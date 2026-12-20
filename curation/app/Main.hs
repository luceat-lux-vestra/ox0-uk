{-# LANGUAGE OverloadedStrings #-}
-- | Thin CLI entrypoint for the ox0-curation PwTP engine.
module Main (main) where

import Data.Aeson (encode)
import qualified Data.ByteString.Lazy.Char8 as BLC
import Data.List (isPrefixOf)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Ox0.Evidence.Types (defaultRuntimeEnv)
import Ox0.Net.Http (liveHttpsTransport)
import Ox0.Pipeline
  ( runCheckPolicy
  , runCurateAndStageWithState
  , runValidateSiteDir
  , runValidateProposedState
  , runVerifyLiveAndCommit
  )
import System.Environment (getArgs, lookupEnv)
import System.Exit (exitFailure)
import System.IO (hPutStrLn, stderr)

usage :: String
usage = unlines
  [ "Usage: ox0-curation <command>"
  , "  check-policy <policy.json>"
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
