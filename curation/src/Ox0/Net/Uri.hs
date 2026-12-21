{-# LANGUAGE OverloadedStrings #-}
-- | Strict RFC 3986 HTTPS URI parsing and inspection built on @network-uri@
-- and @http-types@.
--
-- Single source of truth for URL validation across policy decoding, HTTP
-- transport, evidence collectors, and the static site contract validator.
module Ox0.Net.Uri
  ( URI
  , parseStrictHttpsUri
  , validateCanonicalUrl
  , validateHostOnly
  , uriHostLower
  , httpsAuthorityKey
  , uriPathText
  , uriUnreservedPathText
  , uriQueryText
  , uriQueryParam
  , urlEncodeSegment
  ) where

import Data.Char (chr, digitToInt, isAlphaNum, isAscii, isHexDigit)
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Network.HTTP.Types.URI (parseSimpleQuery, urlEncode)
import Network.URI (URI (..), URIAuth (..), parseURI)

-- | Parse an @https://@ URI strictly per RFC 3986, rejecting:
--   * leading/trailing whitespace, ASCII control characters, and backslashes
--   * non-@https:@ schemes (case-insensitive)
--   * missing or empty authority / host (e.g. @https:///@)
--   * embedded userinfo (@user:pass\@@)
--   * non-ASCII characters or percent-encoded non-ASCII bytes in the host
parseStrictHttpsUri :: Text -> Either String URI
parseStrictHttpsUri raw
  | T.null raw = Left "empty URL"
  | T.any (\c -> c <= '\x20' || c == '\x7f' || c == '\\') raw =
      Left ("URL contains whitespace, control character, or backslash: " <> T.unpack raw)
  | otherwise =
      case parseURI (T.unpack raw) of
        Nothing ->
          Left ("invalid RFC 3986 URI: " <> T.unpack raw)
        Just u -> do
          let scheme = T.toLower (T.pack (uriScheme u))
          if scheme /= "https:"
            then Left ("expected https:// URL, got: " <> T.unpack raw)
            else case uriAuthority u of
              Nothing ->
                Left ("missing authority in HTTPS URL: " <> T.unpack raw)
              Just auth
                | not (null (uriUserInfo auth)) ->
                    Left ("userinfo not allowed in HTTPS URL: " <> T.unpack raw)
                | null (uriRegName auth) ->
                    Left ("empty host in HTTPS URL: " <> T.unpack raw)
                | not (all isAscii (uriRegName auth))
                    || hasPercentNonAscii (T.pack (uriRegName auth)) ->
                    Left ("non-ASCII host in HTTPS URL: " <> T.unpack raw)
                | otherwise ->
                    Right u

-- | Validate a canonical site base URL: strict HTTPS URI with no query or
-- fragment and a trailing slash on the path (e.g. @https://ox0.uk/@).
validateCanonicalUrl :: Text -> Either String Text
validateCanonicalUrl raw = do
  u <- parseStrictHttpsUri raw
  if not (null (uriQuery u))
    then Left ("canonical_url must not contain a query string: " <> T.unpack raw)
    else if not (null (uriFragment u))
      then Left ("canonical_url must not contain a fragment: " <> T.unpack raw)
      else if not ("/" `T.isSuffixOf` T.pack (uriPath u))
        then Left ("canonical_url must end with '/': " <> T.unpack raw)
        else Right raw

-- | Validate a bare ASCII DNS hostname without scheme, port, userinfo, path,
-- query, or fragment (e.g. @ek.ox0.uk@, @crates.io@).
validateHostOnly :: Text -> Either String Text
validateHostOnly raw =
  let h = T.strip raw
      validChar c = isAscii c && (isAlphaNum c || c == '-' || c == '.')
      labels = T.splitOn "." h
      validLabel l =
        not (T.null l)
          && T.compareLength l 63 /= GT
          && not ("-" `T.isPrefixOf` l)
          && not ("-" `T.isSuffixOf` l)
  in if T.null h || T.compareLength h 253 == GT || T.any (not . validChar) h || not (all validLabel labels)
       then Left ("invalid bare hostname: " <> T.unpack raw)
       else Right (T.toLower h)

-- | Lowercased host name of a validated URI (empty if authority is absent).
uriHostLower :: URI -> Text
uriHostLower u =
  case uriAuthority u of
    Nothing   -> T.empty
    Just auth -> T.toLower (T.pack (uriRegName auth))

-- | Comparison key for validated HTTPS URLs. The URI library includes
-- the leading colon in a port. Normalize digits without parsing unbounded Ints.
httpsAuthorityKey :: URI -> Text
httpsAuthorityKey u = uriHostLower u <> portSuffix
  where
    raw = maybe "" uriPort (uriAuthority u)
    portSuffix = case raw of
      "" -> ""
      ":" -> ""
      port -> case dropWhile (== '0') (drop 1 port) of
        "443" -> ""
        "" -> ":0"
        digits -> T.pack (':' : digits)

-- | Path component of a URI as 'Text'.
uriPathText :: URI -> Text
uriPathText = T.pack . uriPath

-- | Comparison view of the path per RFC 3986 §6.2.2.2. Decode only
-- percent-encoded ASCII unreserved characters, once. Preserve reserved
-- delimiters, UTF-8 byte escapes and path case. Do not use this view to
-- reconstruct a link or to make an access-control decision.
uriUnreservedPathText :: URI -> Text
uriUnreservedPathText = T.pack . go . uriPath
  where
    go ('%':a:b:rest)
      | isHexDigit a && isHexDigit b =
          let c = chr (16 * digitToInt a + digitToInt b)
          in if isAscii c && (isAlphaNum c || c `elem` ("-._~" :: String))
               then c : go rest
               else '%' : a : b : go rest
    go (c:rest) = c : go rest
    go [] = []

-- | Query component of a URI (including leading @?@ when non-empty) as 'Text'.
uriQueryText :: URI -> Text
uriQueryText = T.pack . uriQuery

-- | Look up an exact query parameter value using @http-types@ 'parseSimpleQuery'.
uriQueryParam :: Text -> URI -> Maybe Text
uriQueryParam key u =
  case uriQuery u of
    ('?' : q) ->
      let pairs = parseSimpleQuery (TE.encodeUtf8 (T.pack q))
          keyBs = TE.encodeUtf8 key
      in case lookup keyBs pairs of
           Just valBs ->
             case TE.decodeUtf8' valBs of
               Right val | not (T.null val) -> Just val
               _                            -> Nothing
           Nothing -> Nothing
    _ -> Nothing

-- | Percent-encode a single URI path or query component (UTF-8 bytes).
urlEncodeSegment :: Text -> Text
urlEncodeSegment = TE.decodeUtf8 . urlEncode True . TE.encodeUtf8

hasPercentNonAscii :: Text -> Bool
hasPercentNonAscii = go . T.unpack
  where
    go [] = False
    go ('%':a:b:rest)
      | isHexDigit a && isHexDigit b =
          digitToInt a >= 8 || go rest
    go (_:rest) = go rest
