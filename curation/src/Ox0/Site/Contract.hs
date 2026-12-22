{-# LANGUAGE OverloadedStrings #-}
-- | Strict 4-file static public site contract validator.
--
-- Enforces fail-closed invariants by construction across @index.html@,
-- @styles.css@, @robots.txt@, and @sitemap.xml@:
--   * One leading HTML5 doctype and no other declarations or directives.
--   * Zero JavaScript, zero inline event handlers, zero @<style>@ / @style=@.
--   * Zero rawtext/RCDATA parser-differential elements (@<noembed>@, @<noframes>@,
--     @<noscript>@, @<xmp>@, @<textarea>@, @<plaintext>@, @<listing>@) and no
--     nested markup inside @<title>@.
--   * No CSS imports, @url(...)@ or @image-set(...)@ in @styles.css@, plus a real
--     @\@media (... prefers-reduced-motion ...)@ query outside comments/strings.
--   * Only local @url(#ident)@ fragment references in non-URL SVG/HTML attributes.
--   * Zero @srcset@ / @imagesrcset@ multi-URL attributes; every URL attribute
--     validated via @network-uri@ ('parseStrictHttpsUri') or local allowlist.
--   * Zero internal operations host leakage (including HTML5 named/numeric entities
--     via @tagsoup@, CSS backslash escapes, percent-encoding via @http-types@, and
--     split-tag obfuscation).
--   * Strict XML Sitemap validation via @xml-conduit@ ('parseSitemapUrls').
module Ox0.Site.Contract
  ( PublicArtifactSet (..)
  , ContractError (..)
  , containsForbiddenHost
  , validatePublicSite
  ) where

import Control.Monad (unless, when)
import Data.ByteString (ByteString)
import qualified Data.ByteString as BS
import Data.Char (chr, digitToInt, isAlphaNum, isAscii, isAsciiLower, isAsciiUpper, isDigit, isHexDigit)
import qualified Data.Set as Set
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Network.HTTP.Types.URI (urlDecode)
import Numeric (readHex)
import Ox0.Codec.StrictXml (parseSitemapUrls)
import Ox0.Net.Uri (parseStrictHttpsUri)
import Ox0.Policy (Policy (..), PublicationsConfig (..), RuntimeLimits (..), SitePolicy (..))
import Text.HTML.TagSoup (Tag (..), parseTags)
import Text.HTML.TagSoup.Entity (lookupNamedEntity)

data PublicArtifactSet = PublicArtifactSet
  { pasIndexHtml  :: !ByteString
  , pasStylesCss  :: !ByteString
  , pasRobotsTxt  :: !ByteString
  , pasSitemapXml :: !ByteString
  } deriving (Eq, Show)

newtype ContractError = ContractError { unContractError :: Text }
  deriving (Eq, Show)

validatePublicSite :: Policy -> PublicArtifactSet -> Either ContractError ()
validatePublicSite pol art = do
  let sp   = polSite pol
      maxB = rtMaxLiveFileBytes (polRuntime pol)
  requireBoundedBytes maxB "index.html"  (pasIndexHtml art)
  requireBoundedBytes maxB "styles.css"  (pasStylesCss art)
  requireBoundedBytes maxB "robots.txt"  (pasRobotsTxt art)
  requireBoundedBytes maxB "sitemap.xml" (pasSitemapXml art)

  htmlTxt   <- decodeUtf8Strict "index.html"  (pasIndexHtml art)
  cssTxt    <- decodeUtf8Strict "styles.css"  (pasStylesCss art)
  robotsTxt <- decodeUtf8Strict "robots.txt"  (pasRobotsTxt art)
  smapTxt   <- decodeUtf8Strict "sitemap.xml" (pasSitemapXml art)

  forbidOpsHosts sp "index.html"  htmlTxt
  forbidOpsHosts sp "styles.css"  cssTxt
  forbidOpsHosts sp "robots.txt"  robotsTxt
  forbidOpsHosts sp "sitemap.xml" smapTxt

  validateCssStrict cssTxt
  validateHtml sp htmlTxt
  validateSitemap pol (pasSitemapXml art)
  validateRobots sp robotsTxt

requireBoundedBytes :: Int -> Text -> ByteString -> Either ContractError ()
requireBoundedBytes maxB name bs = do
  when (BS.null bs) $
    Left (ContractError ("missing or empty public file: " <> name))
  when (BS.length bs > maxB) $
    Left (ContractError ("public file exceeds max_live_file_bytes (" <> T.pack (show maxB) <> "): " <> name))

decodeUtf8Strict :: Text -> ByteString -> Either ContractError Text
decodeUtf8Strict name bs =
  case TE.decodeUtf8' bs of
    Left _    -> Left (ContractError ("invalid UTF-8 in public file: " <> name))
    Right txt -> pure txt

-- | Return 'True' if any forbidden operations host appears raw or obfuscated
-- via HTML entities, CSS backslash escapes, percent-encoding, or control characters.
containsForbiddenHost :: SitePolicy -> Text -> Bool
containsForbiddenHost sp raw = not (null (leakedForbiddenHosts sp raw))

leakedForbiddenHosts :: SitePolicy -> Text -> [Text]
leakedForbiddenHosts sp raw =
  let normalized = T.toLower (percentDecode (decodeCssEscapes (percentDecode (decodeHtmlEntities raw))))
      noCtrl     = T.filter (\c -> c > '\x1f' && c /= '\x7f') normalized
  in filter (\h -> h `T.isInfixOf` normalized || h `T.isInfixOf` noCtrl) (siteForbiddenHosts sp)

-- | Fail closed if any forbidden operations host appears raw or obfuscated via
-- HTML entities, CSS backslash escapes, percent-encoding, or control characters.
forbidOpsHosts :: SitePolicy -> Text -> Text -> Either ContractError ()
forbidOpsHosts sp ctx raw = do
  let leaked = leakedForbiddenHosts sp raw
  unless (null leaked) $
    Left (ContractError ("operations host leaked in " <> ctx <> ": " <> T.intercalate ", " leaked))

-- | Forbid imports, URL functions and image sets in @styles.css@, and
-- verify that a real @\@media@ rule declaring @prefers-reduced-motion@ is present
-- outside CSS comments and quoted strings.
validateCssStrict :: Text -> Either ContractError ()
validateCssStrict raw = do
  let stripped        = stripCssComments raw
      decoded         = T.toLower (decodeCssEscapes stripped)
      compact         = T.filter (\c -> c > '\x20' && c /= '\x7f') decoded
      unquotedDecoded = T.toLower (decodeCss ForMediaRule (stripCssCommentsAndStrings raw))
  when ("@import" `T.isInfixOf` decoded || "@import" `T.isInfixOf` compact) $
    Left (ContractError "CSS @import is forbidden in static styles.css")
  when ("url(" `T.isInfixOf` decoded || "url(" `T.isInfixOf` compact) $
    Left (ContractError "CSS url(...) is forbidden in static styles.css")
  -- String candidates in image-set (including -webkit-image-set) fetch
  -- resources without url(). Keep the static stylesheet resource-free.
  when ("image-set(" `T.isInfixOf` compact) $
    Left (ContractError "CSS image-set(...) is forbidden in static styles.css")
  unless (hasReducedMotionMediaQuery unquotedDecoded) $
    Left (ContractError "styles.css must declare @media (prefers-reduced-motion: reduce)")

-- | Require the site's dedicated reduced-motion media rule outside comments
-- and strings. The public stylesheet uses a single positive feature test,
-- not a compound query whose qualifiers could disable it on some devices.
hasReducedMotionMediaQuery :: Text -> Bool
hasReducedMotionMediaQuery = seekTopLevel 0
  where
    seekTopLevel :: Int -> Text -> Bool
    seekTopLevel 0 t =
      -- Only an at-rule can end at a semicolon. In a qualified rule it
      -- belongs to the prelude all the way to the opening block.
      let start = T.dropWhile cssSpace t
          atRule = maybe False (isAsciiLower . fst) (T.stripPrefix "@" start >>= T.uncons)
          (header, rest) = T.break (\c -> c == '{' || (atRule && c == ';')) start
      in case T.uncons rest of
           Just ('{', body) ->
             maybe False (matchesReducedMotion . stripCssSpace) (T.stripPrefix "@media" (stripCssSpace header))
             || seekTopLevel 1 body
           Just (_, tailText) ->
             -- Do not restart inside a function or bracketed at-rule.
             not (T.any (`elem` ("([" :: String)) header) && seekTopLevel 0 tailText
           Nothing -> False
    seekTopLevel depth t =
      case T.uncons (T.dropWhile (\c -> c /= '{' && c /= '}') t) of
        Just ('{', rest) -> seekTopLevel (depth + 1) rest
        Just (_, rest)  -> seekTopLevel (depth - 1) rest
        Nothing          -> False

    stripCssSpace = T.dropAround cssSpace
    cssSpace c = c `elem` [' ', '\t', '\r', '\n', '\f']

    matchesReducedMotion prelude =
      case T.stripPrefix "(" prelude >>= T.stripSuffix ")" of
        Just feature ->
          let (name, value) = T.breakOn ":" feature
          in stripCssSpace name == "prefers-reduced-motion"
             && not (T.null value)
             && stripCssSpace (T.drop 1 value) == "reduce"
        Nothing -> False

-- | Linear-time O(n) CSS comment stripper that preserves quoted strings
-- (@"..."@ and @'...'@ with backslash escapes) so literal @/*@ inside a string
-- cannot mask subsequent declarations.
stripCssComments :: Text -> Text
stripCssComments = stripCssImpl True

-- | Remove comments and mask whole quoted tokens without erasing their
-- syntactic position. A quoted token is never CSS whitespace.
stripCssCommentsAndStrings :: Text -> Text
stripCssCommentsAndStrings = stripCssImpl False

stripCssImpl :: Bool -> Text -> Text
stripCssImpl keepStrings = T.concat . reverse . go []
  where
    go acc t =
      case T.uncons t of
        Nothing -> acc
        Just ('/', rest)
          | Just ('*', body) <- T.uncons rest ->
              let (_, after) = T.breakOn "*/" body
                  -- A preceding hex escape can consume one whitespace
                  -- character. Keep a second one as the token boundary.
                  separated = "  " : acc
              in if T.null after
                   then separated
                   else go separated (T.drop 2 after)
        Just ('\\', rest) ->
          case T.uncons rest of
            Nothing       -> "\\" : acc
            Just (c2, r2) -> go (T.singleton c2 : "\\" : acc) r2
        Just (q, rest) | q == '"' || q == '\'' ->
          let (strChunk, afterQ) = takeCssString q rest
          in if keepStrings
               then go (strChunk : T.singleton q : acc) afterQ
               else go ("\xfffd" : acc) afterQ
        Just (c, rest) ->
          let (plain, next) = T.break (\ch -> ch == '/' || ch == '"' || ch == '\'' || ch == '\\') rest
          in go (plain : T.singleton c : acc) next

    takeCssString :: Char -> Text -> (Text, Text)
    takeCssString q = loop []
      where
        loop acc s =
          case T.uncons s of
            Nothing -> (T.concat (reverse acc), T.empty)
            Just ('\\', r) ->
              case T.uncons r of
                Nothing       -> (T.concat (reverse ("\\" : acc)), T.empty)
                Just (c2, r2) -> loop (T.singleton c2 : "\\" : acc) r2
            Just (c, r)
              | c == q -> (T.concat (reverse (T.singleton c : acc)), r)
              | otherwise ->
                  let (plain, next) = T.break (\ch -> ch == q || ch == '\\') r
                  in loop (plain : T.singleton c : acc) next

validateHtml :: SitePolicy -> Text -> Either ContractError ()
validateHtml sp htmlTxt = do
  -- Validate the literal declaration before TagSoup projects it into an
  -- ordinary tag record, discarding the original declaration syntax.
  let (declaration, remainder) = T.breakOn ">" (T.dropWhile space htmlTxt)
      declarationWords = filter (not . T.null) (T.split space (T.toLower declaration))
  unless (declarationWords == ["<!doctype", "html"] && not (T.null remainder)) $
    Left (ContractError "index.html must begin with an HTML5 doctype")
  let body = T.drop 1 remainder
  when (hasUnexpectedDeclaration body) $
    Left (ContractError "unexpected HTML declaration or directive")
  st <- foldTags (parseTags body) initState
  when (stInTitle st) $
    Left (ContractError "unclosed <title> element")
  forbidOpsHosts sp "combined HTML text" (T.concat (reverse (stTextChunks st)))
  unless (stHasLang st) $
    Left (ContractError "missing <html lang=\"...\"> declaration")
  unless (stH1Count st == 1) $
    Left (ContractError ("expected exactly one <h1>, found " <> T.pack (show (stH1Count st))))
  unless (stMainCount st == 1) $
    Left (ContractError ("expected exactly one <main>, found " <> T.pack (show (stMainCount st))))
  let canonicals  = reverse (stCanonicals st)
      stylesheets = reverse (stStylesheets st)
  unless (canonicals == [siteCanonicalUrl sp]) $
    Left (ContractError ("canonical URL mismatch: " <> T.intercalate ", " canonicals))
  unless (stylesheets == ["./styles.css"]) $
    Left (ContractError ("stylesheet contract mismatch: " <> T.intercalate ", " stylesheets))
  let missingLinks = filter (`Set.notMember` stLinks st) (siteRequiredLinks sp)
  unless (null missingLinks) $
    Left (ContractError ("missing required links: " <> T.intercalate ", " missingLinks))
  let brokenFragments =
        [ T.drop 1 l
        | l <- Set.toList (stLinks st)
        , "#" `T.isPrefixOf` l
        , T.drop 1 l `Set.notMember` stIds st
        ]
  unless (null brokenFragments) $
    Left (ContractError ("broken fragment link(s): " <> T.intercalate ", " brokenFragments))
  where
    -- TagSoup loses declaration syntax. Skip only complete comments and
    -- quoted attribute values in start tags. The raw host check covers both.
    hasUnexpectedDeclaration txt =
      let (_, suffix) = T.breakOn "<" txt
      in case T.uncons (T.drop 1 suffix) of
           Nothing -> False
           Just ('!', rest) | Just body <- T.stripPrefix "--" rest ->
             let (comment, end) = T.breakOn "-->" body
             in ">" `T.isPrefixOf` comment || "->" `T.isPrefixOf` comment
                || T.null end || "--!>" `T.isInfixOf` comment || "<!--" `T.isInfixOf` comment
                || hasUnexpectedDeclaration (T.drop 3 end)
           Just (ch, rest)
             | ch == '!' || ch == '?' -> True
             | isAsciiLower ch || isAsciiUpper ch -> scanTag (T.dropWhile nameChar rest)
             | otherwise -> hasUnexpectedDeclaration rest

    nameChar c = not (space c || c `elem` ("=<>/\"'" :: String))
    space c = c `elem` (" \t\r\n\f" :: String)
    scanTag t =
      let rest = T.dropWhile space t
          (name, after) = T.span nameChar rest
      in if T.null name
           then hasUnexpectedDeclaration rest
           else case T.stripPrefix "=" (T.dropWhile space after) of
             Nothing -> scanTag after
             Just value ->
               case T.uncons (T.dropWhile space value) of
                 Just (quote, content) | quote == '"' || quote == '\'' ->
                   let end = T.dropWhile (/= quote) content
                   in T.null end || scanTag (T.drop 1 end)
                 Just _ -> scanTag (T.dropWhile (\c -> not (space c || c == '<' || c == '>'))
                                           (T.dropWhile space value))
                 Nothing -> True

    foldTags [] st     = pure st
    foldTags (t:ts) st = stepTag t st >>= foldTags ts

    relTokensOf attrs =
      case lookup "rel" attrs of
        Nothing -> []
        Just r  -> T.words (T.toLower r)

    stepTag (TagOpen rawName rawAttrs) st = do
      let tag   = T.toLower rawName
          attrs = [(T.toLower k, v) | (k, v) <- rawAttrs]
      when (stInTitle st) $
        Left (ContractError ("nested markup is forbidden inside <title>: <" <> tag <> ">"))
      when (length attrs /= Set.size (Set.fromList (map fst attrs))) $
        Left (ContractError ("duplicate attribute on <" <> tag <> ">"))
      when (tag `elem`
            [ "script", "noscript", "iframe", "object", "embed", "form", "style", "base"
            , "xmp", "textarea", "noembed", "noframes", "plaintext", "listing"
            , "set", "animate", "animatetransform", "animatemotion", "animatecolor"
            ]) $
        Left (ContractError ("forbidden tag in zero-JS static site: <" <> tag <> ">"))
      when (tag == "meta" && fmap (T.toLower . T.strip) (lookup "http-equiv" attrs) == Just "refresh") $
        Left (ContractError "forbidden <meta http-equiv=\"refresh\"> in zero-JS static site")
      when (any (\(k, _) -> "on" `T.isPrefixOf` k || k == "style" || k == "srcset" || k == "imagesrcset" || k == "ping") attrs) $
        Left (ContractError ("forbidden inline handler, style, srcset, or ping attribute on <" <> tag <> ">"))

      mapM_ (uncurry (validateAttr sp tag attrs)) attrs

      ids' <- case lookup "id" attrs of
        Nothing -> pure (stIds st)
        Just ident -> do
          when (T.null ident || ident `Set.member` stIds st) $
            Left (ContractError ("empty or duplicate id: " <> ident))
          pure (Set.insert ident (stIds st))

      let relTokens = relTokensOf attrs
          links' = case (tag, lookup "href" attrs) of
            ("a", Just href)    -> Set.insert href (stLinks st)
            ("area", Just href) -> Set.insert href (stLinks st)
            _                   -> stLinks st
          canon' = case (tag, "canonical" `elem` relTokens, lookup "href" attrs) of
            ("link", True, Just h) -> h : stCanonicals st
            _                      -> stCanonicals st
          css' = case (tag, "stylesheet" `elem` relTokens, lookup "href" attrs) of
            ("link", True, Just h) -> h : stStylesheets st
            _                      -> stStylesheets st
          lang'  = stHasLang st || (tag == "html" && maybe False (not . T.null) (lookup "lang" attrs))
          h1'    = stH1Count st + if tag == "h1" then 1 else 0
          main'  = stMainCount st + if tag == "main" then 1 else 0
          title' = stInTitle st || tag == "title"

      pure st
        { stIds         = ids'
        , stLinks       = links'
        , stCanonicals  = canon'
        , stStylesheets = css'
        , stHasLang     = lang'
        , stH1Count     = h1'
        , stMainCount   = main'
        , stInTitle     = title'
        }
    stepTag (TagClose rawName) st =
      let tag = T.toLower rawName
      in if stInTitle st && tag /= "title"
           then Left (ContractError ("unexpected closing tag inside <title>: </" <> tag <> ">"))
           else pure st { stInTitle = tag /= "title" && stInTitle st }
    stepTag (TagText txt) st = do
      -- A greater-than sign is ordinary title RCDATA, not a markup opener.
      when (stInTitle st && "<" `T.isInfixOf` txt) $
        Left (ContractError "less-than text is forbidden inside <title>")
      forbidOpsHosts sp "HTML text" txt
      pure st { stTextChunks = txt : stTextChunks st }
    stepTag _ st =
      if stInTitle st
        then Left (ContractError "comment or directive markup is forbidden inside <title>")
        else pure st

urlAttrs :: [Text]
urlAttrs =
  [ "href"
  , "xlink:href"
  , "action"
  , "formaction"
  , "src"
  , "poster"
  , "cite"
  , "background"
  , "lowsrc"
  , "dynsrc"
  , "longdesc"
  , "manifest"
  ]

validateAttr :: SitePolicy -> Text -> [(Text, Text)] -> Text -> Text -> Either ContractError ()
validateAttr sp tag attrs k v = do
  forbidOpsHosts sp ("attribute " <> k <> " on <" <> tag <> ">") v
  if k `elem` urlAttrs
    then validateUrlAttr tag attrs k v
    else do
      -- For non-URL attributes (e.g. SVG fill/stroke/clip-path), allow strictly
      -- local #fragment references inside url(...).
      let vDec = decodeHtmlEntities v
          vLow = T.toLower (decodeCssEscapes vDec)
      when ("url(" `T.isInfixOf` vLow) $
        unless (isLocalFragmentUrl vDec) $
          Left (ContractError ("non-local url(...) in attribute " <> k <> " on <" <> tag <> ">: " <> v))

isLocalFragmentUrl :: Text -> Bool
isLocalFragmentUrl v =
  case T.stripPrefix "url(#" (T.strip v) >>= T.stripSuffix ")" of
    Just ident -> not (T.null ident) && T.all (\c -> isAscii c && (isAlphaNum c || c == '-' || c == '_')) ident
    Nothing    -> False

validateUrlAttr :: Text -> [(Text, Text)] -> Text -> Text -> Either ContractError ()
validateUrlAttr tag attrs k rawVal
  | rawVal == "./" && tag `elem` ["a", "area"] && k == "href" =
      Right ()
  | rawVal == "./styles.css"
  , tag == "link"
  , k == "href"
  , fmap (T.words . T.toLower) (lookup "rel" attrs) == Just ["stylesheet"] =
      Right ()
  | Just frag <- T.stripPrefix "#" rawVal
  , not (T.null frag)
  , T.all (\c -> isAscii c && (isAlphaNum c || c == '-' || c == '_')) frag
  , tag `elem` ["a", "area"] && k == "href" =
      Right ()
  | otherwise =
      case parseStrictHttpsUri rawVal of
        Right _ -> Right ()
        Left err ->
          Left (ContractError ("invalid URL in " <> k <> " on <" <> tag <> ">: " <> T.pack err))

data HtmlState = HtmlState
  { stIds         :: !(Set.Set Text)
  , stLinks       :: !(Set.Set Text)
  , stCanonicals  :: ![Text]
  , stStylesheets :: ![Text]
  , stHasLang     :: !Bool
  , stH1Count     :: !Int
  , stMainCount   :: !Int
  , stInTitle     :: !Bool
  , stTextChunks  :: ![Text]
  }

initState :: HtmlState
initState = HtmlState Set.empty Set.empty [] [] False 0 0 False []

validateSitemap :: Policy -> ByteString -> Either ContractError ()
validateSitemap pol raw =
  let sp       = polSite pol
      maxBytes = rtMaxLiveFileBytes (polRuntime pol)
      maxUrls  = pubMaxSitemapUrls (polPublications pol)
  in case parseSitemapUrls maxBytes maxUrls raw of
       Left err -> Left (ContractError (T.pack err))
       Right locs ->
         unless (locs == [siteCanonicalUrl sp]) $
           Left (ContractError ("sitemap <loc> mismatch: " <> T.intercalate ", " locs))

validateRobots :: SitePolicy -> Text -> Either ContractError ()
validateRobots sp txt = do
  let expected = "Sitemap: " <> siteCanonicalUrl sp <> "sitemap.xml"
      lines'   = filter ("Sitemap:" `T.isPrefixOf`) (map T.strip (T.lines txt))
  unless (lines' == [expected]) $
    Left (ContractError ("robots.txt sitemap directive mismatch: expected " <> expected))

-- | Decode HTML5 named entities via @tagsoup@'s WHATWG entity table and numeric
-- character references (with or without trailing semicolon, bounded to U+10FFFF).
decodeHtmlEntities :: Text -> Text
decodeHtmlEntities = T.pack . go . T.unpack
  where
    go [] = []
    go ('&':'#':rest) =
      case parseNumericEntity rest of
        Just (ch, after) -> ch : go after
        Nothing          -> '&' : '#' : go rest
    go ('&':rest) =
      case scanNamedEntity 32 [] rest of
        Just (ent, after) | not (null ent) ->
          case lookupNamedEntity (ent <> ";") of
            Just decoded -> decoded <> go after
            Nothing ->
              case lookupNamedEntity (T.unpack (T.toLower (T.pack ent)) <> ";") of
                Just decoded -> decoded <> go after
                Nothing      -> '&' : go rest
        _ -> '&' : go rest
    go (c:rest) = c : go rest

    parseNumericEntity :: String -> Maybe (Char, String)
    parseNumericEntity ('x':cs) = parseDigits 16 isHexDigit cs
    parseNumericEntity ('X':cs) = parseDigits 16 isHexDigit cs
    parseNumericEntity cs       = parseDigits 10 isDigit cs

    parseDigits :: Int -> (Char -> Bool) -> String -> Maybe (Char, String)
    parseDigits base isD input =
      let (digs, afterDigits) = span isD input
          after = case afterDigits of
                    (';':r) -> r
                    r       -> r
      in if null digs
           then Nothing
           else case accBounded base 0 digs of
                  Just n  -> fmap (, after) (validUnicode n)
                  Nothing -> Nothing

    accBounded :: Int -> Int -> String -> Maybe Int
    accBounded _ acc [] = Just acc
    accBounded base acc (d:ds) =
      let next = acc * base + digitToInt d
      in if next > 0x10FFFF
           then Nothing
           else accBounded base next ds

    scanNamedEntity :: Int -> String -> String -> Maybe (String, String)
    scanNamedEntity _ acc (';':after) = Just (reverse acc, after)
    scanNamedEntity 0 _   _           = Nothing
    scanNamedEntity _ _   []          = Nothing
    scanNamedEntity n acc (c:cs)
      | isAlphaNum c = scanNamedEntity (n - 1) (c : acc) cs
      | otherwise    = Nothing

    validUnicode :: Int -> Maybe Char
    validUnicode n
      | n > 0 && n <= 0x10FFFF && not (n >= 0xD800 && n <= 0xDFFF) = Just (chr n)
      | otherwise = Nothing

-- | Percent-decode using @http-types@ 'urlDecode'.
percentDecode :: Text -> Text
percentDecode = TE.decodeLatin1 . urlDecode False . TE.encodeUtf8

decodeCssEscapes :: Text -> Text
decodeCssEscapes = decodeCss ForContent

data CssContext = ForContent | ForMediaRule

-- Escaped punctuation is identifier data. Only literal delimiters may
-- introduce a rule, block or feature. Content checks still decode everything.
decodeCss :: CssContext -> Text -> Text
decodeCss ctx = T.pack . go . T.unpack
  where
    escaped c rest = case ctx of
      ForContent -> c : rest
      ForMediaRule
        | isAlphaNum c || c == '-' -> c : rest
        | otherwise -> '\xfffd' : rest
    continuation rest = case ctx of
      ForContent -> go rest
      ForMediaRule -> '\xfffd' : go rest

    go [] = []
    go ('\\':'\r':'\n':rest) = continuation rest
    go ('\\':c:rest) | c `elem` ("\n\r\f" :: String) = continuation rest
    go ('\\':rest) =
      case span isHexDigit (take 6 rest) of
        (hex@(_:_), _) ->
          let afterHex = drop (length hex) rest
              afterWs  = case afterHex of
                           ('\r':'\n':cs) -> cs
                           (c:cs) | c `elem` (" \t\n\r\f" :: String) -> cs
                           _ -> afterHex
          in case readHex hex of
               [(n, "")] | n > 0 && n <= 0x10FFFF && not (n >= 0xD800 && n <= 0xDFFF) ->
                 escaped (chr n) (go afterWs)
               _ -> '\\' : go rest
        ([], _) ->
          case rest of
            (c:cs) -> escaped c (go cs)
            []     -> ['\\']
    go (c:rest) = c : go rest
