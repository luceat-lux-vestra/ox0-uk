{-# LANGUAGE OverloadedStrings #-}
module Main (main) where

import Control.Monad (unless)
import Data.Aeson (Result (..), Value (..), encode, fromJSON, object, (.=))
import qualified Data.Aeson.Key as Key
import qualified Data.Aeson.KeyMap as KM
import qualified Data.ByteString as BS
import qualified Data.ByteString.Lazy as BL
import qualified Data.Set as Set
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Data.Time (UTCTime, defaultTimeLocale, diffUTCTime, formatTime, parseTimeM)
import qualified Data.Vector as V
import Ox0.Codec.StrictJson (decodeStrictJson)
import Ox0.Crypto.Sha256 (sha256Hex)
import System.Environment (getArgs)
import System.Exit (die)
import System.IO (IOMode (ReadMode), withBinaryFile)
import Text.Read (readMaybe)

main :: IO ()
main = do
  args <- getArgs
  case args of
    ["due", raw, now, previous] ->
      emit (cadence (T.pack raw) now previous)
    ["verify", expectedModel, source, prediction] -> do
      sourceBytes <- boundedFile 65536 source
      replyBytes <- boundedFile 32768 prediction
      emit (verify (T.pack expectedModel) sourceBytes replyBytes)
    ["manifest", now, originFile, resultFile] -> do
      origin <- boundedFile 4096 originFile
      result <- boundedFile 65536 resultFile
      emit (manifest now origin result)
    ["verify-lineage", now, originFile, metaFile, resultFile, sourceFile, expectedModel] -> do
      origin <- boundedFile 4096 originFile
      meta <- boundedFile 4096 metaFile
      result <- boundedFile 65536 resultFile
      source <- boundedFile 65536 sourceFile
      emit (verifyLineage now origin meta result source (T.pack expectedModel))
    _ -> die "expected due, verify, manifest or verify-lineage with their documented arguments"

emit :: Either String Value -> IO ()
emit = either die (BL.putStr . encode)

boundedFile :: Int -> FilePath -> IO BS.ByteString
boundedFile cap path = withBinaryFile path ReadMode $ \h -> do
  raw <- BS.hGet h (cap + 1)
  if BS.length raw > cap then die "input exceeds byte cap" else pure raw

cadence :: Text -> String -> String -> Either String Value
cadence raw nowStr priorStr = do
  let interval = if T.null raw then "1d" else raw
  period <- case interval of
    "off" -> Right Nothing
    "1d" -> Right (Just 24)
    "7d" -> Right (Just 168)
    "15d" -> Right (Just 360)
    "30d" -> Right (Just 720)
    _ -> case T.stripSuffix "h" interval >>= readMaybe . T.unpack of
      Just n | n >= (1 :: Int) && n <= 720
             , interval == T.pack (show n) <> "h" -> Right (Just n)
      _ -> Left "invalid cadence"
  now <- timestamp nowStr
  result <- case period of
    Nothing -> pure False
    Just _ | priorStr == "-" -> pure True
    Just hours -> do
      old <- timestamp priorStr
      unless (old <= now) (Left "cadence marker is in the future")
      pure (diffUTCTime now old >= fromIntegral (hours * 3600))
  pure (object ["due" .= result, "interval" .= interval])

timestamp :: String -> Either String UTCTime
timestamp raw =
  case parseTimeM True defaultTimeLocale "%Y-%m-%dT%H:%M:%SZ" raw of
    Just t | formatTime defaultTimeLocale "%Y-%m-%dT%H:%M:%SZ" t == raw -> Right t
    _ -> Left "timestamp is not canonical UTC seconds"

verify :: Text -> BS.ByteString -> BS.ByteString -> Either String Value
verify model source response = do
  src <- decodeStrictJson 65536 source >>= closed ["url", "body", "view"]
  answer <- decodeStrictJson 32768 response >>= closed ["id", "body_sha256", "view", "model", "signals"]
  url <- str "url" src
  body <- str "body" src
  view <- str "view" src
  unless (T.compareLength body 8192 /= GT && view == "github-public-issue-body-v1" && canonical url) $
    Left "source is not a bounded canonical public GitHub record"
  let bodyHash = sha256Hex (TE.encodeUtf8 body)
  ident <- str "id" answer
  replyHash <- str "body_sha256" answer
  replyView <- str "view" answer
  replyModel <- str "model" answer
  unless (not (T.null model) && ident == url && replyHash == bodyHash && replyView == view && replyModel == model) $
    Left "model response does not match trusted input and approved model"
  spans <- case KM.lookup "signals" answer of
    Just (Array xs) | V.length xs <= 7 -> traverse (spanFor body) (V.toList xs)
    _ -> Left "expected bounded signals array"
  let distinct = Set.fromList (map fst spans)
  unless (Set.size distinct == length spans) (Left "duplicate evidence flag")
  pure (object ["id" .= url, "body_sha256" .= bodyHash, "view" .= view, "model" .= model
               , "signals" .= Object (KM.fromList [(Key.fromText k, v) | (k,v) <- spans])])

-- The origin file is a caller-owned, independently obtained GitHub identity,
-- not model output or artifact contents. Run success is an independent API
-- prerequisite for callers retrieving an artifact.
manifest :: String -> BS.ByteString -> BS.ByteString -> Either String Value
manifest now originBytes result = do
  _ <- timestamp now
  origin <- trustedOrigin originBytes
  _ <- decodeStrictJson 65536 result >>= closed ["id", "body_sha256", "view", "model", "signals"]
  pure (object ["schema" .= artifactSchema, "origin" .= origin
               , "created_at" .= now, "result_sha256" .= sha256Hex result])

verifyLineage :: String -> BS.ByteString -> BS.ByteString -> BS.ByteString -> BS.ByteString -> Text -> Either String Value
verifyLineage nowStr originBytes metaBytes result source approvedModel = do
  now <- timestamp nowStr
  origin <- trustedOrigin originBytes
  fields <- decodeStrictJson 4096 metaBytes >>= closed ["schema", "origin", "created_at", "result_sha256"]
  schema <- str "schema" fields
  created <- str "created_at" fields >>= timestamp . T.unpack
  fingerprint <- str "result_sha256" fields
  unless (schema == artifactSchema && KM.lookup "origin" fields == Just origin
          && created <= now && diffUTCTime now created <= 31 * 86400
          && fingerprint == sha256Hex result) $
    Left "result artifact lineage, age, or content does not match"
  fieldsResult <- decodeStrictJson 65536 result >>= closed ["id", "body_sha256", "view", "model", "signals"]
  src <- decodeStrictJson 65536 source >>= closed ["url", "body", "view"]
  body <- str "body" src
  url <- str "url" src
  view <- str "view" src
  ident <- str "id" fieldsResult
  lastHash <- str "body_sha256" fieldsResult
  lastView <- str "view" fieldsResult
  lastModel <- str "model" fieldsResult
  unless (canonical url && T.compareLength body 8192 /= GT && view == "github-public-issue-body-v1"
          && not (T.null approvedModel) && ident == url && lastView == view
          && lastModel == approvedModel && lastHash == sha256Hex (TE.encodeUtf8 body)) $
    Left "stored result does not match the current independently fetched input"
  case KM.lookup "signals" fieldsResult of
    Just (Object spans) -> mapM_ (verifySpan body) (KM.toList spans)
    _ -> Left "stored result has invalid signals"
  pure (object ["lineage_verified" .= True, "source_verified" .= True])

verifySpan :: Text -> (Key.Key, Value) -> Either String ()
verifySpan body (key, value) = do
  fields <- closed ["start", "end", "quote_sha256"] value
  start <- offset "start" fields
  end <- offset "end" fields
  expectedHash <- str "quote_sha256" fields
  let quote = T.take (end - start) (T.drop start body)
  unless (Key.toText key `elem` flags && start >= 0 && end <= 8192 && start < end
          && end - start >= 4 && end - start <= 180 && T.compareLength body end /= LT
          && quote == T.strip quote && expectedHash == sha256Hex (TE.encodeUtf8 quote)) $
    Left "stored quote does not match the current source"
  where
    offset :: Key.Key -> KM.KeyMap Value -> Either String Int
    offset k fields = case fromJSON <$> KM.lookup k fields of
      Just (Success n) -> Right n
      _ -> Left "invalid quote boundary"

artifactSchema :: Text
artifactSchema = "ox0-impact-artifact-v1"

trustedOrigin :: BS.ByteString -> Either String Value
trustedOrigin raw = do
  val <- decodeStrictJson 4096 raw
  origin <- closed ["repository", "workflow", "ref", "run_id", "run_attempt", "sha"] val
  repo <- str "repository" origin
  workflow <- str "workflow" origin
  ref <- str "ref" origin
  runId <- str "run_id" origin
  attempt <- str "run_attempt" origin
  sha <- str "sha" origin
  let isDigit c = c >= '0' && c <= '9'
      positiveId v = T.compareLength v 20 /= GT && T.all isDigit v
                      && maybe False (\(c, _) -> c /= '0') (T.uncons v)
      hex c = isDigit c || (c >= 'a' && c <= 'f')
  unless (repo == "luceat-lux-vestra/ox0-uk" && workflow == ".github/workflows/impact-classify.yml"
          && ref == "refs/heads/main" && positiveId runId && positiveId attempt
          && T.compareLength sha 40 == EQ && T.all hex sha) $
    Left "unapproved result producer identity"
  pure val

spanFor :: Text -> Value -> Either String (Text, Value)
spanFor body val = do
  entry <- closed ["signal", "quote"] val
  flag <- str "signal" entry
  quote <- str "quote" entry
  let (before, found) = T.breakOn quote body
      count = T.foldl' (\n _ -> n + 1) (0 :: Int)
      start = count before
      end = start + count quote
  unless (flag `elem` flags && T.compareLength quote 4 /= LT && T.compareLength quote 180 /= GT
          && quote == T.strip quote && not (T.null found)) (Left "unknown flag or invalid exact evidence")
  pure (flag, object ["start" .= start, "end" .= end, "quote_sha256" .= sha256Hex (TE.encodeUtf8 quote)])

flags :: [Text]
flags = ["reproduction", "expected_actual", "technical_analysis", "environment", "empirical", "code_block", "measurement"]

closed :: [Key.Key] -> Value -> Either String (KM.KeyMap Value)
closed keys (Object fields) | Set.fromList (KM.keys fields) == Set.fromList keys = Right fields
closed _ _ = Left "unexpected JSON structure"

str :: Key.Key -> KM.KeyMap Value -> Either String Text
str key fields = case KM.lookup key fields of
  Just (String value) -> Right value
  _ -> Left "expected string field"

canonical :: Text -> Bool
canonical url = case T.splitOn "/" url of
  ["https:", "", "github.com", owner, repo, kind, num] ->
    segment 39 (== '-') owner && segment 100 (`elem` ("_.-" :: String)) repo
      && repo `notElem` [".", ".."] && kind `elem` ["issues", "pull"]
      && T.compareLength num 12 /= GT && T.all digit num
      && maybe False (\(c, _) -> c /= '0') (T.uncons num)
  _ -> False
  where
    digit c = c >= '0' && c <= '9'
    alnum c = digit c || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
    segment cap extra x = not (T.null x) && T.compareLength x cap /= GT && T.all (\c -> alnum c || extra c) x
