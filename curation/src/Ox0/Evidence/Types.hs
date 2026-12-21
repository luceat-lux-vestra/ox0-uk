{-# LANGUAGE DeriveAnyClass #-}
{-# LANGUAGE DerivingStrategies #-}
{-# LANGUAGE OverloadedStrings #-}
-- | Collected public evidence structures, dynamic overview metrics, runtime
-- execution environment, and persisted Focus hysteresis state passed between
-- Layer 2 collectors and the LiquidHaskell-verified Layer 1 @Ox0.Proof.*@ modules.
module Ox0.Evidence.Types
  ( OverviewMetrics (..)
  , FocusCard (..)
  , FeaturedCard (..)
  , PublicationCard (..)
  , ImpactCard (..)
  , CuratedSiteData (..)
  , CollectionStatus (..)
  , CollectionWarning (..)
  , EvidenceBundle (..)
  , RuntimeEnv (..)
  , defaultRuntimeEnv
  , PersistedChallenge (..)
  , PersistedFocusState (..)
  ) where

import Control.Concurrent (threadDelay)
import Control.DeepSeq (NFData)
import Data.Aeson (FromJSON (..), ToJSON (..), object, withObject, (.:), (.:?), (.=))
import Data.Text (Text)
import Data.Time (Day, UTCTime, getCurrentTime)
import GHC.Generics (Generic)
import Ox0.Net.Http (HttpTransport)

data OverviewMetrics = OverviewMetrics
  { omActiveProjects    :: !Integer
  , omProjectsNote      :: !Text
  , omTotalInstalls     :: !Integer
  , omInstallsNote      :: !Text
  , omPublishingDomains :: !Integer
  , omDomainsNote       :: !Text
  , omUpstreamCount     :: !Integer
  } deriving stock (Eq, Show, Generic)
    deriving anyclass (NFData)

data FocusCard = FocusCard
  { fcardName        :: !Text
  , fcardRepoUrl     :: !Text
  , fcardLanguage    :: !Text
  , fcardCategory    :: !(Maybe Text)
  , fcardRecentChange :: !Text
  , fcardHighlight   :: !Text
  , fcardScoreMp     :: !Integer
  } deriving stock (Eq, Show, Generic)
    deriving anyclass (NFData)

data FeaturedCard = FeaturedCard
  { featName          :: !Text
  , featRepoUrl       :: !Text
  , featLanguage      :: !Text
  , featCategory      :: !(Maybe Text)
  , featDescription   :: !Text
  , featReleaseTag    :: !(Maybe Text)
  , featPackageSource :: !(Maybe Text)
  , featScore         :: !Integer
  , featBand          :: !Integer
  , featStars         :: !Integer
  , featDownloads     :: !Integer
  } deriving stock (Eq, Show, Generic)
    deriving anyclass (NFData)

data PublicationCard = PublicationCard
  { pubSource      :: !Text
  , pubHost        :: !Text
  , pubTitle       :: !Text
  , pubUrl         :: !Text
  , pubPublishedAt :: !Text
  , pubLanguage    :: !Text
  } deriving stock (Eq, Show, Generic)
    deriving anyclass (NFData)

data ImpactCard = ImpactCard
  { impKindLabel :: !Text
  , impRepo      :: !Text
  , impTitle     :: !Text
  , impUrl       :: !Text
  , impDate      :: !Text
  , impScore     :: !Integer
  , impSignals   :: ![Text]
  } deriving stock (Eq, Show, Generic)
    deriving anyclass (NFData)

data CuratedSiteData = CuratedSiteData
  { csdGeneratedAt  :: !Text
  , csdOverview     :: !OverviewMetrics
  , csdFocus        :: ![FocusCard]
  , csdFeatured     :: ![FeaturedCard]
  , csdPublications :: ![PublicationCard]
  , csdImpact       :: ![ImpactCard]
  } deriving stock (Eq, Show, Generic)
    deriving anyclass (NFData)

-- | Typed collection completeness status preventing budget-exhausted or partial
-- runs from ever being treated as fresh.
data CollectionStatus
  = CollectionComplete
  | CollectionIncomplete
  | CollectionBudgetExhausted
  deriving (Eq, Show)

data CollectionWarning = CollectionWarning
  { cwOrigin :: !Text
  , cwReason :: !Text
  } deriving stock (Eq, Show, Generic)
    deriving anyclass (NFData)

data EvidenceBundle = EvidenceBundle
  { ebSiteData            :: !CuratedSiteData
  , ebWarnings            :: ![CollectionWarning]
  , ebNotices             :: ![CollectionWarning]
  , ebVisibilityFailure   :: !Bool
  , ebVisibilityUncertain :: !Bool
  , ebCollectionStatus    :: !CollectionStatus
  } deriving (Eq, Show)

-- | Dependency-injected runtime environment (HTTPS transport, wall
-- clock, and pacing delay) enabling deterministic fake-clock budget testing.
data RuntimeEnv = RuntimeEnv
  { reTransport :: !HttpTransport
  , reGetTime   :: !(IO UTCTime)
  , reDelay     :: !(Int -> IO ())
  }

defaultRuntimeEnv :: HttpTransport -> RuntimeEnv
defaultRuntimeEnv transport =
  RuntimeEnv
    { reTransport = transport
    , reGetTime   = getCurrentTime
    , reDelay     = threadDelay
    }

data PersistedChallenge = PersistedChallenge
  { pcChallenger :: !Integer
  , pcIncumbent  :: !Integer
  , pcCount      :: !Integer
  } deriving (Eq, Show)

instance FromJSON PersistedChallenge where
  parseJSON = withObject "PersistedChallenge" $ \o ->
    PersistedChallenge
      <$> o .: "challenger"
      <*> o .: "incumbent"
      <*> o .: "count"

instance ToJSON PersistedChallenge where
  toJSON c = object
    [ "challenger" .= pcChallenger c
    , "incumbent"  .= pcIncumbent c
    , "count"      .= pcCount c
    ]

data PersistedFocusState = PersistedFocusState
  { pfsObservedDay         :: !Day
  , pfsSelected            :: ![Integer]
  , pfsChallenge           :: !(Maybe PersistedChallenge)
  , pfsLastFreshUtc        :: !(Maybe UTCTime)
  , pfsLastFreshHtmlSha256 :: !(Maybe Text)
  } deriving (Eq, Show)

instance FromJSON PersistedFocusState where
  parseJSON = withObject "PersistedFocusState" $ \o ->
    PersistedFocusState
      <$> o .: "observed_day"
      <*> o .: "selected"
      <*> o .:? "challenge"
      <*> o .:? "last_fresh_utc"
      <*> o .:? "last_fresh_html_sha256"

instance ToJSON PersistedFocusState where
  toJSON s = object
    [ "observed_day"           .= pfsObservedDay s
    , "selected"               .= pfsSelected s
    , "challenge"              .= pfsChallenge s
    , "last_fresh_utc"         .= pfsLastFreshUtc s
    , "last_fresh_html_sha256" .= pfsLastFreshHtmlSha256 s
    ]
