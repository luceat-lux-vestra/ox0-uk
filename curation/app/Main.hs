{-# LANGUAGE OverloadedStrings #-}
-- | Thin CLI entrypoint for the ox0-curation PwTP engine.
module Main (main) where

import Data.Aeson (encode)
import qualified Data.ByteString.Lazy.Char8 as BLC
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Ox0.Net.Http (liveHttpsTransport)
import Ox0.Pipeline
  ( runCheckPolicy
  , runCurateAndStage
  , runValidateSiteDir
  , runVerifyLive
  )
import System.Environment (getArgs, lookupEnv)
import System.Exit (exitFailure)
import System.IO (hPutStrLn, stderr)

usage :: String
usage = unlines
  [ "Usage: ox0-curation <command>"
  , "  check-policy <policy.json>"
  , "  validate-site <policy.json> <site-dir>"
  , "  curate <policy.json> <template.html> <styles.css> <stage-dir> [--state <state.json>]"
  , "  verify-live <policy.json> <staged-dir>"
  ]

failWith :: String -> IO a
failWith msg = hPutStrLn stderr ("FAIL: " <> msg) >> exitFailure

runCurateCmd :: FilePath -> FilePath -> FilePath -> FilePath -> Maybe FilePath -> IO ()
runCurateCmd policyPath tmplPath cssPath stageDir mStatePath = do
  transport <- liveHttpsTransport
  mGhStr <- lookupEnv "GITHUB_TOKEN"
  mEpStr <- lookupEnv "EP_READ_TOKEN"
  let mGhToken = fmap (TE.encodeUtf8 . T.pack) mGhStr
      mEpToken = fmap (TE.encodeUtf8 . T.pack) mEpStr
  res <- runCurateAndStage policyPath tmplPath cssPath stageDir mStatePath transport mGhToken mEpToken
  case res of
    Left err      -> failWith err
    Right receipt -> BLC.putStrLn (encode receipt)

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

    ["curate", policyPath, tmplPath, cssPath, stageDir] ->
      runCurateCmd policyPath tmplPath cssPath stageDir Nothing

    ["curate", policyPath, tmplPath, cssPath, stageDir, "--state", statePath] ->
      runCurateCmd policyPath tmplPath cssPath stageDir (Just statePath)

    ["verify-live", policyPath, stagedDir] -> do
      transport <- liveHttpsTransport
      res <- runVerifyLive policyPath stagedDir transport
      case res of
        Left err -> failWith err
        Right () -> putStrLn "PASS: live 4-file byte verification"

    _ -> failWith usage
