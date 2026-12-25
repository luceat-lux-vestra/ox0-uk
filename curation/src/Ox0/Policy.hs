{-# LANGUAGE OverloadedStrings #-}
-- | Single Source of Truth for @config/curation.json@.
-- Every field is validated once at startup with closed-key checks and bridged
-- cleanly into the LiquidHaskell-verified @Ox0.Proof.*@ policy types.
--
-- Project catalogs are NEVER hardcoded in policy; they are discovered dynamically
-- from Engineering Portfolio Project #2 (with public owner-repo fallback).
module Ox0.Policy
  ( Policy (..)
  , SitePolicy (..)
  , CratesConfig (..)
  , DiscoveryConfig (..)
  , FocusConfig (..)
  , PortfolioConfig (..)
  , MarketplaceConfig (..)
  , PublicationsConfig (..)
  , PublicationSource (..)
  , publicationHosts
  , ImpactConfig (..)
  , RuntimeLimits (..)
  , EventKind (..)
  , loadPolicy
  , decodePolicyBytes
  , toProofFeaturedPolicy
  , toProofImpactPolicy
  ) where

import Control.Exception (IOException, try)
import Control.Monad (unless, when)
import Data.Aeson (FromJSON (..), withObject, (.:))
import qualified Data.ByteString as BS
import Data.Char (isAsciiUpper, isDigit)
import Data.Containers.ListUtils (nubOrd)
import qualified Data.Map.Strict as Map
import Data.Text (Text)
import qualified Data.Text as T
import Ox0.Codec.StrictJson
import Ox0.Crypto.Sha256 (sha256Hex)
import Ox0.Net.Uri (validateCanonicalUrl, validateHostOnly)
import Ox0.Proof.Featured (FeaturedPolicy (..))
import Ox0.Proof.Impact (ImpactPolicy (..))
import Ox0.Text.Matcher (ImpactSignalKey (..))

data EventKind = EventMerged | EventProof | EventRelease
  deriving (Eq, Ord, Show)


data SitePolicy = SitePolicy
  { siteCanonicalUrl      :: !Text
  , siteGoogleAnalyticsId :: !Text
  , siteForbiddenHosts    :: ![Text]
  , siteRequiredLinks     :: ![Text]
  } deriving (Eq, Show)

-- | Strict GA4 measurement ID: @G-@ followed by 6-20 uppercase alphanumerics.
-- Anything else (legacy @UA-@ IDs, lowercase, embedded markup) is rejected at
-- policy load so the ID can be substituted into HTML without escaping risk.
validateGoogleAnalyticsId :: Text -> Either String Text
validateGoogleAnalyticsId raw =
  case T.stripPrefix "G-" raw of
    Just suffix
      | len >= 6 && len <= 20 && T.all (\c -> isAsciiUpper c || isDigit c) suffix ->
          Right raw
      -- T.take bounds the unpacked prefix; a longer suffix yields 21 and
      -- is rejected. Avoids Text.length (STAN-0208).
      where len = length (T.unpack (T.take 21 suffix))
    _ -> Left "google_analytics_id must be a GA4 measurement ID (G- followed by 6-20 uppercase alphanumerics)"

instance FromJSON SitePolicy where
  parseJSON = withObject "SitePolicy" $ \o -> do
    checkClosedKeys ["canonical_url", "google_analytics_id", "forbidden_hosts", "required_links"] o
    canonRaw <- o .: "canonical_url"
    canon <- case validateCanonicalUrl canonRaw of
      Right u  -> pure u
      Left err -> fail err
    gaId <- o .: "google_analytics_id" >>= either fail pure . validateGoogleAnalyticsId
    forbLower <- o .: "forbidden_hosts" >>= mapM (either fail pure . validateHostOnly)
    reqs  <- o .: "required_links" >>= mapM requireNonEmptyText
    when (null forbLower) $ fail "forbidden_hosts must not be empty"
    unless (all (\l -> not (any (`T.isInfixOf` T.toLower l) forbLower)) reqs) $
      fail "required_links cannot reference any forbidden host"
    pure (SitePolicy canon gaId forbLower reqs)

data CratesConfig = CratesConfig
  { crHost     :: !Text
  , crMaxBytes :: !Int
  } deriving (Eq, Show)

instance FromJSON CratesConfig where
  parseJSON = withObject "CratesConfig" $ \o -> do
    checkClosedKeys ["host", "max_bytes"] o
    hostRaw <- o .: "host" >>= requireNonEmptyText
    host <- either fail pure (validateHostOnly hostRaw)
    maxB <- o .: "max_bytes" >>= requireExactInt 1024 10485760
    pure (CratesConfig host maxB)

data DiscoveryConfig = DiscoveryConfig
  { dcPortfolioProjectNumber :: !Integer
  , dcExcludeRepos           :: ![Text]
  , dcExcludeSuffixes        :: ![Text]
  , dcSupportRepoSuffix      :: !Text
  , dcCratesIo               :: !CratesConfig
  } deriving (Eq, Show)

instance FromJSON DiscoveryConfig where
  parseJSON = withObject "DiscoveryConfig" $ \o -> do
    checkClosedKeys
      [ "portfolio_project_number"
      , "exclude_repos"
      , "exclude_suffixes"
      , "support_repo_suffix"
      , "crates_io"
      ]
      o
    pnum  <- o .: "portfolio_project_number" >>= requireExactInteger 1 10000
    exRep <- o .: "exclude_repos"            >>= mapM requireNonEmptyText
    exSuf <- o .: "exclude_suffixes"         >>= mapM requireNonEmptyText
    supSf <- o .: "support_repo_suffix"      >>= requireNonEmptyText
    crCfg <- o .: "crates_io"
    pure
      (DiscoveryConfig
        pnum
        (map T.toLower exRep)
        (map T.toLower exSuf)
        (T.toLower supSf)
        crCfg)

data FocusConfig = FocusConfig
  { fcSlots             :: !Integer
  , fcLookbackDays      :: !Integer
  , fcHalfLifeDays      :: !Integer
  , fcMinimumCompleted  :: !Integer
  , fcDailyCapMp        :: !Integer
  , fcActiveDayWeightMp :: !Integer
  , fcSwitchMarginBps   :: !Integer
  , fcConfirmDays       :: !Integer
  , fcWeightsMp         :: !(Map.Map EventKind Integer)
  } deriving (Eq, Show)

instance FromJSON FocusConfig where
  parseJSON = withObject "FocusConfig" $ \o -> do
    checkClosedKeys
      [ "slots", "lookback_days", "half_life_days"
      , "minimum_completed", "daily_cap_mp", "active_day_weight_mp"
      , "switch_margin_bps", "confirm_days", "weights_mp"
      ]
      o
    slots   <- o .: "slots"                >>= requireExactInteger 1 6
    lb      <- o .: "lookback_days"        >>= requireExactInteger 7 365
    hl      <- o .: "half_life_days"       >>= requireExactInteger 1 180
    minC    <- o .: "minimum_completed"    >>= requireExactInteger 1 100
    dcap    <- o .: "daily_cap_mp"         >>= requireExactInteger 100 100000
    adw     <- o .: "active_day_weight_mp" >>= requireExactInteger 0 50000
    margin  <- o .: "switch_margin_bps"    >>= requireExactInteger 0 10000
    confirm <- o .: "confirm_days"         >>= requireExactInteger 1 30
    wVal    <- o .: "weights_mp"
    weights <- withObject "weights_mp" (\wo -> do
      checkClosedKeys ["merged", "proof", "release"] wo
      wm <- wo .: "merged"  >>= requireExactInteger 0 50000
      wp <- wo .: "proof"   >>= requireExactInteger 0 50000
      wr <- wo .: "release" >>= requireExactInteger 0 50000
      pure $ Map.fromList
        [ (EventMerged, wm)
        , (EventProof, wp)
        , (EventRelease, wr)
        ]) wVal
    pure (FocusConfig slots lb hl minC dcap adw margin confirm weights)

data MarketplaceConfig = MarketplaceConfig
  { mpHost               :: !Text
  , mpMaxBytes           :: !Int
  , mpDownloadThresholds :: ![Integer]
  } deriving (Eq, Show)

instance FromJSON MarketplaceConfig where
  parseJSON = withObject "MarketplaceConfig" $ \o -> do
    checkClosedKeys ["host", "max_bytes", "download_thresholds"] o
    hostRaw <- o .: "host" >>= requireNonEmptyText
    host <- either fail pure (validateHostOnly hostRaw)
    maxB <- o .: "max_bytes"           >>= requireExactInt 1024 10485760
    ts   <- o .: "download_thresholds" >>= requireStrictlyAscending
    pure (MarketplaceConfig host maxB ts)

data PortfolioConfig = PortfolioConfig
  { pcSlots          :: !Integer
  , pcMinScore       :: !Integer
  , pcMaxNameChars   :: !Int
  , pcMaxDescChars   :: !Int
  , pcDocumentedPts  :: !Integer
  , pcStablePts      :: !Integer
  , pcAdoptionPts    :: !Integer
  , pcStarThresholds :: ![Integer]
  , pcMaxBand        :: !Integer
  , pcMarketplace    :: !MarketplaceConfig
  } deriving (Eq, Show)

instance FromJSON PortfolioConfig where
  parseJSON = withObject "PortfolioConfig" $ \o -> do
    checkClosedKeys
      [ "slots", "min_score", "max_name_chars", "max_description_chars"
      , "weights", "star_thresholds", "max_adoption_band", "marketplace"
      ]
      o
    slots   <- o .: "slots"                 >>= requireExactInteger 1 12
    minS    <- o .: "min_score"             >>= requireExactInteger 0 100
    maxN    <- o .: "max_name_chars"        >>= requireExactInt 16 240
    maxD    <- o .: "max_description_chars" >>= requireExactInt 40 400
    wVal    <- o .: "weights"
    (dPts, sPts, aPts) <- withObject "portfolio.weights" (\wo -> do
      checkClosedKeys ["documented", "stable_release", "adoption"] wo
      d <- wo .: "documented"     >>= requireExactInteger 0 20
      s <- wo .: "stable_release" >>= requireExactInteger 0 20
      a <- wo .: "adoption"       >>= requireExactInteger 0 20
      pure (d, s, a)) wVal
    stars   <- o .: "star_thresholds"   >>= requireStrictlyAscending
    maxBand <- o .: "max_adoption_band" >>= requireExactInteger 1 10
    mp      <- o .: "marketplace"
    pure (PortfolioConfig slots minS maxN maxD dPts sPts aPts stars maxBand mp)

data PublicationSource = PublicationSource
  { psName                :: !Text
  , psHost                :: !Text
  , psPath                :: !Text
  , psAllowedLanguages    :: ![Text]
  , psPairLocaleSuffixes   :: !Bool
  } deriving (Eq, Show)

instance FromJSON PublicationSource where
  parseJSON = withObject "PublicationSource" $ \o -> do
    checkClosedKeys ["name", "host", "path", "allowed_languages", "pair_locale_suffixes"] o
    name    <- o .: "name" >>= requireNonEmptyText
    hostRaw <- o .: "host" >>= requireNonEmptyText
    host    <- either fail pure (validateHostOnly hostRaw)
    path    <- o .: "path" >>= requireNonEmptyText
    unless ("/" `T.isPrefixOf` path) $ fail "publication source path must start with /"
    langs <- o .: "allowed_languages" >>= mapM requireNonEmptyText
    when (null langs) $ fail "allowed_languages must not be empty"
    pairLocaleSuffixes <- o .: "pair_locale_suffixes"
    pure (PublicationSource name host path langs pairLocaleSuffixes)

data PublicationsConfig = PublicationsConfig
  { pubMaxItems         :: !Int
  , pubMaxFeedBytes     :: !Int
  , pubMaxItemsPerFeed  :: !Int
  , pubMaxOriginSeconds :: !Int
  , pubMaxTitleChars    :: !Int
  , pubMaxSitemapUrls   :: !Int
  , pubSources          :: ![PublicationSource]
  } deriving (Eq, Show)

-- | Count publishing sites, not individual feeds configured for those sites.
publicationHosts :: PublicationsConfig -> [Text]
publicationHosts = nubOrd . map psHost . pubSources

instance FromJSON PublicationsConfig where
  parseJSON = withObject "PublicationsConfig" $ \o -> do
    checkClosedKeys
      [ "max_items", "max_feed_bytes", "max_items_per_feed"
      , "max_origin_seconds", "max_title_chars", "max_sitemap_urls", "sources"
      ]
      o
    mi   <- o .: "max_items"          >>= requireExactInt 1 12
    mfb  <- o .: "max_feed_bytes"     >>= requireExactInt 4096 16777216
    mipf <- o .: "max_items_per_feed" >>= requireExactInt 1 500
    mos  <- o .: "max_origin_seconds" >>= requireExactInt 5 300
    mtc  <- o .: "max_title_chars"    >>= requireExactInt 32 400
    msu  <- o .: "max_sitemap_urls"   >>= requireExactInt 1 50000
    srcs <- o .: "sources"
    when (null srcs) $ fail "publications.sources must not be empty"
    pure (PublicationsConfig mi mfb mipf mos mtc msu srcs)

data ImpactConfig = ImpactConfig
  { impReportSlots       :: !Integer
  , impOutcomeSlots      :: !Integer
  , impRecentFixDays     :: !Int
  , impMinBodyChars      :: !Int
  , impMinScore          :: !Integer
  , impMaxTitleChars     :: !Int
  , impExcludeNotPlanned :: !Bool
  , impSignalPoints      :: !(Map.Map ImpactSignalKey Integer)
  } deriving (Eq, Show)

instance FromJSON ImpactConfig where
  parseJSON = withObject "ImpactConfig" $ \o -> do
    checkClosedKeys
      [ "report_slots", "outcome_slots", "recent_fix_days", "min_body_chars"
      , "min_score", "max_title_chars", "exclude_not_planned_reports", "signal_points"
      ]
      o
    rs   <- o .: "report_slots"    >>= requireExactInteger 0 10
    os   <- o .: "outcome_slots"   >>= requireExactInteger 0 10
    rfd  <- o .: "recent_fix_days" >>= requireExactInt 7 730
    mbc  <- o .: "min_body_chars"  >>= requireExactInt 50 5000
    ms   <- o .: "min_score"       >>= requireExactInteger 0 50
    mtc  <- o .: "max_title_chars" >>= requireExactInt 32 400
    excl <- o .: "exclude_not_planned_reports"
    sVal <- o .: "signal_points"
    sigs <- withObject "impact.signal_points" (\so -> do
      checkClosedKeys
        [ "reproduction", "expected_actual", "technical_analysis"
        , "environment", "empirical", "code_block", "measurement"
        ]
        so
      s1 <- so .: "reproduction"       >>= requireExactInteger 0 10
      s2 <- so .: "expected_actual"    >>= requireExactInteger 0 10
      s3 <- so .: "technical_analysis" >>= requireExactInteger 0 10
      s4 <- so .: "environment"        >>= requireExactInteger 0 10
      s5 <- so .: "empirical"          >>= requireExactInteger 0 10
      s6 <- so .: "code_block"         >>= requireExactInteger 0 10
      s7 <- so .: "measurement"        >>= requireExactInteger 0 10
      pure $ Map.fromList
        [ (SigReproduction, s1)
        , (SigExpectedActual, s2)
        , (SigTechnicalAnalysis, s3)
        , (SigEnvironment, s4)
        , (SigEmpirical, s5)
        , (SigCodeBlock, s6)
        , (SigMeasurement, s7)
        ]) sVal
    pure (ImpactConfig rs os rfd mbc ms mtc excl sigs)

data RuntimeLimits = RuntimeLimits
  { rtStateMaxAgeDays   :: !Int
  , rtRetainMaxAgeHrs   :: !Integer
  , rtRetainDeadlineSec :: !Integer
  , rtMaxLiveFileBytes  :: !Int
  , rtMaxStateBytes     :: !Int
  } deriving (Eq, Show)

instance FromJSON RuntimeLimits where
  parseJSON = withObject "RuntimeLimits" $ \o -> do
    checkClosedKeys
      [ "state_max_age_days", "retain_max_age_hours"
      , "retain_deadline_seconds", "max_live_file_bytes", "max_state_bytes"
      ]
      o
    smad <- o .: "state_max_age_days"      >>= requireExactInt 1 30
    rmah <- o .: "retain_max_age_hours"    >>= requireExactInteger 1 168
    rdls <- o .: "retain_deadline_seconds" >>= requireExactInteger 30 3600
    mlfb <- o .: "max_live_file_bytes"     >>= requireExactInt 4096 16777216
    msb  <- o .: "max_state_bytes"         >>= requireExactInt 1024 4194304
    pure (RuntimeLimits smad rmah rdls mlfb msb)

data Policy = Policy
  { polOwner        :: !Text
  , polSite         :: !SitePolicy
  , polDiscovery    :: !DiscoveryConfig
  , polFocus        :: !FocusConfig
  , polPortfolio    :: !PortfolioConfig
  , polPublications :: !PublicationsConfig
  , polImpact       :: !ImpactConfig
  , polRuntime      :: !RuntimeLimits
  } deriving (Eq, Show)

instance FromJSON Policy where
  parseJSON = withObject "Policy" $ \o -> do
    checkClosedKeys
      ["owner", "site", "discovery", "focus", "portfolio", "publications", "impact", "runtime"]
      o
    owner <- o .: "owner" >>= requireNonEmptyText
    site  <- o .: "site"
    disc  <- o .: "discovery"
    focus <- o .: "focus"
    port  <- o .: "portfolio"
    pubs  <- o .: "publications"
    imp   <- o .: "impact"
    rt    <- o .: "runtime"
    pure (Policy owner site disc focus port pubs imp rt)

decodePolicyBytes :: BS.ByteString -> Either String (Text, Policy)
decodePolicyBytes raw = do
  pol <- decodeStrictJson (256 * 1024) raw
  let digest = sha256Hex raw
  pure (digest, pol)

loadPolicy :: FilePath -> IO (Either String (Text, Policy))
loadPolicy fp = do
  res <- try (BS.readFile fp) :: IO (Either IOException BS.ByteString)
  case res of
    Left ex   -> pure (Left ("cannot read policy file " <> fp <> ": " <> show ex))
    Right raw -> pure (decodePolicyBytes raw)

toProofFeaturedPolicy :: PortfolioConfig -> FeaturedPolicy
toProofFeaturedPolicy pc =
  FeaturedPolicy
    { fpSlots          = pcSlots pc
    , fpMinScore       = pcMinScore pc
    , fpDocumentedPts  = pcDocumentedPts pc
    , fpStablePts      = pcStablePts pc
    , fpAdoptionPts    = pcAdoptionPts pc
    , fpMaxBand        = pcMaxBand pc
    , fpStarThresholds = pcStarThresholds pc
    , fpDownThresholds = mpDownloadThresholds (pcMarketplace pc)
    }

toProofImpactPolicy :: ImpactConfig -> ImpactPolicy
toProofImpactPolicy ic =
  ImpactPolicy
    { ipOutcomeSlots      = impOutcomeSlots ic
    , ipReportSlots       = impReportSlots ic
    , ipMinScore          = impMinScore ic
    , ipExcludeNotPlanned = impExcludeNotPlanned ic
    }
