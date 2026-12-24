{-# LANGUAGE OverloadedStrings #-}
-- | End-to-end dependency-injected curation, rendering, contract validation,
-- fail-closed retention/publication decisioning, two-phase Focus state commit,
-- and live post-deploy verification.
module Ox0.Pipeline
  ( Receipt (..)
  , runCheckPolicy
  , runValidateSiteDir
  , runValidateProposedState
  , runCurateAndStage
  , runCurateAndStageWithState
  , runVerifyLiveAndCommit
  ) where

import Control.Exception (IOException, try)
import Control.Monad (void)
import Data.Aeson (FromJSON (..), ToJSON (..), encode, object, withObject, (.:), (.=))
import qualified Data.ByteString as BS
import qualified Data.ByteString.Lazy as BL
import Data.List (isPrefixOf)
import qualified Data.Map.Strict as Map
import Data.Maybe (catMaybes, isJust)
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Data.Time (UTCTime, addUTCTime, diffUTCTime)
import Data.Time.Format (defaultTimeLocale, parseTimeM)
import Ox0.Codec.StrictJson (decodeStrictJson)
import Ox0.Crypto.Sha256 (sha256Hex)
import Ox0.Evidence.Collectors (collectCuratedDataWithEnv)
import Ox0.Evidence.Types
  ( CollectionStatus (..)
  , CollectionWarning (..)
  , CuratedSiteData (..)
  , EvidenceBundle (..)
  , PersistedFocusState (..)
  , RuntimeEnv (..)
  , defaultRuntimeEnv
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
import Ox0.Site.Contract
  ( ContractError (..)
  , PublicArtifactSet (..)
  , extractReferencedLocalAssets
  , validatePublicSite
  )
import Ox0.Site.Render (renderPublicSite, renderSafeShell)
import Ox0.Site.Staging
  ( computeManifest
  , loadOptionalAssetsDir
  , loadPublicArtifacts
  , publicFileNames
  , stagePublicArtifacts
  , writeAtomic
  )
import System.Directory
  ( canonicalizePath
  , createDirectoryIfMissing
  , doesFileExist
  , doesPathExist
  , getSymbolicLinkTarget
  , makeAbsolute
  , pathIsSymbolicLink
  , removeFile
  )
import System.IO.Error (isDoesNotExistError)
import System.FilePath
  ( (</>)
  , dropTrailingPathSeparator
  , isAbsolute
  , normalise
  , splitDirectories
  , takeDirectory
  , takeFileName
  )

data Receipt = Receipt
  { rcMode             :: !Text
  , rcDeploy           :: !Bool
  , rcExactMatch       :: !Bool
  , rcStateCommitted   :: !Bool
  , rcCollectionStatus :: !Text
  , rcPolicySha256     :: !Text
  , rcWarnings         :: ![Text]
  , rcNotices          :: ![Text]
  , rcManifest         :: !(Map.Map FilePath Text)
  } deriving (Eq, Show)

instance ToJSON Receipt where
  toJSON r = object
    [ "mode"              .= rcMode r
    , "deploy"            .= rcDeploy r
    , "exact_match"       .= rcExactMatch r
    , "state_committed"   .= rcStateCommitted r
    , "collection_status" .= rcCollectionStatus r
    , "policy_sha256"     .= rcPolicySha256 r
    , "warnings"          .= rcWarnings r
    , "notices"           .= rcNotices r
    , "manifest"          .= rcManifest r
    ]

-- | Validated candidate and publication intent, before staging.
data StageDecision = StageDecision
  { sdMode :: !RunMode
  , sdExactMatch :: !Bool
  , sdArtifacts :: !PublicArtifactSet
  , sdWarnings :: ![CollectionWarning]
  }

data ProposedFocusState = ProposedFocusState !PersistedFocusState !(Map.Map FilePath Text)

instance ToJSON ProposedFocusState where
  toJSON (ProposedFocusState state manifest) =
    object ["state" .= state, "manifest" .= manifest]

instance FromJSON ProposedFocusState where
  parseJSON = withObject "ProposedFocusState" $ \o ->
    ProposedFocusState <$> o .: "state" <*> o .: "manifest"

data LiveRead = InitialRead | Revalidate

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
      eArt <- loadPublicArtifacts (rtMaxLiveFileBytes (polRuntime pol)) siteDir
      case eArt of
        Left err -> pure (Left err)
        Right art ->
          case validatePublicSite pol art of
            Left (ContractError msg) -> pure (Left (T.unpack msg))
            Right ()                 -> pure (Right (computeManifest art))

-- | Backwards-compatible wrapper using the default system clock/delay and
-- committed-state-only path (never mutates committed state while deploy is pending).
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
runCurateAndStage policyPath templatePath cssPath stageDir mStatePath transport =
  runCurateAndStageWithState
    policyPath
    templatePath
    cssPath
    stageDir
    mStatePath
    Nothing
    (defaultRuntimeEnv transport)

-- | Curate public evidence under a shared end-to-end collection deadline,
-- decide publication mode before validating the normal candidate (keeping
-- SafeShell as an independent policy-only 4-file path), stage validated
-- artifacts, and keep committed Focus state separate from proposed state until
-- live verification confirms publication (or proves an exact-match no-op).
runCurateAndStageWithState
  :: FilePath
  -> FilePath
  -> FilePath
  -> FilePath
  -> Maybe FilePath -- ^ Last committed Focus state path (@--state@)
  -> Maybe FilePath -- ^ Proposed Focus state output path (@--proposed-state@)
  -> RuntimeEnv
  -> Maybe BS.ByteString -- ^ @GITHUB_TOKEN@
  -> Maybe BS.ByteString -- ^ @EP_READ_TOKEN@
  -> IO (Either String Receipt)
runCurateAndStageWithState policyPath templatePath cssPath stageDir mStatePath mProposedPath env mGhToken mEpToken = do
  eIso <- validateCuratePaths policyPath templatePath cssPath stageDir mStatePath mProposedPath
  case eIso of
    Left err -> pure (Left err)
    Right () ->
      runCurateAndStageIsolated
        policyPath
        templatePath
        cssPath
        stageDir
        mStatePath
        mProposedPath
        env
        mGhToken
        mEpToken

validateCuratePaths
  :: FilePath -> FilePath -> FilePath -> FilePath -> Maybe FilePath -> Maybe FilePath
  -> IO (Either String ())
validateCuratePaths policy template css stage committed proposed = do
  isolated <- validateAllStatePaths stage committed proposed
  case isolated of
    Left err -> pure (Left err)
    Right () -> do
      assetsIso <- validateAllStatePaths (takeDirectory css </> "assets") committed proposed
      case assetsIso of
        Left err -> pure (Left err)
        Right () -> validateStateInputPaths [policy, template, css] [committed, proposed]

validateStateInputPaths :: [FilePath] -> [Maybe FilePath] -> IO (Either String ())
validateStateInputPaths inputs outputs = do
  destinations <- mapM (resolvePathAliases 32) (catMaybes outputs)
  if null destinations
    then pure (Right ())
    else do
      sources <- mapM (resolvePathAliases 32) inputs
      pure $ do
        outs <- sequence destinations
        ins <- sequence sources
        if any (`elem` ins) outs
          then Left "state output must not alias a command input"
          else Right ()

validateAllStatePaths :: FilePath -> Maybe FilePath -> Maybe FilePath -> IO (Either String ())
validateAllStatePaths stageDir mStatePath mProposedPath = do
  e1 <- validateStatePathIsolation stageDir mStatePath
  case e1 of
    Left err -> pure (Left err)
    Right () -> do
      e2 <- validateStatePathIsolation stageDir mProposedPath
      case (e2, mStatePath, mProposedPath) of
        (Right (), Just committed, Just proposed) -> do
          committedPath <- resolvePathAliases 32 committed
          proposedPath <- resolvePathAliases 32 proposed
          pure $ do
            c <- committedPath
            p <- proposedPath
            if c == p
              then Left "committed and proposed Focus state paths must be distinct"
              else Right ()
        _ -> pure e2

validateStatePathIsolation :: FilePath -> Maybe FilePath -> IO (Either String ())
validateStatePathIsolation _ Nothing = pure (Right ())
validateStatePathIsolation stageDir (Just statePath)
  | hasParentSegment statePath =
      pure (Left ("state file path must not contain '..' segments: " <> statePath))
  | otherwise = do
      eStage <- resolvePathAliases 32 stageDir
      eState <- resolvePathAliases 32 statePath
      case (eStage, eState) of
        (Left err, _) -> pure (Left ("failed to resolve staging directory path: " <> err))
        (_, Left err) -> pure (Left ("failed to resolve state file path: " <> err))
        (Right rStage, Right rState)
          | hasParentSegment rState ->
              pure (Left ("resolved state file path must not contain '..' segments: " <> rState))
          | otherwise ->
              let absStage = splitDirectories (dropTrailingPathSeparator (normalise rStage))
                  absState = splitDirectories (dropTrailingPathSeparator (normalise rState))
              in if absStage `isPrefixOf` absState
                   then pure (Left ("state file path must be outside staging directory: " <> statePath))
                   else pure (Right ())

hasParentSegment :: FilePath -> Bool
hasParentSegment fp =
  ".." `elem` splitDirectories fp || ".." `elem` splitDirectories (normalise fp)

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
  -> Maybe FilePath
  -> RuntimeEnv
  -> Maybe BS.ByteString
  -> Maybe BS.ByteString
  -> IO (Either String Receipt)
runCurateAndStageIsolated policyPath templatePath cssPath stageDir mStatePath mProposedPath env mGhToken mEpToken = do
  ePol <- loadPolicy policyPath
  case ePol of
    Left err -> pure (Left err)
    Right (digest, pol) -> do
      eInputs <- readSiteInputs (rtMaxLiveFileBytes (polRuntime pol)) templatePath cssPath
      case eInputs of
        Left err -> pure (Left err)
        Right (tmplTxt, cssBytes, siteAssets) -> do
          startedAt <- reGetTime env
          mPrevState <- loadPersistedState pol mStatePath
          -- Reserve time for live revalidation and staging within the end-to-end deadline.
          let totalDeadlineSec = rtRetainDeadlineSec (polRuntime pol)
              reserveSec       = min 90 (max 0 (totalDeadlineSec `div` 4))
              collectionSec    = max 1 (totalDeadlineSec - reserveSec)
              collectionDeadline = addUTCTime (fromIntegral collectionSec) startedAt
              liveDeadline = addUTCTime (fromIntegral totalDeadlineSec) startedAt
          -- Snapshot live site before collection for exact-match & TOCTOU retention checks.
          liveBefore <- fetchLiveSite InitialRead pol env collectionDeadline
          (bundle, nextState) <-
            collectCuratedDataWithEnv
              pol
              env
              collectionDeadline
              mGhToken
              mEpToken
              mPrevState
              (liveIndexHtml liveBefore)

          let siteData = ebSiteData bundle
              visFailure = ebVisibilityFailure bundle
              visUncertain = ebVisibilityUncertain bundle
              collectionIncomplete = ebCollectionStatus bundle /= CollectionComplete
              sourcesDegraded =
                collectionIncomplete
                  || not (null (ebWarnings bundle))
                  || null (csdFocus siteData)
                  || null (csdFeatured siteData)
              liveBeforeHealthy = isLiveHealthy liveBefore

              buildAndValidateNormal :: Either String PublicArtifactSet
              buildAndValidateNormal = do
                normalArt <- renderPublicSite pol tmplTxt cssBytes siteAssets siteData
                case validatePublicSite pol normalArt of
                  Left (ContractError msg) -> Left ("rendered site failed contract check: " <> T.unpack msg)
                  Right ()                 -> Right normalArt

              buildAndValidateSafeShell :: Either String PublicArtifactSet
              buildAndValidateSafeShell = do
                shellArt <- renderSafeShell pol tmplTxt cssBytes siteAssets
                case validatePublicSite pol shellArt of
                  Left (ContractError msg) -> Left ("safe shell failed contract check: " <> T.unpack msg)
                  Right ()                 -> Right shellArt

              evaluateFallbackPath :: [CollectionWarning] -> IO (Either String StageDecision)
              evaluateFallbackPath extraWarns = do
                -- TOCTOU revalidation: re-fetch live site and confirm bytes match before retaining.
                liveAfter <- fetchLiveSite Revalidate pol env liveDeadline
                nowAfter <- reGetTime env
                let liveAfterHealthy = isLiveHealthy liveAfter
                    liveUnchanged = case (liveBefore, liveAfter) of
                      (LiveHealthy b _, LiveHealthy a _) -> b == a
                      _                                  -> False
                    maxAgeSec = rtRetainMaxAgeHrs (polRuntime pol) * 3600
                    ageSec = computeLiveAgeSeconds nowAfter mPrevState liveAfter liveBefore maxAgeSec
                    withinDeadline = nowAfter >= startedAt && nowAfter < liveDeadline
                    retIn = RetentionInput
                      { riVisibilityFailure = visFailure || visUncertain
                      , riSourcesDegraded   = True
                      , riWithinDeadline    = withinDeadline
                      , riAgeSeconds        = ageSec
                      , riMaxAgeSeconds     = maxAgeSec
                      , riLiveMatchBefore   = liveBeforeHealthy
                      , riRevalidated       = liveAfterHealthy
                      , riLiveMatchAfter    = liveUnchanged
                      }
                    mode
                      | decideRetention retIn = ModeRetained
                      | visFailure
                          || liveAfter == LiveAbsent
                          || liveAfter == LiveUnhealthy = ModeSafeShell
                      | otherwise = ModeDegraded
                -- Mode is decided BEFORE validating normal output: SafeShell always uses
                -- the dedicated static shell so an invalid optional feed or section cannot
                -- prevent the fallback.
                case mode of
                  ModeSafeShell ->
                    case buildAndValidateSafeShell of
                      Left err       -> pure (Left err)
                      Right shellArt -> pure (Right (StageDecision ModeSafeShell (liveArtMatches liveAfter shellArt) shellArt extraWarns))
                  _ ->
                    case buildAndValidateNormal of
                      Right normalArt -> pure (Right (StageDecision mode (liveArtMatches liveAfter normalArt) normalArt extraWarns))
                      Left normErr ->
                        case buildAndValidateSafeShell of
                          Left err -> pure (Left err)
                          Right shellArt ->
                            let w = CollectionWarning "render/contract" (T.pack normErr)
                            in pure (Right (StageDecision mode (liveArtMatches liveAfter shellArt) shellArt (extraWarns <> [w])))

          eDecision <-
            if not sourcesDegraded && not visFailure && not visUncertain
              then
                case buildAndValidateNormal of
                  Right normalArt ->
                    if liveArtMatches liveBefore normalArt
                      then do
                        -- Revalidate after collection; unreachable read-back cannot
                        -- attest state or authorize overwriting the previous bundle.
                        current <- fetchLiveSite Revalidate pol env liveDeadline
                        pure $ Right $ case current of
                          LiveUnreachable -> StageDecision ModeDegraded False normalArt
                            [CollectionWarning "live read-back" "fresh no-op could not be revalidated"]
                          _ -> StageDecision ModeFresh (liveArtMatches current normalArt) normalArt []
                      else pure (Right (StageDecision ModeFresh False normalArt []))
                  Left normErr ->
                    evaluateFallbackPath [CollectionWarning "render/contract" (T.pack normErr)]
              else
                evaluateFallbackPath []

          case eDecision of
            Left err -> pure (Left err)
            Right decision -> do
              let mode = sdMode decision
                  exactMatch = sdExactMatch decision
                  art = sdArtifacts decision
                  dec = decidePublication mode exactMatch
                  allWarns = ebWarnings bundle <> sdWarnings decision
              eMan <- stagePublicArtifacts stageDir art
              case eMan of
                Left err -> pure (Left err)
                Right manifest -> do
                  -- Two-phase Focus state commit:
                  --   * Fresh exact-match no-op (already live on all 4 files): commit immediately to --state.
                  --   * Fresh deployment pending (deploy=True): write ONLY to --proposed-state; leave --state untouched.
                  --   * Non-fresh run: leave --state untouched and clear any stale --proposed-state.
                  let boundState = nextState { pfsLastFreshHtmlSha256 = Just (sha256Hex (pasIndexHtml art)) }
                  eStateRes <-
                    if pdFresh dec
                      then do
                        eReIso <- validateCuratePaths policyPath templatePath cssPath stageDir mStatePath mProposedPath
                        case eReIso of
                          Left err -> pure (Left err)
                          Right () ->
                            if not (pdDeploy dec)
                              then do
                                cleared <- removeStaleFile mProposedPath
                                case cleared of
                                  Left err -> pure (Left err)
                                  Right () -> fmap (fmap (const (isJust mStatePath))) (savePersistedState mStatePath boundState)
                              else do
                                eProp <- savePersistedState mProposedPath (ProposedFocusState boundState manifest)
                                pure (fmap (const False) eProp)
                      else fmap (fmap (const False)) (removeStaleFile mProposedPath)
                  case eStateRes of
                    Left err -> pure (Left err)
                    Right stateCommitted ->
                      pure $ Right Receipt
                        { rcMode             = modeLabel mode
                        , rcDeploy           = pdDeploy dec
                        , rcExactMatch       = exactMatch
                        , rcStateCommitted   = stateCommitted
                        , rcCollectionStatus = collectionStatusLabel (ebCollectionStatus bundle)
                        , rcPolicySha256     = digest
                        , rcWarnings         = [cwOrigin w <> ": " <> cwReason w | w <- allWarns]
                        , rcNotices          = [cwOrigin n <> ": " <> cwReason n | n <- ebNotices bundle]
                        , rcManifest         = manifest
                        }

modeLabel :: RunMode -> Text
modeLabel ModeFresh     = "fresh"
modeLabel ModeRetained  = "retained"
modeLabel ModeDegraded  = "degraded"
modeLabel ModeSafeShell = "safe_shell"

collectionStatusLabel :: CollectionStatus -> Text
collectionStatusLabel CollectionComplete        = "complete"
collectionStatusLabel CollectionIncomplete      = "incomplete"
collectionStatusLabel CollectionBudgetExhausted = "budget_exhausted"

readSiteInputs :: Int -> FilePath -> FilePath -> IO (Either String (Text, BS.ByteString, Map.Map FilePath BS.ByteString))
readSiteInputs maxBytes tmplPath cssPath = do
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
            Right bs -> do
              eAssets <- loadOptionalAssetsDir maxBytes (takeDirectory cssPath </> "assets")
              case eAssets of
                Left err     -> pure (Left err)
                Right assets -> pure (Right (tmplTxt, bs, assets))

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

savePersistedState :: ToJSON a => Maybe FilePath -> a -> IO (Either String ())
savePersistedState Nothing _ = pure (Right ())
savePersistedState (Just fp) st = do
  res <- try (do
    createDirectoryIfMissing True (takeDirectory fp)
    writeAtomic fp (BL.toStrict (encode st))
    ) :: IO (Either IOException ())
  case res of
    Left ex  -> pure (Left ("failed to persist Focus state to " <> fp <> ": " <> show ex))
    Right () -> pure (Right ())

removeStaleFile :: Maybe FilePath -> IO (Either String ())
removeStaleFile Nothing = pure (Right ())
removeStaleFile (Just fp) = do
  removed <- try (removeFile fp) :: IO (Either IOException ())
  pure $ case removed of
    Left err | not (isDoesNotExistError err) -> Left ("failed to clear proposed Focus state: " <> show err)
    _ -> Right ()

fetchLiveSite
  :: LiveRead
  -> Policy
  -> RuntimeEnv
  -> UTCTime
  -> IO LiveSiteStatus
fetchLiveSite phase pol env deadline = do
  let base = siteCanonicalUrl (polSite pol)
      maxB = rtMaxLiveFileBytes (polRuntime pol)
      getOne url = do
        now <- reGetTime env
        let remaining = floor (diffUTCTime deadline now * 1000000) :: Integer
        if remaining <= 0
          then pure (Left "live snapshot exceeded curation deadline")
          else do
            response <- runHttpRequest (reTransport env) (mkGetRequest url [] maxB (fromInteger (min remaining 10000000)))
            observed <- reGetTime env
            pure (if observed >= deadline then Left "live snapshot exceeded curation deadline" else response)
  rIdx <- getOne base
  rCss <- getOne (base <> "styles.css")
  rRob <- getOne (base <> "robots.txt")
  rSmp <- getOne (base <> "sitemap.xml")
  let responses = [rIdx, rCss, rRob, rSmp]
      isTransient (Left _)  = True
      isTransient (Right r) = hresStatus r >= 500 || hresStatus r == 429
      isAbsent (Right r) = hresStatus r == 404
      isAbsent (Left _)  = False
      ok200 (Right r) | hresStatus r == 200 = Just r
      ok200 _                               = Nothing
      mCore = do
        i <- ok200 rIdx
        c <- ok200 rCss
        r <- ok200 rRob
        s <- ok200 rSmp
        let coreArt = PublicArtifactSet (hresBody i) (hresBody c) (hresBody r) (hresBody s) Map.empty
            hdrMap = [(T.toLower (TE.decodeLatin1 k), v) | (k, v) <- hresHeaders i]
            mLastMod = lookup "last-modified" hdrMap >>= parseHttpDate
        pure (coreArt, mLastMod)
  case mCore of
    Just (coreArt, mLastMod) ->
      case extractReferencedLocalAssets (pasIndexHtml coreArt) of
        Left _ -> pure LiveUnhealthy
        Right assetPaths -> do
          assetResponses <- mapM (\relPath -> getOne (base <> T.pack relPath)) assetPaths
          case mapM ok200 assetResponses of
            Just okAssets ->
              let assetsMap = Map.fromList (zip assetPaths (map hresBody okAssets))
                  art = coreArt { pasAssets = assetsMap }
              in case validatePublicSite pol art of
                   Right () -> case phase of
                     InitialRead -> pure (LiveHealthy art mLastMod)
                     Revalidate -> do
                       -- A changed or missing closing index cannot attest a stable
                       -- bundle. Keep the same deadline and avoid deploying on drift.
                       closing <- getOne base
                       pure $ case ok200 closing of
                         Just response | hresBody response == pasIndexHtml art -> LiveHealthy art mLastMod
                         Just _ -> LiveUnreachable
                         Nothing -> LiveUnreachable
                   Left _ -> pure LiveUnhealthy
            Nothing
              | any isTransient assetResponses -> pure LiveUnreachable
              | otherwise -> pure LiveUnhealthy
    Nothing
      | all isAbsent responses -> pure LiveAbsent
      -- An isolated index 404 may be stale CDN evidence for a still-present
      -- bundle. It must not authorize the degraded cold-bootstrap fallback.
      | any isTransient responses || isAbsent rIdx -> pure LiveUnreachable
      | otherwise -> pure LiveUnhealthy

parseHttpDate :: BS.ByteString -> Maybe UTCTime
parseHttpDate bs =
  case TE.decodeUtf8' bs of
    Left _    -> Nothing
    Right txt ->
      let cleaned = T.strip txt
          formats =
            [ "%a, %d %b %Y %H:%M:%S GMT"
            , "%a, %d %b %Y %H:%M:%S UTC"
            , "%a, %d %b %Y %H:%M:%S %Z"
            , "%a, %d %b %Y %H:%M:%S %z"
            ]
      in case [t | fmt <- formats, Just t <- [parseTimeM True defaultTimeLocale fmt (T.unpack cleaned)]] of
           (t:_) -> Just t
           []    -> Nothing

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

-- | Verify all 4 live files served at @canonical_url@ match the staged artifact
-- bytes (retrying across bounded intervals for CDN propagation), and ONLY AFTER
-- all 4 live files match promote a hash-bound proposed Focus state file to the
-- committed state path.
runVerifyLiveAndCommit
  :: FilePath
  -> FilePath
  -> Maybe FilePath -- ^ Proposed Focus state (@--proposed-state@)
  -> Maybe FilePath -- ^ Committed Focus state target (@--commit-state@)
  -> RuntimeEnv
  -> IO (Either String ())
runVerifyLiveAndCommit policyPath stagedDir mProposedPath mCommitPath env = do
  eIso <- case (mProposedPath, mCommitPath) of
    (Nothing, Nothing) -> pure (Right ())
    (Just proposed, Just _) -> do
      ePaths <- validateAllStatePaths stagedDir mCommitPath mProposedPath
      case ePaths of
        Left err -> pure (Left err)
        Right () -> do
          separated <- validateStateInputPaths [policyPath] [mCommitPath, mProposedPath]
          case separated of
            Left err -> pure (Left err)
            Right () -> do
              exists <- doesFileExist proposed
              pure (if exists then Right () else Left "requested proposed Focus state is missing")
    _ -> pure (Left "verify-live requires both proposed and committed Focus state paths")
  case eIso of
    Left err -> pure (Left err)
    Right () -> do
      ePol <- loadPolicy policyPath
      case ePol of
        Left err -> pure (Left err)
        Right (_, pol) -> do
          let maxB = rtMaxLiveFileBytes (polRuntime pol)
          eArt <- loadPublicArtifacts maxB stagedDir
          case eArt of
            Left err -> pure (Left err)
            Right art -> do
              let base = siteCanonicalUrl (polSite pol)
                  assetExpected =
                    [ (relPath, base <> T.pack relPath, bytes)
                    | (relPath, bytes) <- Map.toAscList (pasAssets art)
                    ]
                  expected =
                    [ ("index.html",  base,                  pasIndexHtml art)
                    , ("styles.css",  base <> "styles.css",  pasStylesCss art)
                    , ("robots.txt",  base <> "robots.txt",  pasRobotsTxt art)
                    , ("sitemap.xml", base <> "sitemap.xml", pasSitemapXml art)
                    ] <> assetExpected
              if any (\(_, _, bytes) -> BS.length bytes > maxB) expected
                then pure (Left "staged reference exceeds the live verification byte limit")
                else do
                  -- Bracket companion reads with the expected index so a
                  -- visible revision change during the observation rejects.
                  eLive <- verifyWithRetry 12 (30 * 1000 * 1000) maxB (expected <> take 1 expected)
                  case eLive of
                    Left err -> pure (Left err)
                    Right () -> promoteProposedState pol art mProposedPath mCommitPath
  where
    verifyWithRetry :: Int -> Int -> Int -> [(String, Text, BS.ByteString)] -> IO (Either String ())
    verifyWithRetry attemptsLeft delayMicros maxB expected = do
      res <- checkAll maxB expected
      case res of
        Right () -> pure (Right ())
        Left err
          | attemptsLeft <= 1 -> pure (Left err)
          | otherwise -> do
              reDelay env delayMicros
              verifyWithRetry (attemptsLeft - 1) delayMicros maxB expected

    checkAll _ [] = pure (Right ())
    checkAll maxB ((name, url, wantBytes):rest) = do
      res <- runHttpRequest (reTransport env) (mkGetRequest url [] maxB (15 * 1000 * 1000))
      case res of
        Left err -> pure (Left ("live fetch failed for " <> name <> ": " <> err))
        Right resp | hresStatus resp /= 200 ->
          pure (Left ("live HTTP " <> show (hresStatus resp) <> " for " <> name))
        Right resp | hresBody resp /= wantBytes ->
          pure (Left ("live byte mismatch for " <> name <> " (" <> show (length publicFileNames) <> "-core-file + assets contract)"))
        Right _ -> checkAll maxB rest

promoteProposedState
  :: Policy
  -> PublicArtifactSet
  -> Maybe FilePath
  -> Maybe FilePath
  -> IO (Either String ())
promoteProposedState _ _ Nothing _ = pure (Right ())
promoteProposedState _ _ _ Nothing = pure (Right ())
promoteProposedState pol stagedArt (Just proposedPath) (Just commitPath) = do
  checked <- readBoundProposedState pol stagedArt proposedPath
  case checked of
    Left err -> pure (Left err)
    Right proposed -> savePersistedState (Just commitPath) proposed

-- | Check the proposal before deployment, without contacting live Pages or
-- writing committed state. Promotion reuses the same validator.
runValidateProposedState :: FilePath -> FilePath -> FilePath -> IO (Either String ())
runValidateProposedState policyPath stagedDir proposedPath = do
  ePol <- loadPolicy policyPath
  case ePol of
    Left err -> pure (Left err)
    Right (_, pol) -> do
      eArt <- loadPublicArtifacts (rtMaxLiveFileBytes (polRuntime pol)) stagedDir
      case eArt of
        Left err -> pure (Left err)
        Right art -> fmap void (readBoundProposedState pol art proposedPath)

readBoundProposedState
  :: Policy -> PublicArtifactSet -> FilePath -> IO (Either String PersistedFocusState)
readBoundProposedState pol stagedArt proposedPath = do
  eRaw <- try (BS.readFile proposedPath) :: IO (Either IOException BS.ByteString)
  pure $ do
    raw <- either (Left . ("failed to read proposed Focus state: " <>) . show) Right eRaw
    ProposedFocusState proposed manifest <- either (Left . ("invalid proposed Focus state: " <>)) Right
      (decodeStrictJson (rtMaxStateBytes (polRuntime pol)) raw)
    let expectedHash = Just (sha256Hex (pasIndexHtml stagedArt))
    if pfsLastFreshHtmlSha256 proposed == expectedHash && manifest == computeManifest stagedArt
      then Right proposed
      else Left "proposed Focus state does not match the four staged files"
