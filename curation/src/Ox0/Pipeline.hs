{-# LANGUAGE OverloadedStrings #-}
-- | End-to-end dependency-injected curation, rendering, contract validation,
-- fail-closed retention/publication decisioning, and live post-deploy verification.
module Ox0.Pipeline
  ( Receipt (..)
  , runCheckPolicy
  , runValidateSiteDir
  , runCurateAndStage
  , runVerifyLive
  ) where

import Control.Concurrent (threadDelay)
import Control.Exception (IOException, try)
import Data.Aeson (ToJSON (..), encode, object, (.=))
import qualified Data.ByteString as BS
import qualified Data.ByteString.Lazy as BL
import Data.List (isPrefixOf)
import qualified Data.Map.Strict as Map
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Data.Time (UTCTime, diffUTCTime, getCurrentTime)
import Data.Time.Format (defaultTimeLocale, parseTimeM)
import Ox0.Codec.StrictJson (decodeStrictJson)
import Ox0.Crypto.Sha256 (sha256Hex)
import Ox0.Evidence.Collectors (collectCuratedData)
import Ox0.Evidence.Types
  ( CollectionWarning (..)
  , CuratedSiteData (..)
  , EvidenceBundle (..)
  , PersistedFocusState (..)
  )
import Ox0.Net.Http (HttpResponse (..), HttpTransport (..), mkGetRequest)
import Ox0.Policy
import Ox0.Proof.Retention
  ( PublicationDecision (..)
  , RetentionInput (..)
  , RunMode (..)
  , decidePublication
  , decideRetention
  )
import Ox0.Site.Contract (ContractError (..), PublicArtifactSet (..), validatePublicSite)
import Ox0.Site.Render (renderPublicSite)
import Ox0.Site.Staging
  ( computeManifest
  , loadPublicArtifacts
  , publicFileNames
  , stagePublicArtifacts
  )
import System.Directory (canonicalizePath, createDirectoryIfMissing, doesFileExist, doesPathExist, getSymbolicLinkTarget, makeAbsolute, pathIsSymbolicLink)
import System.FilePath ((</>), dropTrailingPathSeparator, isAbsolute, normalise, splitDirectories, takeDirectory, takeFileName)

data Receipt = Receipt
  { rcMode         :: !Text
  , rcDeploy       :: !Bool
  , rcExactMatch   :: !Bool
  , rcPolicySha256 :: !Text
  , rcWarnings     :: ![Text]
  , rcNotices      :: ![Text]
  , rcManifest     :: !(Map.Map FilePath Text)
  } deriving (Eq, Show)

instance ToJSON Receipt where
  toJSON r = object
    [ "mode"          .= rcMode r
    , "deploy"        .= rcDeploy r
    , "exact_match"   .= rcExactMatch r
    , "policy_sha256" .= rcPolicySha256 r
    , "warnings"      .= rcWarnings r
    , "notices"       .= rcNotices r
    , "manifest"      .= rcManifest r
    ]

data LiveSiteStatus
  = LiveHealthy !PublicArtifactSet !(Maybe UTCTime)
  | LiveAbsent
  | LiveUnhealthy
  | LiveUnreachable
  deriving (Eq, Show)

runCheckPolicy :: FilePath -> IO (Either String Text)
runCheckPolicy policyPath = do
  ePol <- loadPolicy policyPath
  pure (fmap fst ePol)

runValidateSiteDir :: FilePath -> FilePath -> IO (Either String (Map.Map FilePath Text))
runValidateSiteDir policyPath siteDir = do
  ePol <- loadPolicy policyPath
  case ePol of
    Left err -> pure (Left err)
    Right (_, pol) -> do
      eArt <- loadPublicArtifacts siteDir
      case eArt of
        Left err -> pure (Left err)
        Right art ->
          case validatePublicSite pol art of
            Left (ContractError msg) -> pure (Left (T.unpack msg))
            Right ()                 -> pure (Right (computeManifest art))

-- | Curate public evidence, evaluate fail-closed retention & publication decisions
-- against the live site (including Cold Bootstrap when no live site exists yet),
-- persist Focus hysteresis state on fresh runs, and stage the validated 4-file bundle.
runCurateAndStage
  :: FilePath
  -> FilePath
  -> FilePath
  -> FilePath
  -> Maybe FilePath
  -> HttpTransport
  -> Maybe BS.ByteString -- ^ @GITHUB_TOKEN@
  -> Maybe BS.ByteString -- ^ @EP_READ_TOKEN@
  -> IO (Either String Receipt)
runCurateAndStage policyPath templatePath cssPath stageDir mStatePath transport mGhToken mEpToken = do
  eIso <- validateStatePathIsolation stageDir mStatePath
  case eIso of
    Left err -> pure (Left err)
    Right () -> runCurateAndStageIsolated policyPath templatePath cssPath stageDir mStatePath transport mGhToken mEpToken

validateStatePathIsolation :: FilePath -> Maybe FilePath -> IO (Either String ())
validateStatePathIsolation _ Nothing = pure (Right ())
validateStatePathIsolation stageDir (Just statePath) = do
  eStage <- resolvePathAliases 32 stageDir
  eState <- resolvePathAliases 32 statePath
  case (eStage, eState) of
    (Left err, _) -> pure (Left ("failed to resolve staging directory path: " <> err))
    (_, Left err) -> pure (Left ("failed to resolve state file path: " <> err))
    (Right rStage, Right rState) ->
      let absStage = splitDirectories (dropTrailingPathSeparator (normalise rStage))
          absState = splitDirectories (dropTrailingPathSeparator (normalise rState))
      in if absStage `isPrefixOf` absState
           then pure (Left ("state file path must be outside staging directory: " <> statePath))
           else pure (Right ())

resolvePathAliases :: Int -> FilePath -> IO (Either String FilePath)
resolvePathAliases hopsLeft rawPath
  | hopsLeft <= 0 =
      pure (Left ("too many symbolic link levels while resolving path: " <> rawPath))
  | otherwise = do
      eAbs <- try (fmap (dropTrailingPathSeparator . normalise) (makeAbsolute rawPath)) :: IO (Either IOException FilePath)
      case eAbs of
        Left ex       -> pure (Left (show ex))
        Right absPath -> go absPath []
  where
    go curr suffix = do
      eIsLink <- try (pathIsSymbolicLink curr) :: IO (Either IOException Bool)
      case eIsLink of
        Right True -> do
          eTarget <- try (getSymbolicLinkTarget curr) :: IO (Either IOException FilePath)
          case eTarget of
            Left ex -> pure (Left (show ex))
            Right target ->
              let nextBase = if isAbsolute target then target else takeDirectory curr </> target
                  nextPath = normalise (foldl' (</>) nextBase suffix)
              in resolvePathAliases (hopsLeft - 1) nextPath
        _ -> do
          eEx <- try (doesPathExist curr) :: IO (Either IOException Bool)
          case eEx of
            Left ex -> pure (Left (show ex))
            Right True -> do
              eCanon <- try (canonicalizePath curr) :: IO (Either IOException FilePath)
              case eCanon of
                Left ex     -> pure (Left (show ex))
                Right canon -> pure (Right (normalise (foldl' (</>) canon suffix)))
            Right False ->
              let parent = dropTrailingPathSeparator (takeDirectory curr)
                  name   = takeFileName curr
              in if parent == curr || null name
                   then pure (Right (normalise (foldl' (</>) curr suffix)))
                   else go parent (name : suffix)

runCurateAndStageIsolated
  :: FilePath
  -> FilePath
  -> FilePath
  -> FilePath
  -> Maybe FilePath
  -> HttpTransport
  -> Maybe BS.ByteString
  -> Maybe BS.ByteString
  -> IO (Either String Receipt)
runCurateAndStageIsolated policyPath templatePath cssPath stageDir mStatePath transport mGhToken mEpToken = do
  ePol <- loadPolicy policyPath
  case ePol of
    Left err -> pure (Left err)
    Right (digest, pol) -> do
      eInputs <- readTemplateAndCss templatePath cssPath
      case eInputs of
        Left err -> pure (Left err)
        Right (tmplTxt, cssBytes) -> do
          startedAt <- getCurrentTime
          mPrevState <- loadPersistedState pol mStatePath
          -- Snapshot live site before collection for exact-match & TOCTOU retention checks.
          liveBefore <- fetchLiveSite pol transport
          (bundle, nextState) <- collectCuratedData pol transport mGhToken mEpToken mPrevState (liveIndexHtml liveBefore)
          case renderPublicSite pol tmplTxt cssBytes (ebSiteData bundle) of
            Left err -> pure (Left err)
            Right art ->
              case validatePublicSite pol art of
                Left (ContractError msg) ->
                  pure (Left ("rendered site failed contract check: " <> T.unpack msg))
                Right () -> do
                  let siteData = ebSiteData bundle
                      sourcesDegraded =
                        not (null (ebWarnings bundle))
                          || null (csdFocus siteData)
                          || null (csdFeatured siteData)
                      liveBeforeHealthy = isLiveHealthy liveBefore

                  (mode, exactMatch) <-
                    if not sourcesDegraded && not (ebVisibilityFailure bundle) && not (ebVisibilityUncertain bundle)
                      then pure (ModeFresh, liveArtMatches liveBefore art)
                      else do
                        -- TOCTOU revalidation: re-fetch live site and confirm bytes match before retaining.
                        liveAfter <- fetchLiveSite pol transport
                        nowAfter <- getCurrentTime
                        let liveAfterHealthy = isLiveHealthy liveAfter
                            liveUnchanged = case (liveBefore, liveAfter) of
                              (LiveHealthy b _, LiveHealthy a _) -> b == a
                              _                                  -> False
                            maxAgeSec = rtRetainMaxAgeHrs (polRuntime pol) * 3600
                            ageSec = computeLiveAgeSeconds nowAfter mPrevState liveAfter liveBefore maxAgeSec
                            elapsedSec = floor (diffUTCTime nowAfter startedAt) :: Integer
                            withinDeadline =
                              elapsedSec >= 0 && elapsedSec <= rtRetainDeadlineSec (polRuntime pol)
                            retIn = RetentionInput
                              { riVisibilityFailure = ebVisibilityFailure bundle || ebVisibilityUncertain bundle
                              , riSourcesDegraded   = sourcesDegraded
                              , riWithinDeadline    = withinDeadline
                              , riAgeSeconds        = ageSec
                              , riMaxAgeSeconds     = maxAgeSec
                              , riLiveMatchBefore   = liveBeforeHealthy
                              , riRevalidated       = liveAfterHealthy
                              , riLiveMatchAfter    = liveUnchanged
                              }
                            m | decideRetention retIn = ModeRetained
                              | ebVisibilityFailure bundle
                                  || liveAfter == LiveAbsent
                                  || liveAfter == LiveUnhealthy = ModeSafeShell
                              | otherwise = ModeDegraded
                        pure (m, liveArtMatches liveAfter art)

                  let dec = decidePublication mode exactMatch
                  eMan <- stagePublicArtifacts stageDir art
                  case eMan of
                    Left err -> pure (Left err)
                    Right manifest -> do
                      -- Persist Focus hysteresis state strictly on fresh, non-degraded runs after staging succeeds,
                      -- cryptographically binding pfsLastFreshUtc to the rendered index.html SHA-256.
                      let boundState = nextState { pfsLastFreshHtmlSha256 = Just (sha256Hex (pasIndexHtml art)) }
                      eSave <- if pdFresh dec
                        then do
                          eReIso <- validateStatePathIsolation stageDir mStatePath
                          case eReIso of
                            Left err -> pure (Left err)
                            Right () -> savePersistedState mStatePath boundState
                        else pure (Right ())
                      case eSave of
                        Left err -> pure (Left err)
                        Right () ->
                          pure $ Right Receipt
                            { rcMode         = modeLabel mode
                            , rcDeploy       = pdDeploy dec
                            , rcExactMatch   = exactMatch
                            , rcPolicySha256 = digest
                            , rcWarnings     = [cwOrigin w <> ": " <> cwReason w | w <- ebWarnings bundle]
                            , rcNotices      = [cwOrigin n <> ": " <> cwReason n | n <- ebNotices bundle]
                            , rcManifest     = manifest
                            }

modeLabel :: RunMode -> Text
modeLabel ModeFresh     = "fresh"
modeLabel ModeRetained  = "retained"
modeLabel ModeDegraded  = "degraded"
modeLabel ModeSafeShell = "safe_shell"

readTemplateAndCss :: FilePath -> FilePath -> IO (Either String (Text, BS.ByteString))
readTemplateAndCss tmplPath cssPath = do
  eTmpl <- try (BS.readFile tmplPath) :: IO (Either IOException BS.ByteString)
  case eTmpl of
    Left ex -> pure (Left ("cannot read template file " <> tmplPath <> ": " <> show ex))
    Right tmplRaw ->
      case TE.decodeUtf8' tmplRaw of
        Left err -> pure (Left ("invalid UTF-8 in template: " <> show err))
        Right tmplTxt -> do
          eCss <- try (BS.readFile cssPath) :: IO (Either IOException BS.ByteString)
          case eCss of
            Left ex  -> pure (Left ("cannot read stylesheet " <> cssPath <> ": " <> show ex))
            Right bs -> pure (Right (tmplTxt, bs))

loadPersistedState :: Policy -> Maybe FilePath -> IO (Maybe PersistedFocusState)
loadPersistedState _ Nothing = pure Nothing
loadPersistedState pol (Just fp) = do
  ex <- doesFileExist fp
  if not ex
    then pure Nothing
    else do
      eBytes <- try (BS.readFile fp) :: IO (Either IOException BS.ByteString)
      case eBytes of
        Left _ -> pure Nothing
        Right raw ->
          case decodeStrictJson (rtMaxStateBytes (polRuntime pol)) raw of
            Right st -> pure (Just st)
            Left _   -> pure Nothing

savePersistedState :: Maybe FilePath -> PersistedFocusState -> IO (Either String ())
savePersistedState Nothing _ = pure (Right ())
savePersistedState (Just fp) st = do
  res <- try (do
    createDirectoryIfMissing True (takeDirectory fp)
    BS.writeFile fp (BL.toStrict (encode st))
    ) :: IO (Either IOException ())
  case res of
    Left ex  -> pure (Left ("failed to persist Focus state to " <> fp <> ": " <> show ex))
    Right () -> pure (Right ())

fetchLiveSite
  :: Policy
  -> HttpTransport
  -> IO LiveSiteStatus
fetchLiveSite pol transport = do
  let base = siteCanonicalUrl (polSite pol)
      maxB = rtMaxLiveFileBytes (polRuntime pol)
      getOne url = runHttpRequest transport (mkGetRequest url [] maxB (10 * 1000 * 1000))
  rIdx <- getOne base
  rCss <- getOne (base <> "styles.css")
  rRob <- getOne (base <> "robots.txt")
  rSmp <- getOne (base <> "sitemap.xml")
  let responses = [rIdx, rCss, rRob, rSmp]
      isTransient (Left _)  = True
      isTransient (Right r) = hresStatus r >= 500 || hresStatus r == 429
      ok200 (Right r) | hresStatus r == 200 = Just r
      ok200 _                               = Nothing
      mLive = do
        i <- ok200 rIdx
        c <- ok200 rCss
        r <- ok200 rRob
        s <- ok200 rSmp
        let art = PublicArtifactSet (hresBody i) (hresBody c) (hresBody r) (hresBody s)
            mLastMod = lookup "last-modified" (hresHeaders i) >>= parseHttpDate
        pure (art, mLastMod)
  case mLive of
    Just (art, mLastMod) ->
      case validatePublicSite pol art of
        Right () -> pure (LiveHealthy art mLastMod)
        Left _   -> pure LiveUnhealthy
    Nothing
      | any isTransient responses -> pure LiveUnreachable
      | Right i <- rIdx, hresStatus i == 404 -> pure LiveAbsent
      | otherwise -> pure LiveUnhealthy

parseHttpDate :: BS.ByteString -> Maybe UTCTime
parseHttpDate bs =
  case TE.decodeUtf8' bs of
    Left _    -> Nothing
    Right txt ->
      parseTimeM True defaultTimeLocale "%a, %d %b %Y %H:%M:%S GMT" (T.unpack (T.strip txt))

isLiveHealthy :: LiveSiteStatus -> Bool
isLiveHealthy (LiveHealthy _ _) = True
isLiveHealthy _                 = False

liveArtMatches :: LiveSiteStatus -> PublicArtifactSet -> Bool
liveArtMatches (LiveHealthy liveArt _) art = liveArt == art
liveArtMatches _ _                         = False

liveIndexHtml :: LiveSiteStatus -> Maybe BS.ByteString
liveIndexHtml (LiveHealthy art _) = Just (pasIndexHtml art)
liveIndexHtml _                   = Nothing

liveLastModified :: LiveSiteStatus -> Maybe UTCTime
liveLastModified (LiveHealthy _ mTs) = mTs
liveLastModified _                   = Nothing

computeLiveAgeSeconds
  :: UTCTime
  -> Maybe PersistedFocusState
  -> LiveSiteStatus
  -> LiveSiteStatus
  -> Integer
  -> Integer
computeLiveAgeSeconds now mPrev liveAfter liveBefore maxAgeSec =
  let mLastModTs =
        case liveLastModified liveAfter of
          Just ts -> Just ts
          Nothing -> liveLastModified liveBefore
      mLiveHtmlSha =
        case liveIndexHtml liveAfter of
          Just bs -> Just (sha256Hex bs)
          Nothing -> fmap sha256Hex (liveIndexHtml liveBefore)
      -- Trust pfsLastFreshUtc only when cryptographically bound to the live served index.html bytes.
      mVerifiedFreshTs =
        case (mPrev, mLiveHtmlSha) of
          (Just st, Just liveSha)
            | pfsLastFreshHtmlSha256 st == Just liveSha -> pfsLastFreshUtc st
          _ -> Nothing
      toAge ts = floor (diffUTCTime now ts) :: Integer
  in case (fmap toAge mLastModTs, fmap toAge mVerifiedFreshTs) of
       (Just a, Just b)  -> min a b
       (Just a, Nothing) -> a
       (Nothing, Just b) -> b
       -- Fail closed if no observation timestamp can be established.
       (Nothing, Nothing) -> maxAgeSec + 1

-- | Verify all 4 live files served at @canonical_url@ match the staged artifact bytes,
-- retrying across bounded intervals to accommodate GitHub Pages CDN cache propagation.
runVerifyLive :: FilePath -> FilePath -> HttpTransport -> IO (Either String ())
runVerifyLive policyPath stagedDir transport = do
  ePol <- loadPolicy policyPath
  case ePol of
    Left err -> pure (Left err)
    Right (_, pol) -> do
      eArt <- loadPublicArtifacts stagedDir
      case eArt of
        Left err -> pure (Left err)
        Right art -> do
          let base = siteCanonicalUrl (polSite pol)
              maxB = rtMaxLiveFileBytes (polRuntime pol)
              expected =
                [ ("index.html",  base,                  pasIndexHtml art)
                , ("styles.css",  base <> "styles.css",  pasStylesCss art)
                , ("robots.txt",  base <> "robots.txt",  pasRobotsTxt art)
                , ("sitemap.xml", base <> "sitemap.xml", pasSitemapXml art)
                ]
          verifyWithRetry 12 (30 * 1000 * 1000) maxB expected
  where
    verifyWithRetry :: Int -> Int -> Int -> [(String, Text, BS.ByteString)] -> IO (Either String ())
    verifyWithRetry attemptsLeft delayMicros maxB expected = do
      res <- checkAll maxB expected
      case res of
        Right () -> pure (Right ())
        Left err
          | attemptsLeft <= 1 -> pure (Left err)
          | otherwise -> do
              threadDelay delayMicros
              verifyWithRetry (attemptsLeft - 1) delayMicros maxB expected

    checkAll _ [] = pure (Right ())
    checkAll maxB ((name, url, wantBytes):rest) = do
      res <- runHttpRequest transport (mkGetRequest url [] maxB (15 * 1000 * 1000))
      case res of
        Left err -> pure (Left ("live fetch failed for " <> name <> ": " <> err))
        Right resp | hresStatus resp /= 200 ->
          pure (Left ("live HTTP " <> show (hresStatus resp) <> " for " <> name))
        Right resp | hresBody resp /= wantBytes ->
          pure (Left ("live byte mismatch for " <> name <> " (" <> show (length publicFileNames) <> "-file contract)"))
        Right _ -> checkAll maxB rest
