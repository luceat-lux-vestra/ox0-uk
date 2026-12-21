{-# LANGUAGE OverloadedStrings #-}
-- | Thin CLI entrypoint for the ox0-curation PwTP engine.
module Main (main) where

import Control.Exception (IOException, try)
import Data.Aeson (encode)
import Data.Char (isHexDigit)
import qualified Data.ByteString as BS
import qualified Data.ByteString.Lazy.Char8 as BLC
import Data.List (isPrefixOf)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Ox0.Evidence.Collectors (collectPublicCatalog)
import Ox0.Evidence.Types (defaultRuntimeEnv)
import Ox0.Net.Http (liveHttpsTransport)
import Ox0.NotionPlan (catalogCollisionReadSummary, catalogPlan, catalogPublicInventoryCount, catalogStaleRowSummary, validatePublicInventorySource)
import Ox0.NotionRead (notionReadCode, readCollisionInventory, readNotionSnapshot, readPublicClaimsInventory)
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
import System.Exit (ExitCode (ExitFailure), exitFailure, exitWith)
import System.IO (IOMode (ReadMode), hPutStrLn, stderr, withBinaryFile)

usage :: String
usage = unlines
  [ "Usage: ox0-curation <command>"
  , "  check-policy <policy.json>"
  , "  catalog-manifest <policy.json>"
  , "  catalog-plan <policy.json> <catalog.json> <managed-fixture.json>"
  , "  catalog-plan-notion <policy.json> <catalog.json>"
  , "  catalog-stale-summary <policy.json> <catalog.json> <expected-target> <expected-ledger-sha256> <inventory.json> <ledger.json>"
  , "  catalog-collision-notion <policy.json> <catalog.json>"
  , "  catalog-public-count-notion <policy.json> <catalog.json>"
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

    ["catalog-stale-summary", policyPath, manifestPath, expectedTarget, expectedLedgerSha, inventoryPath, ledgerPath] -> do
      policy <- loadPolicy policyPath
      case policy of
        Left err -> failWith err
        Right (digest, pol) -> do
          now <- getCurrentTime
          catalog <- readPlanInput manifestPath
          inventory <- readPlanInput inventoryPath
          ledger <- readPlanInput ledgerPath
          case catalogStaleRowSummary now pol digest (T.pack expectedTarget) (T.pack expectedLedgerSha) catalog inventory ledger of
            Left _ -> failWith "public catalog readiness inputs failed contract validation"
            Right (clear, summary) -> do
              BLC.putStrLn (encode summary)
              if clear then pure () else exitWith (ExitFailure 2)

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

    ["catalog-public-count-notion", policyPath, manifestPath] -> do
      trusted <- lookupEnv "GITHUB_REPOSITORY"
      ref <- lookupEnv "GITHUB_REF"
      actor <- lookupEnv "GITHUB_ACTOR_ID"
      attempt <- lookupEnv "GITHUB_RUN_ATTEMPT"
      event <- lookupEnv "GITHUB_EVENT_NAME"
      allowed <- lookupEnv "OX0_PRIVATE_HUB_READ_ON"
      approved <- lookupEnv "OX0_PRIVATE_HUB_APPROVED_SHA"
      workflowSha <- lookupEnv "GITHUB_WORKFLOW_SHA"
      checkoutSha <- lookupEnv "GITHUB_SHA"
      let exactSha sha = length sha == 40 && all isHexDigit sha
      if trusted /= Just "luceat-lux-vestra/ox0-uk" || ref /= Just "refs/heads/experiment/ox0-notion-read"
        || actor /= Just "7198776" || attempt /= Just "1" || event /= Just "push" || allowed /= Just "true"
        || not (maybe False exactSha approved) || workflowSha /= approved || checkoutSha /= approved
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
                  catalog <- readPlanInput manifestPath
                  before <- getCurrentTime
                  either (const (failWith "notion_public_count_contract_invalid")) pure
                    (validatePublicInventorySource before pol digest catalog)
                  transport <- liveHttpsTransport
                  result <- readPublicClaimsInventory getCurrentTime transport (T.pack sourceId) (TE.encodeUtf8 (T.pack token))
                  case result of
                    Left code -> failWith (notionReadCode code)
                    Right inventory -> do
                      now <- getCurrentTime
                      either (const (failWith "notion_public_count_contract_invalid")) (BLC.putStrLn . encode)
                        (catalogPublicInventoryCount now pol digest (T.pack sourceId) catalog (BLC.toStrict (encode inventory)))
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
