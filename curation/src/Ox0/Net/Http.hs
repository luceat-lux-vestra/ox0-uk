{-# LANGUAGE OverloadedStrings #-}
-- | Pure-Haskell bounded HTTPS client built on @http-client-tls@.
--
-- Security guarantees:
--   * Only @https://@ URLs permitted.
--   * Redirects disabled at protocol level (@redirectCount = 0@).
--   * Total deadline enforced across BOTH response headers AND body streaming.
--   * Async exceptions (timeouts/cancellation) are never swallowed.
--   * Streaming chunked read aborts on the first chunk exceeding @maxBytes@.
--   * Rejects @Refresh@, @Content-Range@, and non-identity @Content-Encoding@ headers.
--   * Deduplicates default and caller-supplied request headers case-insensitively.
module Ox0.Net.Http
  ( HttpRequest (..)
  , HttpResponse (..)
  , HttpTransport (..)
  , mkGetRequest
  , mkPostJsonRequest
  , liveHttpsTransport
  , mergeHeaders
  ) where

import Control.Exception (SomeAsyncException, SomeException, fromException, throwIO, try)
import Control.Monad (when)
import Data.ByteString (ByteString)
import qualified Data.ByteString as BS
import qualified Data.ByteString.Builder as BB
import qualified Data.ByteString.Lazy as BL
import qualified Data.CaseInsensitive as CI
import qualified Data.Set as Set
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Network.HTTP.Client
  ( BodyReader
  , Manager
  , Request (..)
  , RequestBody (RequestBodyBS)
  , Response
  , brRead
  , parseRequest
  , responseBody
  , responseHeaders
  , responseStatus
  , responseTimeoutMicro
  , withResponse
  )
import Network.HTTP.Client.TLS (newTlsManager)
import Network.HTTP.Types.Header (Header)
import Network.HTTP.Types.Status (statusCode)
import Ox0.Net.Uri (parseStrictHttpsUri)
import System.Timeout (timeout)

data HttpRequest = HttpRequest
  { hreqMethod       :: !ByteString
  , hreqUrl          :: !Text
  , hreqHeaders      :: ![(ByteString, ByteString)]
  , hreqBody         :: !(Maybe ByteString)
  , hreqMaxBytes     :: !Int
  , hreqTimeoutMicro :: !Int
  } deriving (Eq, Show)

mkGetRequest :: Text -> [(ByteString, ByteString)] -> Int -> Int -> HttpRequest
mkGetRequest url hdrs maxBytes timeoutMicro =
  HttpRequest
    { hreqMethod       = "GET"
    , hreqUrl          = url
    , hreqHeaders      = hdrs
    , hreqBody         = Nothing
    , hreqMaxBytes     = maxBytes
    , hreqTimeoutMicro = timeoutMicro
    }

mkPostJsonRequest :: Text -> [(ByteString, ByteString)] -> ByteString -> Int -> Int -> HttpRequest
mkPostJsonRequest url hdrs body maxBytes timeoutMicro =
  let filtered = filter (\(k, _) -> CI.mk k /= CI.mk "Content-Type") hdrs
  in HttpRequest
       { hreqMethod       = "POST"
       , hreqUrl          = url
       , hreqHeaders      = ("Content-Type", "application/json") : filtered
       , hreqBody         = Just body
       , hreqMaxBytes     = maxBytes
       , hreqTimeoutMicro = timeoutMicro
       }

data HttpResponse = HttpResponse
  { hresStatus  :: !Int
  , hresHeaders :: ![(ByteString, ByteString)]
  , hresBody    :: !ByteString
  } deriving (Eq, Show)

newtype HttpTransport = HttpTransport
  { runHttpRequest :: HttpRequest -> IO (Either String HttpResponse)
  }

liveHttpsTransport :: IO HttpTransport
liveHttpsTransport = HttpTransport . performRequest <$> newTlsManager

-- | Merge default headers with caller-supplied headers without emitting duplicates.
-- Deduplicates case-insensitively within both lists; caller headers take precedence
-- over defaults, and the first occurrence within each list wins.
mergeHeaders :: [(ByteString, ByteString)] -> [(ByteString, ByteString)] -> [Header]
mergeHeaders defaults caller =
  let callerDedup = dedupCI caller
      callerKeys  = Set.fromList (map fst callerDedup)
      defaultDedup =
        [ hdr
        | hdr@(k, _) <- dedupCI defaults
        , Set.notMember k callerKeys
        ]
  in defaultDedup <> callerDedup
  where
    dedupCI = go Set.empty
      where
        go _ [] = []
        go seen ((k, v):rest) =
          let ck = CI.mk k
          in if Set.member ck seen
               then go seen rest
               else (ck, v) : go (Set.insert ck seen) rest

performRequest :: Manager -> HttpRequest -> IO (Either String HttpResponse)
performRequest mgr hreq =
  case parseStrictHttpsUri (hreqUrl hreq) of
    Left err ->
      pure (Left ("refused invalid/non-HTTPS URL: " <> err))
    Right _
      | hreqTimeoutMicro hreq <= 0 ->
          pure (Left "invalid non-positive HTTP timeout")
      | otherwise -> do
          mTimed <- timeout (hreqTimeoutMicro hreq) (trySync (execute mgr hreq))
          case mTimed of
            Nothing ->
              pure (Left ("HTTPS request/body timed out after " <> show (hreqTimeoutMicro hreq) <> "us"))
            Just (Left err) ->
              pure (Left err)
            Just (Right r) ->
              pure r

-- | Catch synchronous exceptions only; always rethrow asynchronous exceptions
-- (such as 'System.Timeout.Timeout' or thread cancellation).
trySync :: IO a -> IO (Either String a)
trySync action = do
  res <- try action
  case res of
    Right val -> pure (Right val)
    Left (ex :: SomeException) ->
      case fromException ex :: Maybe SomeAsyncException of
        Just _  -> throwIO ex
        Nothing -> pure (Left ("HTTPS transport error: " <> show ex))

execute :: Manager -> HttpRequest -> IO (Either String HttpResponse)
execute mgr hreq = do
  baseReq <- parseRequest (T.unpack (hreqUrl hreq))
  let req = baseReq
        { method          = hreqMethod hreq
        , redirectCount   = 0
        , responseTimeout = responseTimeoutMicro (hreqTimeoutMicro hreq)
        , requestBody     = maybe (requestBody baseReq) RequestBodyBS (hreqBody hreq)
        , requestHeaders  =
            mergeHeaders
              [ ("User-Agent", "ox0-curation/2.1 (+https://ox0.uk/)")
              , ("Accept-Encoding", "identity")
              ]
              (hreqHeaders hreq)
        }
  withResponse req mgr $ \resp ->
    case validateResponseHeaders resp of
      Left err -> pure (Left err)
      Right hdrs -> do
        eBody <- readBoundedBody (hreqMaxBytes hreq) (responseBody resp)
        case eBody of
          Left err   -> pure (Left err)
          Right body ->
            pure $ Right HttpResponse
              { hresStatus  = statusCode (responseStatus resp)
              , hresHeaders = hdrs
              , hresBody    = body
              }

validateResponseHeaders :: Response BodyReader -> Either String [(ByteString, ByteString)]
validateResponseHeaders resp = do
  let hdrs = [(CI.foldedCase k, v) | (k, v) <- responseHeaders resp]
  when (any ((== "refresh") . fst) hdrs) $
    Left "rejected HTTP Refresh header"
  when (any ((== "content-range") . fst) hdrs) $
    Left "rejected partial Content-Range response"
  let badEncodings =
        [ enc
        | (k, enc) <- hdrs
        , k == "content-encoding"
        , T.toLower (T.strip (TE.decodeLatin1 enc)) /= "identity"
        ]
  case badEncodings of
    (enc:_) -> Left ("rejected non-identity Content-Encoding: " <> show enc)
    []      -> pure ()
  pure hdrs

readBoundedBody :: Int -> BodyReader -> IO (Either String ByteString)
readBoundedBody maxBytes reader = go 0 mempty
  where
    go total acc = do
      chunk <- brRead reader
      if BS.null chunk
        then pure (Right (BL.toStrict (BB.toLazyByteString acc)))
        else do
          let nextTotal = total + BS.length chunk
          if nextTotal > maxBytes
            then pure (Left ("response body exceeded byte cap of " <> show maxBytes))
            else go nextTotal (acc <> BB.byteString chunk)
