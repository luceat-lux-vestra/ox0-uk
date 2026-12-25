{-# LANGUAGE OverloadedStrings #-}
-- | Strict static public site contract validator.
--
-- Enforces fail-closed invariants by construction across @index.html@,
-- @styles.css@, @robots.txt@, @sitemap.xml@, and verified static raster images
-- under @assets/@:
--   * One leading HTML5 doctype and no other declarations or directives.
--   * Zero JavaScript except exactly one policy-pinned Google Analytics
--     gtag pair in @<head>@; zero inline event handlers, zero @<style>@ / @style=@.
--   * Zero rawtext/RCDATA parser-differential elements (@<noembed>@, @<noframes>@,
--     @<noscript>@, @<xmp>@, @<textarea>@, @<plaintext>@, @<listing>@) and no
--     nested markup inside @<title>@.
--   * No CSS imports, @url(...)@ or @image-set(...)@ in @styles.css@, plus a real
--     @\@media (... prefers-reduced-motion ...)@ query outside comments/strings.
--   * Only local @url(#ident)@ fragment references in non-URL SVG/HTML attributes.
--   * Zero @srcset@ / @imagesrcset@ multi-URL attributes; every URL attribute
--     validated via @network-uri@ ('parseStrictHttpsUri') or strict local allowlist
--     (including verified @assets/<name>.(jpg|jpeg|png|webp|avif)@ on @<img src>@).
--   * Exact 1-to-1 match between local assets referenced in @index.html@ and
--     bounded raster-verified bytes bundled in 'pasAssets'.
--   * Zero internal operations host leakage across the four curated text files
--     (including HTML5 named/numeric entities via @tagsoup@, CSS backslash
--     escapes, percent-encoding via @http-types@, and split-tag obfuscation).
--   * Strict XML Sitemap validation via @xml-conduit@ ('parseSitemapUrls').
module Ox0.Site.Contract
  ( PublicArtifactSet (..)
  , ContractError (..)
  , maxPublicAssets
  , isValidAssetFileName
  , isValidLocalAssetPath
  , extractReferencedLocalAssets
  , containsForbiddenHost
  , validatePublicSite
  ) where

import Control.Monad (unless, when)
import Data.ByteString (ByteString)
import qualified Data.ByteString as BS
import Data.Char (chr, digitToInt, isAlphaNum, isAscii, isAsciiLower, isAsciiUpper, isDigit, isHexDigit)
import qualified Data.Map.Strict as Map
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

maxPublicAssets :: Int
maxPublicAssets = 16

data PublicArtifactSet = PublicArtifactSet
  { pasIndexHtml  :: !ByteString
  , pasStylesCss  :: !ByteString
  , pasRobotsTxt  :: !ByteString
  , pasSitemapXml :: !ByteString
  , pasAssets     :: !(Map.Map FilePath ByteString)
  } deriving (Eq, Show)

newtype ContractError = ContractError { unContractError :: Text }
  deriving (Eq, Show)

-- | Validate an allowlisted static raster filename inside @assets/@.
isValidAssetFileName :: FilePath -> Bool
isValidAssetFileName name =
  let txt = T.pack name
      low = T.toLower txt
      allowedExt = any (`T.isSuffixOf` low) [".jpg", ".jpeg", ".png", ".webp", ".avif"]
      noLeadingDot = case name of
        (c:_) -> c /= '.'
        []    -> False
  in not (null name)
       && null (drop 128 name)
       && noLeadingDot
       && all (\c -> isAscii c && (isAlphaNum c || c == '-' || c == '_' || c == '.')) name
       && not (".." `T.isInfixOf` txt)
       && allowedExt

-- | Validate a canonical relative asset reference (@assets/<safe-name>.<ext>@).
isValidLocalAssetPath :: Text -> Bool
isValidLocalAssetPath raw =
  case T.stripPrefix "assets/" raw of
    Just fileName -> isValidAssetFileName (T.unpack fileName)
    Nothing       -> False

-- | Extract the sorted unique set of valid local @assets/*@ references from
-- @index.html@ @<img src="...">@ tags for live snapshot verification.
extractReferencedLocalAssets :: ByteString -> Either ContractError [FilePath]
extractReferencedLocalAssets rawHtml = do
  htmlTxt <- decodeUtf8Strict "index.html" rawHtml
  let found = foldl' step Set.empty (parseTags htmlTxt)
  when (Set.size found > maxPublicAssets) $
    Left (ContractError "index.html references too many local assets")
  pure (map T.unpack (Set.toAscList found))
  where
    step acc (TagOpen rawName rawAttrs)
      | T.toLower rawName == "img" =
          let attrs = [(T.toLower k, v) | (k, v) <- rawAttrs]
          in case lookup "src" attrs of
               Just srcVal | isValidLocalAssetPath srcVal -> Set.insert srcVal acc
               _                                          -> acc
    step acc _ = acc

validatePublicSite :: Policy -> PublicArtifactSet -> Either ContractError ()
validatePublicSite pol art = do
  let sp   = polSite pol
      maxB = rtMaxLiveFileBytes (polRuntime pol)
  requireBoundedBytes maxB "index.html"  (pasIndexHtml art)
  requireBoundedBytes maxB "styles.css"  (pasStylesCss art)
  requireBoundedBytes maxB "robots.txt"  (pasRobotsTxt art)
  requireBoundedBytes maxB "sitemap.xml" (pasSitemapXml art)
  when (Map.size (pasAssets art) > maxPublicAssets) $
    Left (ContractError "public bundle exceeds maximum static asset count")
  mapM_ (uncurry (validateBundledAsset maxB)) (Map.toAscList (pasAssets art))

  htmlTxt   <- decodeUtf8Strict "index.html"  (pasIndexHtml art)
  cssTxt    <- decodeUtf8Strict "styles.css"  (pasStylesCss art)
  robotsTxt <- decodeUtf8Strict "robots.txt"  (pasRobotsTxt art)
  smapTxt   <- decodeUtf8Strict "sitemap.xml" (pasSitemapXml art)

  forbidOpsHosts sp "index.html"  htmlTxt
  forbidOpsHosts sp "styles.css"  cssTxt
  forbidOpsHosts sp "robots.txt"  robotsTxt
  forbidOpsHosts sp "sitemap.xml" smapTxt

  validateCssStrict cssTxt
  referencedAssets <- validateHtml sp htmlTxt
  let bundledAssets = Set.map T.pack (Map.keysSet (pasAssets art))
      missingAssets = Set.difference referencedAssets bundledAssets
      orphanAssets  = Set.difference bundledAssets referencedAssets
  unless (Set.null missingAssets) $
    Left (ContractError ("missing referenced public asset(s): " <> T.intercalate ", " (Set.toAscList missingAssets)))
  unless (Set.null orphanAssets) $
    Left (ContractError ("unreferenced public asset(s): " <> T.intercalate ", " (Set.toAscList orphanAssets)))
  validateSitemap pol (pasSitemapXml art)
  validateRobots sp robotsTxt

validateBundledAsset :: Int -> FilePath -> ByteString -> Either ContractError ()
validateBundledAsset maxB relPath bs = do
  let relTxt = T.pack relPath
  unless (isValidLocalAssetPath relTxt) $
    Left (ContractError ("invalid public asset path: " <> relTxt))
  requireBoundedBytes maxB relTxt bs
  validateRasterAssetBytes relTxt bs

validateRasterAssetBytes :: Text -> ByteString -> Either ContractError ()
validateRasterAssetBytes relTxt bs =
  let low = T.toLower relTxt
      ok
        | ".jpg" `T.isSuffixOf` low || ".jpeg" `T.isSuffixOf` low =
            BS.pack [0xFF, 0xD8, 0xFF] `BS.isPrefixOf` bs
        | ".png" `T.isSuffixOf` low =
            BS.pack [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A] `BS.isPrefixOf` bs
        | ".webp" `T.isSuffixOf` low =
            BS.length bs >= 12 && BS.take 4 bs == "RIFF" && BS.take 4 (BS.drop 8 bs) == "WEBP"
        | ".avif" `T.isSuffixOf` low =
            isValidAvifFtyp bs
        | otherwise = False
  in unless ok $
       Left (ContractError ("public asset failed raster signature check: " <> relTxt))

-- | Verify a bounded ISO BMFF @ftyp@ box declaring an AVIF-specific brand
-- (@avif@ or @avis@) as major brand or compatible brand (AOM AVIF v1.1.0).
isValidAvifFtyp :: ByteString -> Bool
isValidAvifFtyp bs =
  case BS.unpack (BS.take 4 bs) of
    [b0, b1, b2, b3]
      | BS.length bs >= 16
      , BS.take 4 (BS.drop 4 bs) == "ftyp" ->
          let boxSize :: Integer
              boxSize =
                ((toInteger b0 * 256 + toInteger b1) * 256 + toInteger b2) * 256 + toInteger b3
              major = BS.take 4 (BS.drop 8 bs)
              compatLen = fromInteger (boxSize - 16) :: Int
              compatBytes = BS.take compatLen (BS.drop 16 bs)
              isAvifBrand b = b == "avif" || b == "avis"
              hasAvifCompat rest
                | BS.length rest < 4 = False
                | otherwise =
                    let (brand, next) = BS.splitAt 4 rest
                    in isAvifBrand brand || hasAvifCompat next
          in boxSize >= 16
               && boxSize <= toInteger (BS.length bs)
               && boxSize <= 4096
               && (boxSize - 16) `mod` 4 == 0
               && (isAvifBrand major || hasAvifCompat compatBytes)
    _ -> False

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

validateHtml :: SitePolicy -> Text -> Either ContractError (Set.Set Text)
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
  unless (stGaStage st == GaDone) $
    Left (ContractError "index.html must contain exactly one policy-pinned Google Analytics gtag pair in <head>")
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
  pure (stLocalAssets st)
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
      when (stGaStage st `elem` [GaExternalOpen, GaInlineOpen] && tag /= "script") $
        Left (ContractError ("nested markup is forbidden inside Google Analytics <script>: <" <> tag <> ">"))
      -- Body-only elements implicitly end the head in a browser; reject
      -- them while the head is open so the GA pair cannot drift into an
      -- implicit body. Only head-content elements may appear in <head>.
      when (stInHead st && stGaStage st /= GaDone
            && tag `notElem` ["meta", "title", "link", "script", "template"]) $
        Left (ContractError ("non-head element inside <head> before GA pair complete: <" <> tag <> ">"))
      when (tag == "script" && stTemplateDepth st > 0) $
        Left (ContractError "Google Analytics <script> must not be inside inert <template>")
      when (tag `elem`
            [ "noscript", "iframe", "object", "embed", "form", "style", "base"
            , "xmp", "textarea", "noembed", "noframes", "plaintext", "listing"
            , "set", "animate", "animatetransform", "animatemotion", "animatecolor"
            ]) $
        Left (ContractError ("forbidden tag in zero-JS-except-GA static site: <" <> tag <> ">"))
      when (tag == "meta" && fmap (T.toLower . T.strip) (lookup "http-equiv" attrs) == Just "refresh") $
        Left (ContractError "forbidden <meta http-equiv=\"refresh\"> in zero-JS-except-GA static site")
      when (any (\(k, _) -> "on" `T.isPrefixOf` k || k == "style" || k == "srcset" || k == "imagesrcset" || k == "ping") attrs) $
        Left (ContractError ("forbidden inline handler, style, srcset, or ping attribute on <" <> tag <> ">"))

      gaStage' <- case tag of
        "script" -> validateGaScriptOpen sp (stInHead st) (stGaStage st) attrs
        "head"   -> do
          when (stInHead st || stHeadSeen st || stBodyStarted st) $
            Left (ContractError "late or nested <head> element")
          pure (stGaStage st)
        "body"   -> do
          -- An omitted </head> ends the head implicitly; the GA pair must
          -- already be complete, so it cannot drift into the body.
          unless (stGaStage st == GaDone) $
            Left (ContractError "Google Analytics gtag pair must be complete before <body>")
          pure (stGaStage st)
        _        -> pure (stGaStage st)

      mapM_ (uncurry (validateAttr sp tag attrs)) attrs

      ids' <- case lookup "id" attrs of
        Nothing -> pure (stIds st)
        Just ident -> do
          when (T.null ident || ident `Set.member` stIds st) $
            Left (ContractError ("empty or duplicate id: " <> ident))
          pure (Set.insert ident (stIds st))

      assets' <- case (tag, lookup "src" attrs) of
        ("img", Just srcVal) | isValidLocalAssetPath srcVal -> do
          when (srcVal `Set.member` stLocalAssets st) $
            Left (ContractError ("duplicate local asset reference: " <> srcVal))
          pure (Set.insert srcVal (stLocalAssets st))
        _ -> pure (stLocalAssets st)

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
          inHead' = (stInHead st || tag == "head") && tag /= "body"
                      && not (stInHead st && stGaStage st == GaDone
                              && tag `notElem` ["meta", "title", "link", "script", "template"])
          templateDepth' = stTemplateDepth st + if tag == "template" then 1 else 0
          headSeen' = stHeadSeen st || tag == "head"
          bodyStarted' = stBodyStarted st || tag == "body"
                           || (stInHead st && stGaStage st == GaDone
                               && tag `notElem` ["meta", "title", "link", "script", "template"])
                           -- Body content before the first explicit <head>
                           -- implicitly creates and closes a head; a later
                           -- <head> is ignored by the browser.
                           || (not (stHeadSeen st)
                               && tag `notElem` ["html", "head", "meta", "title", "link", "script", "template"])

      pure st
        { stIds         = ids'
        , stLinks       = links'
        , stLocalAssets = assets'
        , stCanonicals  = canon'
        , stStylesheets = css'
        , stHasLang     = lang'
        , stH1Count     = h1'
        , stMainCount   = main'
        , stInTitle     = title'
        , stInHead      = inHead'
        , stGaStage     = gaStage'
        , stTemplateDepth = templateDepth'
        , stHeadSeen    = headSeen'
        , stBodyStarted = bodyStarted'
        }
    stepTag (TagClose rawName) st = do
      let tag = T.toLower rawName
      when (stInTitle st && tag /= "title") $
        Left (ContractError ("unexpected closing tag inside <title>: </" <> tag <> ">"))
      when (stGaStage st `elem` [GaExternalOpen, GaInlineOpen] && tag /= "script") $
        Left (ContractError ("unexpected closing tag inside Google Analytics <script>: </" <> tag <> ">"))
      case tag of
        "script" -> do
          stage' <- validateGaScriptClose sp (stGaStage st) (stGaBody st)
          pure st { stGaStage = stage', stGaBody = [] }
        "template" ->
          pure st { stTemplateDepth = max 0 (stTemplateDepth st - 1) }
        "head" -> do
          unless (stGaStage st == GaDone) $
            Left (ContractError "Google Analytics gtag pair must be complete before </head>")
          pure st { stInHead = False }
        _ | tag `elem` ["body", "html", "br"] -> do
          -- These closing tags implicitly end the browser head (</br> is
          -- parsed as <br>); before the GA pair completes they would move
          -- the scripts into the body, and a later <head> cannot reopen it.
          unless (stGaStage st == GaDone) $
            Left (ContractError ("closing tag </" <> tag <> "> implicitly starts the body before GA pair complete"))
          pure st { stInHead = False, stBodyStarted = True
                  , stInTitle = tag /= "title" && stInTitle st }
        _ ->
          pure st { stInTitle = tag /= "title" && stInTitle st }
    stepTag (TagText txt) st = do
      -- A greater-than sign is ordinary title RCDATA, not a markup opener.
      when (stInTitle st && "<" `T.isInfixOf` txt) $
        Left (ContractError "less-than text is forbidden inside <title>")
      when (stGaStage st == GaExternalOpen && not (T.all space txt)) $
        Left (ContractError "external Google Analytics <script> must have an empty body")
      when (stInHead st && not (stInTitle st)
            && stGaStage st `notElem` [GaExternalOpen, GaInlineOpen, GaDone]
            && not (T.all space txt)) $
        Left (ContractError "non-whitespace text inside <head> implicitly starts the body")
      forbidOpsHosts sp "HTML text" txt
      pure st
        { stTextChunks = txt : stTextChunks st
        , stGaBody = if stGaStage st == GaInlineOpen
                       then txt : stGaBody st
                       else stGaBody st
        , stInHead = stInHead st
                       && not (stGaStage st == GaDone && not (stInTitle st)
                               && not (T.all space txt))
        , stBodyStarted = stBodyStarted st
                            || (stInHead st && stGaStage st == GaDone
                                && not (stInTitle st) && not (T.all space txt))
                            || (not (stHeadSeen st) && not (stInTitle st)
                                && stGaStage st `notElem` [GaExternalOpen, GaInlineOpen]
                                && not (T.all space txt))
        }
    stepTag _ st
      | stInTitle st =
          Left (ContractError "comment or directive markup is forbidden inside <title>")
      | stGaStage st `elem` [GaExternalOpen, GaInlineOpen] =
          Left (ContractError "comment or directive markup is forbidden inside Google Analytics <script>")
      | otherwise = pure st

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
  | tag == "img" && k == "src" && isValidLocalAssetPath rawVal =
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
  , stLocalAssets :: !(Set.Set Text)
  , stCanonicals  :: ![Text]
  , stStylesheets :: ![Text]
  , stHasLang     :: !Bool
  , stH1Count     :: !Int
  , stMainCount   :: !Int
  , stInTitle     :: !Bool
  , stTextChunks  :: ![Text]
  , stInHead      :: !Bool
  , stGaStage     :: !GaStage
  , stGaBody      :: ![Text]
  , stTemplateDepth :: !Int
  , stHeadSeen    :: !Bool
  , stBodyStarted :: !Bool
  }

initState :: HtmlState
initState = HtmlState Set.empty Set.empty Set.empty [] [] False 0 0 False [] False GaNone [] 0 False False

-- | Google Analytics gtag pair state machine. Exactly one external loader
-- script followed by exactly one inline config script, both in @<head>@,
-- pinned to the policy measurement ID; every other @<script>@ fails closed.
data GaStage
  = GaNone          -- ^ no GA script seen yet
  | GaExternalOpen  -- ^ inside the external gtag.js loader
  | GaExternalDone  -- ^ loader closed, inline config must be next script
  | GaInlineOpen    -- ^ inside the inline config script
  | GaDone          -- ^ pair complete; any further script is forbidden
  deriving (Eq, Show)

gaLoaderUrl :: SitePolicy -> Text
gaLoaderUrl sp =
  "https://www.googletagmanager.com/gtag/js?id=" <> siteGoogleAnalyticsId sp

gaInlineBody :: SitePolicy -> Text
gaInlineBody sp = T.unwords
  [ "window.dataLayer = window.dataLayer || [];"
  , "function gtag(){dataLayer.push(arguments);}"
  , "gtag('js', new Date());"
  , "gtag('config', '" <> siteGoogleAnalyticsId sp <> "');"
  ]

validateGaScriptOpen :: SitePolicy -> Bool -> GaStage -> [(Text, Text)] -> Either ContractError GaStage
validateGaScriptOpen sp inHead stage attrs = do
  unless inHead $
    Left (ContractError "Google Analytics <script> is only allowed in <head>")
  case stage of
    GaNone -> do
      let asyncOk = lookup "async" attrs `elem` [Just "", Just "async"]
          srcOk   = lookup "src" attrs == Just (gaLoaderUrl sp)
      unless (length attrs == 2 && asyncOk && srcOk) $
        Left (ContractError "external Google Analytics <script> must carry exactly async and the policy-pinned gtag.js src")
      pure GaExternalOpen
    GaExternalDone -> do
      unless (null attrs) $
        Left (ContractError "inline Google Analytics <script> must carry no attributes")
      pure GaInlineOpen
    _ ->
      Left (ContractError "unexpected <script> in zero-JS-except-GA static site")

validateGaScriptClose :: SitePolicy -> GaStage -> [Text] -> Either ContractError GaStage
validateGaScriptClose sp stage bodyChunks =
  case stage of
    GaExternalOpen -> Right GaExternalDone
    GaInlineOpen ->
      let body = T.unwords (T.words (T.concat (reverse bodyChunks)))
      in if body == gaInlineBody sp
           then Right GaDone
           else Left (ContractError "inline Google Analytics <script> body must be exactly the canonical gtag config for the policy measurement ID")
    _ -> Left (ContractError "unexpected </script> in zero-JS-except-GA static site")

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
