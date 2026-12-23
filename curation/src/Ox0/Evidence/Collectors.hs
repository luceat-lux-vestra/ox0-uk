{-# LANGUAGE OverloadedStrings #-}
-- | Dependency-injected public evidence collectors (GitHub REST + GraphQL EP #2
-- discovery + Search, crates.io, JetBrains Marketplace, and publication RSS/Atom
-- feeds) invoking the LiquidHaskell-verified Layer 1 @Ox0.Proof.*@ modules.
module Ox0.Evidence.Collectors
  ( EpRepoMeta (..)
  , collectCuratedData
  , collectCuratedDataWithEnv
  , deduplicateBilingualEntries
  , rankFocusCandidates
  , scoreImpactBody
  , extractJetBrainsLocator
  , extractEpPublicRepoMeta
  , extractLiveOwnerRepos
  , parseOwnerRepoName
  , CrateDownloadsEntry (..)
  , CrateMadParams (..)
  , defaultCrateMadParams
  , aggregateDailyCrateDownloads
  , computeCrateMadSpikeDelta
  , computeCrateMadSpikeDeltaWith
  , formatDomainHosts
  , isHubFeedUrl
  , isEligibleFeedEntry
  ) where

import Control.Applicative ((<|>))
import Control.Concurrent.Async (mapConcurrently)
import Control.Concurrent.QSem (newQSem, signalQSem, waitQSem)
import Control.DeepSeq (force)
import Control.Exception (bracket_, evaluate)
import Data.Aeson (FromJSON (..), Value (..), encode, object, withObject, (.:), (.:?), (.=))
import qualified Data.Aeson.KeyMap as KM
import qualified Data.ByteString as BS
import qualified Data.ByteString.Char8 as BSC
import qualified Data.ByteString.Lazy as BL
import Data.Char (isAlphaNum, isDigit, isHexDigit, toLower)
import Data.Containers.ListUtils (nubOrd, nubOrdOn)
import Data.IORef (IORef, newIORef, readIORef, writeIORef)
import Data.List (sort, sortBy)
import qualified Data.List as L
import qualified Data.Map.Strict as Map
import Data.Maybe (catMaybes, fromMaybe, isJust, listToMaybe, mapMaybe, maybeToList)
import Data.Ord (Down (..), comparing)
import qualified Data.Set as Set
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Data.Time (Day, UTCTime (..), addUTCTime, diffDays, diffUTCTime)
import Data.Time.Clock.POSIX (utcTimeToPOSIXSeconds)
import Data.Time.Format (defaultTimeLocale, formatTime, parseTimeM)
import qualified Data.Vector as V
import Ox0.Codec.StrictJson (decodeStrictJson)
import Ox0.Codec.StrictXml (FeedEntry (..), parseFeedEntriesFrom)
import Ox0.Crypto.Sha256 (sha256)
import Ox0.Evidence.Types
import Ox0.Net.Http
  ( HttpRequest (..)
  , HttpResponse (..)
  , HttpTransport (..)
  , mkGetRequest
  , mkPostJsonRequest
  )
import Ox0.Net.Uri
  ( httpsAuthorityKey
  , parseStrictHttpsUri
  , uriHostLower
  , uriPathText
  , uriUnreservedPathText
  , uriQueryParam
  , uriQueryText
  , urlEncodeSegment
  )
import Ox0.Policy
import Ox0.Proof.Featured
  ( FeaturedResult (..)
  , ProductMetrics (..)
  , selectFeatured
  )
import Ox0.Proof.Focus
  ( Challenge (..)
  , FocusCandidate (..)
  , FocusState (..)
  , advanceFocus
  , applyDailyCap
  , decayMilliPoints
  )
import Ox0.Proof.Impact
  ( ImpactItem (..)
  , ImpactKind (..)
  , ImpactSelection (..)
  , StateReason (..)
  , selectImpact
  )
import Ox0.Proof.Selection (SelectItem (..), selectTopDistinct)
import Ox0.Site.Contract (containsForbiddenHost)
import Ox0.Text.Matcher (ImpactSignalKey (..), detectImpactSignals)
import Text.HTML.TagSoup (Tag (..), parseTags)
import Text.Read (readMaybe)

data GhRepo = GhRepo
  { ghrId          :: !Integer
  , ghrName        :: !Text
  , ghrHtmlUrl     :: !Text
  , ghrDescription :: !(Maybe Text)
  , ghrLanguage    :: !(Maybe Text)
  , ghrHomepage    :: !(Maybe Text)
  , ghrTopics      :: ![Text]
  , ghrStars       :: !Integer
  , ghrPushedAt    :: !(Maybe UTCTime)
  , ghrArchived    :: !Bool
  , ghrFork        :: !Bool
  , ghrPrivate     :: !Bool
  } deriving (Eq, Show)

instance FromJSON GhRepo where
  parseJSON = withObject "GhRepo" $ \o ->
    GhRepo
      <$> o .: "id"
      <*> o .: "name"
      <*> o .: "html_url"
      <*> o .:? "description"
      <*> o .:? "language"
      <*> o .:? "homepage"
      <*> (fromMaybe [] <$> o .:? "topics")
      <*> (fromMaybe 0 <$> o .:? "stargazers_count")
      <*> o .:? "pushed_at"
      <*> (fromMaybe False <$> o .:? "archived")
      <*> (fromMaybe False <$> o .:? "fork")
      <*> o .: "private"

data GhRelease = GhRelease
  { grlTagName     :: !Text
  , grlDraft       :: !Bool
  , grlPrerelease  :: !Bool
  , grlPublishedAt :: !(Maybe UTCTime)
  } deriving (Eq, Show)

instance FromJSON GhRelease where
  parseJSON = withObject "GhRelease" $ \o ->
    GhRelease
      <$> o .: "tag_name"
      <*> (fromMaybe False <$> o .:? "draft")
      <*> (fromMaybe False <$> o .:? "prerelease")
      <*> o .:? "published_at"

newtype GhPrMeta = GhPrMeta
  { gpmMergedAt :: Maybe UTCTime
  } deriving (Eq, Show)

instance FromJSON GhPrMeta where
  parseJSON = withObject "GhPrMeta" $ \o ->
    GhPrMeta <$> o .:? "merged_at"

data GhSearchResponse = GhSearchResponse
  { gsrTotalCount        :: !Integer
  , gsrIncompleteResults :: !Bool
  , gsrItems             :: ![GhSearchItem]
  } deriving (Eq, Show)

instance FromJSON GhSearchResponse where
  parseJSON = withObject "GhSearchResponse" $ \o ->
    GhSearchResponse
      <$> o .: "total_count"
      <*> o .: "incomplete_results"
      <*> o .: "items"

data GhSearchItem = GhSearchItem
  { gsiTitle       :: !Text
  , gsiHtmlUrl     :: !Text
  , gsiRepoUrl     :: !Text
  , gsiState       :: !Text
  , gsiStateReason :: !(Maybe Text)
  , gsiPullRequest :: !(Maybe GhPrMeta)
  , gsiBody        :: !(Maybe Text)
  , gsiCreatedAt   :: !(Maybe UTCTime)
  , gsiUpdatedAt   :: !UTCTime
  , gsiClosedAt    :: !(Maybe UTCTime)
  , gsiDraft       :: !(Maybe Bool)
  } deriving (Eq, Show)

instance FromJSON GhSearchItem where
  parseJSON = withObject "GhSearchItem" $ \o ->
    GhSearchItem
      <$> o .: "title"
      <*> o .: "html_url"
      <*> o .: "repository_url"
      <*> o .: "state"
      <*> o .:? "state_reason"
      <*> o .:? "pull_request"
      <*> o .:? "body"
      <*> o .:? "created_at"
      <*> o .: "updated_at"
      <*> o .:? "closed_at"
      <*> o .:? "draft"

data MpPlugin = MpPlugin
  { mpId        :: !(Maybe Integer)
  , mpDownloads :: !Integer
  } deriving (Eq, Show)

instance FromJSON MpPlugin where
  parseJSON = withObject "MpPlugin" $ \o ->
    MpPlugin
      <$> o .:? "id"
      <*> o .: "downloads"

data EpDiscoveryScope
  = EpUnconfigured
  | EpScoped !(Map.Map Text EpRepoMeta)
  deriving (Eq, Show)

data MpSearchEntry = MpSearchEntry
  { mseId        :: !(Maybe Integer)
  , mseXmlId     :: !(Maybe Text)
  , mseDownloads :: !(Maybe Integer)
  } deriving (Eq, Show)

instance FromJSON MpSearchEntry where
  parseJSON = withObject "MpSearchEntry" $ \o ->
    MpSearchEntry
      <$> o .:? "id"
      <*> o .:? "xmlId"
      <*> o .:? "downloads"

newtype MpSearchResponse = MpSearchResponse
  { msrPlugins :: [MpSearchEntry]
  } deriving (Eq, Show)

instance FromJSON MpSearchResponse where
  parseJSON = withObject "MpSearchResponse" $ \o ->
    MpSearchResponse <$> o .: "plugins"

data CrateInner = CrateInner
  { ciDownloads        :: !Integer
  , ciMaxStableVersion :: !(Maybe Text)
  , ciRepository       :: !(Maybe Text)
  } deriving (Eq, Show)

instance FromJSON CrateInner where
  parseJSON = withObject "CrateInner" $ \o ->
    CrateInner
      <$> o .: "downloads"
      <*> o .:? "max_stable_version"
      <*> o .:? "repository"

newtype CrateResponse = CrateResponse
  { crCrate :: CrateInner
  } deriving (Eq, Show)

instance FromJSON CrateResponse where
  parseJSON = withObject "CrateResponse" $ \o ->
    CrateResponse <$> o .: "crate"

data CrateDownloadsEntry = CrateDownloadsEntry
  { cdeDate      :: !Text
  , cdeDownloads :: !Integer
  } deriving (Eq, Show)

instance FromJSON CrateDownloadsEntry where
  parseJSON = withObject "CrateDownloadsEntry" $ \o ->
    CrateDownloadsEntry <$> o .: "date" <*> o .: "downloads"

data CrateExtraDownload = CrateExtraDownload
  { cedDate      :: !Text
  , cedDownloads :: !Integer
  } deriving (Eq, Show)

instance FromJSON CrateExtraDownload where
  parseJSON = withObject "CrateExtraDownload" $ \o ->
    CrateExtraDownload <$> o .: "date" <*> o .: "downloads"

newtype CrateDownloadsMeta = CrateDownloadsMeta
  { cdmExtraDownloads :: [CrateExtraDownload]
  } deriving (Eq, Show)

instance FromJSON CrateDownloadsMeta where
  parseJSON = withObject "CrateDownloadsMeta" $ \o ->
    CrateDownloadsMeta . fromMaybe [] <$> (o .:? "extra_downloads")

data CrateDownloadsSeries = CrateDownloadsSeries
  { cdsEntries      :: ![CrateDownloadsEntry]
  , cdsExtraEntries :: ![CrateExtraDownload]
  } deriving (Eq, Show)

instance FromJSON CrateDownloadsSeries where
  parseJSON = withObject "CrateDownloadsSeries" $ \o -> do
    entries <- o .: "version_downloads"
    mMeta   <- o .:? "meta"
    let extras = maybe [] cdmExtraDownloads mMeta
    pure (CrateDownloadsSeries entries extras)

data CrateMadParams = CrateMadParams
  { cmpMinSamples  :: !Int
  , cmpMinFloor    :: !Double
  , cmpMultiplier  :: !Double
  , cmpNormalScale :: !Double
  } deriving (Eq, Show)

-- | Default MAD spike-detection parameters derived from crates.io 90-day
-- daily series conventions (minimum 4 samples, floor 20, 6x scaled MAD).
defaultCrateMadParams :: CrateMadParams
defaultCrateMadParams =
  let minDays = 2 + 2
      floorDl = fromIntegral (4 * 5 :: Int)
      sigmaK  = fromIntegral (3 * 2 :: Int)
      phiInv  = 1.4826
  in CrateMadParams minDays floorDl sigmaK phiInv

-- | Aggregate per-version crates.io download rows and meta extra_downloads into daily totals by date.
aggregateDailyCrateDownloads :: [CrateDownloadsEntry] -> [Integer]
aggregateDailyCrateDownloads entries =
  aggregateCrateDownloadsWith entries []

aggregateCrateDownloadsWith :: [CrateDownloadsEntry] -> [CrateExtraDownload] -> [Integer]
aggregateCrateDownloadsWith entries extras =
  let basePairs   = [(cdeDate e, max 0 (cdeDownloads e)) | e <- entries]
      extraPairs  = [(cedDate x, max 0 (cedDownloads x)) | x <- extras]
  in Map.elems (Map.fromListWith (+) (basePairs <> extraPairs))

-- | Dynamic MAD-based spike excess adjustment for crates.io daily downloads.
computeCrateMadSpikeDelta :: [Integer] -> Integer
computeCrateMadSpikeDelta = computeCrateMadSpikeDeltaWith defaultCrateMadParams

-- | Parameterized MAD-based spike excess adjustment for crates.io daily downloads.
computeCrateMadSpikeDeltaWith :: CrateMadParams -> [Integer] -> Integer
computeCrateMadSpikeDeltaWith params dailyTotals
  | length dailyTotals < cmpMinSamples params = 0
  | otherwise =
      let sorted = sort [fromIntegral (max 0 x) :: Double | x <- dailyTotals]
          med = medianSorted sorted
          devs = sort [abs (x - med) | x <- sorted]
          mad = medianSorted devs
          scaledMad = mad * cmpNormalScale params
          thresh = max (cmpMinFloor params) (med + cmpMultiplier params * scaledMad)
          excessFor x =
            if scaledMad > 0 && x > thresh
              then max 0 (round (x - med) :: Integer)
              else 0
      in sum [excessFor x | x <- sorted]
  where
    medianSorted xs =
      let m = length xs
          mid = m `div` 2
      in case drop mid xs of
           [] -> 0.0
           (hi:_) ->
             if odd m
               then hi
               else case drop (mid - 1) xs of
                 (lo:_) -> (lo + hi) / 2.0
                 []     -> hi

data EpRepoMeta = EpRepoMeta
  { epDisplayName :: !(Maybe Text)
  , epCategory    :: !(Maybe Text)
  } deriving (Eq, Show)

mergeEpMeta :: EpRepoMeta -> EpRepoMeta -> EpRepoMeta
mergeEpMeta a b =
  EpRepoMeta
    { epDisplayName = case epDisplayName a of { Just x -> Just x; Nothing -> epDisplayName b }
    , epCategory    = case epCategory a    of { Just x -> Just x; Nothing -> epCategory b }
    }

data DiscoveredProject = DiscoveredProject
  { dpId           :: !Integer
  , dpName         :: !Text
  , dpDisplayName  :: !Text
  , dpDescription  :: !Text
  , dpLanguage     :: !Text
  , dpCategory     :: !(Maybe Text)
  , dpRepo         :: !GhRepo
  , dpSupportRepos :: ![Text]
  } deriving (Eq, Show)

data PackageAdoption = PackageAdoption
  { paPackageKey :: !Text
  , paDownloads  :: !Integer
  , paSourceName :: !Text
  , paVersion    :: !(Maybe Text)
  } deriving (Eq, Show)

data ProjectEvidence = ProjectEvidence
  { peRecentCommits     :: !(Maybe Integer)
  , peRecentChange      :: !(Maybe (UTCTime, Text))
  , peCommitDays        :: !(Set.Set Day)
  , peCommitsLowerBound :: !Bool
  , peCommitPageCapped  :: !Bool
  , peHasReadme         :: !Bool
  , peStableRelease     :: !(Maybe GhRelease)
  } deriving (Eq, Show)

emptyEvidence :: ProjectEvidence
emptyEvidence = ProjectEvidence Nothing Nothing Set.empty False False False Nothing

data JetBrainsLocator
  = JbPluginId !Integer
  | JbXmlId !Text
  deriving (Eq, Show)

-- | Extract a JetBrains Marketplace numeric ID or xmlId from a repository's
-- public homepage URL using the policy-configured marketplace host.
httpsScheme :: Text
httpsScheme = "https:" <> "//"

extractJetBrainsLocator :: Text -> Text -> Maybe JetBrainsLocator
extractJetBrainsLocator expectedHost rawUrl =
  case parseStrictHttpsUri (T.strip rawUrl) of
    Left _ -> Nothing
    Right u
      | uriHostLower u /= T.toLower (T.strip expectedHost) -> Nothing
      | otherwise ->
          case uriQueryParam "xmlId" u of
            Just xmlId -> Just (JbXmlId xmlId)
            Nothing ->
              let path = uriPathText u
              in case T.breakOn "/plugin/" path of
                   (_, rest) | not (T.null rest) ->
                     let digits = T.takeWhile isDigit (T.drop 8 rest)
                     in fmap JbPluginId (readMaybe (T.unpack digits))
                   _ -> Nothing

-- | Minimal consumer defense for downstream RSS feeds (e.g. Quartz hubs).
-- Recognizes root (@/@) and @/tags/@ listing paths after decoding
-- percent-encoded ASCII unreserved characters for comparison only. Other
-- folder hubs (e.g. @/concepts/@) and original article links are unchanged.
isHubFeedUrl :: Text -> Text -> Bool
isHubFeedUrl host rawUrl =
  case parseStrictHttpsUri (T.strip rawUrl) of
    Left _ -> True
    Right u ->
      let h = uriHostLower u
          p = uriUnreservedPathText u
      in h == T.toLower host
           && (p == ""
                 || p == "/"
                 || p == "/tags"
                 || "/tags/" `T.isPrefixOf` p)

-- | Minimal consumer-side eligibility gate for a single publication feed item:
-- non-empty title, canonical source host, and not a root or @/tags/@ hub.
isEligibleFeedEntry :: Text -> FeedEntry -> Bool
isEligibleFeedEntry host e =
  not (T.null (T.strip (feTitle e)))
    && case parseStrictHttpsUri (T.strip (feLink e)) of
         Left _  -> False
         Right u -> uriHostLower u == T.toLower host && not (isHubFeedUrl host (feLink e))

-- | Deterministic best-first ordering for Focus candidates:
-- higher milli-point score first, ties broken by ascending family ID.
rankFocusCandidates :: [FocusCandidate] -> [FocusCandidate]
rankFocusCandidates =
  sortBy (comparing (Down . fcScoreMp) <> comparing fcFamily)

-- | Compute linear-time evidence quality score for an external issue/PR body.
scoreImpactBody :: ImpactConfig -> Text -> (Integer, [Text])
scoreImpactBody ic body =
  let keys   = detectImpactSignals body
      points = sum [Map.findWithDefault 0 k (impSignalPoints ic) | k <- keys]
      labels = map signalLabel keys
  in (points, labels)

signalLabel :: ImpactSignalKey -> Text
signalLabel SigReproduction      = "reproduction"
signalLabel SigExpectedActual    = "expected/actual"
signalLabel SigTechnicalAnalysis = "root-cause analysis"
signalLabel SigEnvironment       = "environment"
signalLabel SigEmpirical         = "empirical benchmark"
signalLabel SigCodeBlock         = "code reproducer"
signalLabel SigMeasurement       = "measurement"

-- | Collect verified public evidence via injected 'HttpTransport', dynamically
-- discover Engineering Portfolio projects (with public owner-repo fallback),
-- restore bounded Focus hysteresis state across runs, and run all selection
-- decisions through the LiquidHaskell-verified @Ox0.Proof.*@ core.
data BudgetCtx = BudgetCtx
  { bcEnv      :: !RuntimeEnv
  , bcDeadline :: !UTCTime
  , bcHit      :: !(IORef Bool)
  }

data EnrichmentResult = EnrichmentResult
  { erEvMap       :: !(Map.Map Integer ProjectEvidence)
  , erEvWarns     :: ![CollectionWarning]
  , erEvNotices   :: ![CollectionWarning]
  , erPkgMap      :: !(Map.Map Integer PackageAdoption)
  , erPkgWarns    :: ![CollectionWarning]
  , erPubs        :: ![PublicationCard]
  , erPubWarns    :: ![CollectionWarning]
  , erImpactCards :: ![ImpactCard]
  , erUpCount     :: !Integer
  , erImpWarns    :: ![CollectionWarning]
  }

emptyEnrichment :: EnrichmentResult
emptyEnrichment = EnrichmentResult Map.empty [] [] Map.empty [] [] [] [] 0 []

remainingMicros :: BudgetCtx -> IO Integer
remainingMicros ctx = do
  nowTs <- reGetTime (bcEnv ctx)
  pure (floor (diffUTCTime (bcDeadline ctx) nowTs * 1000000))

budgetedRequest :: BudgetCtx -> HttpRequest -> IO (Either String HttpResponse)
budgetedRequest ctx req = do
  remUs <- remainingMicros ctx
  if remUs <= 0
    then do
      writeIORef (bcHit ctx) True
      pure (Left "collection time budget exhausted")
    else do
      let capped    = min (toInteger (hreqTimeoutMicro req)) remUs
          cappedInt = fromInteger (max 1 (min capped (toInteger (maxBound :: Int))))
      runHttpRequest (reTransport (bcEnv ctx)) (req { hreqTimeoutMicro = cappedInt })

-- | Wait @delayMicros@ ONLY when enough budget remains to both sleep and issue
-- the subsequent request; otherwise mark budget exhausted without sleeping.
budgetedDelay :: BudgetCtx -> Int -> IO Bool
budgetedDelay ctx delayMicros = do
  remUs <- remainingMicros ctx
  if remUs <= toInteger delayMicros
    then do
      writeIORef (bcHit ctx) True
      pure False
    else do
      reDelay (bcEnv ctx) delayMicros
      remAfter <- remainingMicros ctx
      if remAfter <= 0
        then do
          writeIORef (bcHit ctx) True
          pure False
        else pure True

mapConcurrentlyBounded :: Int -> (a -> IO b) -> [a] -> IO [b]
mapConcurrentlyBounded maxConc f xs = do
  sem <- newQSem (max 1 maxConc)
  mapConcurrently (bracket_ (waitQSem sem) (signalQSem sem) . f) xs

collectCuratedData
  :: Policy
  -> HttpTransport
  -> Maybe BS.ByteString -- ^ @GITHUB_TOKEN@ (REST / Search)
  -> Maybe BS.ByteString -- ^ @EP_READ_TOKEN@ (optional Classic PAT for EP #2 GraphQL)
  -> Maybe PersistedFocusState
  -> Maybe BS.ByteString -- ^ Live @index.html@ bytes for live visibility verification
  -> IO (EvidenceBundle, PersistedFocusState)
collectCuratedData pol transport mGhToken mEpToken mPrevState mLiveHtml = do
  let env = defaultRuntimeEnv transport
  started <- reGetTime env
  let totalSec   = rtRetainDeadlineSec (polRuntime pol)
      reserveSec = min 90 (max 0 (totalSec `div` 4))
      deadline   = addUTCTime (fromIntegral (max 1 (totalSec - reserveSec))) started
  collectCuratedDataWithEnv pol env deadline mGhToken mEpToken mPrevState mLiveHtml

collectCuratedDataWithEnv
  :: Policy
  -> RuntimeEnv
  -> UTCTime -- ^ Shared end-to-end collection deadline (reserving revalidation & staging time)
  -> Maybe BS.ByteString -- ^ @GITHUB_TOKEN@ (REST / Search)
  -> Maybe BS.ByteString -- ^ @EP_READ_TOKEN@ (optional Classic PAT for EP #2 GraphQL)
  -> Maybe PersistedFocusState
  -> Maybe BS.ByteString -- ^ Live @index.html@ bytes for live visibility verification
  -> IO (EvidenceBundle, PersistedFocusState)
collectCuratedDataWithEnv pol env deadline mGhToken mEpToken mPrevState mLiveHtml = do
  now <- reGetTime env
  budgetHitRef <- newIORef False
  let today = utctDay now
      ctx   = BudgetCtx env deadline budgetHitRef
  (rawRepoMap, ghListingOk, ghWarns) <- fetchGitHubRepos pol ctx mGhToken
  (epScope, epWarns)                 <- fetchEpProjectMetadata pol ctx mEpToken

  let (sameDay, prevSel, prevChal) = restoreFocusState pol today mPrevState
      -- Verified visibility failure: prefer repositories actually linked on the
      -- live page when available (confirming any missing live repo via bounded
      -- direct lookup to guard against cross-page pagination drift, and merging
      -- any confirmed-public repos back into discovery). Fall back to
      -- non-expired Focus state only when no live HTML baseline exists.
      rawPublicNames = Set.fromList [T.toLower (ghrName r) | r <- Map.elems rawRepoMap, not (ghrPrivate r)]
      liveRepoNames = maybe [] (extractLiveOwnerRepos (polOwner pol)) mLiveHtml
      missingLiveNames =
        if isJust mLiveHtml
          then [n | n <- liveRepoNames, Set.notMember n rawPublicNames]
          else []
  LiveConfirmResult confirmedLiveLoss recoveredRepos visUncertain visWarns <-
    confirmMissingLiveRepos pol ctx mGhToken missingLiveNames
  let repoMap   = Map.union rawRepoMap (Map.fromList [(T.toLower (ghrName r), r) | r <- recoveredRepos])
      projects  = buildDiscoveredProjects pol repoMap epScope
      publicIds = Set.fromList [ghrId r | r <- Map.elems repoMap, not (ghrPrivate r)]
      visFailure =
        if isJust mLiveHtml
          then confirmedLiveLoss
          else ghListingOk && any (`Set.notMember` publicIds) prevSel

  -- Short-circuit enrichment when visibility loss is confirmed: SafeShell uses
  -- approved static links only, so confirmed-loss fallback reaches staging
  -- immediately without waiting on multi-repo enrichment or pacing delays.
  enrich <-
    if visFailure
      then pure emptyEnrichment
      else do
        (evM, evW, evN)   <- fetchProjectEvidence pol now ctx mGhToken projects
        (pkgM, pkgW)      <- fetchPackageAdoption pol ctx projects
        (ps, pubW)        <- fetchPublications pol now ctx
        (impC, upC, impW) <- fetchImpactItems pol now ctx mGhToken
        pure (EnrichmentResult evM evW evN pkgM pkgW ps pubW impC upC impW)
  let evMap       = erEvMap enrich
      evWarns     = erEvWarns enrich
      evNotices   = erEvNotices enrich
      pkgMap      = erPkgMap enrich
      pkgWarns    = erPkgWarns enrich
      pubs        = erPubs enrich
      pubWarns    = erPubWarns enrich
      impactCards = erImpactCards enrich
      upCount     = erUpCount enrich
      impWarns    = erImpWarns enrich

  let fc       = polFocus pol
      baseWt   = Map.findWithDefault 2000 EventMerged (fcWeightsMp fc)
      proofWt  = Map.findWithDefault 2500 EventProof (fcWeightsMp fc)
      relWt    = Map.findWithDefault 3000 EventRelease (fcWeightsMp fc)

      possibleCommitDays = focusWindowDays now fc

      capWarns =
        [ CollectionWarning (dpName p) "commit history reached 5-page cap before Focus score stabilized"
        | p <- projects
        , let ev = Map.findWithDefault emptyEvidence (dpId p) evMap
        , peCommitPageCapped ev
        , let score evidence = computeFocusScore now fc baseWt proofWt relWt p evidence repoMap
              upperEvidence = ev { peRecentCommits = Just (fcMinimumCompleted fc)
                                 , peCommitDays = possibleCommitDays }
        , score ev /= score upperEvidence
        ]

      rawFocusCandidates :: [FocusCandidate]
      rawFocusCandidates =
        [ FocusCandidate (dpId p) sc
        | p <- projects
        , dpId p > 0
        , let ev = Map.findWithDefault emptyEvidence (dpId p) evMap
              sc = computeFocusScore now fc baseWt proofWt relWt p ev repoMap
        , sc > 0
        ]

      rankedFocus :: [FocusCandidate]
      rankedFocus = rankFocusCandidates rawFocusCandidates

      focusState :: FocusState
      focusState =
        advanceFocus
          (fcSlots fc)
          (fcConfirmDays fc)
          (fcSwitchMarginBps fc)
          sameDay
          prevSel
          prevChal
          rankedFocus

      projectById   = Map.fromList [(dpId p, p) | p <- projects]
      scoreByFamily = Map.fromList [(fcFamily c, fcScoreMp c) | c <- rankedFocus]

      focusCards =
        [ let ev = Map.findWithDefault emptyEvidence (dpId p) evMap
          in FocusCard
               { fcardName        = dpDisplayName p
               , fcardRepoUrl     = ghrHtmlUrl (dpRepo p)
               , fcardLanguage    = dpLanguage p
               , fcardCategory    = dpCategory p
               , fcardRecentChange = maybe "" snd (peRecentChange ev)
               , fcardHighlight   = describeFocusEvidence fc p ev repoMap now
               , fcardScoreMp     = Map.findWithDefault 0 fid scoreByFamily
               }
        | fid <- fsSelected focusState
        , Just p <- [Map.lookup fid projectById]
        ]

      metrics :: [ProductMetrics]
      metrics =
        [ let ev    = Map.findWithDefault emptyEvidence (dpId p) evMap
              mPkg  = Map.lookup (dpId p) pkgMap
              stars = max 0 (ghrStars (dpRepo p))
              dls   = max 0 (maybe 0 paDownloads mPkg)
              hasRel = isJust (peStableRelease ev) || isJust (mPkg >>= paVersion)
          in ProductMetrics
               { pmId            = dpId p
               , pmEligible      = not (ghrPrivate (dpRepo p)) && not (ghrArchived (dpRepo p))
               , pmDocumented    = peHasReadme ev
               , pmStableRelease = hasRel
               , pmMarketplace   = dls > 0
               , pmStars         = stars
               , pmDownloads     = dls
               }
        | p <- projects
        , dpId p > 0
        ]

      featuredRes :: [FeaturedResult]
      featuredRes = selectFeatured (toProofFeaturedPolicy (polPortfolio pol)) metrics

      featuredCards =
        [ let ev   = Map.findWithDefault emptyEvidence (dpId p) evMap
              mPkg = Map.lookup (dpId p) pkgMap
              releaseText = safePublicText (polSite pol)
              packageVersion = releaseText (mPkg >>= paVersion)
              relTag = releaseText (grlTagName <$> peStableRelease ev)
                <|> fmap (\v -> if "v" `T.isPrefixOf` v then v else "v" <> v) packageVersion
          in FeaturedCard
               { featName          = T.take (pcMaxNameChars (polPortfolio pol)) (dpDisplayName p)
               , featRepoUrl       = ghrHtmlUrl (dpRepo p)
               , featLanguage      = dpLanguage p
               , featCategory      = dpCategory p
               , featDescription   = T.take (pcMaxDescChars (polPortfolio pol)) (dpDescription p)
               , featReleaseTag    = relTag
               , featPackageSource = fmap paSourceName mPkg
               , featScore         = frScore res
               , featBand          = frAdoptionBand res
               , featStars         = pmStars (frProduct res)
               , featDownloads     = pmDownloads (frProduct res)
               }
        | res <- featuredRes
        , Just p <- [Map.lookup (pmId (frProduct res)) projectById]
        ]

      totalInstalls =
        sum (Map.elems (Map.fromListWith max [(paPackageKey pa, max 0 (paDownloads pa)) | pa <- Map.elems pkgMap]))
      activeCount   = toInteger (length projects)
      hosts         = publicationHosts (polPublications pol)
      domainCount   = toInteger (length hosts)
      domainHosts   = formatDomainHosts hosts
      langSummary   = summarizeTopLanguages 4 projects
      scopeLabel    = case epScope of
        EpScoped _     -> "EP public repos"
        EpUnconfigured -> "Public owned repos"
      projectsNote  = if T.null langSummary then scopeLabel else scopeLabel <> " · " <> langSummary
      pkgSources    = nubOrd (sort [paSourceName pa | pa <- Map.elems pkgMap, paDownloads pa > 0])
      installsNote  =
        if null pkgSources
          then crHost (dcCratesIo (polDiscovery pol)) <> " · " <> mpHost (pcMarketplace (polPortfolio pol))
          else T.intercalate " · " pkgSources
      overview = OverviewMetrics
        { omActiveProjects    = activeCount
        , omProjectsNote      = projectsNote
        , omTotalInstalls     = totalInstalls
        , omInstallsNote      = installsNote
        , omPublishingDomains = domainCount
        , omDomainsNote       = domainHosts
        , omUpstreamCount     = max (toInteger (length impactCards)) upCount
        }

      siteData = CuratedSiteData
        { csdGeneratedAt  = T.pack (show now)
        , csdOverview     = overview
        , csdFocus        = focusCards
        , csdFeatured     = featuredCards
        , csdPublications = pubs
        , csdImpact       = impactCards
        }

      allWarnings = ghWarns <> epWarns <> visWarns <> evWarns <> capWarns <> pkgWarns <> pubWarns <> impWarns
  -- Charge scoring, selection and the complete card payloads to collection.
  -- Strict list fields alone only evaluate the first list constructor.
  _ <- evaluate (force (siteData, allWarnings, evNotices))
  budgetHit <- readIORef budgetHitRef
  -- Finishing after the collection cutoff still consumes the time reserved
  -- for live revalidation; completed inputs do not authorize fresh publication.
  afterCollection <- remainingMicros ctx
  let colStatus
        | budgetHit || afterCollection <= 0 = CollectionBudgetExhausted
        | visFailure || visUncertain || not (null allWarnings) = CollectionIncomplete
        | otherwise              = CollectionComplete
      nextPersisted = PersistedFocusState
        { pfsObservedDay         = today
        , pfsSelected            = fsSelected focusState
        , pfsChallenge           = fmap toPersistedChallenge (fsChallenge focusState)
        , pfsLastFreshUtc        =
            if colStatus == CollectionComplete && not visFailure && not visUncertain
              then Just now
              else mPrevState >>= pfsLastFreshUtc
        , pfsLastFreshHtmlSha256 = mPrevState >>= pfsLastFreshHtmlSha256
        }

  pure (EvidenceBundle siteData allWarnings evNotices visFailure visUncertain colStatus, nextPersisted)

-- | Build the dynamically discovered project catalog strictly from public,
-- non-archived, non-forked GitHub repositories, scoped by EP #2 enrollment
-- when available and filtered by policy exclusions. Display name and category
-- are projected directly from EP #2 fields and GitHub repository metadata
-- with zero hardcoded repository names or keyword heuristics.
buildDiscoveredProjects
  :: Policy
  -> Map.Map Text GhRepo
  -> EpDiscoveryScope
  -> [DiscoveredProject]
buildDiscoveredProjects pol repoMap epScope =
  let dc        = polDiscovery pol
      exclSet   = Set.fromList (dcExcludeRepos dc)
      exclSufs  = dcExcludeSuffixes dc
      suppSuf   = dcSupportRepoSuffix dc
      allKeys   = Map.keysSet repoMap

      isExcluded nameLow =
        Set.member nameLow exclSet || any (`T.isSuffixOf` nameLow) exclSufs

      inScope nameLow =
        case epScope of
          EpScoped epMap -> Map.member nameLow epMap
          EpUnconfigured -> True

      candidates =
        [ r
        | (nameLow, r) <- Map.toList repoMap
        , ghrId r > 0
        , not (ghrPrivate r)
        , not (ghrArchived r)
        , not (ghrFork r)
        , not (isExcluded nameLow)
        , inScope nameLow
        ]

      sp = polSite pol
      toDiscovered r =
        let nameLow  = T.toLower (ghrName r)
            mMeta    = case epScope of
                         EpScoped epMap -> Map.lookup nameLow epMap
                         EpUnconfigured -> Nothing
            suppKey  = nameLow <> suppSuf
            supports = case Map.lookup suppKey repoMap of
                         Just sr | not (ghrPrivate sr) && not (ghrArchived sr) -> [ghrName sr]
                         _ -> []
            lang     = fromMaybe "" (safePublicText sp (ghrLanguage r))
            dispName = fromMaybe (ghrName r) (safePublicText sp (mMeta >>= epDisplayName))
            cat      = case safePublicText sp (mMeta >>= epCategory) of
                         Just c  -> Just c
                         Nothing -> firstNonEmptyTopic (filter (not . containsForbiddenHost sp) (ghrTopics r))
            desc     = fromMaybe ("Open-source repository " <> ghrName r <> ".") (safePublicText sp (ghrDescription r))
        in DiscoveredProject
             { dpId           = ghrId r
             , dpName         = ghrName r
             , dpDisplayName  = dispName
             , dpDescription  = desc
             , dpLanguage     = lang
             , dpCategory     = cat
             , dpRepo         = r
             , dpSupportRepos = if Set.member suppKey allKeys then supports else []
             }
      -- A moving repository listing may contain the same stable ID under two
      -- names during a rename. Use the newest eligible snapshot; break ties by
      -- name so evidence and every consumer see one deterministic project.
      byRecency = comparing (Down . ghrPushedAt . dpRepo) <> comparing dpId <> comparing dpName
  in nubOrdOn dpId (sortBy byRecency (map toDiscovered candidates))

safePublicText :: SitePolicy -> Maybe Text -> Maybe Text
safePublicText sp mTxt =
  case nonEmptyText mTxt of
    Just t | not (containsForbiddenHost sp t) -> Just t
    _                                         -> Nothing

nonEmptyText :: Maybe Text -> Maybe Text
nonEmptyText Nothing = Nothing
nonEmptyText (Just t) =
  let s = T.strip t
  in if T.null s then Nothing else Just s

firstNonEmptyTopic :: [Text] -> Maybe Text
firstNonEmptyTopic = L.find (not . T.null) . map T.strip

-- | Summarize the most frequent repository languages dynamically from discovered projects.
summarizeTopLanguages :: Int -> [DiscoveredProject] -> Text
summarizeTopLanguages maxLangs projs =
  let counts =
        L.foldl'
          (\acc p ->
            let l = T.strip (dpLanguage p)
            in if T.null l then acc else Map.insertWith (+) l (1 :: Int) acc)
          Map.empty
          projs
      ranked = sortBy (comparing (Down . snd) <> comparing fst) (Map.toList counts)
  in T.intercalate " · " (map fst (take maxLangs ranked))

-- | Format configured publication hosts dynamically, compacting a shared
-- multi-label suffix (e.g. @ek · r2a · blog.example.org@) when all hosts share it.
formatDomainHosts :: [Text] -> Text
formatDomainHosts [] = ""
formatDomainHosts [h] = h
formatDomainHosts hosts =
  let splitHost h =
        case T.breakOn "." h of
          (sub, rest) | not (T.null sub) && T.count "." rest >= 2 -> Just (sub, rest)
          _ -> Nothing
  in case mapM splitHost hosts of
       Just pairs@((_, commonSuffix):_)
         | all ((== commonSuffix) . snd) pairs ->
             T.intercalate " · " (map fst pairs) <> commonSuffix
       _ -> T.intercalate " · " hosts

toPersistedChallenge :: Challenge -> PersistedChallenge
toPersistedChallenge c =
  PersistedChallenge (chChallenger c) (chIncumbent c) (chCount c)

restoreFocusState
  :: Policy
  -> Day
  -> Maybe PersistedFocusState
  -> (Bool, [Integer], Maybe Challenge)
restoreFocusState _ _ Nothing = (False, [], Nothing)
restoreFocusState pol today (Just st) =
  let maxAge = toInteger (rtStateMaxAgeDays (polRuntime pol))
      age    = diffDays today (pfsObservedDay st)
      slots  = fromIntegral (fcSlots (polFocus pol))
  in if age < 0 || age > maxAge
       then (False, [], Nothing)
       else
         let sel = take slots (nubOrd (filter (> 0) (pfsSelected st)))
             chal = case pfsChallenge st of
               Just pc
                 | pcChallenger pc > 0
                 , pcIncumbent pc > 0
                 , pcChallenger pc /= pcIncumbent pc
                 , pcCount pc >= 1
                 , pcCount pc < fcConfirmDays (polFocus pol) ->
                     Just (Challenge (pcChallenger pc) (pcIncumbent pc) (pcCount pc))
               _ -> Nothing
         in (age == 0, sel, chal)

extractLiveOwnerRepos :: Text -> BS.ByteString -> [Text]
extractLiveOwnerRepos owner rawHtml =
  case TE.decodeUtf8' rawHtml of
    Left _ -> []
    Right txt ->
      let prefix = httpsScheme <> "github" <> ".com/" <> T.toLower owner <> "/"
          isRepoChar c = isAlphaNum c || c == '-' || c == '_' || c == '.'
          extractHref (TagOpen rawName rawAttrs)
            | T.toLower rawName == "a" =
                case lookup "href" [(T.toLower k, v) | (k, v) <- rawAttrs] of
                  Just href ->
                    case T.stripPrefix prefix (T.toLower (T.strip href)) of
                      Just rest ->
                        let name = T.takeWhile isRepoChar rest
                        in if T.null name then Nothing else Just name
                      Nothing -> Nothing
                  Nothing -> Nothing
          extractHref _ = Nothing
      in nubOrd (mapMaybe extractHref (parseTags txt))

focusLookbackStart :: UTCTime -> FocusConfig -> UTCTime
focusLookbackStart now fc =
  addUTCTime (negate (fromIntegral (fcLookbackDays fc) * 86400)) now

-- Every UTC day on which a timestamp in the rolling window could fall.
-- Used only as an optimistic upper bound when commit collection is capped.
focusWindowDays :: UTCTime -> FocusConfig -> Set.Set Day
focusWindowDays now fc =
  Set.fromDistinctAscList [utctDay (focusLookbackStart now fc) .. utctDay now]

focusEvidenceDay :: UTCTime -> FocusConfig -> UTCTime -> Maybe Day
focusEvidenceDay now fc ts
  | ts >= focusLookbackStart now fc && ts <= now = Just (utctDay ts)
  | otherwise = Nothing

decayFocusDay :: UTCTime -> FocusConfig -> Integer -> Day -> Integer
decayFocusDay now fc points day =
  decayMilliPoints (max 0 points) (max 0 (diffDays (utctDay now) day)) (max 1 (fcHalfLifeDays fc))

-- One completed-work base for the lookback, plus one contribution per UTC
-- commit day. Keep each integer decay independent: extra dated evidence can
-- only increase the score, including when the newest day changes.
focusCommitPoints :: UTCTime -> FocusConfig -> Integer -> Set.Set Day -> Integer
focusCommitPoints now fc baseWt days =
  maybe 0 (decayFocusDay now fc baseWt) (Set.lookupMax days)
    + sum (map (decayFocusDay now fc (fcActiveDayWeightMp fc)) (Set.toList days))

computeFocusScore
  :: UTCTime
  -> FocusConfig
  -> Integer
  -> Integer
  -> Integer
  -> DiscoveredProject
  -> ProjectEvidence
  -> Map.Map Text GhRepo
  -> Integer
computeFocusScore now fc baseWt proofWt relWt proj ev repoMap =
  let completed = maybe False (>= fcMinimumCompleted fc) (peRecentCommits ev)
      releaseDay = peStableRelease ev >>= grlPublishedAt >>= focusEvidenceDay now fc
      supportDay = Set.lookupMax (Set.fromList
        [ day
        | sr <- dpSupportRepos proj
        , Just ts <- [Map.lookup (T.toLower sr) repoMap >>= ghrPushedAt]
        , Just day <- [focusEvidenceDay now fc ts]
        ])
      onDay points = maybe 0 (decayFocusDay now fc points)
      commitPoints = if completed then focusCommitPoints now fc baseWt (peCommitDays ev) else 0
  in if completed || isJust releaseDay
       then applyDailyCap (fcDailyCapMp fc)
              (commitPoints + onDay proofWt supportDay + onDay relWt releaseDay)
       else 0

describeFocusEvidence
  :: FocusConfig
  -> DiscoveredProject
  -> ProjectEvidence
  -> Map.Map Text GhRepo
  -> UTCTime
  -> Text
describeFocusEvidence fc proj ev repoMap now =
  let commitPart =
        case peRecentCommits ev of
          Nothing -> "commit activity unavailable"
          Just n ->
            let countTxt =
                  if peCommitsLowerBound ev
                    then T.pack (show n) <> "+"
                    else T.pack (show n)
            in countTxt <> " commits in the last " <> T.pack (show (fcLookbackDays fc)) <> " days"
      relPart = case peStableRelease ev >>= grlPublishedAt >>= focusEvidenceDay now fc of
        Just day -> "; stable release published " <> T.pack (formatTime defaultTimeLocale "%Y-%m-%d" day)
        Nothing -> ""
      activeSupports =
        [ sr
        | sr <- dpSupportRepos proj
        , Just ts <- [Map.lookup (T.toLower sr) repoMap >>= ghrPushedAt]
        , isJust (focusEvidenceDay now fc ts)
        ]
      proofPart =
        if null activeSupports
          then ""
          else "; recent activity in companion repos (" <> T.intercalate ", " activeSupports <> ")"
  in "Verified public activity: " <> commitPart <> relPart <> proofPart <> "."

ghHeaders :: Maybe BS.ByteString -> [(BS.ByteString, BS.ByteString)]
ghHeaders mToken =
  ("Accept", "application/vnd.github+json")
    : case mToken of
        Just tok | not (BS.null tok) -> [("Authorization", "Bearer " <> tok)]
        _ -> []

-- | Fetch all public owner repositories across up to 5 pages (500 repos cap).
-- Returns @ghListingOk = True@ strictly when every page returned HTTP 200 and
-- decoded cleanly so transient API outages never impersonate visibility loss.
fetchGitHubRepos
  :: Policy
  -> BudgetCtx
  -> Maybe BS.ByteString
  -> IO (Map.Map Text GhRepo, Bool, [CollectionWarning])
fetchGitHubRepos pol ctx mToken = go (1 :: Int) Map.empty
  where
    maxPages = 5
    go page acc
      | page > maxPages =
          pure (acc, False, [CollectionWarning "github.com/repos" "repository listing reached 5-page (500 repo) pagination cap"])
      | otherwise = do
          let url =
                "https://api.github.com/users/" <> polOwner pol
                  <> "/repos?type=owner&per_page=100&sort=updated&page=" <> T.pack (show page)
              req = mkGetRequest url (ghHeaders mToken) (2 * 1024 * 1024) (15 * 1000 * 1000)
          res <- budgetedRequest ctx req
          case res of
            Left err ->
              pure (acc, False, [CollectionWarning "github.com/repos" (T.pack err)])
            Right resp | hresStatus resp /= 200 ->
              pure (acc, False, [CollectionWarning "github.com/repos" ("HTTP " <> T.pack (show (hresStatus resp)))])
            Right resp ->
              case decodeStrictJson (2 * 1024 * 1024) (hresBody resp) :: Either String [GhRepo] of
                Left err ->
                  pure (acc, False, [CollectionWarning "github.com/repos" (T.pack err)])
                Right repos ->
                  let merged = Map.union acc (Map.fromList [(T.toLower (ghrName r), r) | r <- repos])
                  in if length repos < 100
                       then pure (merged, True, [])
                       else go (page + 1) merged

maxLiveRepoConfirmations :: Int
maxLiveRepoConfirmations = 20

-- | Confirm whether repositories linked on the live site that were absent from
-- the paginated listing genuinely disappeared or turned private, guarding
-- against cross-page pagination drift. Distinguishes confirmed visibility loss
-- (404 / @private: true@), transient request errors (warnings), and confirmation
-- budget exhaustion (unchecked remainder -> visibility uncertain, blocking
-- retention without asserting a repository turned private).
data LiveConfirmResult = LiveConfirmResult !Bool ![GhRepo] !Bool ![CollectionWarning]

confirmMissingLiveRepos
  :: Policy
  -> BudgetCtx
  -> Maybe BS.ByteString
  -> [Text]
  -> IO LiveConfirmResult
confirmMissingLiveRepos _ _ _ [] = pure (LiveConfirmResult False [] False [])
confirmMissingLiveRepos pol ctx mToken names =
  let (toCheck, overflow) = splitAt maxLiveRepoConfirmations names
      capExhausted        = not (null overflow)
      capWarn             =
        [ CollectionWarning
            "github.com/repos"
            ("live visibility confirmation cap (" <> T.pack (show maxLiveRepoConfirmations)
              <> ") reached; " <> T.pack (show (length overflow)) <> " live link(s) unchecked")
        | capExhausted
        ]
  in go toCheck False [] capWarn capExhausted
  where
    hdrs = ghHeaders mToken
    go [] lost rec warns uncertain = pure (LiveConfirmResult lost (reverse rec) uncertain (reverse warns))
    go (n:ns) lost rec warns uncertain = do
      remUs <- remainingMicros ctx
      if remUs <= 0
        then do
          writeIORef (bcHit ctx) True
          let w = CollectionWarning "github.com/repos" "collection time budget exhausted during live visibility confirmation"
          pure (LiveConfirmResult lost (reverse rec) True (reverse (w : warns)))
        else do
          let url = httpsScheme <> "api.github.com/repos/" <> polOwner pol <> "/" <> n
          res <- budgetedRequest ctx (mkGetRequest url hdrs (512 * 1024) (10 * 1000 * 1000))
          afterUs <- remainingMicros ctx
          if afterUs <= 0
            then do
              -- The confirmation is outside this run's observation window.
              -- Keep any earlier conclusive loss, but do not classify this link.
              writeIORef (bcHit ctx) True
              let outcome = case res of
                    Left err | "HTTPS request/body timed out" `T.isPrefixOf` T.pack err -> "HTTPS request timed out"
                    Left _ -> "transport failed"
                    Right resp -> "HTTP " <> T.pack (show (hresStatus resp))
                  warning = CollectionWarning url ("live visibility not confirmed before collection cutoff: " <> outcome)
              pure (LiveConfirmResult lost (reverse rec) True (reverse (warning : warns)))
            else case res of
              Right resp | hresStatus resp == 404 ->
                go ns True rec warns uncertain
              Right resp | hresStatus resp == 200 ->
                case decodeStrictJson (512 * 1024) (hresBody resp) :: Either String GhRepo of
                  Right r | ghrPrivate r -> go ns True rec warns uncertain
                  Right r                -> go ns lost (r : rec) warns uncertain
                  Left err               -> go ns lost rec (CollectionWarning url (T.pack err) : warns) uncertain
              Right resp ->
                go ns lost rec (CollectionWarning url ("HTTP " <> T.pack (show (hresStatus resp))) : warns) uncertain
              Left err ->
                go ns lost rec (CollectionWarning url (T.pack err) : warns) uncertain


-- | Query GitHub Project v2 (EP #2) via GraphQL when @EP_READ_TOKEN@ is
-- provided, reading both public repository enrollment and optional native
-- Project v2 metadata fields (@Display Name@ / @Category@). Strictly drops
-- private repositories in memory, falls back to public owner repos ONLY when
-- @EP_READ_TOKEN@ is unset ('EpUnconfigured'), and keeps failed/incomplete
-- configured lookups strictly scoped to confirmed enrollments ('EpScoped').
fetchEpProjectMetadata
  :: Policy
  -> BudgetCtx
  -> Maybe BS.ByteString
  -> IO (EpDiscoveryScope, [CollectionWarning])
fetchEpProjectMetadata _ _ Nothing = pure (EpUnconfigured, [])
fetchEpProjectMetadata _ _ (Just tok) | BS.null tok = pure (EpUnconfigured, [])
fetchEpProjectMetadata pol ctx (Just tok) = go (1 :: Int) Nothing Map.empty False
  where
    owner    = polOwner pol
    pnum     = dcPortfolioProjectNumber (polDiscovery pol)
    maxPages = 5
    gqlUrl   = httpsScheme <> "api.github.com/graphql"
    queryTxt :: Text
    queryTxt =
      "query($owner:String!,$num:Int!,$cursor:String){user(login:$owner){projectV2(number:$num){items(first:50,after:$cursor){pageInfo{hasNextPage endCursor}nodes{content{... on Issue{repository{name nameWithOwner isPrivate}}... on PullRequest{repository{name nameWithOwner isPrivate}}}fieldValues(first:50){pageInfo{hasNextPage} nodes{... on ProjectV2ItemFieldTextValue{text field{... on ProjectV2FieldCommon{name}}}... on ProjectV2ItemFieldSingleSelectValue{name field{... on ProjectV2FieldCommon{name}}}}}}}}}}"

    finish acc incomplete warnings =
      pure (EpScoped acc, warnings <> [CollectionWarning "github.com/graphql/ep" "EP item field values were incomplete" | incomplete])

    go page mCursor acc incomplete
      | page > maxPages =
          finish acc incomplete [CollectionWarning "github.com/graphql/ep" "EP project pagination reached 5-page cap"]
      | otherwise = do
          let vars = case mCursor of
                Just c  -> object ["owner" .= owner, "num" .= pnum, "cursor" .= c]
                Nothing -> object ["owner" .= owner, "num" .= pnum, "cursor" .= Null]
              payload = BL.toStrict $ encode $ object ["query" .= queryTxt, "variables" .= vars]
              req = mkPostJsonRequest gqlUrl (ghHeaders (Just tok)) payload (1024 * 1024) (15 * 1000 * 1000)
          res <- budgetedRequest ctx req
          case res of
            Left err ->
              finish acc incomplete [CollectionWarning "github.com/graphql/ep" (T.pack err)]
            Right resp | hresStatus resp /= 200 ->
              finish acc incomplete [CollectionWarning "github.com/graphql/ep" ("HTTP " <> T.pack (show (hresStatus resp)))]
            Right resp ->
              case decodeStrictJson (1024 * 1024) (hresBody resp) :: Either String Value of
                Left err ->
                  finish acc incomplete [CollectionWarning "github.com/graphql/ep" (T.pack err)]
                Right val ->
                  if hasGraphQlErrors val
                    then finish acc incomplete [CollectionWarning "github.com/graphql/ep" "GraphQL response contained errors"]
                    else
                      case lookupPath ["data", "user", "projectV2", "items", "nodes"] val of
                        Just (Array nodes) ->
                          let incompleteNow = incomplete || V.any incompleteEpNode nodes
                              pageMeta = extractEpPublicRepoMeta owner val
                              merged   = Map.unionWith mergeEpMeta acc pageMeta
                          in case lookupPath ["data", "user", "projectV2", "items", "pageInfo", "hasNextPage"] val of
                               Just (Bool True) ->
                                 case lookupPath ["data", "user", "projectV2", "items", "pageInfo", "endCursor"] val of
                                   Just (String c) | not (T.null c) ->
                                     go (page + 1) (Just c) merged incompleteNow
                                   _ ->
                                     finish merged incompleteNow [CollectionWarning "github.com/graphql/ep" "EP pagination reported hasNextPage=true without a valid endCursor"]
                               Just (Bool False) ->
                                 if Map.null merged
                                   then finish merged incompleteNow [CollectionWarning "github.com/graphql/ep" "no public repositories resolved from EP project"]
                                   else finish merged incompleteNow []
                               _ ->
                                 finish merged incompleteNow [CollectionWarning "github.com/graphql/ep" "EP pagination metadata missing Boolean hasNextPage"]
                        _ ->
                          finish acc incomplete [CollectionWarning "github.com/graphql/ep" "GraphQL response missing projectV2 items"]

hasGraphQlErrors :: Value -> Bool
hasGraphQlErrors (Object o) =
  case KM.lookup "errors" o of
    Just (Array v) -> not (V.null v)
    Just Null      -> False
    Just _         -> True
    Nothing        -> False
hasGraphQlErrors _ = False

extractEpPublicRepoMeta :: Text -> Value -> Map.Map Text EpRepoMeta
extractEpPublicRepoMeta owner rootVal =
  case lookupPath ["data", "user", "projectV2", "items", "nodes"] rootVal of
    Just (Array nodes) ->
      L.foldl' (Map.unionWith mergeEpMeta) Map.empty (map (extractNodeRepoMeta owner) (V.toList nodes))
    _ -> Map.empty

-- A truncated connection might hide the explicit Source Repository. Do not
-- infer a fallback enrollment or attach partial labels from that item.
incompleteEpNode :: Value -> Bool
incompleteEpNode node =
  not (isPrivateEpNode node) &&
    case (lookupPath ["fieldValues", "pageInfo", "hasNextPage"] node,
          lookupPath ["fieldValues", "nodes"] node) of
      (Just (Bool False), Just (Array _)) -> False
      _                                 -> True

isPrivateEpNode :: Value -> Bool
isPrivateEpNode node =
  lookupPath ["content", "repository", "isPrivate"] node == Just (Bool True)

extractNodeRepoMeta :: Text -> Value -> Map.Map Text EpRepoMeta
extractNodeRepoMeta owner node
  | isPrivateEpNode node || incompleteEpNode node = Map.empty
  | otherwise =
      let ownerPrefix = T.toLower owner <> "/"
          fromContent =
            case lookupPath ["content", "repository"] node of
              Just (Object o) ->
                case (KM.lookup "name" o, KM.lookup "nameWithOwner" o, KM.lookup "isPrivate" o) of
                  (Just (String n), Just (String nwo), Just (Bool False))
                    | ownerPrefix `T.isPrefixOf` T.toLower (T.strip nwo) -> Just (T.toLower (T.strip n))
                  _ -> Nothing
              _ -> Nothing
          fieldNodes =
            case lookupPath ["fieldValues", "nodes"] node of
              Just (Array fvs) -> V.toList fvs
              _                -> []
          -- One EP item describes one source project. The issue's own
          -- repository is only a fallback, not a second enrollment.
          sourceRepo = listToMaybe (mapMaybe (extractSourceRepoField owner) fieldNodes)
      in maybe Map.empty (\repo -> Map.singleton repo (extractItemMeta fieldNodes)) (sourceRepo <|> fromContent)

extractItemMeta :: [Value] -> EpRepoMeta
extractItemMeta fvs =
  let mDisp = listToMaybe (mapMaybe (extractFieldVal ["display name", "project name"]) fvs)
      mCat  = listToMaybe (mapMaybe (extractFieldVal ["category", "track", "domain"]) fvs)
  in EpRepoMeta mDisp mCat

extractFieldVal :: [Text] -> Value -> Maybe Text
extractFieldVal allowedNames fv =
  case lookupPath ["field", "name"] fv of
    Just (String fname) | T.toLower (T.strip fname) `elem` allowedNames ->
      case lookupPath ["name"] fv of
        Just (String v) -> nonEmptyText (Just v)
        _ -> case lookupPath ["text"] fv of
               Just (String v) -> nonEmptyText (Just v)
               _               -> Nothing
    _ -> Nothing

extractSourceRepoField :: Text -> Value -> Maybe Text
extractSourceRepoField owner fv =
  case (lookupPath ["field", "name"] fv, lookupPath ["text"] fv) of
    (Just (String fname), Just (String raw))
      | "source repository" `T.isInfixOf` T.toLower fname
          || "repository" == T.toLower (T.strip fname) ->
            parseOwnerRepoName owner raw
    _ -> Nothing

parseOwnerRepoName :: Text -> Text -> Maybe Text
parseOwnerRepoName owner raw =
  let cleaned  = T.dropWhileEnd (== '/') (T.strip raw)
      ownerLow = T.toLower owner
      normalizeRepo rest =
        let stripped = fromMaybe rest (T.stripSuffix ".git" rest)
        in if not (T.null stripped) && not ("/" `T.isInfixOf` stripped)
             then Just stripped
             else Nothing
  in case parseStrictHttpsUri cleaned of
       Right u | uriHostLower u == ("github" <> ".com") ->
         T.stripPrefix ("/" <> ownerLow <> "/") (T.toLower (uriPathText u)) >>= normalizeRepo
       _ ->
         T.stripPrefix (ownerLow <> "/") (T.toLower cleaned) >>= normalizeRepo

lookupPath :: [KM.Key] -> Value -> Maybe Value
lookupPath [] v = Just v
lookupPath (k:ks) (Object o) = KM.lookup k o >>= lookupPath ks
lookupPath _ _ = Nothing

data CommitCountConfidence = ExactCommitCount | CommitCountLowerBound
  deriving (Eq)

data CommitPageOutcome = CommitPageCapReached | CommitPageCapNotReached
  deriving (Eq)

data CommitActivityResult = CommitActivityResult
  !(Maybe Integer, Set.Set Day, CommitCountConfidence)
  !(Maybe (UTCTime, Text))
  ![CollectionWarning]
  !CommitPageOutcome

data RepoEvResult = RepoEvResult !Integer !ProjectEvidence ![CollectionWarning] ![CollectionWarning]

fetchProjectEvidence
  :: Policy
  -> UTCTime
  -> BudgetCtx
  -> Maybe BS.ByteString
  -> [DiscoveredProject]
  -> IO (Map.Map Integer ProjectEvidence, [CollectionWarning], [CollectionWarning])
fetchProjectEvidence pol now ctx mToken projects = do
  results <- mapConcurrentlyBounded 4 fetchOne projects
  let evMap   = Map.fromList [(pid, ev) | RepoEvResult pid ev _ _ <- results]
      warns   = concat [ws | RepoEvResult _ _ ws _ <- results]
      notices = concat [ns | RepoEvResult _ _ _ ns <- results]
  pure (evMap, warns, notices)
  where
    lookbackStart = focusLookbackStart now (polFocus pol)
    sinceIso = T.pack (formatTime defaultTimeLocale "%Y-%m-%dT%H:%M:%SZ" lookbackStart)
    hdrs = ghHeaders mToken

    fetchOne p = do
      remUs <- remainingMicros ctx
      if remUs <= 0
        then do
          writeIORef (bcHit ctx) True
          pure (RepoEvResult (dpId p) emptyEvidence [CollectionWarning (dpName p) "collection time budget exhausted before project evidence"] [])
        else do
          let baseRepoUrl = httpsScheme <> "api.github.com/repos/" <> polOwner pol <> "/" <> dpName p
          CommitActivityResult (mCommitsN, commitDays, confidence) mChange w1 pageOutcome <- fetchCommitActivity (baseRepoUrl <> "/commits?since=" <> sinceIso <> "&per_page=100")
          (hasDoc,   w2) <- fetchHasReadme (baseRepoUrl <> "/readme")
          (mRel,     w3) <- fetchStableRelease (baseRepoUrl <> "/releases/latest")
          let ev = ProjectEvidence mCommitsN mChange commitDays (confidence == CommitCountLowerBound)
                (pageOutcome == CommitPageCapReached) hasDoc mRel
          pure (RepoEvResult (dpId p) ev (w1 <> w2 <> w3) [])

    extractCommitTime val =
      case lookupPath ["commit", "author", "date"] val >>= validCommitTime of
        Just ts -> Just ts
        Nothing -> lookupPath ["commit", "committer", "date"] val >>= validCommitTime

    validCommitTime (String d) =
      parseTimeM True defaultTimeLocale "%Y-%m-%dT%H:%M:%S%QZ" (T.unpack d) :: Maybe UTCTime
    validCommitTime _ = Nothing

    fetchCommitActivity baseUrl = goPage (1 :: Int) False 0 Set.empty Set.empty Nothing []
      where
        maxCommitPages = 5
        partialResult hasAny countAcc daysAcc =
          if hasAny
            then (Just countAcc, daysAcc, CommitCountLowerBound)
            else (Nothing, Set.empty, ExactCommitCount)

        goPage page hasAny countAcc daysAcc seenAcc changeAcc warnsAcc
          | page > maxCommitPages =
              pure (CommitActivityResult (partialResult hasAny countAcc daysAcc) changeAcc (reverse warnsAcc) CommitPageCapReached)
          | otherwise = do
              let url = baseUrl <> "&page=" <> T.pack (show page)
              res <- budgetedRequest ctx (mkGetRequest url hdrs (2 * 1024 * 1024) (10 * 1000 * 1000))
              case res of
                Right resp | hresStatus resp == 200 ->
                  case decodeStrictJson (2 * 1024 * 1024) (hresBody resp) :: Either String [Value] of
                    Right arr ->
                      let dated        = mapMaybe (\v -> fmap (v,) (extractCommitTime v)) arr
                          malformed    = length dated /= length arr
                          inWindow     = filter (\(_, ts) -> ts >= lookbackStart && ts <= now) dated
                          (nextSeen, unique) = foldl' recordCommit (seenAcc, []) inWindow
                          nextChange   = foldl' max changeAcc (map (recentChange . fst) unique)
                          nextCount    = countAcc + toInteger (length unique)
                          nextDays     = Set.union daysAcc (Set.fromList (map (utctDay . snd) unique))
                          nextHasAny   = hasAny || not (null dated)
                          result
                            | null nextWarns = (Just nextCount, nextDays, ExactCommitCount)
                            | otherwise = partialResult nextHasAny nextCount nextDays
                          nextWarns    =
                            if malformed
                              then CollectionWarning url "malformed commit record(s) missing valid commit date" : warnsAcc
                              else warnsAcc
                      -- Even at the score cap, a later page can contain a
                      -- newer author date and a better public subject.
                      in if length arr < 100
                           then pure (CommitActivityResult result nextChange (reverse nextWarns) CommitPageCapNotReached)
                           else goPage (page + 1) nextHasAny nextCount nextDays nextSeen nextChange nextWarns
                    Left err -> pure (CommitActivityResult (partialResult hasAny countAcc daysAcc) changeAcc (reverse (CollectionWarning url (T.pack err) : warnsAcc)) CommitPageCapNotReached)
                Right resp | hresStatus resp == 409 && page == 1 -> pure (CommitActivityResult (Just 0, Set.empty, ExactCommitCount) changeAcc (reverse warnsAcc) CommitPageCapNotReached)
                Right resp -> pure (CommitActivityResult (partialResult hasAny countAcc daysAcc) changeAcc (reverse (CollectionWarning url ("HTTP " <> T.pack (show (hresStatus resp))) : warnsAcc)) CommitPageCapNotReached)
                Left err   -> pure (CommitActivityResult (partialResult hasAny countAcc daysAcc) changeAcc (reverse (CollectionWarning url (T.pack err) : warnsAcc)) CommitPageCapNotReached)

    -- Moving offset pages can repeat an already observed default-branch commit.
    -- Fixtures or degraded responses without an ID retain the date-only semantics;
    -- distinct commits with the same timestamp must not be collapsed.
    recordCommit (seen, unique) entry =
      case lookupPath ["sha"] (fst entry) of
        Just (String raw)
          | T.compareLength raw 40 == EQ && T.all isHexDigit raw ->
              let key = T.toLower raw
              in if Set.member key seen
                   then (seen, unique)
                   else (Set.insert key seen, entry : unique)
        _ -> (seen, entry : unique)

    recentChange val = do
      ts <- extractCommitTime val
      String message <- lookupPath ["commit", "message"] val
      let subject = T.unwords (T.words (T.takeWhile (/= '\n') message))
      if ts < lookbackStart || ts > now || T.null subject
          || containsForbiddenHost (polSite pol) subject
        then Nothing
        else Just (ts, T.take (pcMaxDescChars (polPortfolio pol)) subject)

    fetchHasReadme url = do
      res <- budgetedRequest ctx (mkGetRequest url hdrs (512 * 1024) (10 * 1000 * 1000))
      case res of
        Right resp | hresStatus resp == 200 -> pure (not (BS.null (hresBody resp)), [])
        Right resp | hresStatus resp == 404 -> pure (False, [])
        Right resp -> pure (False, [CollectionWarning url ("HTTP " <> T.pack (show (hresStatus resp)))])
        Left err   -> pure (False, [CollectionWarning url (T.pack err)])

    fetchStableRelease url = do
      res <- budgetedRequest ctx (mkGetRequest url hdrs (512 * 1024) (10 * 1000 * 1000))
      case res of
        Right resp | hresStatus resp == 200 ->
          case decodeStrictJson (512 * 1024) (hresBody resp) :: Either String GhRelease of
            Right rel ->
              if not (grlDraft rel) && not (grlPrerelease rel) && maybe True (<= now) (grlPublishedAt rel)
                then pure (Just rel, [])
                else pure (Nothing, [])
            Left err -> pure (Nothing, [CollectionWarning url (T.pack err)])
        Right resp | hresStatus resp == 404 -> pure (Nothing, [])
        Right resp -> pure (Nothing, [CollectionWarning url ("HTTP " <> T.pack (show (hresStatus resp)))])
        Left err   -> pure (Nothing, [CollectionWarning url (T.pack err)])

-- | Auto-discover package/plugin installs from JetBrains Marketplace (via
-- repository homepage URL) and crates.io (for public Rust repositories).
fetchPackageAdoption
  :: Policy
  -> BudgetCtx
  -> [DiscoveredProject]
  -> IO (Map.Map Integer PackageAdoption, [CollectionWarning])
fetchPackageAdoption pol ctx projects = go False projects Map.empty []
  where
    mpCfg = pcMarketplace (polPortfolio pol)
    crCfg = dcCratesIo (polDiscovery pol)

    mkJbKey mPid fallbackKey =
      case mPid of
        Just pid | pid > 0 -> "jb:id:" <> T.pack (show pid)
        _                  -> fallbackKey

    searchXmlIdFallback xmlId = do
      let term = urlEncodeSegment (lastDotSegment xmlId)
          url  = httpsScheme <> mpHost mpCfg <> "/api/searchPlugins?search=" <> term
          req  = mkGetRequest url [("Accept", "application/json")] (mpMaxBytes mpCfg) (10 * 1000 * 1000)
      res <- budgetedRequest ctx req
      case res of
        Right resp | hresStatus resp == 200 ->
          case decodeStrictJson (mpMaxBytes mpCfg) (hresBody resp) of
            Right (MpSearchResponse plugins) ->
              case [x | x <- plugins, mseXmlId x == Just xmlId] of
                (found:_) ->
                  case mseDownloads found of
                    Just dls ->
                      pure (Just (mkJbKey (mseId found) ("jb:xml:" <> T.toLower xmlId), max 0 dls), [])
                    Nothing ->
                      pure (Nothing, [CollectionWarning (mpHost mpCfg) "Marketplace search match missing downloads field"])
                [] -> pure (Nothing, [])
            Left err ->
              pure (Nothing, [CollectionWarning (mpHost mpCfg) (T.pack err)])
        Right resp ->
          pure (Nothing, [CollectionWarning (mpHost mpCfg) ("HTTP " <> T.pack (show (hresStatus resp)))])
        Left err ->
          pure (Nothing, [CollectionWarning (mpHost mpCfg) (T.pack err)])

    go _ [] acc warns = pure (acc, reverse warns)
    go cratesQueried (p:ps) acc warns = do
      remUs <- remainingMicros ctx
      if remUs <= 0
        then do
          writeIORef (bcHit ctx) True
          let w = CollectionWarning "adoption" "collection time budget exhausted during package adoption discovery"
          pure (acc, reverse (w : warns))
        else
          case ghrHomepage (dpRepo p) >>= extractJetBrainsLocator (mpHost mpCfg) of
            Just (JbPluginId mid) -> do
              let url = httpsScheme <> mpHost mpCfg <> "/api/plugins/" <> T.pack (show mid)
                  req = mkGetRequest url [("Accept", "application/json")] (mpMaxBytes mpCfg) (10 * 1000 * 1000)
              res <- budgetedRequest ctx req
              case res of
                Right resp | hresStatus resp == 200 ->
                  case decodeStrictJson (mpMaxBytes mpCfg) (hresBody resp) of
                    Right (MpPlugin mPid dls) ->
                      let key = mkJbKey mPid ("jb:id:" <> T.pack (show mid))
                      in go cratesQueried ps (Map.insert (dpId p) (PackageAdoption key (max 0 dls) "Marketplace" Nothing) acc) warns
                    Left err ->
                      go cratesQueried ps acc (CollectionWarning (mpHost mpCfg) (T.pack err) : warns)
                Right resp ->
                  go cratesQueried ps acc (CollectionWarning (mpHost mpCfg) ("HTTP " <> T.pack (show (hresStatus resp))) : warns)
                Left err ->
                  go cratesQueried ps acc (CollectionWarning (mpHost mpCfg) (T.pack err) : warns)

            Just (JbXmlId xmlId) -> do
              -- Prefer exact xmlId lookup before falling back to URL-encoded searchPlugins.
              let directUrl = httpsScheme <> mpHost mpCfg <> "/api/plugins/intellij/" <> urlEncodeSegment xmlId
                  directReq = mkGetRequest directUrl [("Accept", "application/json")] (mpMaxBytes mpCfg) (10 * 1000 * 1000)
                  runFallback mDirectWarn = do
                    (mFound, ws) <- searchXmlIdFallback xmlId
                    case mFound of
                      Just (key, dls) ->
                        go cratesQueried ps (Map.insert (dpId p) (PackageAdoption key dls "Marketplace" Nothing) acc) (ws <> warns)
                      Nothing ->
                        go cratesQueried ps acc (ws <> maybeToList mDirectWarn <> warns)
              dRes <- budgetedRequest ctx directReq
              case dRes of
                Right resp | hresStatus resp == 200 ->
                  case decodeStrictJson (mpMaxBytes mpCfg) (hresBody resp) of
                    Right (MpPlugin mPid dls) ->
                      let key = mkJbKey mPid ("jb:xml:" <> T.toLower xmlId)
                      in go cratesQueried ps (Map.insert (dpId p) (PackageAdoption key (max 0 dls) "Marketplace" Nothing) acc) warns
                    Left err ->
                      runFallback (Just (CollectionWarning (mpHost mpCfg) (T.pack err)))
                Right resp | hresStatus resp == 404 ->
                  runFallback Nothing
                Right resp ->
                  runFallback (Just (CollectionWarning (mpHost mpCfg) ("HTTP " <> T.pack (show (hresStatus resp)))))
                Left err ->
                  runFallback (Just (CollectionWarning (mpHost mpCfg) (T.pack err)))

            Nothing
              | T.toLower (dpLanguage p) == "rust" -> do
                  -- Respect crates.io crawler policy (<= 1 request/sec) across consecutive Rust repos,
                  -- stopping immediately without sleeping if the pacing delay would exhaust the budget.
                  canProceed <-
                    if cratesQueried
                      then budgetedDelay ctx 1000000
                      else pure True
                  if not canProceed
                    then do
                      let w = CollectionWarning (crHost crCfg) "collection time budget exhausted before crates.io pacing delay"
                      pure (acc, reverse (w : warns))
                    else do
                      let url = httpsScheme <> crHost crCfg <> "/api/v1/crates/" <> urlEncodeSegment (T.toLower (dpName p))
                          req = mkGetRequest url [("Accept", "application/json")] (crMaxBytes crCfg) (10 * 1000 * 1000)
                      res <- budgetedRequest ctx req
                      case res of
                        Right resp | hresStatus resp == 200 ->
                          case decodeStrictJson (crMaxBytes crCfg) (hresBody resp) of
                            Right (CrateResponse ci) ->
                              let repoMatches =
                                    case ciRepository ci >>= parseOwnerRepoName (polOwner pol) of
                                      Just rName -> rName == T.toLower (dpName p)
                                      Nothing    -> False
                              in if repoMatches
                                   then do
                                     let rawDls = max 0 (ciDownloads ci)
                                         dlUrl  = url <> "/downloads"
                                         dlReq  = mkGetRequest dlUrl [("Accept", "application/json")] (crMaxBytes crCfg) (10 * 1000 * 1000)
                                     pacingOk <- budgetedDelay ctx 1000000
                                     (adjDls, extraWarns) <-
                                       if not pacingOk
                                         then pure (rawDls, [CollectionWarning (crHost crCfg) "skipped crates.io daily downloads MAD adjustment due to budget"])
                                         else do
                                               dlRes <- budgetedRequest ctx dlReq
                                               case dlRes of
                                                 Right dlResp | hresStatus dlResp == 200 ->
                                                   case decodeStrictJson (crMaxBytes crCfg) (hresBody dlResp) of
                                                     Right series@(CrateDownloadsSeries entries _) ->
                                                       let dayTotals = aggregateCrateDownloadsWith entries (cdsExtraEntries series)
                                                           delta     = computeCrateMadSpikeDelta dayTotals
                                                           adj       = max 0 (rawDls - delta)
                                                           adjWarns  = [CollectionWarning (crHost crCfg) ("adjusted " <> T.toLower (dpName p) <> " downloads by -" <> T.pack (show delta) <> " (MAD spike excess)") | delta > 0]
                                                       in pure (adj, adjWarns)
                                                     Left err ->
                                                       pure (rawDls, [CollectionWarning (crHost crCfg) ("crates.io daily downloads decode fallback: " <> T.pack err)])
                                                 Right dlResp ->
                                                   pure (rawDls, [CollectionWarning (crHost crCfg) ("crates.io daily downloads HTTP " <> T.pack (show (hresStatus dlResp)) <> " fallback")])
                                                 Left err ->
                                                   pure (rawDls, [CollectionWarning (crHost crCfg) ("crates.io daily downloads request fallback: " <> T.pack err)])
                                     go True ps (Map.insert (dpId p) (PackageAdoption ("crate:" <> T.toLower (dpName p)) adjDls (crHost crCfg) (ciMaxStableVersion ci)) acc) (extraWarns <> warns)
                                   else go True ps acc warns
                            Left err ->
                              go True ps acc (CollectionWarning (crHost crCfg) (T.pack err) : warns)
                        Right resp | hresStatus resp == 404 ->
                          go True ps acc warns
                        Right resp ->
                          go True ps acc (CollectionWarning (crHost crCfg) ("HTTP " <> T.pack (show (hresStatus resp))) : warns)
                        Left err ->
                          go True ps acc (CollectionWarning (crHost crCfg) (T.pack err) : warns)
              | otherwise -> go cratesQueried ps acc warns

lastDotSegment :: Text -> Text
lastDotSegment txt =
  case reverse (T.splitOn "." txt) of
    (x:_) | not (T.null x) -> x
    _                      -> txt

data RankedPubCandidate = RankedPubCandidate
  { rpcSourceRank :: !Integer
  , rpcScore      :: !Integer
  , rpcBilingual  :: !Bool
  , rpcCard       :: !PublicationCard
  }

fetchPublications
  :: Policy
  -> UTCTime
  -> BudgetCtx
  -> IO ([PublicationCard], [CollectionWarning])
fetchPublications pol now ctx = do
  let pubCfg = polPublications pol
  results <- mapConcurrentlyBounded 3 (fetchSource pubCfg) (zip [1..] (pubSources pubCfg))
  let allCards = concatMap fst results
      warns    = concatMap snd results
      indexed  = zip [1..] allCards
      items    =
        [ SelectItem idx (rpcScore rc) (rpcSourceRank rc) (stableKey (canonicalSlugKey (rpcBilingual rc) (pubUrl (rpcCard rc))))
        | (idx, rc) <- indexed
        ]
      chosen   = selectTopDistinct (toInteger (pubMaxItems pubCfg)) items
      byIdx    = Map.fromList [(idx, rpcCard rc) | (idx, rc) <- indexed]
      picked   = [c | si <- chosen, Just c <- [Map.lookup (siId si) byIdx]]
  pure (picked, warns)
  where
    fetchSource pubCfg (sRank, src) = do
      let url = httpsScheme <> psHost src <> psPath src
          req = mkGetRequest url [] (pubMaxFeedBytes pubCfg) (pubMaxOriginSeconds pubCfg * 1000 * 1000)
      res <- budgetedRequest ctx req
      case res of
        Left err ->
          pure ([], [CollectionWarning (psHost src) (T.pack err)])
        Right resp | hresStatus resp /= 200 ->
          pure ([], [CollectionWarning (psHost src) ("HTTP " <> T.pack (show (hresStatus resp)))])
        Right resp ->
          case parseFeedEntriesFrom url (pubMaxFeedBytes pubCfg) (pubMaxItemsPerFeed pubCfg) (hresBody resp) of
            Left err ->
              pure ([], [CollectionWarning (psHost src) (T.pack err)])
            Right entries ->
              let sp = polSite pol
                  allowedLangs = map T.toLower (psAllowedLanguages src)
                  filtered = filter (\e -> isEligibleFeedEntry (psHost src) e && not (containsForbiddenHost sp (feTitle e)) && not (containsForbiddenHost sp (feLink e))) entries
                  isBilingual = psPairLocaleSuffixes src
                  langAllowed = filter (\e -> detectEntryLanguage e `elem` allowedLangs) filtered
                  asOf = mapMaybe observedEntry langAllowed
                  deduped = deduplicateBilingualEntries isBilingual asOf
                  ranked  =
                    sortBy
                      (comparing (Down . feedTimestampRank . fePublishedAt) <> comparing feLink)
                      deduped
                  cards =
                    [ RankedPubCandidate
                        { rpcSourceRank = sRank
                        , rpcScore      = feedTimestampRank (fePublishedAt e) * 10000 + max 0 (10000 - rankPos)
                        , rpcBilingual  = isBilingual
                        , rpcCard       =
                            PublicationCard
                              { pubSource      = psName src
                              , pubHost        = psHost src
                              , pubTitle       = T.take (pubMaxTitleChars pubCfg) (T.strip (feTitle e))
                              , pubUrl         = feLink e
                              , pubPublishedAt = fePublishedAt e
                              , pubLanguage    = detectEntryLanguage e
                              }
                        }
                    | (rankPos, e) <- zip [0..] ranked
                    ]
              in pure (cards, [])

    -- An unknown date can still describe a valid article; do not display the
    -- unparseable input or let a future entry displace an observed article.
    observedEntry e = case parseFeedTimestamp (fePublishedAt e) of
      Just ts | ts > now -> Nothing
      Nothing -> Just (e { fePublishedAt = "" })
      _       -> Just e

-- | Deduplicate publication entries while preserving URL path case; collapses
-- @-en@ / @-ko@ locale pairs (preferring English) only on opted-in sources.
deduplicateBilingualEntries :: Bool -> [FeedEntry] -> [FeedEntry]
deduplicateBilingualEntries isBilingual entries =
  Map.elems (L.foldl' insertPreferred Map.empty entries)
  where
    insertPreferred acc e =
      Map.insertWith prefer (canonicalSlugKey isBilingual (feLink e)) e acc
    prefer incoming previous
      | priority incoming > priority previous = incoming
      | otherwise = previous
    priority e = (isBilingual && detectEntryLanguage e == "en", parseFeedTimestamp (fePublishedAt e))

canonicalSlugKey :: Bool -> Text -> Text
canonicalSlugKey isBilingual url =
  case parseStrictHttpsUri (T.strip url) of
    Right u ->
      let authority = httpsAuthorityKey u
          pathRaw  = uriPathText u
          qRaw     = uriQueryText u
          normPath =
            if isBilingual
              then stripLangSuffix (T.dropWhileEnd (== '/') pathRaw)
              else pathRaw
      in authority <> normPath <> qRaw
    Left _ ->
      let trimmed = T.strip url
      in if isBilingual then stripLangSuffix (T.dropWhileEnd (== '/') trimmed) else trimmed

stripLangSuffix :: Text -> Text
stripLangSuffix t =
  let low = T.toLower t
  in if "-en" `T.isSuffixOf` low || "-ko" `T.isSuffixOf` low
       then T.dropEnd 3 t
       else t

detectEntryLanguage :: FeedEntry -> Text
detectEntryLanguage e =
  let lowPath =
        case parseStrictHttpsUri (T.strip (feLink e)) of
          Right u -> T.dropWhileEnd (== '/') (T.toLower (uriPathText u))
          Left _  -> T.dropWhileEnd (== '/') (T.toLower (T.strip (feLink e)))
  in if "-en" `T.isSuffixOf` lowPath
       then "en"
       else if "-ko" `T.isSuffixOf` lowPath || T.any isHangul (feTitle e)
         then "ko"
         else "en"

isHangul :: Char -> Bool
isHangul c = c >= '\xAC00' && c <= '\xD7A3'

feedTimestampRank :: Text -> Integer
feedTimestampRank = maybe 0 (max 0 . floor . utcTimeToPOSIXSeconds) . parseFeedTimestamp

parseFeedTimestamp :: Text -> Maybe UTCTime
parseFeedTimestamp raw =
  let s = T.unpack (T.strip raw)
      formats =
        [ "%a, %d %b %Y %H:%M:%S %Z"
        , "%a, %d %b %Y %H:%M:%S %z"
        , "%d %b %Y %H:%M:%S %Z"
        , "%d %b %Y %H:%M:%S %z"
        , "%a, %d %b %Y %H:%M %Z"
        , "%a, %d %b %Y %H:%M %z"
        , "%d %b %Y %H:%M %Z"
        , "%d %b %Y %H:%M %z"
        , "%Y-%m-%dT%H:%M:%S%QZ"
        , "%Y-%m-%dT%H:%M:%S%Q%z"
        , "%Y-%m-%d"
        ]
      parsed = catMaybes [parseTimeM True defaultTimeLocale fmt s :: Maybe UTCTime | fmt <- formats]
  in listToMaybe parsed

-- | Collect real upstream public issues & PRs authored by @owner@ outside @owner@'s
-- own repositories, score each body with 'scoreImpactBody', and select bounded
-- disjoint outcomes/reports via LiquidHaskell-verified 'selectImpact'.
fetchImpactItems
  :: Policy
  -> UTCTime
  -> BudgetCtx
  -> Maybe BS.ByteString
  -> IO ([ImpactCard], Integer, [CollectionWarning])
fetchImpactItems pol now ctx mToken = do
  (items, total, warns) <- searchPage 1 Nothing Map.empty []
  let ic         = polImpact pol
      candidates = mapMaybe (toImpactCandidate (polSite pol) ic now) (Map.elems items)
      proofItems = map fst candidates
      metaByUrl  = Map.fromList [(icUrlKey item, cardMeta) | (item, cardMeta) <- candidates]
      sel        = selectImpact (toProofImpactPolicy ic) proofItems
      toCard lbl item = fmap (\mk -> mk lbl (icScore item)) (Map.lookup (icUrlKey item) metaByUrl)
      cards = mapMaybe (toCard "Outcome") (isOutcomes sel) <> mapMaybe (toCard "Report") (isReports sel)
  pure (cards, fromMaybe 0 total, warns)
  where
    owner    = polOwner pol
    origin   = "github.com/search/issues"
    maxPages = 5 :: Int
    pageSize = 100
    maxBytes = 2 * 1024 * 1024
    warning  = CollectionWarning origin

    finish rows total warns = pure (rows, total, reverse warns)

    searchPage page firstTotal rows warns = do
      let url = httpsScheme <> "api.github.com/search/issues?q=author:" <> owner
                  <> "+is:public+-user:" <> owner
                  <> "&sort=updated&order=desc&per_page=100&page=" <> T.pack (show page)
          req = mkGetRequest url (ghHeaders mToken) maxBytes (15 * 1000 * 1000)
      res <- budgetedRequest ctx req
      case res of
        Left err -> finish rows firstTotal (warning (T.pack err) : warns)
        Right resp | hresStatus resp /= 200 ->
          finish rows firstTotal (warning ("HTTP " <> T.pack (show (hresStatus resp))) : warns)
        Right resp ->
          case decodeStrictJson maxBytes (hresBody resp) of
            Left err -> finish rows firstTotal (warning (T.pack err) : warns)
            Right payload
              | gsrTotalCount payload < 0 || length (gsrItems payload) > pageSize ->
                  finish rows firstTotal (warning "GitHub Search API returned invalid page counts" : warns)
            Right payload -> do
              let reported = gsrTotalCount payload
                  total = fromMaybe reported firstTotal
                  pageItems = gsrItems payload
                  merged = Map.union rows (Map.fromList [(gsiHtmlUrl x, x) | x <- pageItems])
                  count = toInteger (Map.size merged)
                  countUnreconciled = count /= total
                  hasNext = any advertisesNext (hresHeaders resp)
                  -- Use only Link's relation as a hint, never its target URL.
                  more = hasNext || (length pageItems >= pageSize && count < total)
                  pageWarns =
                    [warning "GitHub Search API returned incomplete_results=true" | gsrIncompleteResults payload]
                      <> [warning "GitHub Search total_count changed during pagination" | reported /= total]
                      <> warns
                  doneWarns =
                    [warning ("Impact pagination reached " <> T.pack (show maxPages) <> "-page cap") | more]
                      <> [warning ("Impact search returned " <> T.pack (show count)
                        <> " unique items for a reported total of " <> T.pack (show total)) | countUnreconciled]
                      <> pageWarns
              if more && page < maxPages
                then searchPage (page + 1) (Just total) merged pageWarns
                else finish merged (Just total) doneWarns

    advertisesNext (name, value) =
      BSC.map toLower name == "link"
        && ("rel=\"next\"" `BS.isInfixOf` value || "rel=next" `BS.isInfixOf` value)

toImpactCandidate :: SitePolicy -> ImpactConfig -> UTCTime -> GhSearchItem -> Maybe (ImpactItem, Text -> Integer -> ImpactCard)
toImpactCandidate sp ic now item
  | gsiDraft item == Just True = Nothing
  | not ((httpsScheme <> "github.com/") `T.isPrefixOf` gsiHtmlUrl item) = Nothing
  | otherwise =
      let body       = fromMaybe "" (gsiBody item)
          isPr       = isJust (gsiPullRequest item)
          prMerged   = isJust (gsiPullRequest item >>= gpmMergedAt)
          stateLow   = T.toLower (gsiState item)
          reasonLow  = fmap T.toLower (gsiStateReason item)
          reason     = if prMerged
                         then ReasonCompleted
                         else case (stateLow, reasonLow) of
                                ("closed", Just "completed") -> ReasonCompleted
                                ("closed", _)                -> ReasonNotPlanned
                                _                            -> ReasonOpen
          explicitCompletedIssue = not isPr && stateLow == "closed" && reasonLow == Just "completed"
          (sc, sigs) = scoreImpactBody ic body
          recentCutoff = addUTCTime (negate (fromIntegral (impRecentFixDays ic) * 86400)) now
          fixDate
            | prMerged               = gsiPullRequest item >>= gpmMergedAt
            | explicitCompletedIssue = gsiClosedAt item
            | otherwise              = Nothing
          isRecentFix  = maybe False (\ts -> ts >= recentCutoff && ts <= now) fixDate
          -- Require recent verified merged PR or explicitly completed high-signal issue for Outcome.
          kind       = if isRecentFix && (prMerged || (explicitCompletedIssue && sc >= impMinScore ic))
                         then KindOutcome
                         else KindReport
          meetsLen   = T.compareLength (T.strip body) (impMinBodyChars ic) /= LT || (kind == KindOutcome && prMerged)
          repoSlug   = fromMaybe (gsiRepoUrl item) (T.stripPrefix "https://api.github.com/repos/" (gsiRepoUrl item))
          rKey       = stableKey (T.toLower repoSlug)
          uKey       = stableKey (gsiHtmlUrl item)
          eventTime  = fromMaybe (gsiUpdatedAt item) (case fixDate of
                                                        Just ts -> Just ts
                                                        Nothing -> gsiCreatedAt item)
          tRank      = floor (utcTimeToPOSIXSeconds eventTime)
          dateTxt    = T.pack (formatTime defaultTimeLocale "%Y-%m-%d" eventTime)
          titleTxt   = T.take (impMaxTitleChars ic) (T.strip (gsiTitle item))
          leaksHost  = containsForbiddenHost sp titleTxt || containsForbiddenHost sp repoSlug || containsForbiddenHost sp (gsiHtmlUrl item)
      in if not meetsLen || T.null titleTxt || leaksHost
            || maybe False (> now) (gsiCreatedAt item) || eventTime > now
            || (isPr && stateLow == "closed" && not prMerged)
           then Nothing
           else
             let proofItem = ImpactItem kind reason rKey uKey (max 0 sc) tRank
                 mkCard lbl finalScore = ImpactCard
                   { impKindLabel = lbl
                   , impRepo      = repoSlug
                   , impTitle     = titleTxt
                   , impUrl       = gsiHtmlUrl item
                   , impDate      = dateTxt
                   , impScore     = finalScore
                   , impSignals   = sigs
                   }
             in Just (proofItem, mkCard)

-- | Deterministic non-negative 63-bit key from pure-Haskell SHA-256.
stableKey :: Text -> Integer
stableKey txt =
  let digest = sha256 (TE.encodeUtf8 txt)
  in BS.foldl' (\acc b -> acc * 256 + toInteger b) 0 (BS.take 7 digest)
