{-# LANGUAGE OverloadedStrings #-}
-- | Strict pure-Haskell XML 1.0 + Namespaces 1.0 parser using HXT and @xml-conduit@.
--
-- Security & correctness guarantees:
--   * Bounded byte length, element nesting depth and attributes per element.
--   * Explicit fail-closed rejection of @<!DOCTYPE@ and @<!ENTITY@ declarations
--     outside XML comments and CDATA sections (XXE / billion-laughs defense).
--   * Strict UTF-8 validation.
--   * HXT checks the syntax of the original XML without fetching resources.
--   * @xml-conduit@ decodes XML entities and constructs the sole extraction
--     tree. Namespace declarations and qualified names are checked below.
module Ox0.Codec.StrictXml
  ( FeedEntry (..)
  , parseSitemapUrls
  , parseFeedEntries
  , parseFeedEntriesFrom
  ) where

import Control.Monad (unless, when)
import qualified Data.Bifunctor as Bifunctor
import Data.ByteString (ByteString)
import qualified Data.ByteString as BS
import Data.Char (digitToInt, isAscii, isDigit, isHexDigit, isSpace, ord)
import qualified Data.Map.Strict as Map
import Data.Maybe (fromMaybe, isNothing, mapMaybe)
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import qualified Data.Text.Lazy as TL
import Data.XML.Types (Name (..))
import Network.URI (URI, escapeURIString, parseURI, parseURIReference, relativeTo)
import qualified Text.Parsec as P
import Text.XML.HXT.Parser.XmlCharParser (withNormNewline)
import qualified Text.XML.HXT.Parser.XmlParsec as HXT
import qualified Text.XML.HXT.Parser.XmlTokenParser as Token
import Text.XML
  ( Document (..)
  , Element (..)
  , Node (..)
  , ParseSettings (..)
  , decodeXmlEntities
  , def
  , parseText
  )

data FeedEntry = FeedEntry
  { feTitle       :: !Text
  , feLink        :: !Text
  , fePublishedAt :: !Text
  } deriving (Eq, Show)

maxXmlDepth :: Int
maxXmlDepth = 64

-- HXT checks each name against the remaining attributes. Cap the work
-- before that scan, counting namespace declarations like any other attribute.
maxXmlAttributes :: Int
maxXmlAttributes = 128

httpP :: Text
httpP = "http:" <> "/" <> "/"

sitemapNs :: Text
sitemapNs = httpP <> "www." <> "sitemaps.org/schemas/sitemap/0.9"

atomNs :: Text
atomNs = httpP <> "www." <> "w3.org/2005/Atom"

rdfNs :: Text
rdfNs = httpP <> "www." <> "w3.org/1999/02/22-rdf-syntax-ns#"

rss1Ns :: Text
rss1Ns = httpP <> "purl." <> "org/rss/1.0/"

dcNs :: Text
dcNs = httpP <> "purl." <> "org/dc/elements/1.1/"

-- HXT's document parser commits to a declaration on any "<?xml" prefix,
-- including xml-stylesheet. Backtrack only over the optional declaration.
-- Use the XML 1.0 version literal because HXT's versionNum accepts any
-- sequence of name characters. Omit the DTD production entirely.
checkXmlSyntax :: Text -> Either String ()
checkXmlSyntax txt =
  case P.runParser syntax (withNormNewline ()) "XML" (T.unpack txt) of
    Right () -> Right ()
    Left err ->
      let pos = P.errorPos err
      in Left ("XML at line " <> show (P.sourceLine pos) <> ", column "
            <> show (P.sourceColumn pos) <> ": malformed XML syntax")
  where
    syntax = do
      P.optional (P.try declaration)
      P.skipMany HXT.misc
      _ <- HXT.element
      P.skipMany HXT.misc
      P.eof
    declaration = do
      _ <- P.string "<?xml"
      Token.skipS
      _ <- Token.keyword "version"
      Token.eq
      _ <- Token.quoted (P.string "1.0")
      P.optional HXT.encodingDecl
      P.optional HXT.sDDecl
      Token.skipS0
      P.string "?>"

-- | Parse an XML document strictly with byte cap, DTD/ENTITY rejection, UTF-8
-- validation, W3C XML 1.0 + Namespaces 1.0 parsing via @xml-conduit@, and
-- bounded element nesting depth + undeclared namespace prefix rejection.
parseStrictXml :: Int -> ByteString -> Either String Document
parseStrictXml maxBytes raw
  | BS.length raw > maxBytes =
      Left ("XML payload exceeds byte cap of " <> show maxBytes)
  | BS.elem 0 raw =
      Left "XML payload must not contain NUL bytes"
  | otherwise = do
      txt <- case TE.decodeUtf8' raw of
               Left err -> Left ("invalid UTF-8 in XML: " <> show err)
               Right t  -> Right t
      let cleanTxt = fromMaybe txt (T.stripPrefix "\xFEFF" txt)
      rejectDtdOrEntity cleanTxt
      checkXmlSyntax cleanTxt
      let settings = def { psDecodeEntities = decodeXmlEntities, psRetainNamespaces = True }
      doc <- case parseText settings (TL.fromStrict cleanTxt) of
               Left err -> Left ("malformed XML: " <> show err)
               Right d  -> Right d
      validateTree 1 (documentRoot doc)
      Right doc

-- | Scan XML markup outside processing instructions (@<? ... ?>@), comments
-- (@<!-- ... -->@), and CDATA sections (@<![CDATA[ ... ]]>@), rejecting:
--   * numeric character references beyond the Unicode range
--   * @<!DOCTYPE@ and @<!ENTITY@ declarations
--   * whitespace immediately after @<@ or @</@ or between @/@ and @>@
--   * reserved case variants of the XML processing instruction target
--   * missing whitespace between adjacent XML attributes or XML-declaration pseudo-attributes
rejectDtdOrEntity :: Text -> Either String ()
rejectDtdOrEntity original = Bifunctor.first reportPosition (go original)
  where
    -- Internal positions are original suffixes, so the successful scan does
    -- no line/column bookkeeping. Resolve the position only on failure.
    reportPosition (suffix, message) =
      let sourceBytes = TE.encodeUtf8 original
          offset = BS.length sourceBytes - BS.length (TE.encodeUtf8 suffix)
          prefix = TE.decodeUtf8 (BS.take offset sourceBytes)
          (line, column, _) = T.foldl' advancePosition (1, 1, False) prefix
      in "XML at line " <> show line <> ", column " <> show column <> ": " <> message

    advancePosition :: (Int, Int, Bool) -> Char -> (Int, Int, Bool)
    advancePosition (!line, _, _) '\r' = (line + 1, 1, True)
    advancePosition (!line, _, True) '\n' = (line, 1, False)
    advancePosition (!line, _, False) '\n' = (line + 1, 1, False)
    advancePosition (!line, !column, _) _ = (line, column + 1, False)

    -- HXT accumulates character references in Int. Bound every prefix
    -- before parsing so even a very long numeral cannot wrap. The largest
    -- intermediate is 0x10ffff * 16 + 15, safe even with a 32-bit Int.
    checkReference suffix =
      case T.stripPrefix "&#" suffix of
        Nothing -> Right ()
        Just digits -> case T.stripPrefix "x" digits of
          Just hex -> checkDigits isHexDigit 16 0 hex
          Nothing -> checkDigits isDigit 10 0 digits
      where
        checkDigits valid base !value input
          | value > 0x10ffff = Left (suffix, "XML character reference exceeds Unicode range")
          | Just (c, more) <- T.uncons input, valid c =
              checkDigits valid base (value * base + digitToInt c) more
          | otherwise = Right () -- HXT checks syntax and XML character validity.

    go t =
      let rest = T.dropWhile (\c -> c /= '<' && c /= '&') t
      in if T.null rest
           then Right ()
           else if "&" `T.isPrefixOf` rest
             then checkReference rest >> go (T.drop 1 rest)
           else if "<?" `T.isPrefixOf` rest
             then
               let afterPi = T.drop 2 rest
                   (piBody, after) = T.breakOn "?>" afterPi
               in if T.null after
                    then Right ()
                    else do
                      let target = T.takeWhile (not . isSpace) piBody
                      when (target /= "xml" && T.toLower target == "xml") $
                        Left (afterPi, "reserved XML processing instruction target; XML declaration must be lowercase")
                      when (target == "xml") $
                        Bifunctor.first (\(suffix, message) -> (suffix <> after, message)) (checkPseudoAttrSep piBody)
                      go (T.drop 2 after)
             else if "<!--" `T.isPrefixOf` rest
               then
                 let (commentBody, after) = T.breakOn "-->" (T.drop 4 rest)
                 in if T.null after || "--" `T.isInfixOf` commentBody || "-" `T.isSuffixOf` commentBody
                      then Left (rest, "invalid XML comment")
                      else go (T.drop 3 after)
               else if "<![CDATA[" `T.isPrefixOf` rest
                 then
                   let (_, after) = T.breakOn "]]>" (T.drop 9 rest)
                   in if T.null after then Right () else go (T.drop 3 after)
                 else
                   let headLow = T.toLower (T.take 9 rest)
                       afterLt = T.drop 1 rest
                       hasInvalidTagWs =
                         case T.uncons afterLt of
                           Just (c, _) | isSpace c -> True
                           Just ('/', afterSlash) ->
                             case T.uncons afterSlash of
                               Just (c, _) | isSpace c -> True
                               _                       -> False
                           _ -> False
                   in if "<!doctype" `T.isPrefixOf` headLow || "<!entity" `T.isPrefixOf` headLow
                        then Left (rest, "XML DTD/ENTITY declarations are forbidden")
                        else if hasInvalidTagWs
                          then Left (rest, "XML whitespace immediately after '<' or '</' is forbidden")
                          else scanStartTag afterLt

    checkPseudoAttrSep :: Text -> Either (Text, String) ()
    checkPseudoAttrSep = loop Nothing
      where
        loop mQuote s =
          case T.uncons s of
            Nothing -> Right ()
            Just (c, r) ->
              case mQuote of
                Just q
                  | c == q ->
                      case T.uncons r of
                        Nothing               -> Right ()
                        Just (nextC, _)
                          | isSpace nextC     -> loop Nothing r
                          | otherwise         -> Left (r, "missing required whitespace between XML declaration pseudo-attributes")
                  | otherwise -> loop mQuote r
                Nothing
                  | c == '"' || c == '\'' -> loop (Just c) r
                  | otherwise             -> loop Nothing r

    scanStartTag :: Text -> Either (Text, String) ()
    scanStartTag = loop 0 Nothing
      where
        loop :: Int -> Maybe Char -> Text -> Either (Text, String) ()
        loop !count mQuote s =
          case T.uncons s of
            Nothing -> Right ()
            Just (c, r) ->
              case mQuote of
                Just q
                  | c == q ->
                      case T.uncons r of
                        Nothing -> Right ()
                        Just (nextC, _)
                          | isSpace nextC || nextC == '>' || nextC == '/' -> loop count Nothing r
                          | otherwise -> Left (r, "missing required whitespace between XML attributes")
                  | c == '&' -> checkReference s >> loop count mQuote r
                  | otherwise -> loop count mQuote r
                Nothing
                  | c == '>'            -> go r
                  | c == '"' || c == '\'' ->
                      if count >= maxXmlAttributes
                        then Left (s, "XML attribute count exceeds limit " <> show maxXmlAttributes)
                        else loop (count + 1) (Just c) r
                  | c == '/' ->
                      case T.uncons r of
                        Just (c2, _) | isSpace c2 ->
                          Left (r, "XML whitespace between '/' and '>' in empty-element tag is forbidden")
                        _ -> loop count Nothing r
                  | c == '<'            -> go s
                  | otherwise           -> loop count Nothing r

validateTree :: Int -> Element -> Either String ()
validateTree d el
  | d > maxXmlDepth =
      Left ("XML nesting depth exceeds limit " <> show maxXmlDepth)
  | otherwise = do
      checkQualifiedName (elementName el)
      mapM_ checkAttribute (Map.toList (elementAttributes el))
      mapM_ (validateTree (d + 1)) (childElements el)

-- With psRetainNamespaces, xml-conduit represents a declaration as an
-- unqualified attribute whose local name is "xmlns" or "xmlns:prefix".
checkAttribute :: (Name, Text) -> Either String ()
checkAttribute (name, value)
  -- xml-types compares expanded names without their lexical prefix.
  | isNothing (namePrefix name), name == Name "xmlns" Nothing Nothing = checkBinding ""
  | isNothing (namePrefix name), isNothing (nameNamespace name)
  , Just prefix <- T.stripPrefix "xmlns:" (nameLocalName name) = do
      unless (isNcName prefix && prefix /= "xmlns" && not (T.null value)) $
        Left "invalid XML namespace prefix declaration"
      checkBinding prefix
  | otherwise = checkQualifiedName name
  where
    checkBinding :: Text -> Either String ()
    checkBinding prefix =
      when ((prefix == "xml") /= (value == xmlNamespace)
            || value == httpP <> "www.w3.org/2000/xmlns/") $
        Left "invalid reserved XML namespace binding"

xmlNamespace :: Text
xmlNamespace = httpP <> "www.w3.org/XML/1998/namespace"

checkQualifiedName :: Name -> Either String ()
checkQualifiedName n = do
  unless (isNcName (nameLocalName n) && maybe True isNcName (namePrefix n)) $
    Left "invalid XML element or attribute name"
  case namePrefix n of
    Just p | isNothing (nameNamespace n) && p /= "xml" ->
      Left ("undeclared XML namespace prefix: " <> T.unpack p)
    _ -> Right ()

-- XML 1.0 Fifth Edition Name productions, without ':' because local names
-- and namespace prefixes are already represented separately by the parser.
isNcName :: Text -> Bool
isNcName name = case T.uncons name of
  Nothing -> False
  Just (first, rest) -> nameStart first && T.all nameChar rest
  where
    nameStart c =
      let cp = ord c
      in c == '_' || inRanges cp
        [ (0x41, 0x5a), (0x61, 0x7a), (0xc0, 0xd6), (0xd8, 0xf6)
        , (0xf8, 0x2ff), (0x370, 0x37d), (0x37f, 0x1fff), (0x200c, 0x200d)
        , (0x2070, 0x218f), (0x2c00, 0x2fef), (0x3001, 0xd7ff)
        , (0xf900, 0xfdcf), (0xfdf0, 0xfffd), (0x10000, 0xeffff)
        ]
    nameChar c = nameStart c || c == '-' || c == '.'
      || inRanges (ord c) [(0x30, 0x39), (0xb7, 0xb7), (0x300, 0x36f), (0x203f, 0x2040)]
    inRanges n = any (\(lo, hi) -> lo <= n && n <= hi)

-- | Parse @<loc>@ URLs from an XML Sitemap (@<urlset>@) document.
-- Requires the Sitemap 0.9 namespace, enforces that @<loc>@ appears strictly as
-- a direct child of a direct @<url>@ child of @<urlset>@ with character data
-- only (no child elements), and fails closed if URL count exceeds @maxUrls@.
parseSitemapUrls :: Int -> Int -> ByteString -> Either String [Text]
parseSitemapUrls maxBytes maxUrls raw = do
  doc <- parseStrictXml maxBytes raw
  let root   = documentRoot doc
      rName  = elementName root
      rLocal = nameLocalName rName
      rNs    = nameNamespace rName
  when (rLocal /= "urlset" || rNs /= Just sitemapNs) $
    Left ("expected <urlset> in Sitemap 0.9 namespace, got <" <> T.unpack rLocal <> ">")
  urls <- collectUrlset (childElements root)
  if length urls > maxUrls
    then Left ("sitemap exceeds max URL count of " <> show maxUrls)
    else Right urls
  where
    expectedNs = Just sitemapNs

    collectUrlset :: [Element] -> Either String [Text]
    collectUrlset els = concat <$> mapM inspectTop els

    inspectTop :: Element -> Either String [Text]
    inspectTop el
      | nameLocalName (elementName el) == "url" && nameNamespace (elementName el) == expectedNs = do
          locs <- collectUrlChildren (childElements el)
          case locs of
            [loc] -> Right [loc]
            []    -> Left "sitemap <url> missing required <loc> element"
            _     -> Left "sitemap <url> must contain exactly one <loc> element"
      | containsLocal "loc" el || containsLocal "url" el =
          Left "sitemap <loc>/<url> element placed outside valid <urlset>/<url> structure"
      | otherwise =
          Right []

    collectUrlChildren :: [Element] -> Either String [Text]
    collectUrlChildren els = concat <$> mapM inspectInUrl els

    inspectInUrl :: Element -> Either String [Text]
    inspectInUrl el
      | nameLocalName (elementName el) == "loc" && nameNamespace (elementName el) == expectedNs = do
          unless (null (childElements el)) $
            Left "sitemap <loc> must not contain child elements"
          let locTxt = T.strip (directText el)
          if T.null locTxt
            then Left "empty sitemap <loc> element"
            else Right [locTxt]
      | containsLocal "loc" el || containsLocal "url" el =
          Left "sitemap <loc>/<url> element must not be nested or in foreign namespace"
      | otherwise =
          Right []

    containsLocal :: Text -> Element -> Bool
    containsLocal local el =
      nameLocalName (elementName el) == local
        || any (containsLocal local) (childElements el)

-- | Parse RSS 2.0, RSS 1.0 (RDF), or Atom 1.0 feed entries strictly.
parseFeedEntries :: Int -> Int -> ByteString -> Either String [FeedEntry]
parseFeedEntries = parseFeedEntriesAt Nothing

-- | The fetched document URL is the initial base for Atom relative links.
-- The caller still validates the resolved link against the source's public host.
parseFeedEntriesFrom :: Text -> Int -> Int -> ByteString -> Either String [FeedEntry]
parseFeedEntriesFrom source = parseFeedEntriesAt (parseURI (T.unpack source))

parseFeedEntriesAt :: Maybe URI -> Int -> Int -> ByteString -> Either String [FeedEntry]
parseFeedEntriesAt base maxBytes maxItems raw = do
  doc <- parseStrictXml maxBytes raw
  let root   = documentRoot doc
      rName  = elementName root
      rLocal = nameLocalName rName
      rNs    = nameNamespace rName
  case (rLocal, rNs) of
    ("feed", ns) | ns `elem` [Nothing, Just atomNs] ->
      let entries = filter (hasName ns "entry") (childElements root)
      in Right (map (extractAtomEntry ns (atomBase base root)) (take maxItems entries))

    ("rss", Nothing) ->
      case filter (hasName Nothing "channel") (childElements root) of
        []     -> Left "RSS feed missing required <channel> element"
        [chan] ->
          let items = filter (hasName Nothing "item") (childElements chan)
          in Right (map extractRss2Item (take maxItems items))
        _      -> Left "RSS feed must contain exactly one <channel> element"

    ("RDF", Just ns) | ns == rdfNs ->
      let items = filter (hasName (Just rss1Ns) "item") (childElements root)
      in Right (map extractRss1Item (take maxItems items))

    _ ->
      Left ("unsupported XML feed root element: <" <> T.unpack rLocal <> ">")

extractAtomEntry :: Maybe Text -> Maybe URI -> Element -> FeedEntry
extractAtomEntry ns base el =
  let kids  = childElements el
      title = firstChildText ns "title" kids
      link  = pickAtomLink ns (atomBase base el) kids
      pub   = firstNonEmpty
                [ firstChildText ns "published" kids
                , firstChildText ns "updated" kids
                ]
  in FeedEntry title link pub

-- | Select only Atom links with omitted, short or expanded alternate relations; never
-- fall back to @rel="self"@ or @rel="enclosure"@ machine URLs.
pickAtomLink :: Maybe Text -> Maybe URI -> [Element] -> Text
pickAtomLink ns base kids =
  let links = filter (hasName ns "link") kids
      hrefOf e = fmap T.strip (attrValue "href" e)
      isAlternate Nothing = True
      isAlternate (Just raw) =
        let rel = T.strip raw
        in T.toLower rel == "alternate"
           || rel == httpP <> "www.iana.org/assignments/relation/alternate"
      alternates =
        [ h
        | e <- links
        , Just href <- [hrefOf e]
        , not (T.null href)
        , isAlternate (attrValue "rel" e)
        , Just h <- [T.pack . show <$> resolveAtomUrl (atomBase base e) href]
        ]
  in case alternates of
       (h:_) -> h
       []    -> ""

atomBase :: Maybe URI -> Element -> Maybe URI
atomBase prior el =
  case Map.lookup (Name "base" (Just xmlNamespace) (Just "xml")) (elementAttributes el) of
    Nothing -> prior
    Just b  -> resolveAtomUrl prior (T.strip b)

resolveAtomUrl :: Maybe URI -> Text -> Maybe URI
resolveAtomUrl base raw
  | T.all isAtomIriChar raw =
      let ascii = escapeURIString isAscii (T.unpack raw)
      in case base of
           Nothing -> parseURI ascii
           Just u  -> fmap (`relativeTo` u) (parseURIReference ascii)
  | otherwise = Nothing

-- RFC 4287 link references may contain RFC 3987 ucschar characters. Map
-- those to UTF-8 escapes without rewriting existing ASCII escapes or URI
-- delimiters; URI syntax and the downstream HTTPS/host policy still apply.
-- Private-use IRI characters are deliberately not part of public feed links.
isAtomIriChar :: Char -> Bool
isAtomIriChar c =
  let n = ord c
  in isAscii c
     || (n >= 0xA0 && n <= 0xD7FF)
     || (n >= 0xF900 && n <= 0xFDCF)
     || (n >= 0xFDF0 && n <= 0xFFEF)
     || (n >= 0x10000 && n <= 0xDFFFD && n `mod` 0x10000 <= 0xFFFD)
     || (n >= 0xE1000 && n <= 0xEFFFD)

extractRss2Item :: Element -> FeedEntry
extractRss2Item el =
  let kids  = childElements el
      title = firstChildText Nothing "title" kids
      link  = firstChildText Nothing "link" kids
      pub   = firstNonEmpty
                [ firstChildText Nothing "pubDate" kids
                , firstChildText (Just dcNs) "date" kids
                , firstChildText (Just atomNs) "updated" kids
                ]
  in FeedEntry title link pub

extractRss1Item :: Element -> FeedEntry
extractRss1Item el =
  let kids  = childElements el
      title = firstChildText (Just rss1Ns) "title" kids
      link  = firstChildText (Just rss1Ns) "link" kids
      pub   = firstNonEmpty
                [ firstChildText (Just dcNs) "date" kids
                , firstChildText (Just rss1Ns) "pubDate" kids
                , firstChildText (Just atomNs) "updated" kids
                ]
  in FeedEntry title link pub

hasName :: Maybe Text -> Text -> Element -> Bool
hasName expectedNs local el =
  let n = elementName el
  in nameLocalName n == local && nameNamespace n == expectedNs

childElements :: Element -> [Element]
childElements el = mapMaybe toElem (elementNodes el)
  where
    toElem (NodeElement e) = Just e
    toElem _               = Nothing

directText :: Element -> Text
directText el = T.concat [t | NodeContent t <- elementNodes el]

-- | Collect all descendant character data within a selected metadata element
-- (preserving Atom @type="xhtml"@ titles and inline markup).
collectAllText :: Element -> Text
collectAllText el = T.concat (map nodeText (elementNodes el))
  where
    nodeText (NodeContent t) = t
    nodeText (NodeElement e) = collectAllText e
    nodeText _               = ""

firstChildText :: Maybe Text -> Text -> [Element] -> Text
firstChildText expectedNs local kids =
  case filter (hasName expectedNs local) kids of
    (e:_) -> T.strip (normalizeWs (collectAllText e))
    []    -> ""

firstNonEmpty :: [Text] -> Text
firstNonEmpty [] = ""
firstNonEmpty (t:ts)
  | T.null t  = firstNonEmpty ts
  | otherwise = t

normalizeWs :: Text -> Text
normalizeWs = T.unwords . T.words . T.map (\c -> if isSpace c then ' ' else c)

attrValue :: Text -> Element -> Maybe Text
attrValue local el =
  case [v | (k, v) <- Map.toList (elementAttributes el), nameLocalName k == local, isNothing (nameNamespace k)] of
    (v:_) -> Just v
    []    -> Nothing
