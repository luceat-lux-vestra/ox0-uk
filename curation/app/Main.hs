{-# LANGUAGE OverloadedStrings #-}
-- | Thin CLI entrypoint for the ox0-curation PwTP engine.
module Main (main) where

import Control.Exception (IOException, try)
import Data.Aeson (encode)
import qualified Data.ByteString as BS
import qualified Data.ByteString.Lazy.Char8 as BLC
import Data.List (isPrefixOf)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Ox0.Evidence.Collectors (collectPublicCatalog)
import Ox0.Evidence.Types (defaultRuntimeEnv)
import Ox0.Net.Http (liveHttpsTransport)
import Ox0.NotionPlan (catalogCollisionReadSummary, catalogPlan)
import Ox0.NotionRead (notionReadCode, readCollisionInventory, readNotionSnapshot)
import Ox0.Pipeline
  ( runCheckPolicy
  , runCurateAndStageWithState
  , runValidateSiteDir
  , runValidateProposedState
  , runVerifyLiveAndCommit
  )
import Ox0.Policy (loadPolicy)
import Data.Time (getCurrentTime)
import System.Environment (getArgs, lookupEnv)
import System.Exit (exitFailure)
import System.IO (IOMode (ReadMode), hPutStrLn, stderr, withBinaryFile)

usage :: String
usage = unlines
  [ "Usage: ox0-curation <command>"
  , "  check-policy <policy.json>"
  , "  catalog-manifest <policy.json>"
  , "  catalog-plan <policy.json> <catalog.json> <managed-fixture.json>"
  , "  catalog-plan-notion <policy.json> <catalog.json>"
  , "  catalog-collision-notion <policy.json> <catalog.json>"
  , "  validate-site <policy.json> <site-dir>"
  , "  validate-proposed-state <policy.json> <staged-dir> <proposed.json>"
  , "  curate <policy.json> <template.html> <styles.css> <stage-dir> [--state <committed.json>] [--proposed-state <proposed.json>]"
  , "  verify-live <policy.json> <staged-dir> [--proposed-state <proposed.json> --commit-state <committed.json>]"
  ]

failWith :: String -> IO a
failWith msg = hPutStrLn stderr ("FAIL: " <> msg) >> exitFailure

runCurateCmd
  :: FilePath
  -> FilePath
  -> FilePath
  -> FilePath
  -> Maybe FilePath
  -> Maybe FilePath
  -> IO ()
runCurateCmd policyPath tmplPath cssPath stageDir mStatePath mProposedPath = do
  transport <- liveHttpsTransport
  mGhStr <- lookupEnv "GITHUB_TOKEN"
  mEpStr <- lookupEnv "EP_READ_TOKEN"
  let mGhToken = fmap (TE.encodeUtf8 . T.pack) mGhStr
      mEpToken = fmap (TE.encodeUtf8 . T.pack) mEpStr
  res <- runCurateAndStageWithState
           policyPath
           tmplPath
           cssPath
           stageDir
           mStatePath
           mProposedPath
           (defaultRuntimeEnv transport)
           mGhToken
           mEpToken
  case res of
    Left err      -> failWith err
    Right receipt -> BLC.putStrLn (encode receipt)

readPlanInput :: FilePath -> IO BS.ByteString
readPlanInput path = do
  result <- try (withBinaryFile path ReadMode (`BS.hGet` 524289)) :: IO (Either IOException BS.ByteString)
  case result of
    Right raw | BS.length raw <= 524288 -> pure raw
    _ -> failWith "catalog plan input missing, oversized, or unreadable"

parseCurateFlags :: [String] -> Either String (Maybe FilePath, Maybe FilePath)
parseCurateFlags = go Nothing Nothing
  where
    go mSt mPr [] = Right (mSt, mPr)
    go Nothing mPr ("--state" : p : rest) | isPathArgument p = go (Just p) mPr rest
    go mSt Nothing ("--proposed-state" : p : rest) | isPathArgument p = go mSt (Just p) rest
    go _ _ _ = Left usage

parseVerifyFlags :: [String] -> Either String (Maybe FilePath, Maybe FilePath)
parseVerifyFlags = go Nothing Nothing
  where
    go mPr mCm [] =
      case (mPr, mCm) of
        (Nothing, Nothing) -> Right (Nothing, Nothing)
        (Just p, Just c)   -> Right (Just p, Just c)
        _                  -> Left usage
    go Nothing mCm ("--proposed-state" : p : rest) | isPathArgument p = go (Just p) mCm rest
    go mPr Nothing ("--commit-state" : c : rest) | isPathArgument c = go mPr (Just c) rest
    go _ _ _ = Left usage

isPathArgument :: FilePath -> Bool
isPathArgument p = not (null p) && not ("--" `isPrefixOf` p)

main :: IO ()
main = do
  args <- getArgs
  case args of
    ["check-policy", policyPath] -> do
      res <- runCheckPolicy policyPath
      case res of
        Left err     -> failWith err
        Right digest -> putStrLn ("PASS: policy sha256=" <> T.unpack digest)

    ["catalog-manifest", policyPath] -> do
      policy <- loadPolicy policyPath
      case policy of
        Left err -> failWith err
        Right (digest, pol) -> do
          transport <- liveHttpsTransport
          mGh <- fmap (TE.encodeUtf8 . T.pack <$>) (lookupEnv "GITHUB_TOKEN")
          mEp <- fmap (TE.encodeUtf8 . T.pack <$>) (lookupEnv "EP_READ_TOKEN")
          result <- collectPublicCatalog pol digest (defaultRuntimeEnv transport) mGh mEp
          either failWith (BLC.putStrLn . encode) result

    ["catalog-plan", policyPath, manifestPath, snapshotPath] -> do
      policy <- loadPolicy policyPath
      case policy of
        Left err -> failWith err
        Right (digest, pol) -> do
          now <- getCurrentTime
          catalog <- readPlanInput manifestPath
          snapshot <- readPlanInput snapshotPath
          either (const (failWith "catalog or managed fixture failed contract validation")) (BLC.putStrLn . encode)
            (catalogPlan now pol digest catalog snapshot)

    ["catalog-plan-notion", policyPath, manifestPath] -> do
      trusted <- lookupEnv "GITHUB_REPOSITORY"
      allowed <- lookupEnv "OX0_PRIVATE_HUB_READ_ON"
      if trusted /= Just "luceat-lux-vestra/ox0-uk" || allowed /= Just "true"
        then failWith "notion_config_disabled"
        else do
          source <- lookupEnv "NOTION_HUB_SOURCE_ID"
          credential <- lookupEnv "NOTION_HUB_READ_TOKEN"
          case (source, credential) of
            (Just sourceId, Just token) -> do
              policy <- loadPolicy policyPath
              case policy of
                Left _ -> failWith "notion_config_policy_unavailable"
                Right (digest, pol) -> do
                  now <- getCurrentTime
                  catalog <- readPlanInput manifestPath
                  transport <- liveHttpsTransport
                  result <- readNotionSnapshot transport (T.pack sourceId) (TE.encodeUtf8 (T.pack token))
                  case result of
                    Left code -> failWith (notionReadCode code)
                    Right snapshot -> either (const (failWith "notion_plan_contract_invalid"))
                      (BLC.putStrLn . encode) (catalogPlan now pol digest catalog (BLC.toStrict (encode snapshot)))
            _ -> failWith "notion_config_missing"

    ["catalog-collision-notion", policyPath, manifestPath] -> do
      trusted <- lookupEnv "GITHUB_REPOSITORY"
      allowed <- lookupEnv "OX0_PRIVATE_HUB_READ_ON"
      if trusted /= Just "luceat-lux-vestra/ox0-uk" || allowed /= Just "true"
        then failWith "notion_config_disabled"
        else do
          source <- lookupEnv "NOTION_HUB_SOURCE_ID"
          credential <- lookupEnv "NOTION_HUB_READ_TOKEN"
          case (source, credential) of
            (Just sourceId, Just token) -> do
              policy <- loadPolicy policyPath
              case policy of
                Left _ -> failWith "notion_config_policy_unavailable"
                Right (digest, pol) -> do
                  now <- getCurrentTime
                  catalog <- readPlanInput manifestPath
                  transport <- liveHttpsTransport
                  result <- readCollisionInventory transport (T.pack sourceId) (TE.encodeUtf8 (T.pack token))
                  case result of
                    Left code -> failWith (notionReadCode code)
                    Right snapshot -> either (const (failWith "notion_collision_contract_invalid"))
                      (BLC.putStrLn . encode) (catalogCollisionReadSummary now pol digest catalog (BLC.toStrict (encode snapshot)))
            _ -> failWith "notion_config_missing"

    ["validate-site", policyPath, siteDir] -> do
      res <- runValidateSiteDir policyPath siteDir
      case res of
        Left err       -> failWith err
        Right manifest -> BLC.putStrLn (encode manifest)

    ["validate-proposed-state", policyPath, stagedDir, proposedPath] -> do
      res <- runValidateProposedState policyPath stagedDir proposedPath
      case res of
        Left err -> failWith err
        Right () -> putStrLn "PASS: proposed Focus state matches staged index.html"

    ("curate" : policyPath : tmplPath : cssPath : stageDir : rest) | isPathArgument stageDir ->
      case parseCurateFlags rest of
        Left err -> failWith err
        Right (mSt, mPr) -> runCurateCmd policyPath tmplPath cssPath stageDir mSt mPr

    ("verify-live" : policyPath : stagedDir : rest) | isPathArgument stagedDir ->
      case parseVerifyFlags rest of
        Left err -> failWith err
        Right (mPr, mCm) -> do
          transport <- liveHttpsTransport
          res <- runVerifyLiveAndCommit policyPath stagedDir mPr mCm (defaultRuntimeEnv transport)
          case res of
            Left err -> failWith err
            Right () -> putStrLn "PASS: live 4-file byte verification"

    _ -> failWith usage
