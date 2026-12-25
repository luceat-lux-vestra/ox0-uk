{-# LANGUAGE OverloadedStrings #-}
-- | Unit & contract verification test suite for ox0-curation (Layer 1 + Layer 2).
module Main (main) where

import Control.Exception (IOException, bracket, throw, try)
import Control.Monad (forM_, unless, when)
import Data.Aeson (Value (..))
import qualified Data.Aeson as Aeson
import qualified Data.Aeson.Key as Key
import qualified Data.Aeson.KeyMap as KM
import Data.Aeson.Types (parseEither)
import qualified Data.ByteString as BS
import qualified Data.ByteString.Lazy as BL
import Data.Char (isDigit)
import Data.Either (isLeft)
import Data.Foldable (toList)
import Data.IORef (atomicModifyIORef', modifyIORef', newIORef, readIORef, writeIORef)
import Data.List (sort)
import Data.Maybe (isJust, isNothing, maybeToList)
import Data.Scientific (scientific)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Data.Time (UTCTime (..), addDays, addUTCTime, fromGregorian, getCurrentTime, secondsToDiffTime)
import Data.Time.Format (defaultTimeLocale, formatTime)
import Ox0.Codec.StrictJson (decodeStrictJson, requireExactInteger, requireStrictlyAscending)
import Ox0.Codec.StrictXml (FeedEntry (..), parseFeedEntries, parseFeedEntriesFrom, parseSitemapUrls)
import Ox0.Crypto.Sha256 (sha256, sha256Hex)
import qualified Data.Map.Lazy as LazyMap
import Data.Map.Strict (Map)
import qualified Data.Map.Strict as Map
import Ox0.Evidence.Collectors
  ( CrateDownloadsEntry (..)
  , EpRepoMeta (..)
  , collectCuratedData
  , collectCuratedDataWithEnv
  , deduplicateBilingualEntries
  , extractEpPublicRepoMeta
  , extractJetBrainsLocator
  , extractLiveOwnerRepos
  , formatDomainHosts
  , isEligibleFeedEntry
  , isHubFeedUrl
  , aggregateDailyCrateDownloads
  , computeCrateMadSpikeDelta
  , parseOwnerRepoName
  , rankFocusCandidates
  , scoreImpactBody
  )
import Ox0.Evidence.Types
  ( CollectionStatus (..)
  , CollectionWarning (..)
  , CuratedSiteData (..)
  , EvidenceBundle (..)
  , FeaturedCard (..)
  , FocusCard (..)
  , ImpactCard (..)
  , OverviewMetrics (..)
  , PersistedChallenge (..)
  , PersistedFocusState (..)
  , PublicationCard (..)
  , RuntimeEnv (..)
  )
import Ox0.Net.Http (HttpRequest (..), HttpResponse (..), HttpTransport (..), mergeHeaders)
import Ox0.Pipeline (Receipt (..), runCurateAndStage, runCurateAndStageWithState, runValidateProposedState, runVerifyLiveAndCommit)
import Ox0.Net.Uri (parseStrictHttpsUri, uriPathText, uriUnreservedPathText, validateCanonicalUrl, validateHostOnly)
import Ox0.Policy
  ( ImpactConfig (impMinScore, impSignalPoints)
  , Policy (..)
  , PublicationsConfig (..)
  , SitePolicy (..)
  , publicationHosts
  , RuntimeLimits (..)
  , decodePolicyBytes
  , loadPolicy
  , toProofFeaturedPolicy
  , toProofImpactPolicy
  )
import Ox0.Proof.Featured
  ( FeaturedResult (..)
  , ProductMetrics (..)
  , adoptionBand
  , selectFeatured
  )
import Ox0.Proof.Focus
  ( Challenge (..)
  , FocusCandidate (..)
  , FocusState (..)
  , advanceFocus
  , applyDailyCap
  , beatsWithMargin
  , decayMilliPoints
  )
import Ox0.Proof.Impact
  ( ImpactItem (..)
  , ImpactKind (..)
  , ImpactPolicy (..)
  , ImpactSelection (..)
  , StateReason (..)
  , isDescImpact
  , selectImpact
  )
import Ox0.Proof.Retention
  ( PublicationDecision (..)
  , RetentionInput (..)
  , RunMode (..)
  , decidePublication
  , decideRetention
  )
import Ox0.Proof.Selection (SelectItem (..), beats, isDesc, selectTopDistinct, uniqueKeys)
import Ox0.Site.Contract (PublicArtifactSet (..), containsForbiddenHost, extractReferencedLocalAssets, validatePublicSite)
import Ox0.Site.Render (formatWithCommas, renderPublicSite, renderSafeShell)
import Ox0.Site.Staging (computeManifest, loadOptionalAssetsDir, loadPublicArtifacts, stagePublicArtifacts, writeAtomic)
import Ox0.Text.Matcher
  ( ImpactSignalKey (..)
  , detectImpactSignals
  , hasWordPhrase
  )
import System.Directory (createDirectoryIfMissing, createDirectoryLink, createFileLink, doesDirectoryExist, doesFileExist, getTemporaryDirectory, listDirectory, removeDirectoryRecursive)
import System.Exit (exitFailure)
import System.FilePath ((</>))
import System.IO.Error (ioeGetErrorString)
import System.Posix.Temp (mkdtemp)
import Text.Read (readMaybe)

assert :: String -> Bool -> IO ()
assert label ok =
  unless ok $ do
    putStrLn ("FAIL: " <> label)
    exitFailure

withTempDir :: String -> (FilePath -> IO a) -> IO a
withTempDir prefix action = do
  tmpRoot <- getTemporaryDirectory
  bracket (mkdtemp (tmpRoot </> (prefix <> "-"))) removeDirectoryRecursive action

testFeaturedReleaseLabels :: Policy -> T.Text -> BS.ByteString -> Map FilePath BS.ByteString -> IO ()
testFeaturedReleaseLabels basePolicy template css assets = do
  let reservedHost = "release-fixture.invalid"
      site = polSite basePolicy
      policy = basePolicy { polSite = site { siteForbiddenHosts = reservedHost : siteForbiddenHosts site } }
      repoUrl name = "https://github.com/" <> polOwner policy <> "/" <> name
      encode :: Aeson.ToJSON a => a -> BS.ByteString
      encode = BL.toStrict . Aeson.encode
      shownRepo repoId name lang = Aeson.object
        [ "id" Aeson..= (repoId :: Integer)
        , "name" Aeson..= name
        , "html_url" Aeson..= repoUrl name
        , "description" Aeson..= ("Demonstration project" :: T.Text)
        , "language" Aeson..= (lang :: T.Text)
        , "stargazers_count" Aeson..= (20 :: Integer)
        , "archived" Aeson..= False
        , "fork" Aeson..= False
        , "private" Aeson..= False
        ]
      ghRepoName = "release-example"
      crateName = "crate-example"
      githubRelease tag = HttpResponse 200 [] (encode (Aeson.object
        [ "tag_name" Aeson..= (tag :: T.Text), "draft" Aeson..= False, "prerelease" Aeson..= False ]))
      fixture githubTag crateVersion crateTag = HttpTransport $ \req -> pure $ Right $
        case hreqUrl req of
          u | "/repos?type=owner" `T.isInfixOf` u ->
            HttpResponse 200 [] (encode [shownRepo 993 ghRepoName "Kotlin", shownRepo 994 crateName "Rust"])
          u | ("/" <> ghRepoName <> "/releases/latest") `T.isSuffixOf` u -> githubRelease githubTag
          u | ("/" <> crateName <> "/releases/latest") `T.isSuffixOf` u, Just tag <- crateTag -> githubRelease tag
          u | "/releases/latest" `T.isSuffixOf` u -> HttpResponse 404 [] ""
          u | ("/api/v1/crates/" <> crateName) `T.isSuffixOf` u ->
            HttpResponse 200 [] (encode (Aeson.object ["crate" Aeson..= Aeson.object
              [ "downloads" Aeson..= (5000 :: Integer)
              , "max_stable_version" Aeson..= (crateVersion :: T.Text)
              , "repository" Aeson..= repoUrl crateName
              ]]))
          u | "/readme" `T.isSuffixOf` u -> HttpResponse 200 [] "README"
          u | "/commits?" `T.isInfixOf` u -> HttpResponse 200 [] "[]"
          u | "/search/issues" `T.isInfixOf` u ->
            HttpResponse 200 [] "{\"total_count\":0,\"incomplete_results\":false,\"items\":[]}"
          _ -> HttpResponse 200 [] "<rss><channel></channel></rss>"
      collect githubTag crateVersion crateTag =
        ebSiteData . fst <$> collectCuratedData policy (fixture githubTag crateVersion crateTag) Nothing Nothing Nothing Nothing
      tags dat = Map.fromList [(featName c, featReleaseTag c) | c <- csdFeatured dat]
      withoutTags dat = [c { featReleaseTag = Nothing } | c <- csdFeatured dat]
      noBadLabel dat = case renderPublicSite policy template css assets dat of
        Right page -> not (TE.encodeUtf8 reservedHost `BS.isInfixOf` pasIndexHtml page)
        Left _ -> False

  clean <- collect "release-2" "1.2.3" Nothing
  assert "Featured retains the public release label and the package fallback's v prefix"
    (tags clean == Map.fromList [(ghRepoName, Just "release-2"), (crateName, Just "v1.2.3")])
  hidden <- collect ("release2-" <> reservedHost) ("1.2.3+" <> reservedHost) Nothing
  assert "Featured drops unsuitable labels from both origins without changing cards, score, order or rendering success"
    (tags hidden == Map.fromList [(ghRepoName, Nothing), (crateName, Nothing)]
      && withoutTags hidden == withoutTags clean
      && noBadLabel hidden)
  blank <- collect "   " " " Nothing
  assert "Featured omits blank labels without manufacturing a bare v or affecting ranking"
    (tags blank == tags hidden && withoutTags blank == withoutTags clean)

  fallback <- collect "release-2" "1.2.3" (Just ("release-3-" <> reservedHost))
  assert "Featured uses a valid package label if the preferred GitHub label is unsuitable"
    (tags fallback == tags clean && withoutTags fallback == withoutTags clean && noBadLabel fallback)
  preferred <- collect "release-2" "1.2.3" (Just "release-3")
  assert "Featured still prefers a valid GitHub label over a valid package label"
    (tags preferred == Map.fromList [(ghRepoName, Just "release-2"), (crateName, Just "release-3")]
      && withoutTags preferred == withoutTags clean)

main :: IO ()
main = do
  putStrLn "Running ox0-curation PwTP & contract test suite..."

  -- 1. FIPS 180-4 SHA-256 NIST vectors through the library adapter
  assert "sha256Hex matches NIST empty-string vector"
    (sha256Hex "" == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
  assert "sha256Hex matches NIST 'abc' vector"
    (sha256Hex "abc" == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
  assert "sha256Hex matches NIST 2-block vector"
    (sha256Hex "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"
      == "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1")

  assert "sha256 emits the 32 raw NIST abc digest bytes"
    (sha256 "abc" == BS.pack
      [ 0xba, 0x78, 0x16, 0xbf, 0x8f, 0x01, 0xcf, 0xea
      , 0x41, 0x41, 0x40, 0xde, 0x5d, 0xae, 0x22, 0x23
      , 0xb0, 0x03, 0x61, 0xa3, 0x96, 0x17, 0x7a, 0x9c
      , 0xb4, 0x10, 0xff, 0x61, 0xf2, 0x00, 0x15, 0xad
      ])

  -- 2. Proof.Selection tests (including strict antisymmetry)
  let items =
        [ SelectItem 1 100 10 1001
        , SelectItem 2 250 20 1002
        , SelectItem 3 250 20 1003 -- duplicate sourceKey 20
        , SelectItem 4 180 30 1004
        ]
      chosen = selectTopDistinct 2 items
  assert "beats is strictly irreflexive/antisymmetric" (not (beats (SelectItem 1 10 1 1) (SelectItem 1 10 1 1)))
  assert "selectTopDistinct bounds count to 2" (length chosen == 2)
  assert "selectTopDistinct preserves strict descending order" (isDesc chosen)
  assert "selectTopDistinct enforces unique source/url keys" (uniqueKeys chosen)
  assert "selectTopDistinct picks highest distinct items" (map siId chosen == [2, 4])

  -- 3. Proof.Focus fixed-point, ranking & hysteresis tests
  assert "applyDailyCap enforces cap" (applyDailyCap 6000 9500 == 6000)
  assert "decayMilliPoints halves at half-life" (decayMilliPoints 4000 21 21 == 2000)
  assert "beatsWithMargin respects 1500 bps (15%)" (beatsWithMargin 1151 1000 1500)
  assert "beatsWithMargin rejects below 1500 bps" (not (beatsWithMargin 1150 1000 1500))

  let unsortedFocus =
        [ FocusCandidate 10 241
        , FocusCandidate 20 268
        , FocusCandidate 30 5000
        ]
      sortedFocus = rankFocusCandidates unsortedFocus
  assert "rankFocusCandidates places highest score first" (map fcFamily sortedFocus == [30, 20, 10])

  let rankedFocus =
        [ FocusCandidate 30 5000
        , FocusCandidate 10 4000
        , FocusCandidate 20 3000
        ]
      stInit = advanceFocus 2 3 1500 False [] Nothing rankedFocus
  assert "advanceFocus fillSlots preserves descending rank order on cold start"
    (fsSelected stInit == [30, 10] && isNothing (fsChallenge stInit))
  let st1 = advanceFocus 2 3 1500 False [10, 20] Nothing rankedFocus
  assert "advanceFocus opens challenge on day 1 without swapping early"
    (fsSelected st1 == [10, 20] && fsChallenge st1 == Just (Challenge 30 20 1))
  let st2 = advanceFocus 2 3 1500 False (fsSelected st1) (fsChallenge st1) rankedFocus
      st3 = advanceFocus 2 3 1500 False (fsSelected st2) (fsChallenge st2) rankedFocus
  assert "advanceFocus commits swap on confirm day 3"
    (30 `elem` fsSelected st3 && 20 `notElem` fsSelected st3 && isNothing (fsChallenge st3))

  let sameDay = advanceFocus 2 3 1500 True (fsSelected st2) (fsChallenge st2)
      changedChallenger = sameDay (FocusCandidate 40 6000 : rankedFocus)
      changedIncumbent = sameDay
        [FocusCandidate 30 5000, FocusCandidate 20 4000, FocusCandidate 10 3000]
  assert "advanceFocus does not advance a matching challenge twice on the same day"
    (sameDay rankedFocus == FocusState [10, 20] (Just (Challenge 30 20 2)))
  assert "advanceFocus resets confirmation for a changed challenger"
    (changedChallenger == FocusState [10, 20] (Just (Challenge 40 20 1)))
  assert "advanceFocus resets confirmation for a changed incumbent"
    (changedIncumbent == FocusState [10, 20] (Just (Challenge 30 10 1)))

  -- 4. Proof.Featured tests & Policy closed-key checks
  assert "adoptionBand caps at maxBand" (adoptionBand 4 99999 [100, 500, 1000, 5000] == 4)
  ePol <- loadPolicy "../config/curation.json"
  pol <- case ePol of
    Left err     -> putStrLn ("FAIL: loadPolicy: " <> err) >> exitFailure
    Right (_, p) -> pure p

  eMissingPol <- loadPolicy "../config/does-not-exist.json"
  assert "loadPolicy catches missing file IOException and returns Left"
    (case eMissingPol of Left _ -> True; Right _ -> False)

  let featPol = toProofFeaturedPolicy (polPortfolio pol)
      prods =
        [ ProductMetrics 1 True True True False 25 0
        , ProductMetrics 2 True True True True  1  5144
        , ProductMetrics 3 False True True False 500 5000 -- ineligible
        , ProductMetrics 4 True True False False 10 0     -- no stable release
        , ProductMetrics 1 True True True False 25 0      -- duplicate tie
        ]
      featRes = selectFeatured featPol prods
      scoreOf pid = [frScore r | r <- featRes, pmId (frProduct r) == pid]
  assert "selectFeatured excludes ineligible rows" (all (\r -> pmId (frProduct r) /= 3) featRes)
  assert "selectFeatured deduplicates equal (score, id) ties" (length (scoreOf 1) == 1)
  assert "selectFeatured orders higher score first" (take 2 (map (pmId . frProduct) featRes) == [2, 1])
  assert "selectFeatured does not grant stable release points when pmStableRelease is False even with pmMarketplace=True"
    (case selectFeatured featPol [ProductMetrics 10 True True True True 0 0, ProductMetrics 11 True True False True 0 0] of
       [r10, r11] -> frScore r10 > frScore r11
       [r10]      -> pmId (frProduct r10) == 10
       _          -> False)

  -- 5. Proof.Impact disjointness & not_planned policy tests
  let impPol = toProofImpactPolicy (polImpact pol)
      impItems =
        [ ImpactItem KindOutcome ReasonCompleted 10 100 9 20261201
        , ImpactItem KindReport  ReasonCompleted 10 101 12 20261202 -- same repo as outcome
        , ImpactItem KindReport  ReasonNotPlanned 20 102 12 20261203 -- excluded by policy
        , ImpactItem KindReport  ReasonCompleted 30 103 8 20261204
        ]
      impSel = selectImpact impPol impItems
  assert "selectImpact picks 1 outcome" (length (isOutcomes impSel) == 1)
  assert "selectImpact excludes overlapping repo & not_planned report"
    (map icRepoKey (isReports impSel) == [30])
  assert "selectImpact preserves strict descending order (isDescImpact)"
    (isDescImpact (isOutcomes impSel) && isDescImpact (isReports impSel))

  let sharedPathPolicy = ImpactPolicy 1 3 8 True
      sharedPathItems =
        [ ImpactItem KindOutcome ReasonNotPlanned 10 100 2 1
        , ImpactItem KindReport ReasonCompleted 20 100 13 2 -- outcome URL occupied
        , ImpactItem KindReport ReasonNotPlanned 30 101 12 3
        , ImpactItem KindReport ReasonCompleted 40 102 7 4
        , ImpactItem KindReport ReasonCompleted 50 103 8 5
        ]
      strictSelection = selectImpact sharedPathPolicy sharedPathItems
      relaxedSelection =
        selectImpact (sharedPathPolicy { ipExcludeNotPlanned = False }) sharedPathItems
  assert "selectImpact applies eligibility only to reports in its shared selection path"
    (map icRepoKey (isOutcomes strictSelection) == [10]
      && map icRepoKey (isOutcomes relaxedSelection) == [10]
      && map icRepoKey (isReports strictSelection) == [50]
      && map icRepoKey (isReports relaxedSelection) == [30, 50])

  -- 6. Proof.Retention fail-closed tests
  let healthy = RetentionInput False True True 3600 (48 * 3600) True True True
  assert "decideRetention allows safe retention" (decideRetention healthy)
  assert "decideRetention fails closed on visibility failure"
    (not (decideRetention healthy { riVisibilityFailure = True }))
  assert "decideRetention fails closed on expired age"
    (not (decideRetention healthy { riAgeSeconds = 48 * 3600 + 1 }))
  assert "decideRetention fails closed on TOCTOU mismatch"
    (not (decideRetention healthy { riLiveMatchAfter = False }))
  assert "decidePublication never deploys in ModeRetained"
    (not (pdDeploy (decidePublication ModeRetained False)))
  assert "decidePublication never deploys in ModeDegraded"
    (not (pdDeploy (decidePublication ModeDegraded False)))
  assert "decidePublication deploys in ModeSafeShell when live differs"
    (pdDeploy (decidePublication ModeSafeShell False))

  -- 7. StrictJson: valid-JSON unknown-key rejection, big Integer bounds, positive singletons
  rawPol <- BS.readFile "../config/curation.json"
  mutatedPol <- case Aeson.eitherDecodeStrict' rawPol of
    Right (Object obj) ->
      pure (BL.toStrict (Aeson.encode (Object (KM.insert (Key.fromText "unknown_drift_key") (Bool True) obj))))
    _ -> putStrLn "FAIL: config/curation.json did not decode as JSON Object" >> exitFailure
  assert "mutated policy is syntactically valid JSON"
    (case Aeson.eitherDecodeStrict' mutatedPol :: Either String Value of Right _ -> True; Left _ -> False)
  assert "decodePolicyBytes rejects syntactically valid JSON with unknown key"
    (case decodePolicyBytes mutatedPol of
       Left err -> "unknown policy key" `T.isInfixOf` T.pack err
       Right _  -> False)

  let bigVal = Number (scientific 1 25)
      bigCap = (10 :: Integer) ^ (30 :: Int)
  assert "requireExactInteger accepts exact Integer larger than machine Int"
    (parseEither (requireExactInteger 0 bigCap) bigVal == Right ((10 :: Integer) ^ (25 :: Int)))
  assert "requireStrictlyAscending accepts positive singleton [1]"
    (parseEither requireStrictlyAscending [1] == Right [1])
  assert "requireStrictlyAscending rejects nonpositive singleton [0]"
    (case parseEither requireStrictlyAscending [0] of Left _ -> True; Right _ -> False)
  assert "requireStrictlyAscending rejects negative singleton [-1]"
    (case parseEither requireStrictlyAscending [-1] of Left _ -> True; Right _ -> False)
  assert "requireExactInteger rejects minBound Int64 negative exponent without abs overflow"
    (case parseEither (requireExactInteger 0 bigCap) (Number (scientific 0 (minBound :: Int))) of Left _ -> True; Right _ -> False)

  let httpsP = "https:" <> "/" <> "/"
      httpP  = "http:" <> "/" <> "/"
      oxHost = "ox0" <> ".uk"
      blogHost = "blog." <> oxHost
  let parseSiteWithGa gaId host link = parseEither Aeson.parseJSON (Aeson.object
        [ "canonical_url" Aeson..= (httpsP <> oxHost <> "/")
        , "google_analytics_id" Aeson..= (gaId :: T.Text)
        , "forbidden_hosts" Aeson..= [host :: T.Text]
        , "required_links" Aeson..= [link :: T.Text]
        ]) :: Either String SitePolicy
      parseSite = parseSiteWithGa "G-TEST1234"
      paddedHost = "  Blocked.Example  "
      blockedUrl = httpsP <> "blocked.example/path"
  assert "forbidden hosts are normalized before storage and required link checks"
    (case parseSite paddedHost "./" of
       Right sp -> siteForbiddenHosts sp == ["blocked.example"]
                   && containsForbiddenHost sp blockedUrl
                   && isLeft (parseSite paddedHost blockedUrl)
       Left _ -> False)
  assert "malformed google_analytics_id values are rejected"
    (all (\gaId -> isLeft (parseSiteWithGa gaId "blocked.example" "./"))
      [ "", "UA-123456", "g-test1234", "G-test1234", "G-123", "G-TEST 1234"
      , "G-TEST1234\"><script>alert(1)</script>", "G-TEST1234'" ])
  assert "malformed forbidden hosts are rejected"
    (all (\host -> isLeft (parseSite host "./"))
      [" ", "bad..example", "bad.example:443", "bad.example/path", "bad example"])

  slashlessPol <- case Aeson.eitherDecodeStrict' rawPol of
    Right (Object obj) ->
      case KM.lookup (Key.fromText "site") obj of
        Just (Object siteObj) ->
          let badSite = KM.insert (Key.fromText "canonical_url") (String (httpsP <> oxHost)) siteObj
          in pure (BL.toStrict (Aeson.encode (Object (KM.insert (Key.fromText "site") (Object badSite) obj))))
        _ -> putStrLn "FAIL: missing site object" >> exitFailure
    _ -> putStrLn "FAIL: config/curation.json did not decode as JSON Object" >> exitFailure
  assert "decodePolicyBytes rejects canonical_url without trailing slash"
    (case decodePolicyBytes slashlessPol of Left _ -> True; Right _ -> False)

  queryCanonPol <- case Aeson.eitherDecodeStrict' rawPol of
    Right (Object obj) ->
      case KM.lookup (Key.fromText "site") obj of
        Just (Object siteObj) ->
          let badSite = KM.insert (Key.fromText "canonical_url") (String (httpsP <> oxHost <> "/?v=/")) siteObj
          in pure (BL.toStrict (Aeson.encode (Object (KM.insert (Key.fromText "site") (Object badSite) obj))))
        _ -> putStrLn "FAIL: missing site object" >> exitFailure
    _ -> putStrLn "FAIL: config/curation.json did not decode as JSON Object" >> exitFailure
  assert "decodePolicyBytes rejects canonical_url with query component"
    (case decodePolicyBytes queryCanonPol of Left _ -> True; Right _ -> False)

  let dnsLabel = T.replicate 63 "a"
      hostnameAtLimit = T.intercalate "." [dnsLabel, dnsLabel, dnsLabel, T.replicate 61 "b"]
      hostnameOverLimit = hostnameAtLimit <> "b"
      isInvalidHost = either (const True) (const False) . validateHostOnly
  assert "bare DNS hostname preserves ASCII contract and byte limits before normalization"
    (validateHostOnly ("EXAMPLE." <> dnsLabel) == Right ("example." <> dnsLabel)
      && validateHostOnly hostnameAtLimit == Right hostnameAtLimit
      && isInvalidHost hostnameOverLimit
      && isInvalidHost (dnsLabel <> "b.example")
      && isInvalidHost ("\x212A" <> ".example"))
  assert "canonical URL rejects credentials and page fragments"
    (all (either (const True) (const False) . validateCanonicalUrl)
      [httpsP <> "reader@" <> oxHost <> "/", httpsP <> oxHost <> "/#fragment"])
  let pConfig = polPublications pol
      configuredSources = pubSources pConfig
  assert "publishing domain count is stable when the same host provides more than one feed"
    (publicationHosts (pConfig { pubSources = configuredSources <> configuredSources }) == publicationHosts pConfig)

  -- 8. Pure-Haskell StrictXml: XXE, malformed/truncated sitemap, misplaced <loc>, Atom rel=alternate
  let xxeXml = "<?xml version=\"1.0\"?><!DOCTYPE foo [<!ENTITY xxe \"leak\">]><urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\"><url><loc>https://ox0.uk/</loc></url></urlset>"
  assert "parseSitemapUrls rejects DTD/ENTITY XXE"
    (case parseSitemapUrls 65536 10 xxeXml of Left _ -> True; Right _ -> False)

  let truncatedXml = "<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\"><url><loc>https://ox0.uk/"
  assert "parseSitemapUrls rejects truncated/unclosed XML"
    (case parseSitemapUrls 65536 10 truncatedXml of Left _ -> True; Right _ -> False)

  let misplacedLocXml = "<?xml version=\"1.0\"?><urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\"><loc>https://ox0.uk/</loc></urlset>"
  assert "parseSitemapUrls rejects <loc> outside <url>"
    (case parseSitemapUrls 65536 10 misplacedLocXml of Left _ -> True; Right _ -> False)

  let wrongCaseXml = "<?xml version=\"1.0\"?><URLSET><URL><LOC>ox0.uk/</LOC></URL></URLSET>"
  assert "parseSitemapUrls enforces XML case sensitivity"
    (case parseSitemapUrls 65536 10 wrongCaseXml of Left _ -> True; Right _ -> False)

  let nestedLocXml = "<?xml version=\"1.0\"?><urlset xmlns=\"" <> "http:" <> "//www.sitemaps.org/schemas/sitemap/0.9\"><url><loc>" <> "https:" <> "//ox0.uk/<x>junk</x></loc></url></urlset>"
  assert "parseSitemapUrls rejects child elements inside <loc>"
    (case parseSitemapUrls 65536 10 nestedLocXml of
       Left err -> "<loc>" `T.isInfixOf` T.pack err
       Right _  -> False)

  let htmlErrorPage = "<!DOCTYPE html><html><body><h1>502 Bad Gateway</h1></body></html>"
  assert "parseFeedEntries rejects HTML error page"
    (case parseFeedEntries 65536 10 htmlErrorPage of Left _ -> True; Right _ -> False)

  let truncatedRss = "<rss><channel><item><title>Unclosed</title>"
  assert "parseFeedEntries rejects truncated/unclosed feed XML"
    (case parseFeedEntries 65536 10 truncatedRss of Left _ -> True; Right _ -> False)

  let rssXml = "<rss><channel><item><title>Structured Concurrency</title><link>https://ek.ox0.uk/concepts/structured-concurrency</link><pubDate>2026-12-14</pubDate></item></channel></rss>"
  assert "parseFeedEntries parses valid RSS item"
    (case parseFeedEntries 65536 10 rssXml of Right [_] -> True; _ -> False)

  let attributes n = T.concat [" a" <> T.pack (show k) <> "='x=y>\"'" | k <- [1..n :: Int]]
      attrFeed n = parseFeedEntries 65536 10 (TE.encodeUtf8
        ("<rss" <> attributes n <> "><channel" <> attributes n
         <> "><item><title>ok</title></item></channel></rss>"))
  assert "XML attribute budget resets per element and ignores quoted delimiters"
    (fmap (map feTitle) (attrFeed 128) == Right ["ok"])
  assert "oversized XML start tags fail before the HXT syntax scan"
    (case attrFeed 129 of
       Left err -> "XML attribute count exceeds limit" `T.isInfixOf` T.pack err
       Right _ -> False)

  let cdataFeed = "<rss><channel><item><title><![CDATA[Glossary: <!DOCTYPE and <!ENTITY]]></title><link>https://blog.ox0.uk/report/</link></item></channel></rss>"
      lowercaseCdataFeed = "<rss><channel><item><title><![cdata[Report]]></title><link>https://blog.ox0.uk/report/</link></item></channel></rss>"
  assert "RSS CDATA is case-sensitive and declaration words in ordinary CDATA remain text"
    (case (parseFeedEntries 65536 10 cdataFeed, parseFeedEntries 65536 10 lowercaseCdataFeed) of
       (Right [e], Left _) -> feTitle e == "Glossary: <!DOCTYPE and <!ENTITY"
       _ -> False)

  let atomTitle body = "<feed><entry><title>" <> body <> "</title></entry></feed>"
      rssTitle body = "<rss><channel><item><title>" <> body <> "</title></item></channel></rss>"
      readTitles xml = map feTitle <$> parseFeedEntries 4096 10 xml
  forM_ [atomTitle, rssTitle] $ \wrap -> do
    assert "ordinary feed text cannot contain a literal CDATA terminator"
      (all (isLeft . readTitles . wrap) ["]]>", "plain ]]> text", "]]]]>"])
    assert "feed data keeps CDATA, entity escapes and comment boundaries"
      (readTitles (wrap "<![CDATA[content]]>") == Right ["content"]
        && readTitles (wrap "plain ]]&gt; text") == Right ["plain ]]> text"]
        && readTitles (wrap "]]&#62;") == Right ["]]>"]
        && readTitles (wrap "<!-- ]]> -->ok") == Right ["ok"])
    let overflows = ["&#9223372036854775808;", "&#x8000000000000000;", "&#18446744073709551681;",
                     "&#x10000000000000041;", "&#1114112;", "&#x110000;", "&#" <> BS.replicate 2000 57 <> ";"]
    assert "oversized decimal and hex references fail before HXT in text and attributes"
      (all (\ref -> isLeft (readTitles (wrap ref))
        && isLeft (readTitles (wrap ("<b attr='" <> ref <> "'/>")))
        && isLeft (readTitles (wrap ("<b attr=\"" <> ref <> "\"/>")))) overflows)
    assert "valid references and literal reference text keep their XML meaning"
      (readTitles (wrap "&#00065;&#x000041;&#x10FFFF;") == Right ["AA\x10ffff"]
        && readTitles (wrap "<?test &#x8000000000000000;?><!-- &#9223372036854775808; --><![CDATA[&#9223372036854775808;]]>")
             == Right ["&#9223372036854775808;"]
        && readTitles (wrap "&amp;#9223372036854775808;") == Right ["&#9223372036854775808;"])
  assert "XML grammar rejects malformed or misplaced declarations and invalid PI targets"
    (all (isLeft . readTitles)
      [ "<?xml?><rss><channel/></rss>"
      , "<?xml encoding='UTF-8'?><rss><channel/></rss>"
      , "<?xml version='invalid'?><rss><channel/></rss>"
      , "<?xml version='1.0' standalone='maybe'?><rss><channel/></rss>"
      , "<rss><?xml version='1.0'?><channel/></rss>"
      , "<rss><?1bad?><channel/></rss>"
      ])
  assert "XML declaration and ordinary processing instructions can coexist"
    (readTitles "<?xml version='1.0' encoding='UTF-8' standalone='yes'?><?xml-stylesheet href='x'?> <rss><?test:pi ok?><channel/></rss>" == Right [])
  assert "feed namespace declarations respect reserved prefixes and namespace names"
    (all (isLeft . readTitles)
      [ "<rss xmlns:xml='urn:wrong'><channel/></rss>"
      , "<rss><channel xmlns:xmlns='urn:x'/></rss>"
      , "<rss p:xmlns='urn:test'><channel/></rss>"
      , "<rss xmlns:x='http://www.w3.org/XML/1998/namespace'><channel/></rss>"
      , "<rss xmlns:x=''><channel/></rss>"
      , "<rss xmlns:x='http://www.w3.org/2000/xmlns/'><channel/></rss>"
      ]
      && readTitles "<rss xmlns:xml='http://www.w3.org/XML/1998/namespace'><channel/></rss>" == Right [])

  let ordinaryPi = "<?xml-example label=\"demo\"note?><rss><channel><item><title>Report</title><link>https://blog.ox0.uk/report/</link></item></channel></rss>"
      invalidDecl = "<?xml version=\"1.0\"encoding=\"UTF-8\"?><rss><channel/></rss>"
  assert "only the actual XML declaration is checked for pseudo-attribute separators"
    (case (parseFeedEntries 65536 10 ordinaryPi, parseFeedEntries 65536 10 invalidDecl) of
       (Right [e], Left _) -> feTitle e == "Report"
       _ -> False)

  let rssBody = "<rss><channel/></rss>"
      declarations =
        ( "<?xml version=\"1.0\"?>" <> rssBody
        , "<?XML version=\"1.0\"?>" <> rssBody
        , "<?xMl sample?>" <> rssBody
        )
  assert "XML declarations are lowercase and other exact XML PI target variants are reserved"
    (case declarations of
       (valid, uppercase, mixedCase) ->
         case (parseFeedEntries 4096 10 valid, parseFeedEntries 4096 10 uppercase, parseFeedEntries 4096 10 mixedCase) of
           (Right _, Left _, Left _) -> True
           _ -> False)

  let atomXml = "<feed><entry><title>Atom Post</title><link rel=\"self\" href=\"https://blog.ox0.uk/posts/1.atom\"/><link rel=\"alternate\" href=\"https://blog.ox0.uk/posts/1/\"/><updated>2026-12-14</updated></entry></feed>"
  assert "parseFeedEntries selects Atom rel=alternate over earlier rel=self"
    (case parseFeedEntries 65536 10 atomXml of
       Right [entry] -> feLink entry == "https://blog.ox0.uk/posts/1/"
       _             -> False)

  let smapNs = httpP <> "www" <> ".sitemaps.org/schemas/sitemap/0.9"
      atomNs = httpP <> "www" <> ".w3.org/2005/Atom"
      unquotedSitemap = TE.encodeUtf8 ("<?xml version=\"1.0\"?><urlset xmlns=" <> smapNs <> "><url><loc>" <> httpsP <> oxHost <> "/</loc></url></urlset>")
  assert "parseSitemapUrls rejects unquoted xmlns attribute"
    (case parseSitemapUrls 65536 10 unquotedSitemap of Left _ -> True; Right _ -> False)

  let prefixedUrl = httpsP <> blogHost <> "/posts/prefixed/"
      prefixedAtomXml = TE.encodeUtf8 ("<a:feed xmlns:a=\"" <> atomNs <> "\"><a:entry><a:title>Prefixed</a:title><a:link rel=\"alternate\" href=\"" <> prefixedUrl <> "\"/><a:updated>2026-12-18</a:updated></a:entry></a:feed>")
  assert "parseFeedEntries resolves namespace-prefixed Atom feeds"
    (case parseFeedEntries 65536 10 prefixedAtomXml of
       Right [entry] -> feTitle entry == "Prefixed" && feLink entry == prefixedUrl
       _             -> False)

  let realUrl = httpsP <> blogHost <> "/posts/real/"
      atomWithSourceXml = TE.encodeUtf8 ("<feed xmlns=\"" <> atomNs <> "\"><entry><source><title>Source Hub</title><link href=\"" <> httpsP <> blogHost <> "/\"/><updated>2020-01-01</updated></source><title>Real Article</title><link rel=\"alternate\" href=\"" <> realUrl <> "\"/><updated>2026-12-18</updated></entry></feed>")
  assert "parseFeedEntries reads Atom metadata strictly from direct entry children"
    (case parseFeedEntries 65536 10 atomWithSourceXml of
       Right [entry] -> feTitle entry == "Real Article" && feLink entry == realUrl && fePublishedAt entry == "2026-12-18"
       _             -> False)

  let sitemapText body = parseSitemapUrls 4096 10 (TE.encodeUtf8
        ("<urlset xmlns='" <> smapNs <> "'><url><loc>" <> realUrl <> body <> "</loc></url></urlset>"))
  assert "sitemap parsing distinguishes raw terminators from escaped or CDATA text"
    (isLeft (sitemapText "&#x8000000000000000;") && isLeft (sitemapText "]]>") && sitemapText "]]&gt;" == Right [realUrl <> "]]>"]
      && sitemapText "<![CDATA[post]]>" == Right [realUrl <> "post"])
  let expandedAtom = TE.encodeUtf8 ("<feed><entry><title>Post</title><link rel='self' href='feed.xml'/>"
        <> "<link rel='" <> httpP <> "www.iana.org/assignments/relation/alternate' href='" <> realUrl <> "'/></entry></feed>")
  assert "Atom recognizes the expanded alternate relation"
    (fmap (map feLink) (parseFeedEntries 4096 10 expandedAtom) == Right [realUrl])

  let wrongRel = TE.encodeUtf8 (T.replace "/relation/alternate" "/relation/ALTERNATE" (TE.decodeUtf8 expandedAtom))
  assert "Atom expanded relation paths are case-sensitive and duplicate href attributes are invalid"
    (fmap (map feLink) (parseFeedEntries 4096 10 wrongRel) == Right [""]
      && isLeft (parseFeedEntries 4096 10 "<feed><entry><link href='one' href='two'/></entry></feed>"))

  let bomSitemap = BS.append (BS.pack [0xEF, 0xBB, 0xBF]) (TE.encodeUtf8 ("<?xml version=\"1.0\"?><urlset xmlns=\"" <> smapNs <> "\"><url><loc>" <> httpsP <> oxHost <> "/</loc></url></urlset>"))
  assert "parseSitemapUrls accepts UTF-8 BOM-prefixed sitemap"
    (parseSitemapUrls 65536 10 bomSitemap == Right [httpsP <> oxHost <> "/"])

  let wrappedLocSitemap = TE.encodeUtf8 ("<?xml version=\"1.0\"?><urlset xmlns=\"" <> smapNs <> "\"><wrapper><loc>" <> httpsP <> oxHost <> "/</loc></wrapper></urlset>")
  assert "parseSitemapUrls rejects misplaced <loc> inside wrapper element"
    (case parseSitemapUrls 65536 10 wrappedLocSitemap of Left _ -> True; Right _ -> False)

  let withAtomBases = TE.encodeUtf8 $ T.concat
        [ "<feed xml:base=\"/posts/\">"
        , "<entry xml:base=\"2026/\"><title>Relative article</title>"
        , "<link rel=\"self\" href=\"feed.xml\"/>"
        , "<link xml:base=\"dec/\" href=\"article/\"/></entry>"
        , "<entry><title>External base</title><link xml:base=\"", httpsP
        , "external.example/\" href=\"other/\"/></entry></feed>"
        ]
  assert "Atom resolves inherited xml:base and keeps the publication host gate"
    (case parseFeedEntriesFrom (httpsP <> blogHost <> "/feed.atom") 65536 10 withAtomBases of
       Right [local, external] ->
         feLink local == httpsP <> blogHost <> "/posts/2026/dec/article/"
           && isEligibleFeedEntry blogHost local
           && not (isEligibleFeedEntry blogHost external)
       _ -> False)

  let unicodeAtom = TE.encodeUtf8 $ T.concat
        [ "<feed xmlns=\"", atomNs, "\" xml:base=\"/한글/\">"
        , "<entry><title>Localized article</title><link href=\"café/v%20one/\"/></entry>"
        , "<entry><title>Absolute localized article</title><link href=\"", httpsP, blogHost
        , "/기사/\"/></entry>"
        , "<entry><title>Invalid article reference</title><link href=\"unescaped space/\"/></entry>"
        , "</feed>"
        ]
      relativeUnicodeUrl = httpsP <> blogHost <> "/%ED%95%9C%EA%B8%80/caf%C3%A9/v%20one/"
      absoluteUnicodeUrl = httpsP <> blogHost <> "/%EA%B8%B0%EC%82%AC/"
  assert "Atom maps Unicode paths and inherited bases to UTF-8 URI escapes without loosening URI syntax"
    (case parseFeedEntriesFrom (httpsP <> blogHost <> "/feed.atom") 65536 10 unicodeAtom of
       Right [relativeEntry, absoluteEntry, invalidEntry] ->
         map feLink [relativeEntry, absoluteEntry] == [relativeUnicodeUrl, absoluteUnicodeUrl]
           && all (isEligibleFeedEntry blogHost) [relativeEntry, absoluteEntry]
           && not (isEligibleFeedEntry blogHost invalidEntry)
       _ -> False)

  let rssWithAtomExt = TE.encodeUtf8 ("<rss xmlns:atom=\"" <> atomNs <> "\"><channel><item><atom:link href=\"" <> httpsP <> blogHost <> "/self.xml\"/><title>Core Title</title><link>" <> realUrl <> "</link><pubDate>2026-12-18</pubDate></item></channel></rss>")
  assert "parseFeedEntries ignores namespaced atom:link when reading RSS core link"
    (case parseFeedEntries 65536 10 rssWithAtomExt of
       Right [entry] -> feTitle entry == "Core Title" && feLink entry == realUrl
       _             -> False)

  let undeclaredPrefixXml = TE.encodeUtf8 ("<a:feed><a:entry><a:title>Bad</a:title><a:link href=\"" <> realUrl <> "\"/></a:entry></a:feed>")
  assert "parseFeedEntries rejects undeclared namespace prefix"
    (case parseFeedEntries 65536 10 undeclaredPrefixXml of Left _ -> True; Right _ -> False)

  let rdfNsU  = httpP <> "www" <> ".w3.org/1999/02/22-rdf-syntax-ns#"
      rss1NsU = httpP <> "purl" <> ".org/rss/1.0/"
      dcNsU   = httpP <> "purl" <> ".org/dc/elements/1.1/"
      rss1Xml = TE.encodeUtf8 ("<rdf:RDF xmlns:rdf=\"" <> rdfNsU <> "\" xmlns=\"" <> rss1NsU <> "\" xmlns:dc=\"" <> dcNsU <> "\"><item><title>RSS1 Title</title><link>" <> realUrl <> "</link><dc:date>2026-12-18</dc:date></item></rdf:RDF>")
  assert "parseFeedEntries reads RSS 1.0 RDF title, link, and dc:date"
    (case parseFeedEntries 65536 10 rss1Xml of
       Right [entry] -> feTitle entry == "RSS1 Title" && feLink entry == realUrl && fePublishedAt entry == "2026-12-18"
       _             -> False)

  let htmlEntitySitemap = TE.encodeUtf8 ("<?xml version=\"1.0\"?><urlset xmlns=\"" <> smapNs <> "\"><url><loc>https:&sol;&sol;" <> oxHost <> "&sol;</loc></url></urlset>")
  assert "parseSitemapUrls rejects HTML-only &sol; entity"
    (case parseSitemapUrls 65536 10 htmlEntitySitemap of Left _ -> True; Right _ -> False)

  let undeclaredAttrSitemap = TE.encodeUtf8 ("<?xml version=\"1.0\"?><urlset xmlns=\"" <> smapNs <> "\" x:flag=\"1\"><url><loc>" <> httpsP <> oxHost <> "/</loc></url></urlset>")
  assert "parseSitemapUrls rejects undeclared attribute namespace prefix"
    (case parseSitemapUrls 65536 10 undeclaredAttrSitemap of Left _ -> True; Right _ -> False)

  let emptyNsRss = TE.encodeUtf8 ("<rss xmlns=\"\"><channel><item><title>EmptyNS</title><link>" <> realUrl <> "</link></item></channel></rss>")
  assert "parseFeedEntries treats xmlns=\"\" as unqualified default namespace"
    (case parseFeedEntries 65536 10 emptyNsRss of
       Right [entry] -> feTitle entry == "EmptyNS" && feLink entry == realUrl
       _             -> False)

  let noChanRss = TE.encodeUtf8 "<rss version=\"2.0\"></rss>"
  assert "parseFeedEntries rejects RSS without <channel>"
    (case parseFeedEntries 65536 10 noChanRss of Left _ -> True; Right _ -> False)

  let extItemRss = TE.encodeUtf8 ("<rss xmlns:ext=\"" <> httpP <> oxHost <> "/ext\"><channel><ext:item/><item><title>Real</title><link>" <> realUrl <> "</link></item></channel></rss>")
  assert "parseFeedEntries filters extension items before maxItems"
    (case parseFeedEntries 65536 1 extItemRss of
       Right [entry] -> feTitle entry == "Real" && feLink entry == realUrl
       _             -> False)

  -- 9. Dynamic locator & defensive hub-feed URL checks + comma formatting
  assert "extractJetBrainsLocator parses numeric plugin URL"
    (isJust (extractJetBrainsLocator "plugins.jetbrains.com" "https://plugins.jetbrains.com/plugin/30447-zmybatis"))
  assert "extractJetBrainsLocator parses xmlId URL"
    (isJust (extractJetBrainsLocator "plugins.jetbrains.com" "https://plugins.jetbrains.com/plugin/index?xmlId=com.algorist.markflow"))
  assert "isHubFeedUrl drops Quartz root, /tags/, and /tags/<tag> hubs"
    (isHubFeedUrl "r2a.ox0.uk" "https://r2a.ox0.uk/"
      && isHubFeedUrl "r2a.ox0.uk" "https://r2a.ox0.uk"
      && isHubFeedUrl "r2a.ox0.uk" "https://r2a.ox0.uk/tags/"
      && isHubFeedUrl "r2a.ox0.uk" "https://r2a.ox0.uk/tags"
      && isHubFeedUrl "r2a.ox0.uk" "https://r2a.ox0.uk/tags/security")
  assert "Quartz hub aliases with encoded unreserved letters are still listing pages"
    (all (isHubFeedUrl "r2a.ox0.uk")
      [ "https://r2a.ox0.uk/%74ags"
      , "https://r2a.ox0.uk/t%61gs/topic"
      , "https://r2a.ox0.uk/ta%67s/?view=list" ])
  assert "comparison preserves original URI spelling, Unicode byte escapes and reserved delimiters"
    (case parseStrictHttpsUri "https://r2a.ox0.uk/%7Epaper-%ED%95%9C%2FCase" of
      Right u -> uriPathText u == "/%7Epaper-%ED%95%9C%2FCase"
        && uriUnreservedPathText u == "/~paper-%ED%95%9C%2FCase"
      Left _ -> False)
  assert "article eligibility does not conflate encoded delimiters, nested guides or path case with Quartz hubs"
    (all (isEligibleFeedEntry "r2a.ox0.uk")
      [ FeedEntry "Article" "https://r2a.ox0.uk/tags%2Fexplained" ""
      , FeedEntry "Article" "https://r2a.ox0.uk/guide/%74ags" ""
      , FeedEntry "Article" "https://r2a.ox0.uk/Tags" "" ]
      && not (isEligibleFeedEntry "r2a.ox0.uk" (FeedEntry "태그 목록" "https://r2a.ox0.uk/%74ags/" "")))
  assert "isHubFeedUrl does NOT over-filter folder hubs like /concepts/"
    (not (isHubFeedUrl "ek.ox0.uk" "https://ek.ox0.uk/concepts/"))
  assert "isHubFeedUrl keeps actual research note URL"
    (not (isHubFeedUrl "r2a.ox0.uk" "https://r2a.ox0.uk/detection-without-containment-is-not-a-safety-control"))
  assert "isEligibleFeedEntry drops /tags/ with Korean title, root /, and empty titles"
    (not (isEligibleFeedEntry "r2a.ox0.uk" (FeedEntry "태그 목록" "https://r2a.ox0.uk/tags/" ""))
      && not (isEligibleFeedEntry "r2a.ox0.uk" (FeedEntry "Home" "https://r2a.ox0.uk/" ""))
      && not (isEligibleFeedEntry "r2a.ox0.uk" (FeedEntry "   " "https://r2a.ox0.uk/real-note" ""))
      && isEligibleFeedEntry "ek.ox0.uk" (FeedEntry "Concepts" "https://ek.ox0.uk/concepts/" "")
      && isEligibleFeedEntry "r2a.ox0.uk" (FeedEntry "Detection without containment" "https://r2a.ox0.uk/detection-without-containment-is-not-a-safety-control" ""))
  assert "extractJetBrainsLocator rejects spoofed host"
    (isNothing (extractJetBrainsLocator "plugins.jetbrains.com" ("https:" <> "//evil.example/?next=plugins.jetbrains.com/plugin/30447")))
  let ghHost = "github" <> ".com/"
  assert "parseOwnerRepoName normalizes .git suffix and rejects foreign owners"
    (parseOwnerRepoName "luceat-lux-vestra" (httpsP <> ghHost <> "luceat-lux-vestra/oxide-batch.git") == Just "oxide-batch"
      && parseOwnerRepoName "luceat-lux-vestra" (httpsP <> ghHost <> "luceat-lux-vestra/oxide-batch") == Just "oxide-batch"
      && isNothing (parseOwnerRepoName "luceat-lux-vestra" (httpsP <> ghHost <> "other-owner/oxide-batch.git")))

  let liveHtmlSample = TE.encodeUtf8 ("<p>See " <> httpsP <> ghHost <> "luceat-lux-vestra/unlinked-mention</p><a href=\"" <> httpsP <> ghHost <> "luceat-lux-vestra/oxide-batch\">OxideBatch</a>")
  assert "extractLiveOwnerRepos inspects only <a href> and ignores prose mentions"
    (extractLiveOwnerRepos "luceat-lux-vestra" liveHtmlSample == ["oxide-batch"])
  assert "formatWithCommas formats thousands cleanly"
    (formatWithCommas 7245 == "7,245" && formatWithCommas 0 == "0")

  -- 10. Http header deduplication
  let mergedHdrs = mergeHeaders [("User-Agent", "ox0-curation/2.1"), ("Accept-Encoding", "identity")] [("user-agent", "custom/1.0"), ("Accept", "application/json")]
  assert "mergeHeaders deduplicates case-insensitive headers" (length mergedHdrs == 3)

  -- 11. Pure-Haskell Linear Matcher & Native Metadata tests
  assert "formatDomainHosts compacts shared suffix dynamically"
    (formatDomainHosts ["ek.example.org", "r2a.example.org", "blog.example.org"] == "ek · r2a · blog.example.org"
      && formatDomainHosts ["a.one.org", "b.two.net"] == "a.one.org · b.two.net")
  let epJson =
        "{\"data\":{\"user\":{\"projectV2\":{\"items\":{\"nodes\":[{\"content\":{\"repository\":{\"name\":\"oxide-batch\",\"nameWithOwner\":\"luceat-lux-vestra/oxide-batch\",\"isPrivate\":false}},\"fieldValues\":{\"pageInfo\":{\"hasNextPage\":false},\"nodes\":[{\"text\":\"OxideBatch\",\"field\":{\"name\":\"Display Name\"}},{\"name\":\"Systems\",\"field\":{\"name\":\"Category\"}}]}}]}}}}}"
  case Aeson.eitherDecodeStrict' (TE.encodeUtf8 epJson) :: Either String Value of
    Right epVal ->
      assert "extractEpPublicRepoMeta reads Display Name and SingleSelect Category"
        (Map.lookup "oxide-batch" (extractEpPublicRepoMeta "luceat-lux-vestra" epVal)
          == Just (EpRepoMeta (Just "OxideBatch") (Just "Systems")))
    Left err -> putStrLn ("FAIL: epJson decode: " <> err) >> exitFailure
  let sigs = detectImpactSignals "Steps to reproduce: expected 12ms actual 48ms root cause stack trace ```code```"
  assert "detectImpactSignals finds reproduction + expected/actual + measurement"
    (SigReproduction `elem` sigs && SigExpectedActual `elem` sigs && SigMeasurement `elem` sigs)

  let advisoryNoise = detectImpactSignals
        "Fixed in version 2.1. The lifecycle comparison was measured, and the actual scope was what we expected."
      distantPair = detectImpactSignals ("Expected " <> T.replicate 26 "context " <> "actual")
      measuredReport = detectImpactSignals
        "Tested on Linux. Lifecycle trace captured. Expected 12ms; actual 48ms. Measured latency was 48ms."
      evidenceKinds = [SigEnvironment, SigTechnicalAnalysis, SigExpectedActual, SigEmpirical, SigMeasurement]
  assert "unrelated generic words, reversed pairs and distant terms are not concrete Impact evidence"
    (all (`notElem` advisoryNoise) evidenceKinds && SigExpectedActual `notElem` distantPair)
  assert "word phrases match across case and punctuation, but not partial words"
    (hasWordPhrase "tested on" "TESTED-ON Linux" && not (hasWordPhrase "test" "latest"))
  assert "contextual Impact terminology and a nearby expected/actual pair retain evidence"
    (all (`elem` measuredReport) evidenceKinds)
  assert "measurement grammar accepts one decimal separator and one sentence period"
    (all (elem SigMeasurement . detectImpactSignals) ["24ms.", "1.5 GB.", ".5 sec"]
      && all (notElem SigMeasurement . detectImpactSignals) ["24ms...", "1.2.3 GB", "3..2ms", "1.5 GB..."])

  let emptyForm = T.unlines
        [ "### Steps to reproduce", "", "_No response_", "### Expected behavior", "N/A"
        , "### Actual behavior", "None", "### Environment", "_No response_"
        , "### Stack trace", "", "_No response_", "### Benchmark", "_No response_"
        , "```", "placeholder", "```", T.replicate 30 "details "
        ]
      filledForm = T.unlines
        [ "### Steps to reproduce", "", "Open the editor", "### Expected behavior", "Save succeeds"
        , "### Actual behavior", "The editor hangs", "### Environment", "Linux"
        ]
      comparison = elem SigExpectedActual . detectImpactSignals
  assert "blank form headings and placeholder answers supply no affirmative evidence"
    (detectImpactSignals emptyForm == [SigCodeBlock]
      && fst (scoreImpactBody (polImpact pol) emptyForm) < impMinScore (polImpact pol)
      && all (null . detectImpactSignals) ["### Environment", "### Steps to reproduce\n\n### Stack trace", "Stack trace: none", "Benchmark: N/A"])
  assert "populated form fields preserve the reported evidence"
    (all (`elem` detectImpactSignals filledForm) [SigReproduction, SigExpectedActual, SigEnvironment])
  assert "form headings preserve nested inline fields and discard unanswered qualified labels"
    (SigEnvironment `elem` detectImpactSignals "### Environment\nOperating system: Ubuntu 22.04"
      && SigTechnicalAnalysis `elem` detectImpactSignals "### Stack trace\nRoot cause: corrupt file"
      && all (null . detectImpactSignals)
           [ "### Stack trace (optional)\n_No response_"
           , "### Steps to reproduce (required)\nN/A for this version"
           , "### Environment (optional)\nNone provided."
           ])
  assert "multiline comparison fields stay together without borrowing other sections"
    (comparison "### Expected behavior\nFirst line.\nSecond line.\n### Actual behavior\nTimeout."
      && comparison "### Expected result (required)\nOpen the file\nwithout a prompt\n### Actual result\nIt fails."
      && not (comparison "### Expected behavior\n### Extra\nUnrelated.\n### Actual behavior\nTimeout."))
  let fenced heading opener body closer = detectImpactSignals (T.unlines [heading, "", opener, body, closer])
  assert "fenced answers require content beyond the optional language tag"
    (SigTechnicalAnalysis `elem` fenced "### Stack trace" "```" "Exception at Worker.run" "```"
      && SigTechnicalAnalysis `notElem` detectImpactSignals "### Stack trace\nEnvironment: Linux"
      && SigTechnicalAnalysis `elem` detectImpactSignals "### Stack trace\n```Exception at Worker.run```"
      && SigReproduction `elem` fenced "Steps to reproduce:" "```sh" "run test" "```"
      && SigTechnicalAnalysis `notElem` fenced "### Stack trace" "```hs" "" "```"
      && SigTechnicalAnalysis `notElem` fenced "### Stack trace" "~~~hs" "_No response_" "~~~"
      && SigEnvironment `elem` detectImpactSignals "### Stack trace\n```\n```\n### Environment\nLinux")
  assert "expected and actual require affirmative evidence within one comparison"
    (not (any comparison
       [ "No expected or actual output was provided."
       , "The fix works as expected. Actual users are unaffected."
       , "Expected a callback but actual output was not recorded."
       , "Expected a callback but actual output differed."
       , "No benchmark or expected vs actual was provided."
       , "Expected result was unknown; actual result was 17."
       , "Expected 12ms; actual result was not recorded."
       , "Expected: N/A; Actual: timeout."
       , "Expected 12ms while actual users are unaffected."
       , "Expected and actual"
       , "Expected and actual values are missing."
       , "Expected: ; Actual: timeout."
       , "Expected: Actual: timeout."
       , "Expected: ; notes; Actual: timeout."
       , "Expected: one; Actual: ; unrelated text."
       , "Expected: one; Actual: _No response_."
       , "Expected: one; Actual: no data."
       , "Expected: one; Actual: not recorded."
       , "Expected: result was not recorded; actual: 42."
       , "Expected: OK; Actual: the result was unknown."
       , "Expected: OK; Actual: none provided."
       , "Expected: OK; Actual: N/A for this version."
       , "Expected: OK; Actual: not applicable here."
       , "Expected: OK; Actual: no longer available."
       ])
     && all comparison ["Expected 12ms; actual 48ms.", "Expected: one, actual: two."
                        , "Expected 1.5 ms; actual 2.5 ms.", "Expected no error; actual failure."
                        , "Expected: a callback; actual: no callback."
                        , "Expected output: value; actual output: no output."
                        , "Expected: no notification; actual: two."
                        , "Expected .5 ms; actual 1.0 ms."
                        , "Expected: playback continues; Actual: no longer plays audio."
                        , "Expected: callback; Actual: callback was not invoked."])

  assert "decimal values occupy one position at the comparison limit"
    (comparison ("Expected 1.5 ms " <> T.replicate 21 "word " <> "actual 10ms")
      && not (comparison ("Expected 1.5 ms " <> T.replicate 22 "word " <> "actual 10ms")))
  assert "observed negative outcomes remain distinct from missing report data"
    (all comparison
      [ "Expected: HTTP 200; Actual: no response from the server."
      , "### Expected\nHTTP 200\n### Actual\nNo response from the server after 30s, process was killed"
      , "Expected: the value changes; Actual: the value was not updated."
      , "Expected: saved; Actual: output was not saved."
      , "Expected: connected; Actual: not responding."
      , "Expected: HTTP 200; Actual: no response for the request."
      , "### Expected\nHTTP 200\n### Actual\nNo response for the operation."
      , "Expected: invalid input rejected; Actual: the value was not validated by the server."
      , "Expected: failure; Actual: output was not checked by the client."
      , "Expected: invalid input rejected; Actual: the value was not validated by the server when offline."
      , "Expected: invalid input rejected; Actual: the value was not validated by the server automatically."
      , "Expected: accepted; Actual: the value was not validated by the API server on startup."
      ] && not (any comparison
      [ "Expected: HTTP 200; Actual: _No response_."
      , "Expected: HTTP 200; Actual: no response provided."
      , "Expected: saved; Actual: the result was not recorded."
      , "Expected: connected; Actual: the value was never supplied."
      , "Expected: connected; Actual: not yet available."
      , "Expected: connected; Actual: the result was not yet recorded."
      , "Expected: HTTP 200; Actual: none was provided."
      , "Expected: HTTP 200; Actual: none was performed."
      , "Expected: HTTP 200; Actual: none was completed."
      , "Expected: HTTP 200; Actual: none remains available."
      , "Expected: HTTP 200; Actual: none is still available."
      , "Expected: OK; Actual: N/A for this browser."
      , "Expected: HTTP 200; Actual: N/A for this build."
      , "### Expected\nOK\n### Actual\nN/A for this build"
      , "Expected: OK; Actual: not applicable for this OS."
      , "Expected: HTTP 200; Actual: the result was not verified by the backend team."
      , "Expected: HTTP 200; Actual: the result was not verified by the server administrator."
      , "Expected: HTTP 200; Actual: the result was not verified by the backend team when offline."
      , "Expected: HTTP 200; Actual: the result was not verified by the server administrator automatically."
      , "Expected: HTTP 200; Actual: the result was not verified by the reporter."
      , "Expected: HTTP 200; Actual: not tested by the author."
      , "Expected: HTTP 200; Actual: no response was provided."
      , "Expected: HTTP 200; Actual: N/A for this platform."
      , "Expected: HTTP 200; Actual: not yet tested."
      , "Expected: HTTP 200; Actual: the result has not been verified."
      , "Expected: HTTP 200; Actual: never observed."
      , "### Expected behavior\nHTTP 200\n### Actual behavior\nNone has been supplied yet."
      ]) && all (elem SigTechnicalAnalysis . detectImpactSignals)
        [ "### Environment\nNot applicable on Windows; crash reproduces on Linux with stack trace."
        , "### Environment\nNot applicable for Windows; crash reproduces on Linux with stack trace."
        ])

  let hookReport = "Steps to reproduce: register before and after hooks. Expected both callbacks to run. Actual result: neither callback ran. "
        <> "The registration and callback order are identical whether the component is mounted alone or as part of the ordinary settings screen."
      impactConfig = polImpact pol
      (hookScore, hookLabels) = scoreImpactBody impactConfig hookReport
      (benchmarkScore, _) = scoreImpactBody impactConfig (hookReport <> " Benchmark data was collected.")
      disputedKinds = [SigReproduction, SigTechnicalAnalysis, SigEmpirical]
      deniesEvidence = detectImpactSignals "No reproduction is available; root cause unknown; benchmark not performed."
      pendingEvidence = detectImpactSignals "No reliable reproducer. Root cause is still unknown. Benchmark has not yet been performed."
      independentEvidence = detectImpactSignals "No reproduction is attached here. A separate reproducer is available. Root cause is documented. Benchmark completed."
  assert "temporal hooks do not invent a benchmark or qualify an otherwise below-threshold Impact report"
    (hookScore < impMinScore impactConfig && "empirical benchmark" `notElem` hookLabels
      && benchmarkScore >= impMinScore impactConfig)
  assert "local evidence denials do not count or suppress independently affirmative evidence"
    (all (`notElem` deniesEvidence) disputedKinds && all (`notElem` pendingEvidence) disputedKinds
      && all (`elem` independentEvidence) disputedKinds)

  let directNegationCases =
        [ (SigEmpirical, "No, benchmark was recorded.")
        , (SigEmpirical, "Benchmark, was not recorded.")
        , (SigEmpirical, "No reliable, benchmark was available.")
        , (SigTechnicalAnalysis, "Stack trace was, not provided.")
        , (SigEmpirical, "Benchmark has not been measured.")
        , (SigTechnicalAnalysis, "Root cause not confirmed.")
        , (SigReproduction, "Steps to reproduce: not verified.")
        , (SigEmpirical, "Benchmark was not successfully performed.")
        , (SigEmpirical, "Benchmark no longer available.")
        ]
      affirmativeLanguage =
        [ (SigTechnicalAnalysis, "The race condition no longer occurs after the fix.")
        , (SigEmpirical, "The benchmark not only measured rendering but also recorded startup.")
        ]
  assert "direct evidence negation is not limited to a fixed status vocabulary"
    (all (\(signal, report) -> signal `notElem` detectImpactSignals report) directNegationCases)
  assert "temporal resolution and additive phrasing can still describe affirmative evidence"
    (all (\(signal, report) -> signal `elem` detectImpactSignals report) affirmativeLanguage)

  let scoreWithExtra evidence = fst (scoreImpactBody impactConfig (hookReport <> " " <> evidence))
  assert "a diagnosis of a missing component can qualify as technical evidence"
    (all ((>= impMinScore impactConfig) . scoreWithExtra)
      ["Root cause: missing null check.", "Root cause: no synchronization between workers.", "Root cause: missing longer timeout.", "Root cause: missing data validation."]
      && scoreWithExtra "Root cause is missing." < impMinScore impactConfig
      && scoreWithExtra "Root cause: unknown." < impMinScore impactConfig
      && scoreWithExtra "Root cause: no longer available." < impMinScore impactConfig
      && all ((< impMinScore impactConfig) . scoreWithExtra)
        [ "Root cause: no information available.", "Root cause: no information yet."
        , "Root cause: no information about the crash.", "Root cause: no data was collected."
        ])
  assert "a coordinated denial is not empirical evidence but separate affirmative evidence is"
    (scoreWithExtra "No benchmark or measurement was performed." < impMinScore impactConfig
      && scoreWithExtra "No benchmark or stack trace was provided." < impMinScore impactConfig
      && scoreWithExtra "No stack trace or benchmark was provided." < impMinScore impactConfig
      && scoreWithExtra "No reliable steps to reproduce or stack trace or benchmark was provided." < impMinScore impactConfig
      && scoreWithExtra "No measurement or benchmark was performed. A later benchmark was recorded."
        >= impMinScore impactConfig)

  let deniedLists =
        [ "No benchmark, measurement, or stack trace was provided."
        , "No, benchmark, measurement, or stack trace was provided."
        , "Without a fix. No stack trace, benchmark or measurement was available."
        , "No benchmark, stack trace, and measurement."
        , "No benchmark, stack trace."
        , "No benchmark, stack trace was not attached."
        , "No benchmark, or stack trace attached."
        , "No stack trace, benchmark still pending."
        , "No benchmark, stack trace or measurement was provided."
        , "No benchmark, stack trace was not captured."
        , "No benchmark, stack trace from the crash, or logs were provided."
        , "No benchmark, stack trace from the crash, or measurement was provided."
        , "No benchmark from the run, stack trace for the crash or measurement was available."
        , "No stack trace, benchmark of the new implementation, or measurement."
        , "No benchmark, stack trace from the crash was not attached."
        , "No benchmark, stack trace from the crash."
        , "No benchmark, stack trace of the memory leak, or measurement."
        , "No benchmark, stack trace:"
        , "No benchmark, root cause: no information yet."
        , "No benchmark, root cause: missing evidence."
        , "No benchmark, root cause: no longer available."
        ]
  assert "comma-separated denials cannot qualify a report or hide independent evidence"
    (all (\body -> scoreWithExtra body < impMinScore impactConfig
             && all (`notElem` detectImpactSignals body) [SigEmpirical, SigTechnicalAnalysis]) deniedLists
      && SigTechnicalAnalysis `elem` detectImpactSignals "No benchmark, measurement, or stack trace. A stack trace follows."
      && SigEmpirical `elem` detectImpactSignals "No stack trace, but a benchmark was published.")

  let independentClauses =
        [ ("No benchmark, stack trace attached.", SigTechnicalAnalysis, SigEmpirical)
        , ("No benchmark while running a client that captured a stack trace was provided.", SigTechnicalAnalysis, SigEmpirical)
        , ("No benchmark, stack trace is available.", SigTechnicalAnalysis, SigEmpirical)
        , ("No benchmark, stack trace captured.", SigTechnicalAnalysis, SigEmpirical)
        , ("No benchmark, stack trace from the crash was attached.", SigTechnicalAnalysis, SigEmpirical)
        , ("No benchmark, stack trace from the crash shows a null dereference.", SigTechnicalAnalysis, SigEmpirical)
        , ("No benchmark, stack trace from the crash. A stack trace follows.", SigTechnicalAnalysis, SigEmpirical)
        , ("No benchmark, stack trace shows a null dereference.", SigTechnicalAnalysis, SigEmpirical)
        , ("No benchmark, root cause: missing null check.", SigTechnicalAnalysis, SigEmpirical)
        , ("No benchmark, root cause: no synchronization between workers.", SigTechnicalAnalysis, SigEmpirical)
        , ("No stack trace, benchmark was recorded.", SigEmpirical, SigTechnicalAnalysis)
        , ("No benchmark, measurement, stack trace follows.", SigTechnicalAnalysis, SigEmpirical)
        ]
  assert "an independent predicate after a comma contributes only the affirmative evidence"
    (all (\(body, present, absent) ->
       let signals = detectImpactSignals body
       in present `elem` signals && absent `notElem` signals
          && scoreWithExtra body >= impMinScore impactConfig) independentClauses)

  let contrasts = ["but", "while", "whereas", "though", "although", "however"]
      acrossContrast word =
        let body = "No benchmark from the run " <> word <> " a stack trace was captured."
            signals = detectImpactSignals body
        in SigTechnicalAnalysis `elem` signals && SigEmpirical `notElem` signals
           && scoreWithExtra body >= impMinScore impactConfig
  assert "contrast boundaries isolate denial and evidence in either direction"
    (all acrossContrast contrasts
      && detectImpactSignals "No benchmark, stack trace from the crash but a measurement was recorded."
           == [SigEmpirical]
      && detectImpactSignals "Benchmark from the run was recorded, but no stack trace was provided."
           == [SigEmpirical])
  assert "temporal and nominal while preserve the evidence status"
    (all (\body -> null (detectImpactSignals body) && scoreWithExtra body < impMinScore impactConfig)
       [ "Root cause of the crash while scrolling is unknown."
       , "Root cause of the crash while running the benchmark is unknown."
       , "Root cause while repeatedly running the benchmark is still unknown."
       , "Stack trace while recording a benchmark was not provided."
       , "Benchmark of the while statement was not performed."
       , "Root cause of the crash while offline is unknown."
       , "Root cause of the crash while idle is unknown."
       , "Root cause while disconnected is still unknown."
       , "Benchmark while Redis is slow: was not recorded."
       , "Stack trace while Redis is slow: unavailable."
       , "Root cause while the server is overloaded: unknown."
       , "Benchmark while offline was not recorded: the profiler crashed."
       , "Stack trace while idle was not captured: the debugger crashed."
       , "Root cause while offline is unknown: investigation continues."
       , "Benchmark while running that benchmark was not recorded."
       , "Benchmark while running a client that crashes was not recorded."
       , "Stack trace while running a client that crashes was not captured."
       , "Benchmark while running a client that was configured as a proxy was not recorded."
       , "Stack trace while running a client that was configured as a proxy was not captured."
       , "Benchmark while running as a service was not recorded."
       , "Benchmark while running a client that users have configured was not recorded."
       , "Stack trace while running a client that users have configured as a proxy was not captured."
       , "Benchmark while running a client that crashes was not performed as the server was down."
       , "Benchmark while running a client that crashes was not performed as no test server was available."
       , "Stack trace while running a client that crashes was not captured as no server was available."
       , "Stack trace while running a client which crashes was not attached as logging was disabled."
       , "Benchmark while running a client that crashes was not recorded as the server was down."
       , "Stack trace while running a client that crashes was not captured as the server was down."
       , "Benchmark while running a client that was offline was not recorded."
       , "Benchmark while running a client whose connection was unstable was not recorded."
       , "Stack trace while running a client whose connection was unstable was not captured."
       , "Stack trace while running a client that was offline was not captured."
       , "Benchmark while using a client which was offline has not been performed."
       , "Benchmark while offline was not recorded."
       , "Benchmark while running was not recorded because the server was down."
       , "Benchmark while running was not recorded even when the server was ready."
       , "Benchmark while idle was not recorded because the worker was down."
       , "No stack trace while running a benchmark was provided."
       , "Benchmark while offline not recorded."
       , "Stack trace while idle missing."
       , "Benchmark while the service is unavailable was not recorded."
       , "Benchmark while the service is unavailable has not been performed."
       , "Stack trace while the UI is not responding was not captured."
       , "Benchmark while the service is unavailable, was not recorded."
       , "Root cause while scrolling is unknown."
       , "Benchmark of the while loop was not recorded."
       , "Benchmark of the while loop was not recorded and no stack trace was attached."
       ]
      && detectImpactSignals "Benchmark of the while loop was not recorded, but a stack trace was attached."
           == [SigTechnicalAnalysis]
      && detectImpactSignals "No benchmark from the run while we captured a stack trace."
           == [SigTechnicalAnalysis]
      && detectImpactSignals "Benchmark of the while loop was recorded." == [SigEmpirical])
  let deniedActions =
        [ "Benchmark while running a client that crashes " <> status <> action <> " as " <> reason <> "."
        | status <- ["was not ", "has not been "]
        , action <- ["run", "attempted", "recorded", "performed", "timed", "executed"]
        , reason <- ["no test server was available", "the server was down", "an outage was reported"]
        ]
      incompleteActions =
        [ "Benchmark while running a client that crashes " <> status <> " as " <> reason <> "."
        | status <- ["has not completed", "has never finished", "did not run", "has not been run",
                     "was not performed", "has not started", "was never attempted"]
        , reason <- ["no test server was available", "the server was down", "a dependency was missing"]
        ]
      embeddedActions =
        [ "Benchmark while running a client that " <> subject <> " " <> action <> " as " <> role <> " was recorded."
        | subject <- ["users", "admins", "developers", "we", "the users"]
        , action <- ["were not using", "are not using", "have not been using", "have not tested", "have never configured"]
        , role <- ["a proxy", "the primary proxy"]
        ]
      recordedRoles =
        [ "Benchmark while running a client that " <> subject <> " not " <> action <> " as " <> role <> " was recorded."
        | subject <- ["users have", "the developers have", "we have", "a user has"]
        , action <- ["tested", "configured", "used", "verified", "run", "validated"]
        , role <- ["a proxy", "the primary proxy"]
        ]
  assert "causal explanations preserve denials regardless of the evidence verb"
    (all (null . detectImpactSignals) (deniedActions <> incompleteActions))
  assert "the embedded subject's negative action does not negate a recorded benchmark"
    (all ((== [SigEmpirical]) . detectImpactSignals) (recordedRoles <> embeddedActions))
  assert "a full temporal condition preserves the outer positive predicate"
    (all (\body -> detectImpactSignals body == [SigEmpirical])
      [ "Benchmark while the service is unavailable was recorded."
      , "Benchmark while the service is not responding has been performed."
      , "Benchmark while running a client that was not responding was recorded."
      , "Benchmark while running a client that was not configured as a proxy was recorded."
      , "Benchmark while running a client that users have not configured was recorded."
      , "Benchmark while running a client that users have not configured as a proxy was recorded."
      , "Benchmark while running a client whose connection was unavailable was recorded."
      , "Benchmark while testing a client which was unavailable was recorded."
      , "Benchmark while Redis is slow: was recorded."
      , "Benchmark while offline was recorded."
      , "I observed a slowdown while running a benchmark."
      ])
  assert "a runtime condition with its own subject cannot negate a diagnostic"
    (all (\body -> SigTechnicalAnalysis `elem` detectImpactSignals body
                  && scoreWithExtra body >= impMinScore impactConfig)
      [ "Stack trace while the UI is not responding:"
      , "Stack trace while the worker was unavailable: worker.run"
      , "Stack trace while Docker was unavailable: worker.run"
      , "Stack trace while PostgreSQL was not responding: query.execute"
      , "Stack trace while the UI is not responding: \n```\ntrace\n```"
      ])
  assert "an affirmative temporal activity retains its own evidence"
    (all (\body -> all (`elem` detectImpactSignals body) [SigTechnicalAnalysis, SigEmpirical])
      [ "The stack trace captured while running a benchmark is attached."
      , "The stack trace while running a benchmark is attached."
      , "The stack trace while running a benchmark was provided."
      ])
  assert "a negative adjective can describe the measured subject without denying the result"
    (all (\body -> detectImpactSignals body == [SigEmpirical])
      [ "Benchmark for the missing data was recorded."
      , "Benchmark for missing values completed."
      , "Benchmark of an unknown function was performed."
      , "Measurement of the pending requests was recorded."
      ]
      && all (null . detectImpactSignals)
        [ "Benchmark for the missing data was not recorded."
        , "Benchmark from the run missing."
        , "Benchmark of the pending requests is unavailable."
        , "No benchmark for the missing data, or stack trace was provided."
        ])

  let overlapSignals = detectImpactSignals "We measured memory leak growth."
      deniedOverlapSignals = detectImpactSignals "No measured memory leak evidence was provided."
  assert "overlapping affirmative terms survive without reviving denied subphrases"
    (all (`elem` overlapSignals) [SigEmpirical, SigTechnicalAnalysis]
      && all (`notElem` deniedOverlapSignals) [SigEmpirical, SigTechnicalAnalysis])

  -- 12. Single-pass template slot substitution (no re-scanning inserted content)
  tmplRaw <- BS.readFile "../templates/index.html"
  cssRaw  <- BS.readFile "../site/styles.css"
  let maxLiveBytes = rtMaxLiveFileBytes (polRuntime pol)
  eSiteAssets <- loadOptionalAssetsDir maxLiveBytes "../site/assets"
  siteAssets <- case eSiteAssets of
    Right a  -> pure a
    Left err -> putStrLn ("FAIL: loadOptionalAssetsDir ../site/assets: " <> err) >> exitFailure
  tmplTxt <- case TE.decodeUtf8' tmplRaw of
    Right t  -> pure t
    Left err -> putStrLn ("FAIL: template utf8: " <> show err) >> exitFailure
  testFeaturedReleaseLabels pol tmplTxt cssRaw siteAssets
  let sampleOverview = OverviewMetrics 12 "EP public repos" 7245 "crates.io · JetBrains Marketplace" 3 "ek · r2a · blog.ox0.uk" 105
      maliciousData = CuratedSiteData
        { csdGeneratedAt  = "2026-12-17T00:00:00Z"
        , csdOverview     = sampleOverview
        , csdFocus        = [FocusCard "OxideBatch" "https://github.com/luceat-lux-vestra/oxide-batch" "Rust" Nothing "Fix <recovery>" "Verified activity" 4000]
        , csdFeatured     = [FeaturedCard "OxideBatch" "https://github.com/luceat-lux-vestra/oxide-batch" "Rust" (Just "Systems") "Desc" (Just "v0.7.0") (Just "crates.io") 10 4 0 5144]
        , csdPublications = [PublicationCard "Writing" "blog.ox0.uk" "Literal {{FOCUS_ITEMS}} Title" "https://blog.ox0.uk/post/" "2026-12-17" "en"]
        , csdImpact       = []
        }
  case renderPublicSite pol tmplTxt cssRaw siteAssets maliciousData of
    Left err -> putStrLn ("FAIL: renderPublicSite: " <> err) >> exitFailure
    Right rendered ->
      case TE.decodeUtf8' (pasIndexHtml rendered) of
        Left _ -> putStrLn "FAIL: rendered utf8" >> exitFailure
        Right htmlOut -> do
          assert "renderPublicSite preserves literal {{FOCUS_ITEMS}} inside publication title"
            ("Literal {{FOCUS_ITEMS}} Title" `T.isInfixOf` htmlOut)
          assert "renderPublicSite renders focus-card strictly once"
            (length (T.splitOn "class=\"focus-card\"" htmlOut) == 2)
          assert "renderPublicSite escapes Focus commit subjects and links to commit history"
            ("Recent commit: Fix &lt;recovery&gt;" `T.isInfixOf` htmlOut
              && "/oxide-batch/commits\"" `T.isInfixOf` htmlOut)
          assert "renderPublicSite renders formatted overview installs and crates.io badge"
            ("7,245+" `T.isInfixOf` htmlOut && "v0.7.0" `T.isInfixOf` htmlOut && "crates.io downloads" `T.isInfixOf` htmlOut)

  let impactOverviewCheck html =
        "<dt>Engineering Impact</dt>" `T.isInfixOf` html
          && "href=\"#impact\">View evidence" `T.isInfixOf` html
          && "id=\"impact\"" `T.isInfixOf` html
          && not ("Upstream Contributions" `T.isInfixOf` html || ">105+</dd>" `T.isInfixOf` html)
  assert "normal site has qualitative Impact overview linked to existing evidence"
    (case renderPublicSite pol tmplTxt cssRaw siteAssets maliciousData of
       Right a -> either (const False) impactOverviewCheck (TE.decodeUtf8' (pasIndexHtml a))
       Left _  -> False)
  assert "SafeShell preserves the same qualitative Impact navigation"
    (case renderSafeShell pol tmplTxt cssRaw siteAssets of
       Right a -> either (const False) impactOverviewCheck (TE.decodeUtf8' (pasIndexHtml a))
       Left _  -> False)

  -- 13. Public 4-File Site Contract validation + entity/split-tag obfuscation + extra-file rejection
  eArt <- loadPublicArtifacts maxLiveBytes "../site"
  art <- case eArt of
    Left err -> putStrLn ("FAIL: loadPublicArtifacts ../site: " <> err) >> exitFailure
    Right a  -> pure a
  assert "validatePublicSite passes canonical site/ 4-file bundle"
    (case validatePublicSite pol art of Right () -> True; Left _ -> False)

  let leakedUrlArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<!-- stats%2Eox0%2Euk -->" }
  assert "validatePublicSite rejects URL-encoded forbidden ops host"
    (case validatePublicSite pol leakedUrlArt of Left _ -> True; Right _ -> False)

  let leakedEntArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<p>stats&#46;ox0.uk</p>" }
  assert "validatePublicSite rejects HTML-entity-encoded forbidden ops host"
    (case validatePublicSite pol leakedEntArt of Left _ -> True; Right _ -> False)

  let checkExtraHtml extra = validatePublicSite pol (art { pasIndexHtml = pasIndexHtml art <> extra })
  assert "raw host checks decode named and unterminated numeric entities before HTML projection"
    (all (isLeft . checkExtraHtml)
      [ "<p>stats&period;ox0.uk</p>", "<!-- stats&period;ox0.uk -->"
      , "<p>stats&#46ox0.uk</p>", "<!-- stats&#x2eox0.uk -->" ])
  assert "out-of-range numeric entities never wrap to a dot or hide a later host"
    (checkExtraHtml "<!-- stats&#18446744073709551662;ox0.uk -->" == Right ()
      && checkExtraHtml "<p>stats&#x110000;ox0.uk</p>" == Right ()
      && isLeft (checkExtraHtml "<!-- &#1114112; stats&period;ox0.uk -->"))
  assert "literal declaration text in comments and quoted attributes is inert"
    (checkExtraHtml "<!-- example: <!note> --verbose -->" == Right ()
      && checkExtraHtml "<p class=example title='example: <!note> or <?pi?>'>ok</p>" == Right ()
      && all (isLeft . checkExtraHtml)
         ["<!-- ok --><!note>", "<p title='ok'><?pi?></p>", "<!--><!note> -->", "<!-- x --!><!note> -->", "<!-- unclosed"])

  let splitTagArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<p>stats<span>&#46;</span>ox0.uk</p>" }
  assert "validatePublicSite rejects forbidden ops host split across inline HTML tags"
    (case validatePublicSite pol splitTagArt of Left _ -> True; Right _ -> False)

  let scriptArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<script>alert(1)</script>" }
  assert "validatePublicSite rejects non-GA <script> in public output"
    (case validatePublicSite pol scriptArt of Left _ -> True; Right _ -> False)

  let gaId = siteGoogleAnalyticsId (polSite pol)
      gaExternal = "<script async src=\"https://www.googletagmanager.com/gtag/js?id=" <> gaId <> "\"></script>"
      gaInline = "<script>\n    window.dataLayer = window.dataLayer || [];\n    function gtag(){dataLayer.push(arguments);}\n    gtag('js', new Date());\n    gtag('config', '" <> gaId <> "');\n  </script>"
      gaPair = "<!-- Google tag (gtag.js) -->\n  " <> gaExternal <> "\n  " <> gaInline
      siteHtml = TE.decodeUtf8 (pasIndexHtml art)
      gaVariant html = art { pasIndexHtml = TE.encodeUtf8 html }
      gaRejects html = isLeft (validatePublicSite pol (gaVariant html))
  assert "validatePublicSite rejects duplicate GA pair"
    (gaRejects (T.replace "</head>" (gaPair <> "\n</head>") siteHtml))
  assert "validatePublicSite rejects external-only GA script"
    (gaRejects (T.replace gaInline "" siteHtml))
  assert "validatePublicSite rejects inline-only GA script"
    (gaRejects (T.replace gaExternal "" siteHtml))
  assert "validatePublicSite rejects swapped GA script order"
    (gaRejects (T.replace gaPair (gaInline <> "\n  " <> gaExternal) siteHtml))
  assert "validatePublicSite rejects GA script with wrong measurement ID"
    (gaRejects (T.replace gaId "G-WRONG123" siteHtml))
  assert "validatePublicSite rejects GA loader from wrong host"
    (gaRejects (T.replace "www.googletagmanager.com" "www.google-analytics.com" siteHtml))
  assert "validatePublicSite rejects GA loader with extra attribute"
    (gaRejects (T.replace "<script async src=" "<script async defer src=" siteHtml))
  assert "validatePublicSite rejects altered inline GA body"
    (gaRejects (T.replace "gtag('config'" "gtag('event'" siteHtml))
  assert "validatePublicSite rejects GA pair moved to body"
    (gaRejects (T.replace "<body id=\"top\">" ("<body id=\"top\">\n  " <> gaPair)
                  (T.replace (gaPair <> "\n") "" siteHtml)))
  assert "validatePublicSite rejects missing GA pair"
    (gaRejects (T.replace (gaPair <> "\n") "" siteHtml))
  assert "validatePublicSite rejects GA pair after omitted </head>"
    (gaRejects (T.replace "<body id=\"top\">" ("<body id=\"top\">\n  " <> gaPair)
                  (T.replace "</head>\n" "" (T.replace (gaPair <> "\n") "" siteHtml))))
  assert "validatePublicSite rejects GA pair inside inert <template>"
    (gaRejects (T.replace gaPair ("<template>" <> gaPair <> "</template>") siteHtml))
  assert "validatePublicSite rejects GA pair after implicit body start"
    (gaRejects (T.replace "</head>\n" ""
                  (T.replace gaPair ("<div id=\"implicit\"></div>\n  " <> gaPair) siteHtml)))
  assert "validatePublicSite accepts complete GA pair before implicit body start"
    (case validatePublicSite pol (gaVariant
            (T.replace "<body id=\"top\">" "<div id=\"top\">"
              (T.replace "</head>\n" "" siteHtml))) of
       Right () -> True; Left _ -> False)
  assert "validatePublicSite rejects GA pair after nonbreaking space in head"
    (gaRejects (T.replace gaPair ("\x00A0" <> gaPair) siteHtml))
  assert "validatePublicSite rejects late head after implicit body start"
    (all gaRejects
      [ T.replace "<head>" "</body>\n<head>" siteHtml
      , T.replace gaPair ("</br>\n  " <> gaPair) siteHtml
      , T.replace gaPair ("</html>\n  " <> gaPair) siteHtml
      , T.replace "</head>" "</head>\n<head></head>" siteHtml
      , T.replace "<body id=\"top\">" "<div id=\"top\"></div><head></head>"
          (T.replace "</head>\n" "" siteHtml)
      , T.replace "<head>" "<div></div><head>" siteHtml
      , T.replace "<head>" "text<head>" siteHtml ])
  assert "validatePublicSite accepts non-GA template in body"
    (case validatePublicSite pol (gaVariant
            (T.replace "</body>" "<template><p>inert</p></template></body>" siteHtml)) of
       Right () -> True; Left _ -> False)

  let formArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<form action=\"javascript:alert(1)\"></form>" }
  assert "validatePublicSite rejects <form> and javascript: action"
    (case validatePublicSite pol formArt of Left _ -> True; Right _ -> False)

  let anchorJsArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<a href=\"javascript:alert(1)\">x</a>" }
  assert "validatePublicSite rejects javascript: href on allowed <a> tag"
    (case validatePublicSite pol anchorJsArt of Left _ -> True; Right _ -> False)

  let xlinkJsArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<svg><a xlink:href=\"javascript:alert(1)\"></a></svg>" }
  assert "validatePublicSite rejects javascript: xlink:href on allowed <svg><a> tag"
    (case validatePublicSite pol xlinkJsArt of Left _ -> True; Right _ -> False)

  let cssEscArt = art { pasStylesCss = pasStylesCss art <> TE.encodeUtf8 "/* stats\\2e ox0\\2e uk */" }
  assert "validatePublicSite rejects CSS-escaped forbidden ops host"
    (case validatePublicSite pol cssEscArt of Left _ -> True; Right _ -> False)

  let cssContArt = art { pasStylesCss = pasStylesCss art <> TE.encodeUtf8 "/* stats\\\n.ox0.uk */" }
  assert "validatePublicSite rejects forbidden ops host split by CSS string continuation"
    (case validatePublicSite pol cssContArt of Left _ -> True; Right _ -> False)

  let xlinkTabJsArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<svg><a xlink:href=\"java&#9;script:alert(1)\"></a></svg>" }
  assert "validatePublicSite rejects control-char-obfuscated javascript: xlink:href"
    (case validatePublicSite pol xlinkTabJsArt of Left _ -> True; Right _ -> False)

  let fullwidthHostArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 ("<a href=\"" <> httpsP <> "\xFF53\xFF54\xFF41\xFF54\xFF53." <> oxHost <> "/\">x</a>") }
  assert "validatePublicSite rejects non-ASCII fullwidth host in URL attribute"
    (case validatePublicSite pol fullwidthHostArt of Left _ -> True; Right _ -> False)

  let cssCrlfArt = art { pasStylesCss = pasStylesCss art <> TE.encodeUtf8 "/* stats\\2e\r\nox0.uk */" }
  assert "validatePublicSite consumes CRLF together after CSS hex escape"
    (case validatePublicSite pol cssCrlfArt of Left _ -> True; Right _ -> False)

  let cssPctArt = art { pasStylesCss = pasStylesCss art <> TE.encodeUtf8 "/* stats\\25 2eox0.uk */" }
  assert "validatePublicSite decodes percent sequences produced by CSS escapes"
    (case validatePublicSite pol cssPctArt of Left _ -> True; Right _ -> False)

  let upperHttpsArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 ("<a href=\"HTTPS:" <> "/" <> "/" <> oxHost <> "/\">ok</a>") }
  assert "validatePublicSite accepts uppercase HTTPS scheme on <a>"
    (case validatePublicSite pol upperHttpsArt of Right () -> True; Left _ -> False)

  let pctHostArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 ("<a href=\"" <> httpsP <> "%ef%bd%93tats." <> oxHost <> "/\">x</a>") }
  assert "validatePublicSite rejects percent-encoded non-ASCII host"
    (case validatePublicSite pol pctHostArt of Left _ -> True; Right _ -> False)

  let tabSlashHostArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 ("<a href=\"https:\t\\\\\xFF53." <> oxHost <> "/\">x</a>") }
  assert "validatePublicSite rejects control-char/backslash-obfuscated non-ASCII host"
    (case validatePublicSite pol tabSlashHostArt of Left _ -> True; Right _ -> False)

  let entTabHostArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 ("<a href=\"" <> httpsP <> "stats.ox0.&#9;uk/\">x</a>") }
  assert "validatePublicSite rejects entity-encoded tab inside forbidden ops host"
    (case validatePublicSite pol entTabHostArt of Left _ -> True; Right _ -> False)

  let extraSlashHostArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 ("<a href=\"" <> httpsP <> "/\xFF53." <> oxHost <> "/\">x</a>") }
  assert "validatePublicSite rejects non-ASCII host behind extra leading slash"
    (case validatePublicSite pol extraSlashHostArt of Left _ -> True; Right _ -> False)

  let cssUrlNonAsciiArt = art { pasStylesCss = pasStylesCss art <> TE.encodeUtf8 ("body { background: url(\"" <> httpsP <> "\xFF53tats." <> oxHost <> "/bg.png\"); }") }
  assert "validatePublicSite rejects non-ASCII host inside CSS url()"
    (case validatePublicSite pol cssUrlNonAsciiArt of Left _ -> True; Right _ -> False)

  let cssImageSet fn = art { pasStylesCss = pasStylesCss art <> TE.encodeUtf8
        ("body { background: " <> fn <> "(\"" <> httpsP <> "\xFF53tats." <> oxHost <> "/bg.png\" 1x); }") }
  assert "string image candidates cannot bypass the CSS resource ban"
    (all (isLeft . validatePublicSite pol . cssImageSet)
      ["image-set", "-webkit-image-set", "IMAGE-SET", "im\\61 ge-set", "-webkit-image\\2d set"])

  let cssCommentImportArt = art { pasStylesCss = pasStylesCss art <> TE.encodeUtf8 ("/* url( */ @import \"" <> httpsP <> "\xFF53tats." <> oxHost <> "/t.css\";") }
  assert "validatePublicSite rejects non-ASCII host in CSS @import after comment"
    (case validatePublicSite pol cssCommentImportArt of Left _ -> True; Right _ -> False)

  assert "detectImpactSignals recognizes sentence-ending measurements"
    (SigMeasurement `elem` detectImpactSignals "It took 24ms." && SigMeasurement `elem` detectImpactSignals "Used 412 MiB.")

  let jbHost = "plugins.jet" <> "brains" <> ".com"
  assert "extractJetBrainsLocator ignores non-exact xmlId query parameter"
    (fmap show (extractJetBrainsLocator jbHost (httpsP <> jbHost <> "/plugin/42-tool?notxmlId=wrong")) == Just "JbPluginId 42")

  let tightPol = pol { polRuntime = (polRuntime pol) { rtMaxLiveFileBytes = 4096 } }
  assert "validatePublicSite rejects artifact exceeding max_live_file_bytes"
    (case validatePublicSite tightPol art of Left _ -> True; Right _ -> False)

  let cssNonHexArt = art { pasStylesCss = pasStylesCss art <> TE.encodeUtf8 "/* \\. padding-longer-than-6-chars stats.ox0.uk */" }
  assert "validatePublicSite does not truncate after non-hex CSS backslash escape"
    (case validatePublicSite pol cssNonHexArt of Left _ -> True; Right _ -> False)

  let pingAttrArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 ("<a href=\"" <> httpsP <> oxHost <> "/\" ping=\"" <> httpsP <> "evil.example/track\">x</a>") }
  assert "validatePublicSite rejects ping attribute on <a>"
    (case validatePublicSite pol pingAttrArt of Left _ -> True; Right _ -> False)

  let piBypassXml = TE.encodeUtf8 ("<?p <!-- ?><!DOCTYPE rss [<!ENTITY x \"y\">]><!-- --><rss><channel><item><title>A</title><link>" <> httpsP <> blogHost <> "/a</link></item></channel></rss>")
  assert "parseFeedEntries rejects DOCTYPE hidden behind PI comment opener"
    (case parseFeedEntries 65536 10 piBypassXml of Left _ -> True; Right _ -> False)

  let nulXml = BS.pack [0x3c, 0x00, 0x72, 0x00, 0x73, 0x00, 0x73, 0x00, 0x3e, 0x00]
  assert "parseFeedEntries rejects NUL-byte UTF-16LE XML payload"
    (case parseFeedEntries 65536 10 nulXml of Left _ -> True; Right _ -> False)

  eExtra <- withTempDir "ox0-test-extra" $ \extraDir -> do
    BS.writeFile (extraDir </> "index.html")  (pasIndexHtml art)
    BS.writeFile (extraDir </> "styles.css")  (pasStylesCss art)
    BS.writeFile (extraDir </> "robots.txt")  (pasRobotsTxt art)
    BS.writeFile (extraDir </> "sitemap.xml") (pasSitemapXml art)
    BS.writeFile (extraDir </> "unexpected.txt") "should fail"
    loadPublicArtifacts maxLiveBytes extraDir
  assert "loadPublicArtifacts rejects directory with extra files"
    (case eExtra of Left _ -> True; Right _ -> False)

  -- 14. Transient outage over healthy live site MUST retain (rcMode == "retained", rcDeploy == False)
  now <- getCurrentTime
  let recentHttpDate = TE.encodeUtf8 (T.pack (formatTime defaultTimeLocale "%a, %d %b %Y %H:%M:%S GMT" (addUTCTime (-3600) now)))
      healthyLiveTransport = HttpTransport $ \req ->
        case hreqUrl req of
          "https://ox0.uk/" ->
            pure (Right (HttpResponse 200 [("last-modified", recentHttpDate)] (pasIndexHtml art)))
          "https://ox0.uk/styles.css" ->
            pure (Right (HttpResponse 200 [] (pasStylesCss art)))
          "https://ox0.uk/robots.txt" ->
            pure (Right (HttpResponse 200 [] (pasRobotsTxt art)))
          "https://ox0.uk/sitemap.xml" ->
            pure (Right (HttpResponse 200 [] (pasSitemapXml art)))
          u | Just rel <- T.stripPrefix (siteCanonicalUrl (polSite pol)) u
            , Just bs <- Map.lookup (T.unpack rel) (pasAssets art) ->
            pure (Right (HttpResponse 200 [] bs))
          _ ->
            pure (Left "simulated transient upstream outage")
  eRec <- withTempDir "ox0-test-retain" $ \tmpDir ->
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage") Nothing healthyLiveTransport Nothing Nothing
  case eRec of
    Left err -> putStrLn ("FAIL: runCurateAndStage retain test: " <> err) >> exitFailure
    Right rec -> do
      assert "transient upstream outage records warnings" (not (null (rcWarnings rec)))
      assert "transient upstream outage over healthy live site RETAINS instead of overwriting"
        (rcMode rec == "retained" && not (rcDeploy rec))

  -- 15. Cold Bootstrap (live site returns 404) allows initial deployment instead of deadlocking
  let coldBootTransport = HttpTransport $ \req ->
        case hreqUrl req of
          u | "https://ox0.uk/" `T.isPrefixOf` u ->
            pure (Right (HttpResponse 404 [] "Site not found"))
          _ ->
            pure (Left "simulated offline bootstrap")
  eBoot <- withTempDir "ox0-test-boot" $ \tmpDir ->
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage") Nothing coldBootTransport Nothing Nothing
  case eBoot of
    Left err -> putStrLn ("FAIL: runCurateAndStage cold bootstrap test: " <> err) >> exitFailure
    Right rec ->
      assert "cold bootstrap (live 404) enters safe_shell and deploys"
        (rcMode rec == "safe_shell" && rcDeploy rec)

  let mixedColdTransport css = HttpTransport $ \req ->
        if hreqUrl req == "https://ox0.uk/styles.css"
          then pure css
          else runHttpRequest coldBootTransport req
      runMixedCold css = withTempDir "ox0-test-mixed-cold" $ \tmpDir ->
        runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css"
          (tmpDir </> "stage") Nothing (mixedColdTransport css) Nothing Nothing
      preservedOnMixed = either (const False) (\rec -> rcMode rec == "degraded" && not (rcDeploy rec))
  mixedUnavailable <- runMixedCold (Right (HttpResponse 503 [] "temporarily unavailable"))
  mixedStillPresent <- runMixedCold (Right (HttpResponse 200 [] (pasStylesCss art)))
  assert "degraded cold bootstrap requires four definitive 404s, not an isolated index 404"
    (preservedOnMixed mixedUnavailable && preservedOnMixed mixedStillPresent)

  -- 16. Stale live site (> 48h) during upstream outage without visibility failure enters ModeDegraded and does NOT deploy
  let oxBase = "https:" <> "//ox0.uk/"
      staleHttpDate = TE.encodeUtf8 (T.pack (formatTime defaultTimeLocale "%a, %d %b %Y %H:%M:%S GMT" (addUTCTime (-(60 * 3600)) now)))
      staleLiveTransport = HttpTransport $ \req ->
        case hreqUrl req of
          u | u == oxBase ->
            pure (Right (HttpResponse 200 [("last-modified", staleHttpDate)] (pasIndexHtml art)))
          u | u == oxBase <> "styles.css" ->
            pure (Right (HttpResponse 200 [] (pasStylesCss art)))
          u | u == oxBase <> "robots.txt" ->
            pure (Right (HttpResponse 200 [] (pasRobotsTxt art)))
          u | u == oxBase <> "sitemap.xml" ->
            pure (Right (HttpResponse 200 [] (pasSitemapXml art)))
          u | Just rel <- T.stripPrefix oxBase u
            , Just bs <- Map.lookup (T.unpack rel) (pasAssets art) ->
            pure (Right (HttpResponse 200 [] bs))
          _ ->
            pure (Left "simulated prolonged upstream outage")
  eStale <- withTempDir "ox0-test-stale" $ \tmpDir ->
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage") Nothing staleLiveTransport Nothing Nothing
  case eStale of
    Left err -> putStrLn ("FAIL: runCurateAndStage stale degraded test: " <> err) >> exitFailure
    Right rec ->
      assert "expired retention without visibility failure enters degraded and does NOT deploy"
        (rcMode rec == "degraded" && not (rcDeploy rec))

  -- 17. Live site transitions from Absent to Healthy during degraded run MUST NOT enter ModeSafeShell
  seenFirstLive <- newIORef (0 :: Int)
  let duringRevalidation bytes = do
        seen <- readIORef seenFirstLive
        pure (Right (if seen <= 1 then HttpResponse 404 [] "Not found" else HttpResponse 200 [] bytes))
      appearLiveTransport = HttpTransport $ \req ->
        case hreqUrl req of
          u | u == oxBase -> do
            seen <- atomicModifyIORef' seenFirstLive (\n -> (n + 1, n))
            if seen == 0
              then pure (Right (HttpResponse 404 [] "Not found"))
              else pure (Right (HttpResponse 200 [("last-modified", recentHttpDate)] (pasIndexHtml art)))
          u | u == oxBase <> "styles.css" -> duringRevalidation (pasStylesCss art)
          u | u == oxBase <> "robots.txt" -> duringRevalidation (pasRobotsTxt art)
          u | u == oxBase <> "sitemap.xml" -> duringRevalidation (pasSitemapXml art)
          u | Just rel <- T.stripPrefix oxBase u
            , Just bs <- Map.lookup (T.unpack rel) (pasAssets art) -> duringRevalidation bs
          _ ->
            pure (Left "simulated upstream outage")
  eAppear <- withTempDir "ox0-test-appear" $ \tmpDir ->
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage") Nothing appearLiveTransport Nothing Nothing
  case eAppear of
    Left err -> putStrLn ("FAIL: runCurateAndStage appear test: " <> err) >> exitFailure
    Right rec ->
      assert "live site appearing healthy on revalidation enters degraded instead of safe_shell"
        (rcMode rec == "degraded" && not (rcDeploy rec))

  -- 18. Regression: <meta http-equiv="refresh"> blocked by Contract validator
  let metaRefreshArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 ("<meta http-equiv=\"refresh\" content=\"0;url=" <> httpsP <> "evil.example/\">") }
  assert "validatePublicSite rejects <meta http-equiv=refresh> redirect"
    (case validatePublicSite pol metaRefreshArt of Left _ -> True; Right _ -> False)

  -- 19. Regression: expanded Matcher benchmark units (rps, KiB, sec)
  assert "detectImpactSignals recognizes rps, KiB, and sec units"
    (SigMeasurement `elem` detectImpactSignals "Throughput reached 1200 rps."
      && SigMeasurement `elem` detectImpactSignals "Buffer used 512 KiB."
      && SigMeasurement `elem` detectImpactSignals "Completed in 2.5 sec.")

  -- 20. Regression: Render avoids 0+ and emits safe non-empty fallback cards on empty sections
  let emptyOverview = OverviewMetrics 0 "Refresh pending" 0 "crates.io · plugins.jetbrains.com" 3 "ek · r2a · blog.ox0.uk" 0
      emptySiteData = CuratedSiteData "2026-12-19T00:00:00Z" emptyOverview [] [] [] []
  case renderPublicSite pol tmplTxt cssRaw siteAssets emptySiteData of
    Left err -> putStrLn ("FAIL: renderPublicSite empty safe shell: " <> err) >> exitFailure
    Right safeArt -> do
      assert "empty safe shell passes full 4-file contract validation"
        (case validatePublicSite pol safeArt of Right () -> True; Left _ -> False)
      case TE.decodeUtf8' (pasIndexHtml safeArt) of
        Left _ -> putStrLn "FAIL: safeArt utf8" >> exitFailure
        Right safeHtml -> do
          assert "empty safe shell never renders 0+"
            (not (">0+<" `T.isInfixOf` safeHtml))
          assert "empty safe shell renders fallback focus and project cards"
            ("Public activity refresh in progress" `T.isInfixOf` safeHtml
              && "Featured project cards will repopulate" `T.isInfixOf` safeHtml)

  let alternateCanonical = "https://portfolio.example/engineering&research/"
      alternateEscaped = "https://portfolio.example/engineering&amp;research/"
      alternatePol = pol { polSite = (polSite pol) { siteCanonicalUrl = alternateCanonical } }
      noFeedPol = alternatePol { polPublications = (polPublications pol) { pubSources = [] } }
      tagsFollowPolicy produced = case produced of
        Left _ -> False
        Right a ->
          let page = TE.decodeUtf8 (pasIndexHtml a)
          in all (`T.isInfixOf` page)
               [ "<link rel=\"canonical\" href=\"" <> alternateEscaped <> "\">"
               , "<meta property=\"og:url\" content=\"" <> alternateEscaped <> "\">"
               , "<dd>4 core files + static assets · Zero JS except GA analytics · Canonical " <> alternateEscaped <> "</dd>"
               , "<a class=\"p-name u-url\" href=\"" <> alternateEscaped <> "\" itemprop=\"url\">"
               ]
             && not ("{{SITE_CANONICAL_URL}}" `T.isInfixOf` page)
             && not ("{{GA_MEASUREMENT_ID}}" `T.isInfixOf` page)
             && length (T.splitOn (siteGoogleAnalyticsId (polSite pol)) page) == 3
             && TE.encodeUtf8 (alternateCanonical <> "sitemap.xml") `BS.isInfixOf` pasRobotsTxt a
             && TE.encodeUtf8 ("<loc>" <> alternateEscaped <> "</loc>") `BS.isInfixOf` pasSitemapXml a
             && validatePublicSite alternatePol a == Right ()
  assert "fresh and SafeShell metadata, visible canonical URL, h-card link, sitemap and robots follow escaped policy"
    (tagsFollowPolicy (renderPublicSite alternatePol tmplTxt cssRaw siteAssets emptySiteData)
      && tagsFollowPolicy (renderSafeShell alternatePol tmplTxt cssRaw siteAssets))
  assert "empty publication source fallback derives the host label from canonical policy"
    (case renderSafeShell noFeedPol tmplTxt cssRaw siteAssets of
       Right a -> let page = TE.decodeUtf8 (pasIndexHtml a)
                  in ("·</span> portfolio.example" `T.isInfixOf` page)
       Left _  -> False)

  -- 21. Regression: Retention uses fresher pfsLastFreshUtc only when bound to live index.html SHA-256
  eFreshStateRetain <- withTempDir "ox0-test-fresh-state" $ \tmpDir -> do
    let statePath = tmpDir </> "focus-state.json"
        freshTs   = addUTCTime (-(6 * 3600)) now
        st        = PersistedFocusState (utctDay now) [] Nothing (Just freshTs) (Just (sha256Hex (pasIndexHtml art)))
    BS.writeFile statePath (BL.toStrict (Aeson.encode st))
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage") (Just statePath) staleLiveTransport Nothing Nothing
  case eFreshStateRetain of
    Left err -> putStrLn ("FAIL: fresh-state retention test: " <> err) >> exitFailure
    Right rec ->
      assert "stale Last-Modified (>48h) with matching-hash pfsLastFreshUtc (6h) RETAINS"
        (rcMode rec == "retained" && not (rcDeploy rec))

  -- 22. Regression: Mismatched pfsLastFreshHtmlSha256 (e.g. failed deploy) MUST NOT refresh stale live site
  eMismatchState <- withTempDir "ox0-test-mismatch-state" $ \tmpDir -> do
    let statePath = tmpDir </> "focus-state.json"
        freshTs   = addUTCTime (-(6 * 3600)) now
        st        = PersistedFocusState (utctDay now) [] Nothing (Just freshTs) (Just "0000000000000000000000000000000000000000000000000000000000000000")
    BS.writeFile statePath (BL.toStrict (Aeson.encode st))
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage") (Just statePath) staleLiveTransport Nothing Nothing
  case eMismatchState of
    Left err -> putStrLn ("FAIL: mismatch-state retention test: " <> err) >> exitFailure
    Right rec ->
      assert "stale Last-Modified (>48h) with mismatched-hash pfsLastFreshUtc DEGRADES instead of retaining"
        (rcMode rec == "degraded" && not (rcDeploy rec))

  -- 23. Regression: State path inside staging directory MUST be rejected fail-closed
  eBadStatePath <- withTempDir "ox0-test-state-iso" $ \tmpDir ->
    let stageDir = tmpDir </> "stage"
    in runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" stageDir (Just (stageDir </> "focus-state.json")) healthyLiveTransport Nothing Nothing
  assert "runCurateAndStage rejects state file path inside staging directory"
    (case eBadStatePath of Left _ -> True; Right _ -> False)

  -- 24. Regression: StrictXml rejects whitespace after '<' or '</'
  let wsOpenSitemap = TE.encodeUtf8 ("< urlset xmlns=\"" <> smapNs <> "\"><url><loc>" <> httpsP <> oxHost <> "/</loc></url></urlset>")
      wsCloseSitemap = TE.encodeUtf8 ("<urlset xmlns=\"" <> smapNs <> "\"><url><loc>" <> httpsP <> oxHost <> "/</loc></url></ urlset>")
  assert "parseSitemapUrls rejects whitespace after '<'"
    (case parseSitemapUrls 65536 10 wsOpenSitemap of Left _ -> True; Right _ -> False)
  assert "parseSitemapUrls rejects whitespace after '</'"
    (case parseSitemapUrls 65536 10 wsCloseSitemap of Left _ -> True; Right _ -> False)

  -- 25. Regression: Contract forbids SVG SMIL animation tags & EP ignores private-item custom fields
  let svgSetArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 ("<svg><a href=\"" <> httpsP <> oxHost <> "/\"><set attributeName=\"href\" to=\"javascript:alert(1)\"/></a></svg>") }
  assert "validatePublicSite rejects SVG <set> animation tag"
    (case validatePublicSite pol svgSetArt of Left _ -> True; Right _ -> False)

  let privEpJson =
        "{\"data\":{\"user\":{\"projectV2\":{\"items\":{\"nodes\":[{\"content\":{\"repository\":{\"name\":\"secret-repo\",\"nameWithOwner\":\"luceat-lux-vestra/secret-repo\",\"isPrivate\":true}},\"fieldValues\":{\"pageInfo\":{\"hasNextPage\":false},\"nodes\":[{\"text\":\"luceat-lux-vestra/oxide-batch\",\"field\":{\"name\":\"Source Repository\"}},{\"text\":\"LeakedName\",\"field\":{\"name\":\"Display Name\"}}]}}]}}}}}"
  case Aeson.eitherDecodeStrict' (TE.encodeUtf8 privEpJson) :: Either String Value of
    Right privVal ->
      assert "extractEpPublicRepoMeta ignores custom fields on private-repository EP items"
        (Map.null (extractEpPublicRepoMeta "luceat-lux-vestra" privVal))
    Left err -> putStrLn ("FAIL: privEpJson decode: " <> err) >> exitFailure

  -- 26. Regression: StrictXml rejects whitespace between '/' and '>' in start tags
  let slashWsSitemap = TE.encodeUtf8 ("<urlset xmlns=\"" <> smapNs <> "\"><url><loc>" <> httpsP <> oxHost <> "/</loc><lastmod/ ></url></urlset>")
      slashAttrSitemap = TE.encodeUtf8 ("<urlset xmlns=\"" <> smapNs <> "\"><url><loc>" <> httpsP <> oxHost <> "/</loc><note text=\"a/ b\">ok/ text</note></url></urlset>")
  assert "parseSitemapUrls rejects whitespace between '/' and '>' in empty-element tag"
    (case parseSitemapUrls 65536 10 slashWsSitemap of Left _ -> True; Right _ -> False)
  assert "parseSitemapUrls allows '/ ' inside quoted attributes and text content"
    (parseSitemapUrls 65536 10 slashAttrSitemap == Right [httpsP <> oxHost <> "/"])

  -- 27. Regression: Contract forbids <noscript>, <xmp>, and <textarea> parser-differential tags
  let noscriptArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<noscript><p title=\"</noscript><script>alert(1)</script>\"></noscript>" }
  assert "validatePublicSite rejects <noscript> rawtext/RCDATA differential payload"
    (case validatePublicSite pol noscriptArt of Left _ -> True; Right _ -> False)

  -- 28. Regression: Symlink-aliased state path inside staging directory MUST be rejected
  eAliasState <- withTempDir "ox0-test-alias-iso" $ \tmpDir -> do
    let stageDir = tmpDir </> "stage"
        aliasDir = tmpDir </> "alias"
    createDirectoryLink tmpDir aliasDir
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" stageDir (Just (aliasDir </> "stage" </> "focus-state.json")) healthyLiveTransport Nothing Nothing
  assert "runCurateAndStage rejects symlink-aliased state file path inside staging directory"
    (case eAliasState of Left _ -> True; Right _ -> False)

  withTempDir "ox0-test-atomic-siblings" $ \tmpDir -> do
    let committed = tmpDir </> "focus.json.tmp"
        proposed = tmpDir </> "focus.json"
        blocked = tmpDir </> "directory"
    BS.writeFile committed "last verified state"
    writeAtomic proposed "proposal"
    actualCommitted <- BS.readFile committed
    actualProposed <- BS.readFile proposed
    assert "saving new state leaves an existing legitimately named sibling untouched"
      (actualCommitted == "last verified state" && actualProposed == "proposal")
    createDirectoryIfMissing False blocked
    failed <- try (writeAtomic blocked "no publication") :: IO (Either IOException ())
    afterFailure <- listDirectory tmpDir
    assert "failed replacement removes only its temporary file"
      (case failed of Left _ -> length afterFailure == 3; Right _ -> False)

  -- 29. Regression: Collectors handle forbidden description, empty EP, Marketplace ID dedup, XML-ID fallback warning, and incomplete listing live-link loss
  let nowIso = T.pack (formatTime defaultTimeLocale "%Y-%m-%dT%H:%M:%SZ" now)
      reposJson = TE.encodeUtf8 $ T.concat
        [ "[{" , "\"id\":101,\"name\":\"alpha-tool\",\"html_url\":\"" , httpsP , ghHost , "luceat-lux-vestra/alpha-tool\","
        , "\"description\":\"Migrated from stats.ox0.uk internal host\",\"language\":\"Kotlin\","
        , "\"homepage\":\"" , httpsP , jbHost , "/plugin/1347-alpha\",\"topics\":[\"kotlin\"],\"stargazers_count\":20,"
        , "\"pushed_at\":\"" , nowIso , "\",\"archived\":false,\"fork\":false,\"private\":false},"
        , "{\"id\":102,\"name\":\"alpha-alias\",\"html_url\":\"" , httpsP , ghHost , "luceat-lux-vestra/alpha-alias\","
        , "\"description\":\"Companion plugin\",\"language\":\"Kotlin\","
        , "\"homepage\":\"" , httpsP , jbHost , "/plugin/index?xmlId=org.intellij.scala\",\"topics\":[],\"stargazers_count\":5,"
        , "\"pushed_at\":\"" , nowIso , "\",\"archived\":false,\"fork\":false,\"private\":false},"
        , "{\"id\":103,\"name\":\"beta-xml\",\"html_url\":\"" , httpsP , ghHost , "luceat-lux-vestra/beta-xml\","
        , "\"description\":\"XML fallback test\",\"language\":\"Kotlin\","
        , "\"homepage\":\"" , httpsP , jbHost , "/plugin/index?xmlId=com.example.missing\",\"topics\":[],\"stargazers_count\":1,"
        , "\"pushed_at\":\"" , nowIso , "\",\"archived\":false,\"fork\":false,\"private\":false}]"
        ]
      commitsJson = TE.encodeUtf8 ("[{\"commit\":{\"author\":{\"date\":\"" <> nowIso <> "\"}}},{\"commit\":{\"author\":{\"date\":\"" <> nowIso <> "\"}}}]")
      emptyEpResp = TE.encodeUtf8 "{\"data\":{\"user\":{\"projectV2\":{\"items\":{\"pageInfo\":{\"hasNextPage\":false,\"endCursor\":null},\"nodes\":[]}}}}}"
      mockCollectorTransport = HttpTransport $ \req ->
        case hreqUrl req of
          u | "/repos?type=owner" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] reposJson))
          u | "/graphql" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] emptyEpResp))
          u | "/commits?" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] commitsJson))
          u | "/readme" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "README"))
          u | "/releases/latest" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] (TE.encodeUtf8 ("{\"tag_name\":\"v1.0.0\",\"draft\":false,\"prerelease\":false,\"published_at\":\"" <> nowIso <> "\"}"))))
          u | "/api/plugins/1347" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "{\"id\":1347,\"downloads\":5000}"))
          u | "/api/plugins/intellij/org.intellij.scala" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "{\"id\":1347,\"downloads\":5000}"))
          u | "/api/plugins/intellij/com.example.missing" `T.isInfixOf` u -> pure (Right (HttpResponse 503 [] "unavailable"))
          u | "/api/searchPlugins" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "{\"plugins\":[]}"))
          u | "/search/issues" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "{\"total_count\":0,\"incomplete_results\":false,\"items\":[]}"))
          u | "/repos/luceat-lux-vestra/vanished-repo" `T.isInfixOf` u -> pure (Right (HttpResponse 404 [] "Not Found"))
          _ -> pure (Right (HttpResponse 200 [] "<rss><channel></channel></rss>"))

  (bNoEp, _) <- collectCuratedData pol mockCollectorTransport Nothing Nothing Nothing Nothing
  assert "Focus activity does not repeat a repository description"
    (not (null (csdFocus (ebSiteData bNoEp))) && all (T.null . fcardRecentChange) (csdFocus (ebSiteData bNoEp)))
  assert "Featured retains the safe description fallback for the affected project"
    (any (\c -> featName c == "alpha-tool" && featDescription c == "Open-source repository alpha-tool.")
      (csdFeatured (ebSiteData bNoEp)))
  assert "Marketplace numeric and XML-ID aliases sharing id deduplicate in omTotalInstalls"
    (omTotalInstalls (csdOverview (ebSiteData bNoEp)) == 5000)
  assert "XML-ID direct 503 preserves warning when search fallback finds no exact match"
    (not (null (ebWarnings bNoEp)))

  -- A repository renamed while the listing is moving can appear under two
  -- names with the same native ID and different adoption scores.
  let renameTarget (Object row) = KM.lookup "name" row == Just (String "alpha-alias")
                               && KM.lookup "id" row == Just (Number 102)
      renameTarget _ = False
      setNativeId (Object row) | renameTarget (Object row) =
        Object (KM.insert "pushed_at" Null (KM.insert "id" (Number 101) row))
      setNativeId other = other
  renamedRepos <- case Aeson.eitherDecodeStrict' reposJson of
    Right (Array rows) | length (filter renameTarget (toList rows)) == 1 ->
      pure (BL.toStrict (Aeson.encode (Array (fmap setNativeId rows))))
    _ -> putStrLn "FAIL: rename fixture must identify exactly one alpha-alias row" >> exitFailure
  let renameTransport = HttpTransport $ \req ->
        if "/repos?type=owner" `T.isInfixOf` hreqUrl req
          then pure (Right (HttpResponse 200 [] renamedRepos))
          else runHttpRequest mockCollectorTransport req
      aliases = map (\name -> httpsP <> ghHost <> "luceat-lux-vestra/" <> name) ["alpha-tool", "alpha-alias"]
  (bRenamed, _) <- collectCuratedData pol renameTransport Nothing Nothing Nothing Nothing
  assert "a renamed repository keeps one Featured card and prefers the alias with a known push"
    (omActiveProjects (csdOverview (ebSiteData bRenamed)) == 2
      && filter (`elem` aliases) (map featRepoUrl (csdFeatured (ebSiteData bRenamed)))
           == [httpsP <> ghHost <> "luceat-lux-vestra/alpha-tool"])

  (bEmptyEp, _) <- collectCuratedData pol mockCollectorTransport Nothing (Just "fake-ep-token") Nothing Nothing
  assert "authoritative empty EP project keeps 0 discovered projects instead of falling back to public owner repos"
    (omActiveProjects (csdOverview (ebSiteData bEmptyEp)) == 0)

  -- The issue's host repository is not the project it describes.
  let epTextField fieldName value = Aeson.object
        [ "field" Aeson..= Aeson.object ["name" Aeson..= (fieldName :: T.Text)]
        , "text" Aeson..= (value :: T.Text)
        ]
      epItemWithPage mMore fields = Aeson.object
        [ "content" Aeson..= Aeson.object
            [ "repository" Aeson..= Aeson.object
                [ "name" Aeson..= ("alpha-tool" :: T.Text)
                , "nameWithOwner" Aeson..= ("luceat-lux-vestra/alpha-tool" :: T.Text)
                , "isPrivate" Aeson..= False
                ]
            ]
        , "fieldValues" Aeson..= Aeson.object
            (["nodes" Aeson..= (fields :: [Value])]
              <> ["pageInfo" Aeson..= Aeson.object ["hasNextPage" Aeson..= more] | more <- maybeToList (mMore :: Maybe Bool)])
        ]
      epItem = epItemWithPage (Just False)
      remappedItem = epItem
        [ epTextField "Source Repository" "luceat-lux-vestra/alpha-alias"
        , epTextField "Display Name" "Alias project"
        , epTextField "Category" "Alias category"
        ]
      containerItem = epItem
        [ epTextField "Source Repository" "another-owner/unrelated"
        , epTextField "Display Name" "Tool project"
        , epTextField "Category" "Tool category"
        ]
      epResponse epItems = BL.toStrict (Aeson.encode
        (foldr (\key value -> Aeson.object [key Aeson..= value]) itemsObject ["data", "user", "projectV2", "items"]))
        where
          itemsObject = Aeson.object
            [ "nodes" Aeson..= (epItems :: [Value])
            , "pageInfo" Aeson..= Aeson.object ["hasNextPage" Aeson..= False]
            ]
      epTransport epItems = HttpTransport $ \req ->
        if "/graphql" `T.isInfixOf` hreqUrl req
          then pure $ if maybe False (BS.isInfixOf "fieldValues(first:50){pageInfo{hasNextPage}") (hreqBody req)
            then Right (HttpResponse 200 [] (epResponse epItems))
            else Left "EP query did not request nested completeness metadata"
          else runHttpRequest mockCollectorTransport req
      featuredIdentity bundle =
        [ (featRepoUrl card, featName card, featCategory card)
        | card <- csdFeatured (ebSiteData bundle)
        ]
      aliasCard = (httpsP <> ghHost <> "luceat-lux-vestra/alpha-alias", "Alias project", Just "Alias category")
      toolCard = (httpsP <> ghHost <> "luceat-lux-vestra/alpha-tool", "Tool project", Just "Tool category")
  (bSourceOnly, _) <- collectCuratedData pol (epTransport [remappedItem]) Nothing (Just "fake-ep-token") Nothing Nothing
  assert "EP explicit source alone enrolls only that project and binds its Featured labels"
    (omActiveProjects (csdOverview (ebSiteData bSourceOnly)) == 1 && featuredIdentity bSourceOnly == [aliasCard])
  (bSourceAndFallback, _) <- collectCuratedData pol (epTransport [remappedItem, containerItem]) Nothing (Just "fake-ep-token") Nothing Nothing
  assert "EP an independent item with no valid source falls back to its public host and keeps its own Featured labels"
    (omActiveProjects (csdOverview (ebSiteData bSourceAndFallback)) == 2
      && aliasCard `elem` featuredIdentity bSourceAndFallback
      && toolCard `elem` featuredIdentity bSourceAndFallback)

  forM_ [Just True, Nothing] $ \innerPageInfo -> do
    let incompleteItem = epItemWithPage innerPageInfo [epTextField "Display Name" "Unconfirmed project"]
    (bPartialEp, _) <- collectCuratedData pol (epTransport [remappedItem, incompleteItem])
      Nothing (Just "fake-ep-token") Nothing Nothing
    assert "incomplete EP field values cannot create a fallback enrollment or a complete receipt"
      (omActiveProjects (csdOverview (ebSiteData bPartialEp)) == 1
        && featuredIdentity bPartialEp == [aliasCard]
        && ebCollectionStatus bPartialEp == CollectionIncomplete
        && any ((== "EP item field values were incomplete") . cwReason) (ebWarnings bPartialEp))

  -- 30. Regression: Confirmed visibility loss without warnings routes to safe_shell instead of fresh
  let liveHtmlWithVanished = TE.encodeUtf8 ("<a href=\"" <> httpsP <> ghHost <> "luceat-lux-vestra/vanished-repo\">Vanished</a>")
      cleanVisLossTransport = HttpTransport $ \req ->
        case hreqUrl req of
          u | u == oxBase -> pure (Right (HttpResponse 200 [("last-modified", recentHttpDate)] (pasIndexHtml art <> liveHtmlWithVanished)))
          u | u == oxBase <> "styles.css" -> pure (Right (HttpResponse 200 [] (pasStylesCss art)))
          u | u == oxBase <> "robots.txt" -> pure (Right (HttpResponse 200 [] (pasRobotsTxt art)))
          u | u == oxBase <> "sitemap.xml" -> pure (Right (HttpResponse 200 [] (pasSitemapXml art)))
          u | Just rel <- T.stripPrefix oxBase u
            , Just bs <- Map.lookup (T.unpack rel) (pasAssets art) -> pure (Right (HttpResponse 200 [] bs))
          u | "/repos?type=owner" `T.isInfixOf` u ->
            pure (Right (HttpResponse 200 [] (TE.encodeUtf8 $ T.concat
              [ "[{\"id\":101,\"name\":\"alpha-tool\",\"html_url\":\"" , httpsP , ghHost , "luceat-lux-vestra/alpha-tool\","
              , "\"description\":\"Clean tool\",\"language\":\"Kotlin\",\"homepage\":null,\"topics\":[],\"stargazers_count\":20,"
              , "\"pushed_at\":\"" , nowIso , "\",\"archived\":false,\"fork\":false,\"private\":false}]"
              ])))
          u | "/repos/luceat-lux-vestra/vanished-repo" `T.isInfixOf` u -> pure (Right (HttpResponse 404 [] "Not Found"))
          u | "/commits?" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] commitsJson))
          u | "/readme" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "README"))
          u | "/releases/latest" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] (TE.encodeUtf8 ("{\"tag_name\":\"v1.0.0\",\"draft\":false,\"prerelease\":false,\"published_at\":\"" <> nowIso <> "\"}"))))
          u | "/search/issues" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "{\"total_count\":0,\"incomplete_results\":false,\"items\":[]}"))
          _ -> pure (Right (HttpResponse 200 [] "<rss><channel></channel></rss>"))
  eVisLoss <- withTempDir "ox0-test-vis-loss" $ \tmpDir ->
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage") Nothing cleanVisLossTransport Nothing Nothing
  case eVisLoss of
    Left err -> putStrLn ("FAIL: vis-loss test: " <> err) >> exitFailure
    Right rec ->
      assert "confirmed visibility loss without warnings routes to safe_shell instead of fresh"
        (rcMode rec == "safe_shell" && rcDeploy rec)

  -- 31. Regression: Dangling state-file symlink targeting future staging directory MUST be rejected
  eDanglingState <- withTempDir "ox0-test-dangling-iso" $ \tmpDir -> do
    let stageDir  = tmpDir </> "stage"
        stateLink = tmpDir </> "focus-state.json"
    createFileLink ("stage" </> "index.html") stateLink
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" stageDir (Just stateLink) healthyLiveTransport Nothing Nothing
  assert "runCurateAndStage rejects dangling symlink state path pointing into future staging directory"
    (case eDanglingState of Left _ -> True; Right _ -> False)

  -- 32. Regression: Strict JSON duplicate keys, XML cardinality, CSS reduced-motion, host-only policy,
  --     EP fail-closed scope & pagination metadata, commit validation, Marketplace schema, visibility cap,
  --     publication case/bilingual dedup, and older merged PR body minimum.
  assert "decodeStrictJson rejects duplicate object keys"
    (case decodeStrictJson 1024 "{\"a\":1,\"a\":2}" :: Either String Value of Left _ -> True; Right _ -> False)
  assert "parseFeedEntries rejects RSS with multiple <channel> elements"
    (case parseFeedEntries 4096 10 "<rss><channel></channel><channel></channel></rss>" of Left _ -> True; Right _ -> False)
  assert "parseSitemapUrls rejects <url> missing <loc>"
    (case parseSitemapUrls 4096 10 (TE.encodeUtf8 ("<urlset xmlns=\"" <> smapNs <> "\"><url></url></urlset>")) of Left _ -> True; Right _ -> False)
  assert "validatePublicSite rejects styles.css without prefers-reduced-motion"
    (case validatePublicSite pol (art { pasStylesCss = "body { color: #111; }" }) of Left _ -> True; Right _ -> False)
  rawPolBytes <- BS.readFile "../config/curation.json"
  let rawPolicyText = TE.decodeUtf8 rawPolBytes
      badHostPolBytes = TE.encodeUtf8 (T.replace "\"ek.ox0.uk\"" "\"ek.ox0.uk:443\"" rawPolicyText)
      pairOn = "\"pair_locale_suffixes\": true"
      pairOff = "\"pair_locale_suffixes\": false"
      invalidPairPolicy = TE.encodeUtf8 (T.replace pairOn "\"pair_locale_suffixes\": \"true\"" rawPolicyText)
  assert "publication locale-pairing policy requires a JSON boolean"
    (case decodePolicyBytes invalidPairPolicy of Left _ -> True; Right _ -> False)
  assert "decodePolicyBytes rejects publication host with port"
    (case decodePolicyBytes badHostPolBytes of Left _ -> True; Right _ -> False)

  let oldMergedIso = T.pack (formatTime defaultTimeLocale "%Y-%m-%dT%H:%M:%SZ" (addUTCTime (negate (220 * 86400)) now))
      apiReposPrefix = httpsP <> "api.github." <> "com/repos/"
      hardeningTransport = hardeningTransportFor "blog.ox0.uk"
      hardeningTransportFor writingHost = HttpTransport $ \req ->
        case hreqUrl req of
          u | "/repos?type=owner" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] reposJson))
          u | "/graphql" `T.isInfixOf` u -> pure (Right (HttpResponse 503 [] "down"))
          u | "/commits?" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "[{}, {}]"))
          u | "/readme" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "README"))
          u | "/releases/latest" `T.isInfixOf` u -> pure (Right (HttpResponse 404 [] "not found"))
          u | "/api/plugins/1347" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "{}"))
          u | "/api/plugins/intellij/" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "{}"))
          u | "/api/searchPlugins" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "{}"))
          u | "/search/issues" `T.isInfixOf` u ->
            pure (Right (HttpResponse 200 [] (TE.encodeUtf8 $ T.concat
              [ "{\"total_count\":1,\"incomplete_results\":false,\"items\":[{"
              , "\"title\":\"Old short merged PR\",\"html_url\":\"", httpsP, ghHost, "other/repo/pull/1\","
              , "\"repository_url\":\"", apiReposPrefix, "other/repo\","
              , "\"state\":\"closed\",\"state_reason\":null,"
              , "\"pull_request\":{\"merged_at\":\"", oldMergedIso, "\"},"
              , "\"body\":\"Reproduction. Expected. Actual. Root cause.\","
              , "\"created_at\":\"", oldMergedIso, "\",\"updated_at\":\"", oldMergedIso, "\",\"closed_at\":\"", oldMergedIso, "\",\"draft\":false}]}"
              ])))
          u | "ek.ox0.uk" `T.isInfixOf` u ->
            pure (Right (HttpResponse 200 [] (TE.encodeUtf8 $ T.concat
              [ "<rss><channel>"
              , "<item><title>Lower API</title><link>", httpsP, "ek.ox0.uk/api</link><pubDate>Sat, 19 Dec 2026 02:00:00 GMT</pubDate></item>"
              , "<item><title>Newer API slash form</title><link>", httpsP, "ek.ox0.uk/api/</link><pubDate>Sat, 19 Dec 2026 02:15:00 GMT</pubDate></item>"
              , "<item><title>Upper API</title><link>", httpsP, "ek.ox0.uk/API</link><pubDate>Sat, 19 Dec 2026 01:00:00 GMT</pubDate></item>"
              , "</channel></rss>"
              ])))
          u | "r2a.ox0.uk" `T.isInfixOf` u ->
            pure (Right (HttpResponse 200 [] (TE.encodeUtf8 $ T.concat
              [ "<rss><channel>"
              , "<item><title>Newer tags index</title><link>", httpsP, "r2a.ox0.uk/%74ags/</link><pubDate>Sat, 19 Dec 2026 03:00:00 GMT</pubDate></item>"
              , "<item><title>Upper API Research</title><link>", httpsP, "r2a.ox0.uk/%41PI</link><pubDate>Sat, 19 Dec 2026 02:30:00 GMT</pubDate></item>"
              , "</channel></rss>"
              ])))
          u | writingHost `T.isInfixOf` u ->
            pure (Right (HttpResponse 200 [] (TE.encodeUtf8 $ T.concat
              [ "<rss><channel>"
              , "<item><title>Korean Post</title><link>", httpsP, writingHost, "/post-ko/</link><pubDate>Sat, 19 Dec 2026 04:00:00 GMT</pubDate></item>"
              , "<item><title>English Post</title><link>", httpsP, writingHost, "/post-en/</link><pubDate>Sat, 19 Dec 2026 03:00:00 GMT</pubDate></item>"
              , "</channel></rss>"
              ])))
          _ -> pure (Right (HttpResponse 200 [] "<rss><channel></channel></rss>"))

  (bEpFail, _) <- collectCuratedData pol hardeningTransport Nothing (Just "fake-ep-token") Nothing Nothing
  assert "failed EP GraphQL with configured token emits 0 projects instead of owner-repo fallback"
    (omActiveProjects (csdOverview (ebSiteData bEpFail)) == 0 && not (null (ebWarnings bEpFail)))
  assert "older merged PR with short body is excluded from Impact Reports"
    (null (csdImpact (ebSiteData bEpFail)))
  assert "one card per source: timestamp picks the slash form, and locale grouping picks English for Writing"
    (let urls = map pubUrl (csdPublications (ebSiteData bEpFail))
     in (httpsP <> "ek.ox0.uk/api/") `elem` urls
          && ((httpsP <> "ek.ox0.uk/api") `notElem` urls)
          && (httpsP <> "r2a.ox0.uk/%41PI") `elem` urls
          && ((httpsP <> "r2a.ox0.uk/%74ags/") `notElem` urls)
          && (httpsP <> "blog.ox0.uk/post-en/") `elem` urls
          && ((httpsP <> "blog.ox0.uk/post-ko/") `notElem` urls))

  let writingLinksAtScanLimit n = do
        let capped = pol { polPublications = (polPublications pol) { pubMaxItemsPerFeed = n } }
        (bundle, _) <- collectCuratedData capped hardeningTransport Nothing Nothing Nothing Nothing
        pure [pubUrl card | card <- csdPublications (ebSiteData bundle), pubHost card == "blog.ox0.uk"]
  writingAtOne <- writingLinksAtScanLimit 1
  writingAtTwo <- writingLinksAtScanLimit 2
  assert "raw feed scan bounds admitted entries before locale pairing and one-card-per-source ranking"
    (writingAtOne == [httpsP <> "blog.ox0.uk/post-ko/"]
      && writingAtTwo == [httpsP <> "blog.ox0.uk/post-en/"])

  let unicodeWritingTransport = HttpTransport $ \req ->
        if (httpsP <> blogHost <> "/rss/") == hreqUrl req
          then pure (Right (HttpResponse 200 [] unicodeAtom))
          else runHttpRequest hardeningTransport req
  (bUnicodePub, _) <- collectCuratedData pol unicodeWritingTransport Nothing Nothing Nothing Nothing
  assert "collector admits the canonical URI of an ordinary localized Atom article"
    (case [pubUrl card | card <- csdPublications (ebSiteData bUnicodePub), pubHost card == blogHost] of
       [u] -> u `elem` [relativeUnicodeUrl, absoluteUnicodeUrl]
       _   -> False)

  let article port path = FeedEntry "News" (httpsP <> blogHost <> port <> path)
      older = article "" "/post" "2026-12-01"
      newer = article ":443" "/post" "2026-12-03"
      differentPort = article ":8443" "/post" "2026-12-02"
      english = article "" "/post-en/" "2026-12-01"
      englishUpdate = article "" "/post-en/" "2026-12-02"
      korean = article "" "/post-ko/" "2026-12-03"
      chosenEntries paired = sort . map feLink . deduplicateBilingualEntries paired
  assert "publication identity normalizes HTTPS default ports and keeps non-default ports"
    (chosenEntries False [older, differentPort, newer] == sort [feLink newer, feLink differentPort]
      && chosenEntries True [newer, differentPort, older] == sort [feLink newer, feLink differentPort]
      && deduplicateBilingualEntries False [older, article ":0443" "/post" ""] == [older])
  assert "newest duplicate wins within a locale while the English preference stays source-specific"
    (deduplicateBilingualEntries True [english, korean, englishUpdate] == [englishUpdate]
      && deduplicateBilingualEntries True [korean, englishUpdate, english] == [englishUpdate]
      && deduplicateBilingualEntries False [english, englishUpdate] == [englishUpdate])

  let directFeedEntry link = FeedEntry "Fixture title" link ""
      exactPaths = [httpsP <> "ek.ox0.uk/api", httpsP <> "ek.ox0.uk/api/", httpsP <> "ek.ox0.uk/API"]
      localePaths = [httpsP <> "blog.ox0.uk/post-ko/", httpsP <> "blog.ox0.uk/post-en/"]
      dedupUrls paired = map feLink . deduplicateBilingualEntries paired . map directFeedEntry
  assert "publication dedup preserves case and trailing slash for entries admitted to ranking"
    (sort (dedupUrls False exactPaths) == sort exactPaths)
  assert "locale opt-out retains both variants before the per-source cap"
    (sort (dedupUrls False localePaths) == sort localePaths
      && dedupUrls True localePaths == [httpsP <> "blog.ox0.uk/post-en/"])

  let collectWithPolicy policyText writingHost =
        case decodePolicyBytes (TE.encodeUtf8 policyText) of
          Left err -> putStrLn ("FAIL: locale-pairing fixture policy: " <> err) >> exitFailure
          Right (_, fixturePolicy) -> do
            (bundle, _) <- collectCuratedData fixturePolicy (hardeningTransportFor writingHost) Nothing Nothing Nothing Nothing
            pure (filter ((== writingHost) . pubHost) (csdPublications (ebSiteData bundle)))
      relocatedHost = "articles.ox0.uk"
      relocatedPolicy = T.replace "\"Writing\"" "\"Articles\"" (T.replace "blog.ox0.uk" relocatedHost rawPolicyText)
  optedOut <- collectWithPolicy (T.replace pairOn pairOff rawPolicyText) "blog.ox0.uk"
  assert "Writing display name and blog host neither imply nor override locale-pairing opt-out"
    (map pubUrl optedOut == [httpsP <> "blog.ox0.uk/post-ko/"])
  relocated <- collectWithPolicy relocatedPolicy relocatedHost
  assert "explicit locale-pairing opt-in survives display-name and hostname changes"
    (map pubUrl relocated == [httpsP <> relocatedHost <> "/post-en/"] && map pubSource relocated == ["Articles"])

  (bBadCommits, _) <- collectCuratedData pol hardeningTransport Nothing Nothing Nothing Nothing
  assert "malformed commit records and empty Marketplace payloads emit warnings and zero installs"
    (omTotalInstalls (csdOverview (ebSiteData bBadCommits)) == 0
      && any (\w -> "malformed commit" `T.isInfixOf` cwReason w) (ebWarnings bBadCommits))

  let commitPayload = BL.toStrict . Aeson.encode . map (\ts ->
        Aeson.object ["commit" Aeson..= Aeson.object
          [ "author" Aeson..= Aeson.object ["date" Aeson..= ts]
          , "message" Aeson..= (if ts > now then "Future work" else if ts == now then "Verify dashboard recovery <report>\nInternal detail" else "Previous change" :: T.Text)
          ]])
      mixedTimes = [now, addUTCTime (-86400) now, addUTCTime (-(86400 * 180)) now, addUTCTime 60 now]
      withSyntheticCommits times pageTwo = HttpTransport $ \req ->
        case hreqUrl req of
          u | "/commits?" `T.isInfixOf` u && "&page=1" `T.isSuffixOf` u ->
            pure (Right (HttpResponse 200 [] (commitPayload times)))
          u | "/commits?" `T.isInfixOf` u && "&page=2" `T.isSuffixOf` u -> pure pageTwo
          u | "/commits?" `T.isInfixOf` u -> pure (Left "unexpected further page")
          _ -> runHttpRequest mockCollectorTransport req
      collectSynthetic times pageTwo =
        let env = RuntimeEnv (withSyntheticCommits times pageTwo) (pure now) (const (pure ()))
        in collectCuratedDataWithEnv pol env (addUTCTime 60 now) Nothing Nothing Nothing Nothing
      focusEvidence bundle = map fcardHighlight (csdFocus (ebSiteData bundle))
  (mixedCommits, _) <- collectSynthetic mixedTimes (Left "unexpected further page")
  assert "Focus excludes old and future commit timestamps from published counts"
    (not (null (focusEvidence mixedCommits))
      && all (T.isInfixOf "2 commits in the last") (focusEvidence mixedCommits))
  assert "Focus selects the newest in-window commit subject, never its body or a future subject"
    (all ((== "Verify dashboard recovery <report>") . fcardRecentChange) (csdFocus (ebSiteData mixedCommits)))
  assert "Focus does not publish cumulative downloads"
    (not (any (T.isInfixOf "downloads") (focusEvidence mixedCommits)))
  let collectDatedFocus times = collectFocusPayload (commitPayload times)
      collectFocusPayload payload pushTime releaseTime =
        let iso ts = T.pack (formatTime defaultTimeLocale "%Y-%m-%dT%H:%M:%SZ" ts)
            datedRepos = TE.encodeUtf8 (T.replace nowIso (iso pushTime) (TE.decodeUtf8 reposJson))
            releaseBody :: UTCTime -> BS.ByteString
            releaseBody ts = BL.toStrict (Aeson.encode (Aeson.object
              [ "tag_name" Aeson..= ("v1.0.0" :: T.Text)
              , "draft" Aeson..= False
              , "prerelease" Aeson..= False
              , "published_at" Aeson..= ts
              ]))
            transport = HttpTransport $ \req -> case hreqUrl req of
              u | "/repos?type=owner" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] datedRepos))
              u | "/commits?" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] payload))
              u | "/releases/latest" `T.isInfixOf` u ->
                pure (Right (maybe (HttpResponse 404 [] "") (HttpResponse 200 [] . releaseBody) releaseTime))
              _ -> runHttpRequest mockCollectorTransport req
            env = RuntimeEnv transport (pure now) (const (pure ()))
        in collectCuratedDataWithEnv pol env (addUTCTime 60 now) Nothing Nothing Nothing Nothing
      allFocusScores score bundle =
        let cards = csdFocus (ebSiteData bundle)
        in not (null cards) && all ((== score) . fcardScoreMp) cards
      oldRelease = addUTCTime (negate (42 * 86400)) now
      stalePush = addUTCTime (negate (91 * 86400)) now
  (undatedFocus, _) <- collectFocusPayload "[{}]" now (Just now)
  (emptyFocus, _) <- collectDatedFocus [] now (Just now)
  assert "undated commit records are unavailable but a verified empty history is exact zero"
    (not (null (focusEvidence undatedFocus)) && not (null (focusEvidence emptyFocus))
      && all (T.isInfixOf "commit activity unavailable") (focusEvidence undatedFocus)
      && all (T.isInfixOf "0 commits in the last") (focusEvidence emptyFocus))
  (sameDayFocus, _) <- collectDatedFocus [now, now] now Nothing
  (twoDayFocus, _) <- collectDatedFocus [now, addUTCTime (-86400) now] now Nothing
  assert "Focus rewards and decays independent observed commit days"
    (allFocusScores 2400 sameDayFocus && allFocusScores 2791 twoDayFocus)
  (oldReleaseWithFreshPush, _) <- collectDatedFocus [] now (Just oldRelease)
  (oldReleaseWithStalePush, _) <- collectDatedFocus [] stalePush (Just oldRelease)
  (freshReleaseWithStalePush, _) <- collectDatedFocus [] stalePush (Just now)
  assert "unrelated repository pushes cannot refresh or suppress stable release evidence"
    (allFocusScores 750 oldReleaseWithFreshPush
      && allFocusScores 750 oldReleaseWithStalePush
      && allFocusScores 3000 freshReleaseWithStalePush)

  -- The first page alone reaches the score cap. Author dates need not
  -- follow page order, so a later page can still change the public subject.
  let saturatedTimes = concatMap (\day -> replicate 5 (addUTCTime (negate (fromIntegral day) * 86400) now)) [1 .. 20 :: Int]
  (saturatedCommits, _) <- collectSynthetic saturatedTimes (Right (HttpResponse 200 [] (commitPayload [now])))
  assert "Focus still finds a newer safe subject after score saturation"
    (allFocusScores 6000 saturatedCommits
      && all (T.isInfixOf "101 commits in the last") (focusEvidence saturatedCommits)
      && all ((== "Verify dashboard recovery <report>") . fcardRecentChange) (csdFocus (ebSiteData saturatedCommits))
      && not (any (T.isInfixOf "unexpected further page" . cwReason) (ebWarnings saturatedCommits)))
  (partialCommits, _) <- collectSynthetic saturatedTimes (Left "second page unavailable")
  assert "a failed page after saturation preserves the lower bound, safe subject and warning"
    (allFocusScores 6000 partialCommits
      && all (T.isInfixOf "100+ commits in the last") (focusEvidence partialCommits)
      && all ((== "Previous change") . fcardRecentChange) (csdFocus (ebSiteData partialCommits))
      && any (T.isInfixOf "second page unavailable" . cwReason) (ebWarnings partialCommits))

  let recentEntry :: Int -> UTCTime -> T.Text -> Aeson.Value
      recentEntry i ts msg = Aeson.object
        [ "sha" Aeson..= T.justifyRight 40 '0' (T.pack (show i))
        , "commit" Aeson..= Aeson.object
            [ "author" Aeson..= Aeson.object ["date" Aeson..= ts]
            , "message" Aeson..= msg
            ]
        ]
      overlap = recentEntry 1 (addUTCTime (-10) now) "Safe public work"
      firstPage = recentEntry 100 now "Change at stats.ox0.uk" :
        map (\i -> recentEntry i (addUTCTime (-10) now) "Safe public work") [1 .. 99]
      secondPage = [overlap, recentEntry 101 (addUTCTime (-20) now) "Earlier public work"]
      overlapTransport = HttpTransport $ \req -> case hreqUrl req of
        u | "/commits?" `T.isInfixOf` u && "&page=1" `T.isSuffixOf` u ->
            pure (Right (HttpResponse 200 [] (BL.toStrict (Aeson.encode firstPage))))
        u | "/commits?" `T.isInfixOf` u && "&page=2" `T.isSuffixOf` u ->
            pure (Right (HttpResponse 200 [] (BL.toStrict (Aeson.encode secondPage))))
        _ -> runHttpRequest mockCollectorTransport req
      overlapEnv = RuntimeEnv overlapTransport (pure now) (const (pure ()))
  (overlappingCommits, _) <- collectCuratedDataWithEnv pol overlapEnv (addUTCTime 60 now) Nothing Nothing Nothing Nothing
  assert "Focus counts one commit once across adjacent pages, without collapsing shared timestamps"
    (not (null (focusEvidence overlappingCommits))
      && all (T.isInfixOf "101 commits in the last") (focusEvidence overlappingCommits))
  assert "Focus skips a forbidden recent subject and keeps earlier safe activity"
    (all ((== "Safe public work") . fcardRecentChange) (csdFocus (ebSiteData overlappingCommits)))

  let capPage = concatMap (\day -> replicate day (addUTCTime (negate (fromIntegral (day `mod` 10)) * 86400) now)) [1, 2, 97 :: Int]
      collectCapped withRelease =
        let transport = HttpTransport $ \req -> case hreqUrl req of
              u | "/commits?" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] (commitPayload capPage)))
              u | "/releases/latest" `T.isInfixOf` u && not withRelease -> pure (Right (HttpResponse 404 [] ""))
              _ -> runHttpRequest mockCollectorTransport req
            env = RuntimeEnv transport (pure now) (const (pure ()))
        in collectCuratedDataWithEnv pol env (addUTCTime 60 now) Nothing Nothing Nothing Nothing
      capUnresolved = any (T.isInfixOf "5-page cap" . cwReason) . ebWarnings
  (cappedWithRelease, _) <- collectCapped True
  (cappedWithoutRelease, _) <- collectCapped False
  assert "bounded commit history is unresolved only if verified bonuses leave room for a higher score"
    (not (capUnresolved cappedWithRelease) && capUnresolved cappedWithoutRelease
      && any (T.isInfixOf "500+ commits") (focusEvidence cappedWithRelease))

  let badCursorEpResp = TE.encodeUtf8 "{\"data\":{\"user\":{\"projectV2\":{\"items\":{\"pageInfo\":{\"hasNextPage\":true,\"endCursor\":null},\"nodes\":[{\"content\":{\"repository\":{\"name\":\"alpha-tool\",\"nameWithOwner\":\"luceat-lux-vestra/alpha-tool\",\"isPrivate\":false}},\"fieldValues\":{\"pageInfo\":{\"hasNextPage\":false},\"nodes\":[]}}]}}}}}"
      badCursorTransport = HttpTransport $ \req ->
        if "/graphql" `T.isInfixOf` hreqUrl req
          then pure (Right (HttpResponse 200 [] badCursorEpResp))
          else runHttpRequest mockCollectorTransport req
  (bBadCursor, _) <- collectCuratedData pol badCursorTransport Nothing (Just "fake-ep-token") Nothing Nothing
  assert "EP pagination with hasNextPage=true and null endCursor emits warning"
    (any (\w -> "endCursor" `T.isInfixOf` cwReason w) (ebWarnings bBadCursor))

  -- 33. Regression: Live visibility confirmation cap (>20 missing live repos) blocks retention without claiming confirmed loss
  let manyLinksHtml = TE.encodeUtf8 $ T.concat
        [ "<a href=\"" <> httpsP <> ghHost <> "luceat-lux-vestra/missing-" <> T.pack (show i) <> "\">m</a>"
        | i <- [1 .. 22 :: Int]
        ]
      capTransport = HttpTransport $ \req ->
        case hreqUrl req of
          u | u == oxBase -> pure (Right (HttpResponse 200 [("last-modified", recentHttpDate)] (pasIndexHtml art <> manyLinksHtml)))
          u | u == oxBase <> "styles.css" -> pure (Right (HttpResponse 200 [] (pasStylesCss art)))
          u | u == oxBase <> "robots.txt" -> pure (Right (HttpResponse 200 [] (pasRobotsTxt art)))
          u | u == oxBase <> "sitemap.xml" -> pure (Right (HttpResponse 200 [] (pasSitemapXml art)))
          u | Just rel <- T.stripPrefix oxBase u
            , Just bs <- Map.lookup (T.unpack rel) (pasAssets art) -> pure (Right (HttpResponse 200 [] bs))
          u | "/repos/luceat-lux-vestra/missing-" `T.isInfixOf` u ->
            let rName = T.takeWhile (/= '?') (snd (T.breakOnEnd "/repos/luceat-lux-vestra/" u))
            in pure (Right (HttpResponse 200 [] (TE.encodeUtf8 $ T.concat
              [ "{\"id\":999,\"name\":\"", rName, "\",\"html_url\":\"", httpsP, ghHost, "luceat-lux-vestra/", rName, "\","
              , "\"description\":\"ok\",\"language\":\"Rust\",\"homepage\":null,\"topics\":[],\"stargazers_count\":1,"
              , "\"pushed_at\":\"", nowIso, "\",\"archived\":false,\"fork\":false,\"private\":false}"
              ])))
          _ -> runHttpRequest mockCollectorTransport req
  eCapRun <- withTempDir "ox0-test-vis-cap" $ \tmpDir ->
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage") Nothing capTransport Nothing Nothing
  case eCapRun of
    Left err -> putStrLn ("FAIL: vis-cap test: " <> err) >> exitFailure
    Right rec ->
      assert "confirmation cap overflow blocks retention (degraded, not retained or safe_shell)"
        (rcMode rec == "degraded" && not (rcDeploy rec))

  -- 34. Regression (Task 1): Dedicated SafeShell path on confirmed loss + invalid normal candidate,
  --     Cold 404 bootstrap bytes, and transient outage retention bytes.
  let badNormalVisLossTransport = HttpTransport $ \req ->
        case hreqUrl req of
          u | u == oxBase -> pure (Right (HttpResponse 200 [("last-modified", recentHttpDate)] (pasIndexHtml art <> liveHtmlWithVanished)))
          u | u == oxBase <> "styles.css" -> pure (Right (HttpResponse 200 [] (pasStylesCss art)))
          u | u == oxBase <> "robots.txt" -> pure (Right (HttpResponse 200 [] (pasRobotsTxt art)))
          u | u == oxBase <> "sitemap.xml" -> pure (Right (HttpResponse 200 [] (pasSitemapXml art)))
          u | Just rel <- T.stripPrefix oxBase u
            , Just bs <- Map.lookup (T.unpack rel) (pasAssets art) -> pure (Right (HttpResponse 200 [] bs))
          u | "/repos?type=owner" `T.isInfixOf` u ->
            pure (Right (HttpResponse 200 [] (TE.encodeUtf8 $ T.concat
              [ "[{\"id\":101,\"name\":\"alpha-tool\",\"html_url\":\"http://insecure.example/alpha-tool\","
              , "\"description\":\"Clean tool\",\"language\":\"Kotlin\",\"homepage\":null,\"topics\":[],\"stargazers_count\":20,"
              , "\"pushed_at\":\"", nowIso, "\",\"archived\":false,\"fork\":false,\"private\":false}]"
              ])))
          u | "/repos/luceat-lux-vestra/vanished-repo" `T.isInfixOf` u -> pure (Right (HttpResponse 404 [] "Not Found"))
          _ -> pure (Left "unexpected enrichment call after confirmed visibility loss")
  (eVisBad, visBadBytes) <- withTempDir "ox0-test-safeshell-bytes" $ \tmpDir -> do
    let stageDir = tmpDir </> "stage"
    res <- runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" stageDir Nothing badNormalVisLossTransport Nothing Nothing
    staged <- loadPublicArtifacts maxLiveBytes stageDir
    pure (res, staged)
  case (eVisBad, visBadBytes) of
    (Right rec, Right stagedArt) -> do
      assert "confirmed loss + invalid normal candidate still stages SafeShell with deploy=True"
        (rcMode rec == "safe_shell" && rcDeploy rec)
      assert "staged SafeShell passes full 4-file contract validation"
        (case validatePublicSite pol stagedArt of Right () -> True; Left _ -> False)
      let stagedHtml = TE.decodeUtf8 (pasIndexHtml stagedArt)
      assert "staged SafeShell omits collected cards/repos and uses approved static links only"
        (not ("alpha-tool" `T.isInfixOf` stagedHtml)
          && not ("insecure.example" `T.isInfixOf` stagedHtml)
          && ("Public sync pending" `T.isInfixOf` stagedHtml)
          && ((httpsP <> ghHost <> "luceat-lux-vestra") `T.isInfixOf` stagedHtml))
    (Left err, _) -> putStrLn ("FAIL: Task 1 SafeShell run: " <> err) >> exitFailure
    (_, Left err) -> putStrLn ("FAIL: Task 1 SafeShell load: " <> err) >> exitFailure

  (eBootBytes, bootArt) <- withTempDir "ox0-test-boot-bytes" $ \tmpDir -> do
    let stageDir = tmpDir </> "stage"
    res <- runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" stageDir Nothing coldBootTransport Nothing Nothing
    staged <- loadPublicArtifacts maxLiveBytes stageDir
    pure (res, staged)
  case (eBootBytes, bootArt, renderSafeShell pol tmplTxt cssRaw siteAssets) of
    (Right rec, Right stagedArt, Right expectedShell) ->
      assert "cold 404 bootstrap stages exact dedicated SafeShell 4-file bytes"
        (rcMode rec == "safe_shell" && rcDeploy rec && stagedArt == expectedShell)
    _ -> putStrLn "FAIL: cold 404 SafeShell byte verification" >> exitFailure

  -- 35. Regression (Task 2): Two-phase Focus state commit (published A -> failed candidate B -> restores A)
  --     plus exact-match no-op fresh run avoids deploy and commits state directly.
  let twoPhaseReposJson = TE.encodeUtf8 $ T.concat
        [ "[{\"id\":202,\"name\":\"beta-tool\",\"html_url\":\"", httpsP, ghHost, "luceat-lux-vestra/beta-tool\","
        , "\"description\":\"Beta systems tool\",\"language\":\"Kotlin\",\"homepage\":null,\"topics\":[\"systems\"],\"stargazers_count\":50,"
        , "\"pushed_at\":\"", nowIso, "\",\"archived\":false,\"fork\":false,\"private\":false},"
        , "{\"id\":101,\"name\":\"oxide-batch\",\"html_url\":\"", httpsP, ghHost, "luceat-lux-vestra/oxide-batch\","
        , "\"description\":\"Batch engine\",\"language\":\"Kotlin\",\"homepage\":null,\"topics\":[\"systems\"],\"stargazers_count\":10,"
        , "\"pushed_at\":\"", nowIso, "\",\"archived\":false,\"fork\":false,\"private\":false}]"
        ]
      mkLiveRefTransport liveArtRef = HttpTransport $ \req ->
        case hreqUrl req of
          u | u == oxBase -> do
            la <- readIORef liveArtRef
            pure (Right (HttpResponse 200 [("last-modified", recentHttpDate)] (pasIndexHtml la)))
          u | u == oxBase <> "styles.css" -> do
            la <- readIORef liveArtRef
            pure (Right (HttpResponse 200 [] (pasStylesCss la)))
          u | u == oxBase <> "robots.txt" -> do
            la <- readIORef liveArtRef
            pure (Right (HttpResponse 200 [] (pasRobotsTxt la)))
          u | u == oxBase <> "sitemap.xml" -> do
            la <- readIORef liveArtRef
            pure (Right (HttpResponse 200 [] (pasSitemapXml la)))
          u | Just rel <- T.stripPrefix oxBase u
            , "assets/" `T.isPrefixOf` rel -> do
            la <- readIORef liveArtRef
            case Map.lookup (T.unpack rel) (pasAssets la) of
              Just bs -> pure (Right (HttpResponse 200 [] bs))
              Nothing -> pure (Right (HttpResponse 404 [] "Not found"))
          u | "/repos?type=owner" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] twoPhaseReposJson))
          u | "/commits?" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] commitsJson))
          u | "/readme" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "README"))
          u | "/releases/latest" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] (TE.encodeUtf8 ("{\"tag_name\":\"v2.0.0\",\"draft\":false,\"prerelease\":false,\"published_at\":\"" <> nowIso <> "\"}"))))
          u | Just rName <- T.stripPrefix (httpsP <> "api.github.com/repos/luceat-lux-vestra/") u
            , not (T.null rName), not ("/" `T.isInfixOf` rName) ->
            pure (Right (HttpResponse 200 [] (TE.encodeUtf8 $ T.concat
              [ "{\"id\":888,\"name\":\"", rName, "\",\"html_url\":\"", httpsP, ghHost, "luceat-lux-vestra/", rName, "\","
              , "\"description\":\"Live repo\",\"language\":\"Kotlin\",\"homepage\":null,\"topics\":[],\"stargazers_count\":10,"
              , "\"pushed_at\":\"", nowIso, "\",\"archived\":false,\"fork\":false,\"private\":false}"
              ])))
          u | "/search/issues" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "{\"total_count\":0,\"incomplete_results\":false,\"items\":[]}"))
          _ -> pure (Right (HttpResponse 200 [] "<rss><channel></channel></rss>"))

  withTempDir "ox0-test-two-phase-state" $ \tmpDir -> do
    -- Published A has the same repository universe as the two-phase fixture.
    -- The checked-in site snapshot has extra historical repo links whose
    -- recovery would change B's input inventory, not its publication state.
    Right publishedA <- pure (renderPublicSite pol tmplTxt cssRaw siteAssets maliciousData)
    liveArtRef <- newIORef publishedA
    let stateA = PersistedFocusState
          { pfsObservedDay         = addDays (-1) (utctDay now)
          , pfsSelected            = [101]
          , pfsChallenge           = Just (PersistedChallenge 202 101 1)
          , pfsLastFreshUtc        = Just (addUTCTime (-7200) now)
          , pfsLastFreshHtmlSha256 = Just (sha256Hex (pasIndexHtml publishedA))
          }
        committedPath = tmpDir </> "committed-state.json"
        proposedPath  = tmpDir </> "proposed-state.json"
        stageBDir     = tmpDir </> "stage-b"
        stageCDir     = tmpDir </> "stage-c"
        stageNoopDir  = tmpDir </> "stage-noop"
        noSleepEnv    = RuntimeEnv (mkLiveRefTransport liveArtRef) (pure now) (const (pure ()))
    let stateBytes = BL.toStrict (Aeson.encode stateA)
        aliasPath = tmpDir </> "proposed-alias.json"
    BS.writeFile committedPath stateBytes
    createFileLink committedPath aliasPath
    eAlias <- runCurateAndStageWithState "../config/curation.json" "../templates/index.html" "../site/styles.css" stageBDir (Just committedPath) (Just aliasPath) noSleepEnv Nothing Nothing
    assert "curation refuses a proposed state alias before staging or changing committed bytes"
      (case eAlias of Left err -> "must be distinct" `T.isInfixOf` T.pack err; Right _ -> False)
    aliasReadback <- BS.readFile committedPath
    aliasStageExists <- doesDirectoryExist stageBDir
    assert "alias rejection preserves committed state without creating an artifact"
      (aliasReadback == stateBytes && not aliasStageExists)
    eVerifyAlias <- runVerifyLiveAndCommit "../config/curation.json" stageBDir (Just aliasPath) (Just committedPath) noSleepEnv
    assert "verify-live rejects aliased state outputs"
      (case eVerifyAlias of Left err -> "must be distinct" `T.isInfixOf` T.pack err; Right _ -> False)
    eMissing <- runVerifyLiveAndCommit "../config/curation.json" stageBDir (Just proposedPath) (Just committedPath) noSleepEnv
    assert "verify-live with an explicit but missing proposal fails before live reads"
      (case eMissing of Left err -> "proposed Focus state is missing" `T.isInfixOf` T.pack err; Right _ -> False)

    let commandInput = tmpDir </> "template.html"
    BS.writeFile commandInput "do not replace"
    eInputAlias <- runCurateAndStageWithState "../config/curation.json" commandInput "../site/styles.css" stageBDir (Just committedPath) (Just commandInput) noSleepEnv Nothing Nothing
    sourceAfter <- BS.readFile commandInput
    assert "curation rejects state outputs that alias a command input"
      (case eInputAlias of
         Left err -> sourceAfter == "do not replace" && "alias a command input" `T.isInfixOf` T.pack err
         Right _ -> False)
    eVerifyInputAlias <- runVerifyLiveAndCommit commandInput stageBDir (Just proposedPath) (Just commandInput) noSleepEnv
    assert "live verification rejects using the input policy as committed-state output"
      (case eVerifyInputAlias of
         Left err -> "alias a command input" `T.isInfixOf` T.pack err
         Right _ -> False)

    eRunB <- runCurateAndStageWithState "../config/curation.json" "../templates/index.html" "../site/styles.css" stageBDir (Just committedPath) (Just proposedPath) noSleepEnv Nothing Nothing
    case eRunB of
      Left err -> putStrLn ("FAIL: Task 2 run B: " <> err) >> exitFailure
      Right recB -> do
        assert ("fresh deploy B stages without committing state yet: " <> show (rcMode recB, rcWarnings recB))
          (rcMode recB == "fresh" && rcDeploy recB && not (rcStateCommitted recB))
        propEx <- doesFileExist proposedPath
        assert "fresh deploy B writes proposed state file" propEx
        rawCommitAfterB <- BS.readFile committedPath
        assert "committed state A (selection, challenge, timestamp) is preserved before live verification"
          (decodeStrictJson 65536 rawCommitAfterB == Right stateA)

        eValidProposal <- runValidateProposedState "../config/curation.json" stageBDir proposedPath
        assert "preflight accepts a matching proposal without changing committed Focus state" (eValidProposal == Right ())
        let wrongProposal = tmpDir </> "wrong-proposed.json"
        BS.writeFile wrongProposal stateBytes
        eWrongProposal <- runValidateProposedState "../config/curation.json" stageBDir wrongProposal
        assert "preflight rejects a proposal bound to different public bytes" (case eWrongProposal of Left _ -> True; Right _ -> False)
        afterPreflight <- BS.readFile committedPath
        assert "proposal preflight never changes the already committed state" (afterPreflight == stateBytes)

        Right candidateB <- loadPublicArtifacts maxLiveBytes stageBDir
        let alternateStage = tmpDir </> "style-only-candidate"
            alternateArt = candidateB { pasStylesCss = pasStylesCss candidateB <> "\n" }
        Right _ <- stagePublicArtifacts alternateStage alternateArt
        eWrongManifest <- runValidateProposedState "../config/curation.json" alternateStage proposedPath
        assert "proposal identity rejects same index and different companion bytes"
          (case eWrongManifest of Left _ -> True; Right _ -> False)

        eFailVerify <- runVerifyLiveAndCommit "../config/curation.json" stageBDir (Just proposedPath) (Just committedPath) noSleepEnv
        assert "failed live read-back rejects promotion" (case eFailVerify of Left _ -> True; Right _ -> False)
        rawCommitAfterFail <- BS.readFile committedPath
        assert "failed live read-back preserves committed state A"
          (decodeStrictJson 65536 rawCommitAfterFail == Right stateA)

        eRunC <- runCurateAndStageWithState "../config/curation.json" "../templates/index.html" "../site/styles.css" stageCDir (Just committedPath) (Just proposedPath) noSleepEnv Nothing Nothing
        case eRunC of
          Left err -> putStrLn ("FAIL: Task 2 run C: " <> err) >> exitFailure
          Right recC -> do
            assert "next run after failed deploy B restores A and stages cleanly"
              (rcMode recC == "fresh" && rcDeploy recC && not (rcStateCommitted recC))
            Right stagedBArt <- loadPublicArtifacts maxLiveBytes stageCDir
            Right firstCandidate <- loadPublicArtifacts maxLiveBytes stageBDir
            assert "failed publish does not change next staged candidate bytes" (firstCandidate == stagedBArt)
            writeIORef liveArtRef stagedBArt
            let changingLive = HttpTransport $ \req -> do
                  response <- runHttpRequest (reTransport noSleepEnv) req
                  when (hreqUrl req == oxBase <> "sitemap.xml") (writeIORef liveArtRef publishedA)
                  pure response
                changingEnv = noSleepEnv { reTransport = changingLive }
            eMixedObservation <- runVerifyLiveAndCommit "../config/curation.json" stageCDir (Just proposedPath) (Just committedPath) changingEnv
            afterMixed <- BS.readFile committedPath
            assert "post-deploy index reread rejects a visible revision change and preserves state"
              (case eMixedObservation of Left _ -> afterMixed == stateBytes; Right _ -> False)
            writeIORef liveArtRef stagedBArt
            eOkVerify <- runVerifyLiveAndCommit "../config/curation.json" stageCDir (Just proposedPath) (Just committedPath) noSleepEnv
            assert "live read-back matching all 4 files promotes proposed state" (eOkVerify == Right ())
            rawCommittedB <- BS.readFile committedPath
            assert "committed state now binds to verified live index.html SHA-256"
              (case decodeStrictJson 65536 rawCommittedB :: Either String PersistedFocusState of
                 Right st -> pfsLastFreshHtmlSha256 st == Just (sha256Hex (pasIndexHtml stagedBArt))
                 Left _   -> False)

            eNoop <- runCurateAndStageWithState "../config/curation.json" "../templates/index.html" "../site/styles.css" stageNoopDir (Just committedPath) (Just proposedPath) noSleepEnv Nothing Nothing
            case eNoop of
              Left err -> putStrLn ("FAIL: Task 2 exact-match no-op: " <> err) >> exitFailure
              Right recN ->
                assert ("exact-match fresh no-op skips deploy and commits state directly: " <> show ((rcMode recN, rcDeploy recN, rcExactMatch recN), rcWarnings recN))
                  (rcMode recN == "fresh" && not (rcDeploy recN) && rcExactMatch recN && rcStateCommitted recN)
            -- Only the closing index read can observe a change after
            -- the second sitemap. All four earlier responses still match.
            forM_ ["drift", "timeout"] $ \failure -> do
              sitemapReads <- newIORef (0 :: Int)
              let closingTransport = HttpTransport $ \req -> do
                    seen <- readIORef sitemapReads
                    if hreqUrl req == oxBase && seen >= 2
                      then if failure == "drift"
                             then pure (Right (HttpResponse 200 [] (pasIndexHtml publishedA)))
                             else pure (Left "closing read timed out")
                      else do
                        when (hreqUrl req == oxBase <> "sitemap.xml") (modifyIORef' sitemapReads (+ 1))
                        runHttpRequest (reTransport noSleepEnv) req
                  closingEnv = noSleepEnv { reTransport = closingTransport }
              beforeClosing <- BS.readFile committedPath
              eClosing <- runCurateAndStageWithState "../config/curation.json" "../templates/index.html" "../site/styles.css"
                (tmpDir </> ("stage-closing-" <> failure)) (Just committedPath) (Just proposedPath) closingEnv Nothing Nothing
              afterClosing <- BS.readFile committedPath
              assert ("fresh no-op rejects a closing index " <> failure <> " without committing or deploying")
                (case eClosing of
                   Right receipt -> rcMode receipt == "degraded" && not (rcExactMatch receipt || rcDeploy receipt || rcStateCommitted receipt)
                                    && afterClosing == beforeClosing
                   Left _ -> False)
            let driftStage = tmpDir </> "stage-live-drift"
                driftTransport = HttpTransport $ \req -> do
                  result <- runHttpRequest (reTransport noSleepEnv) req
                  when ("/repos?type=owner" `T.isInfixOf` hreqUrl req) $
                    writeIORef liveArtRef publishedA
                  pure result
                driftEnv = noSleepEnv { reTransport = driftTransport }
            eDrift <- runCurateAndStageWithState "../config/curation.json" "../templates/index.html" "../site/styles.css" driftStage (Just committedPath) (Just proposedPath) driftEnv Nothing Nothing
            committedAfterDrift <- BS.readFile committedPath
            assert "live changes during collection prevent an exact-match state commit"
              (case eDrift of
                Right recD -> rcDeploy recD && not (rcExactMatch recD)
                  && not (rcStateCommitted recD) && committedAfterDrift == rawCommittedB
                Left _ -> False)
            writeIORef liveArtRef stagedBArt

            -- Compare the stateless candidate against itself, independent of
            -- the committed Focus selection used by the previous assertions.
            let statelessStage = tmpDir </> "stage-stateless"
            Right statelessCandidate <- runCurateAndStageWithState "../config/curation.json" "../templates/index.html" "../site/styles.css" statelessStage Nothing Nothing noSleepEnv Nothing Nothing
            assert "stateless candidate is fresh" (rcMode statelessCandidate == "fresh")
            Right statelessArtifact <- loadPublicArtifacts maxLiveBytes statelessStage
            writeIORef liveArtRef statelessArtifact
            eStateless <- runCurateAndStageWithState "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage-stateless-noop") Nothing Nothing noSleepEnv Nothing Nothing
            assert "stateless exact-match curation does not claim to persist Focus state"
              (case eStateless of
                Right recS -> rcMode recS == "fresh" && rcExactMatch recS && not (rcStateCommitted recS)
                Left _ -> False)

  -- 36. Regression (Task 3): Fake-clock end-to-end collection budget across slow multi-repo collection
  --     and crates.io pacing delays; plus confirmed-loss short-circuit reaching staging before timeout.
  fakeClockRef <- newIORef now
  crateCallsRef <- newIORef (0 :: Int)
  sleepCallsRef <- newIORef (0 :: Int)
  let advanceFake sec = atomicModifyIORef' fakeClockRef (\t -> (addUTCTime (realToFrac (sec :: Double)) t, ()))
      fiveRustReposJson = TE.encodeUtf8 $ T.concat
        [ "["
        , T.intercalate ","
            [ T.concat
                [ "{\"id\":", T.pack (show i), ",\"name\":\"rust-proj-", T.pack (show i)
                , "\",\"html_url\":\"", httpsP, ghHost, "luceat-lux-vestra/rust-proj-", T.pack (show i)
                , "\",\"description\":\"Rust tool\",\"language\":\"Rust\",\"homepage\":null,\"topics\":[],\"stargazers_count\":15,"
                , "\"pushed_at\":\"", nowIso, "\",\"archived\":false,\"fork\":false,\"private\":false}"
                ]
            | i <- [1 .. 5 :: Int]
            ]
        , "]"
        ]
      slowMultiRepoTransport = HttpTransport $ \req ->
        case hreqUrl req of
          u | "/repos?type=owner" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] fiveRustReposJson))
          u | "/commits?" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] commitsJson))
          u | "/readme" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "README"))
          u | "/releases/latest" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] (TE.encodeUtf8 ("{\"tag_name\":\"v1.0.0\",\"draft\":false,\"prerelease\":false,\"published_at\":\"" <> nowIso <> "\"}"))))
          u | "/api/v1/crates/" `T.isInfixOf` u -> do
            modifyIORef' crateCallsRef (+1)
            advanceFake 1.5
            pure (Right (HttpResponse 404 [] "not found"))
          u | "/search/issues" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "{\"total_count\":0,\"incomplete_results\":false,\"items\":[]}"))
          _ -> pure (Right (HttpResponse 200 [] "<rss><channel></channel></rss>"))
      fakeEnv = RuntimeEnv
        { reTransport = slowMultiRepoTransport
        , reGetTime   = readIORef fakeClockRef
        , reDelay     = \us -> modifyIORef' sleepCallsRef (+1) >> advanceFake (fromIntegral us / 1000000.0)
        }
      tightDeadline = addUTCTime 6 now
  (bBudget, _) <- collectCuratedDataWithEnv pol fakeEnv tightDeadline Nothing Nothing Nothing Nothing
  cCalls <- readIORef crateCallsRef
  sCalls <- readIORef sleepCallsRef
  assert "fake-clock shared budget halts adoption after exercising crates.io requests and pacing"
    (omActiveProjects (csdOverview (ebSiteData bBudget)) == 5
      && ebCollectionStatus bBudget == CollectionBudgetExhausted
      && cCalls == 3 && sCalls == 2)

  -- With one live repository missing from discovery, exhaust the budget
  -- inside that final confirmation (there is no next iteration to detect it).
  confirmationTimeoutRef <- newIORef Nothing
  let collectFinalConfirmation atCutoff result = do
        writeIORef fakeClockRef now
        let transport = HttpTransport $ \req ->
              case hreqUrl req of
                u | "/repos?type=owner" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "[]"))
                u | u == httpsP <> "api.github.com/repos/luceat-lux-vestra/vanished-repo" -> do
                  let timeoutUs = hreqTimeoutMicro req
                  writeIORef confirmationTimeoutRef (Just timeoutUs)
                  when atCutoff (advanceFake (fromIntegral timeoutUs / 1000000.0))
                  pure result
                _ -> pure (Left "unneeded request after final visibility confirmation")
            env = fakeEnv { reTransport = transport }
        fst <$> collectCuratedDataWithEnv pol env tightDeadline Nothing Nothing Nothing (Just liveHtmlWithVanished)
      privateRepo = TE.encodeUtf8 $ T.concat
        [ "{\"id\":1001,\"name\":\"vanished-repo\",\"html_url\":\""
        , httpsP, ghHost, "luceat-lux-vestra/vanished-repo\",\"archived\":false,\"fork\":false,\"private\":true}"
        ]
      notFound = Right (HttpResponse 404 [] "Not Found")
      nowPrivate = Right (HttpResponse 200 [] privateRepo)
      uncertainAtDeadline bundle =
        ebCollectionStatus bundle == CollectionBudgetExhausted
          && ebVisibilityUncertain bundle
          && not (ebVisibilityFailure bundle)
  bFinalConfirmation <- collectFinalConfirmation True (Left "HTTPS request/body timed out after 6000000us")
  confirmationTimeout <- readIORef confirmationTimeoutRef
  assert "final live visibility timeout at the shared deadline is uncertain, not a confirmed loss"
    (confirmationTimeout == Just 6000000 && uncertainAtDeadline bFinalConfirmation
      && any (T.isSuffixOf "HTTPS request timed out" . cwReason) (ebWarnings bFinalConfirmation))
  lateNotFound <- collectFinalConfirmation True notFound
  latePrivate <- collectFinalConfirmation True nowPrivate
  assert "responses received at the collection cutoff cannot confirm a newly private or missing link"
    (uncertainAtDeadline lateNotFound && uncertainAtDeadline latePrivate
      && any (T.isSuffixOf "HTTP 404" . cwReason) (ebWarnings lateNotFound))
  privateWithinBudget <- collectFinalConfirmation False nowPrivate
  assert "a successfully decoded private repository inside the budget still confirms loss"
    (ebVisibilityFailure privateWithinBudget && not (ebVisibilityUncertain privateWithinBudget))

  writeIORef fakeClockRef now
  let finalSearchTransport = HttpTransport $ \req ->
        case hreqUrl req of
          u | "/repos?type=owner" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] "[]"))
          u | "/search/issues" `T.isInfixOf` u -> do
            advanceFake 6
            pure (Right (HttpResponse 200 [] "{\"total_count\":0,\"incomplete_results\":false,\"items\":[]}"))
          _ -> pure (Right (HttpResponse 200 [] "<rss><channel></channel></rss>"))
      finalSearchEnv = fakeEnv { reTransport = finalSearchTransport }
  (bCompletedAtCutoff, _) <- collectCuratedDataWithEnv pol finalSearchEnv tightDeadline Nothing Nothing Nothing Nothing
  assert "even warning-free evidence observed at the collection cutoff is not fresh"
    (null (ebWarnings bCompletedAtCutoff) && ebCollectionStatus bCompletedAtCutoff == CollectionBudgetExhausted)

  writeIORef fakeClockRef now
  enrichCalledRef <- newIORef False
  let slowVisLossTransport = HttpTransport $ \req -> do
        advanceFake 1.0
        case hreqUrl req of
          u | u == oxBase -> pure (Right (HttpResponse 200 [("last-modified", recentHttpDate)] (pasIndexHtml art <> liveHtmlWithVanished)))
          u | u == oxBase <> "styles.css" -> pure (Right (HttpResponse 200 [] (pasStylesCss art)))
          u | u == oxBase <> "robots.txt" -> pure (Right (HttpResponse 200 [] (pasRobotsTxt art)))
          u | u == oxBase <> "sitemap.xml" -> pure (Right (HttpResponse 200 [] (pasSitemapXml art)))
          u | Just rel <- T.stripPrefix oxBase u
            , Just bs <- Map.lookup (T.unpack rel) (pasAssets art) -> pure (Right (HttpResponse 200 [] bs))
          u | "/repos?type=owner" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] fiveRustReposJson))
          u | u == httpsP <> "api.github.com/repos/luceat-lux-vestra/vanished-repo" ->
            pure (Right (HttpResponse 404 [] "Not Found"))
          u | Just rName <- T.stripPrefix (httpsP <> "api.github.com/repos/luceat-lux-vestra/") u
            , not (T.null rName), not ("/" `T.isInfixOf` rName) ->
            -- These are live-link confirmation reads, not enrichment.
            pure (Right (HttpResponse 503 [] "temporarily unavailable"))
          _ -> writeIORef enrichCalledRef True >> pure (Left "enrichment should be skipped on confirmed loss")
      slowVisEnv = RuntimeEnv slowVisLossTransport (readIORef fakeClockRef) (\us -> advanceFake (fromIntegral us / 1000000.0))
  eSlowLoss <- withTempDir "ox0-test-slow-visloss" $ \tmpDir ->
    runCurateAndStageWithState "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage") Nothing Nothing slowVisEnv Nothing Nothing
  enrichWasCalled <- readIORef enrichCalledRef
  finalFakeTime <- readIORef fakeClockRef
  case eSlowLoss of
    Left err -> putStrLn ("FAIL: Task 3 slow vis-loss: " <> err) >> exitFailure
    Right rec ->
      assert "confirmed visibility loss short-circuits enrichment and stages SafeShell well within budget"
        (rcMode rec == "safe_shell" && rcDeploy rec && not enrichWasCalled && finalFakeTime < addUTCTime 30 now)

  let missingFromListing = HttpTransport $ \req ->
        if "/repos?type=owner" `T.isInfixOf` hreqUrl req
          then pure (Right (HttpResponse 200 [] "[]"))
          else pure (Left "no enrichment should run on confirmed visibility loss")
      currentFocus = PersistedFocusState (utctDay now) [101] Nothing Nothing Nothing
  (bMissingFocus, _) <- collectCuratedData pol missingFromListing Nothing Nothing (Just currentFocus) Nothing
  assert "confirmed Focus visibility loss with no transport warnings is not complete evidence"
    (ebVisibilityFailure bMissingFocus && null (ebWarnings bMissingFocus)
      && ebCollectionStatus bMissingFocus == CollectionIncomplete)

  -- 37. Regression: CodeRabbit #6424458398 findings
  assert "decodeStrictJson rejects 1e18446744073709551616 exponent overflow"
    (case decodeStrictJson 1024 "1e18446744073709551616" :: Either String Value of Left _ -> True; Right _ -> False)
  assert "decodeStrictJson accepts 32 nested empty arrays and rejects 33"
    ((case decodeStrictJson 1024 (TE.encodeUtf8 (T.replicate 32 "[" <> T.replicate 32 "]")) :: Either String Value of Right _ -> True; Left _ -> False)
      && (case decodeStrictJson 1024 (TE.encodeUtf8 (T.replicate 33 "[" <> T.replicate 33 "]")) :: Either String Value of Left _ -> True; Right _ -> False))
  assert "parseSitemapUrls rejects missing whitespace between XML attributes"
    (case parseSitemapUrls 4096 10 (TE.encodeUtf8 ("<urlset xmlns=\"" <> smapNs <> "\"a=\"1\"><url><loc>" <> oxBase <> "</loc></url></urlset>")) of Left _ -> True; Right _ -> False)
  let mixedNewlineXml = TE.encodeUtf8 "<rss>\r\n<channel>한글 <item n=\"1\"label=\"title\"/></channel>\r</rss>"
      misplacedCommentXml = "<rss>\r<channel>\n  <!-- bad--comment --></channel></rss>"
  assert "strict feed lexical diagnostics locate malformed attributes and comments in the source"
    (case (parseFeedEntries 4096 10 mixedNewlineXml, parseFeedEntries 4096 10 misplacedCommentXml) of
       (Left attrs, Left comment) ->
         "XML at line 2, column 24: missing required whitespace between XML attributes" == attrs
           && "XML at line 3, column 3: invalid XML comment" == comment
       _ -> False)
  assert "parseSitemapUrls locates missing whitespace between XML declaration pseudo-attributes"
    (case parseSitemapUrls 4096 10 (TE.encodeUtf8 ("<?xml version=\"1.0\"encoding=\"UTF-8\"?><urlset xmlns=\"" <> smapNs <> "\"><url><loc>" <> oxBase <> "</loc></url></urlset>")) of
       Left message -> message == "XML at line 1, column 20: missing required whitespace between XML declaration pseudo-attributes"
       Right _ -> False)
  assert "XML rejects comments with invalid hyphen separators and invalid qualified names"
    (all (\doc -> case parseFeedEntries 4096 10 doc of Left _ -> True; Right _ -> False)
      [ "<rss><channel><!-- ordinary--comment --></channel></rss>"
      , "<rss><channel><!-- ordinary ---></channel></rss>"
      , "<rss><channel><4ordinary/></channel></rss>"
      , "<rss><channel><ordinary 4attr=\"value\"/></channel></rss>"
      ])
  assert "XML accepts legitimate Unicode local and attribute names"
    (case parseFeedEntries 4096 10 (TE.encodeUtf8 "<rss><channel><항목 제목=\"값\"/></channel></rss>") of
      Right _ -> True
      Left _  -> False)
  eDotDotState <- withTempDir "ox0-test-dotdot" $ \tmpDir ->
    runCurateAndStage "../config/curation.json" "../templates/index.html" "../site/styles.css" (tmpDir </> "stage") (Just (tmpDir </> "new" </> ".." </> "stage" </> "index.html")) healthyLiveTransport Nothing Nothing
  assert "runCurateAndStage rejects '..' parent segments in state path"
    (case eDotDotState of Left _ -> True; Right _ -> False)
  assert "validatePublicSite rejects <noembed>, <noframes>, and nested markup inside <title>"
    ((case validatePublicSite pol (art { pasIndexHtml = pasIndexHtml art <> "<noembed><p title=\"</noembed><script>alert(1)</script>\"></noembed>" }) of Left _ -> True; Right _ -> False)
      && (case validatePublicSite pol (art { pasIndexHtml = pasIndexHtml art <> "<noframes>x</noframes>" }) of Left _ -> True; Right _ -> False)
      && (case validatePublicSite pol (art { pasIndexHtml = pasIndexHtml art <> "<title><script>alert(1)</script></title>" }) of Left _ -> True; Right _ -> False))
  assert "validatePublicSite rejects multi-token rel='next stylesheet' and broken <area href='#missing'>"
    ((case validatePublicSite pol (art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<link rel=\"next stylesheet\" href=\"https://example.com/extra.css\">" }) of Left _ -> True; Right _ -> False)
      && (case validatePublicSite pol (art { pasIndexHtml = pasIndexHtml art <> "<area href=\"#missing\">" }) of Left _ -> True; Right _ -> False))
  assert "validatePublicSite rejects prefers-reduced-motion inside CSS string literal without @media"
    (case validatePublicSite pol (art { pasStylesCss = "body::before { content: \"prefers-reduced-motion\"; }" }) of Left _ -> True; Right _ -> False)
  assert "styles.css requires the actual reduce value and exact feature name"
    (all (\css -> case validatePublicSite pol (art { pasStylesCss = css }) of Left _ -> True; Right _ -> False)
      [ "@media (prefers-reduced-motion: no-preference) { html { animation: none } }"
      , "@media (prefers-reduced-motionx: reduce) { html { animation: none } }"
      , "@media (prefers-reduced-motion) { html { animation: none } }"
      , "@media \"screen\" (prefers-reduced-motion: reduce) { html { animation: none } }"
      ])
  let checkCss rule = validatePublicSite pol (art { pasStylesCss = rule <> " { html { animation: none } }" })
  let motionRule = "@media (prefers-reduced-motion: reduce)"
  assert "semicolons terminate standalone at-rules but cannot split a qualified prelude"
    (all (\prefix -> isLeft (checkCss (prefix <> motionRule)))
       ["invalid; ", "; ", "x:y; ", "@supports (invalid; ", "x; @layer a; "]
      && checkCss ("@layer reset, base; " <> motionRule) == Right ()
      && checkCss ("body { color: blue; } " <> motionRule) == Right ())
  assert "CSS comments terminate identifiers even after a hexadecimal escape"
    (all (isLeft . checkCss)
       [ "@m\\65/**/dia (prefers-reduced-motion: reduce)"
       , "@m\\000065/**/dia (prefers-reduced-motion: reduce)"
       , "@media (prefers-reduced-mot\\69/**/on: reduce)"
       , "@media (prefers-reduced-motion: r\\65/**/duce)"
       ]
      && checkCss "@medi\\61/**/(prefers-reduced-motion/**/:/**/reduc\\65/**/)" == Right ())
  assert "CSS identifier escapes never synthesize at-rule or media query delimiters"
    (all (isLeft . checkCss)
       [ "\\40 media (prefers-reduced-motion: reduce)"
       , "\\@media (prefers-reduced-motion: reduce)"
       , "@media \\28 prefers-reduced-motion: reduce)"
       , "@media (prefers-reduced-motion\\3a reduce)"
       , "@media (prefers-reduced-motion: reduce\\29 "
       , "x\\3b @media (prefers-reduced-motion: reduce)"
       ]
      && checkCss "@m\\65 dia (prefers-reduced-motion: r\\65 duce)" == Right ())
  let htmlBody = BS.drop (BS.length "<!doctype html>") (pasIndexHtml art)
      validateIndex html = validatePublicSite pol (art { pasIndexHtml = html })
  let indexWithTitle title = TE.encodeUtf8 $
        T.replace "ox0.uk — Personal Engineering Home" title (TE.decodeUtf8 (pasIndexHtml art))
      plainTitle = indexWithTitle "CSS > HTML"
      escapedTitle = indexWithTitle "CSS &gt; HTML"
  assert "valid greater-than punctuation in an HTML title is accepted as text"
    (case (validateIndex plainTitle, validateIndex escapedTitle) of
       (Right (), Right ()) -> plainTitle /= pasIndexHtml art && escapedTitle /= pasIndexHtml art
       _ -> False)
  assert "valid HTML5 doctype is accepted regardless of ASCII case and spacing"
    (case validateIndex ("<!DOCTYPE\tHTML >\n<!-- ordinary header comment -->" <> htmlBody) of Right () -> True; Left _ -> False)
  assert "index must start with one HTML5 doctype and contain no foreign declaration"
    (case (validateIndex htmlBody, validateIndex (pasIndexHtml art <> "<!note>"),
           validateIndex (pasIndexHtml art <> "<!doctype html>")) of
       (Left _, Left _, Left _) -> True
       _ -> False)
  let queryLangTransport = HttpTransport $ \req ->
        case hreqUrl req of
          u | "blog.ox0.uk" `T.isInfixOf` u ->
            pure (Right (HttpResponse 200 [] (TE.encodeUtf8 $ T.concat
              [ "<rss><channel>"
              , "<item><title>Latin Title</title><link>", httpsP, "blog.ox0.uk/article-ko/?ref=feed</link><pubDate>Sat, 19 Dec 2026 03:00:00 GMT</pubDate></item>"
              , "</channel></rss>"
              ])))
          _ -> runHttpRequest hardeningTransport req
  (bQueryLang, _) <- collectCuratedData pol queryLangTransport Nothing Nothing Nothing Nothing
  assert "URL query string does not hide -ko/ language suffix on path"
    (any (\p -> pubUrl p == httpsP <> "blog.ox0.uk/article-ko/?ref=feed" && pubLanguage p == "ko") (csdPublications (ebSiteData bQueryLang)))

  -- Simulate 105 search results across two pages,
  -- with a moving-search overlap and useful candidates only on page two.
  observedSearchPages <- newIORef ([] :: [Int])
  let observed = UTCTime (fromGregorian 2026 12 19) (secondsToDiffTime (4 * 3600))
      iso ts = T.pack (formatTime defaultTimeLocale "%Y-%m-%dT%H:%M:%SZ" ts)
      impactMerged :: Int -> UTCTime -> Aeson.Value
      impactMerged n merged = Aeson.object
        [ "title" Aeson..= ("Merged candidate " <> T.pack (show n))
        , "html_url" Aeson..= (httpsP <> ghHost <> "other/repo/pull/" <> T.pack (show n))
        , "repository_url" Aeson..= (httpsP <> "api.github.com/repos/other/repo")
        , "state" Aeson..= ("closed" :: T.Text)
        , "pull_request" Aeson..= Aeson.object ["merged_at" Aeson..= iso merged]
        , "created_at" Aeson..= iso (addUTCTime (-86400) observed)
        , "updated_at" Aeson..= iso merged
        ]
      weakImpact :: Int -> Aeson.Value
      weakImpact n = Aeson.object
        [ "title" Aeson..= ("Short report " <> T.pack (show n))
        , "html_url" Aeson..= (httpsP <> ghHost <> "other/repo/issues/" <> T.pack (show n))
        , "repository_url" Aeson..= (httpsP <> "api.github.com/repos/other/repo")
        , "state" Aeson..= ("open" :: T.Text)
        , "created_at" Aeson..= iso observed
        , "updated_at" Aeson..= iso observed
        ]
      searchResponse :: Int -> Bool -> Bool -> [Aeson.Value] -> Either String HttpResponse
      searchResponse total incomplete more rows = Right (HttpResponse 200
        [("Link", "<https://api.github.com/search/issues?per_page=100&page=2>; rel=\"next\"") | more]
        (BL.toStrict (Aeson.encode (Aeson.object
          ["total_count" Aeson..= total, "incomplete_results" Aeson..= incomplete, "items" Aeson..= rows]))))
      datedRss = TE.encodeUtf8 $ T.concat
        [ "<rss><channel><item><title>Scheduled article</title><link>", httpsP
        , "ek.ox0.uk/concepts/scheduled</link><pubDate>", iso (addUTCTime 1 observed)
        , "</pubDate></item><item><title>Observed article</title><link>", httpsP
        , "ek.ox0.uk/concepts/observed</link><pubDate>", iso observed
        , "</pubDate></item></channel></rss>"
        ]
      futureRss = TE.encodeUtf8 $ T.concat
        [ "<rss><channel><item><title>Scheduled RSS article</title><link>", httpsP
        , "ek.ox0.uk/concepts/scheduled-rss</link><pubDate>19 Dec 2026 04:00:01 GMT"
        , "</pubDate></item><item><title>Scheduled minute RSS article</title><link>", httpsP
        , "ek.ox0.uk/concepts/scheduled-minute-rss</link><pubDate>Sat, 19 Dec 2026 04:01 GMT"
        , "</pubDate></item></channel></rss>"
        ]
      timedRss = TE.encodeUtf8 $ T.concat
        [ "<rss><channel><item><title>Observed RSS article</title><link>", httpsP
        , "blog.ox0.uk/observed-rss/</link><pubDate>19 Dec 2026 13:00 +0900"
        , "</pubDate></item></channel></rss>"
        ]
      unknownDateRss = TE.encodeUtf8 $ T.concat
        [ "<rss><channel><item><title>Unknown date</title><link>", httpsP
        , "r2a.ox0.uk/published-without-date</link><pubDate>date unavailable</pubDate></item></channel></rss>"
        ]
      fixtureTransport ekFeed search = HttpTransport $ \req ->
        let u = hreqUrl req
        in if "/search/issues" `T.isInfixOf` u
             then case readMaybe (T.unpack (T.takeWhileEnd isDigit u)) of
                    Nothing -> pure (Left "Impact search did not send a page index")
                    Just page -> do
                      modifyIORef' observedSearchPages (<> [page])
                      pure (search page)
             else pure $ Right $ HttpResponse 200 [] $
               if "/repos?type=owner" `T.isInfixOf` u then "[]"
               else if "ek.ox0.uk" `T.isInfixOf` u then ekFeed
               else if "r2a.ox0.uk" `T.isInfixOf` u then unknownDateRss
               else if "blog.ox0.uk" `T.isInfixOf` u then timedRss
               else "<rss><channel></channel></rss>"
      collectFixtureWithEkFeed ekFeed search =
        collectCuratedDataWithEnv pol
          (RuntimeEnv (fixtureTransport ekFeed search) (pure observed) (\_ -> pure ()))
          (addUTCTime 60 observed) Nothing Nothing Nothing Nothing
      collectFixture = collectFixtureWithEkFeed datedRss
      readPages = readIORef observedSearchPages
      fixtureHasWarn label = any (T.isInfixOf label . cwReason) . ebWarnings
      initialPage = map weakImpact [1..100]
      movingSearch page
        | page == 1 = searchResponse 105 False True initialPage
        | page == 2 = searchResponse 105 False False
            (weakImpact 100 : impactMerged 101 (addUTCTime 1 observed)
              : impactMerged 102 observed : map weakImpact [103..105])
        | otherwise = Left "unnecessary search page"
  (paged, _) <- collectFixture movingSearch
  normalPages <- readPages
  assert "Impact paginates 105 advertised rows, de-duplicates overlapping pages, and excludes future merges"
    (normalPages == [1,2] && null (ebWarnings paged)
      && omUpstreamCount (csdOverview (ebSiteData paged)) == 105
      && map impTitle (csdImpact (ebSiteData paged)) == ["Merged candidate 102"])
  let fixturePublications = csdPublications (ebSiteData paged)
  assert "Current ISO publication precedes an unknown-date article; malformed date is not displayed"
    (filter (/= "Observed RSS article") (map pubTitle fixturePublications)
       == ["Observed article", "Unknown date"]
      && any (\card -> pubTitle card == "Unknown date" && T.null (pubPublishedAt card))
             fixturePublications)
  assert "Weekday-free minute-precision RSS timestamp is parsed at the observation cutoff"
    (any (\card -> pubTitle card == "Observed RSS article"
                && pubPublishedAt card == "19 Dec 2026 13:00 +0900")
         fixturePublications)

  let repeatedRss = TE.encodeUtf8 $ "<rss><channel>" <> T.concat
        [ "<item><title>" <> title <> "</title><link>" <> httpsP <> "ek.ox0.uk/" <> slug
            <> "</link><pubDate>2026-12-" <> day <> "</pubDate></item>"
        | (title, slug, day) <- [("Old A", "a", "01"), ("B", "b", "02"), ("New A", "a", "03")]
        ] <> "</channel></rss>"
  (dedupedFeed, _) <- collectFixtureWithEkFeed repeatedRss (const (searchResponse 0 False False []))
  assert "a newer duplicate participates in cross-article ranking"
    ([pubTitle c | c <- csdPublications (ebSiteData dedupedFeed), pubHost c == "ek.ox0.uk"] == ["New A"])

  -- A lazy test weight makes evaluation order observable without wall-clock timing.
  -- Sampling the final clock before scoring would return normally or set the flag.
  writeIORef observedSearchPages []
  sampledAfterSearch <- newIORef False
  let watchedClock = do
        pages <- readPages
        unless (null pages) (writeIORef sampledAfterSearch True)
        pure observed
      probeWeight = throw (userError "Impact weight evaluated")
      probePolicy = pol { polImpact = impactConfig
        { impSignalPoints = LazyMap.insert SigEmpirical probeWeight (impSignalPoints impactConfig) } }
      withBenchmark (Object row) = Object (KM.insert "body" (String "A benchmark was recorded.") row)
      withBenchmark other = other
      probeSearch = const (searchResponse 1 False False [withBenchmark (impactMerged 1 observed)])
      probeEnv = RuntimeEnv (fixtureTransport datedRss probeSearch) watchedClock (const (pure ()))
  scoring <- try @IOException (collectCuratedDataWithEnv probePolicy probeEnv
    (addUTCTime 60 observed) Nothing Nothing Nothing Nothing)
  sampled <- readIORef sampledAfterSearch
  searchPages <- readPages
  assert "Impact scoring runs after search and before the final collection clock sample"
    (searchPages == [1] && not sampled && case scoring of
       Left err -> ioeGetErrorString err == "Impact weight evaluated"
       Right _ -> False)

  (futureOnly, _) <- collectFixtureWithEkFeed futureRss (const (searchResponse 0 False False []))
  assert "Future RSS items with second or minute precision are excluded without a same-source competitor"
    (not (any (("Scheduled" `T.isPrefixOf`) . pubTitle) (csdPublications (ebSiteData futureOnly))))

  writeIORef observedSearchPages []
  (cappedImpact, _) <- collectFixture $ \page ->
    searchResponse 601 False True (map weakImpact [100 * (page - 1) + 1 .. 100 * page])
  cappedPages <- readPages
  assert "Impact stops after five pages and makes provider coverage truncation observable"
    (cappedPages == [1..5] && ebCollectionStatus cappedImpact == CollectionIncomplete
      && fixtureHasWarn "5-page cap" cappedImpact
      && fixtureHasWarn "500 unique items" cappedImpact)

  writeIORef observedSearchPages []
  (incompleteImpact, _) <- collectFixture $ \page ->
    if page == 1 then searchResponse 105 False True initialPage
    else searchResponse 105 True False (map weakImpact [101..103])
  incompletePages <- readPages
  assert "Impact marks later provider incompleteness and unreconciled totals incomplete"
    (incompletePages == [1,2] && ebCollectionStatus incompleteImpact == CollectionIncomplete
      && fixtureHasWarn "incomplete_results=true" incompleteImpact
      && fixtureHasWarn "103 unique items" incompleteImpact)

  let baselineSeries = replicate 83 22 ++ [248, 260, 232, 289, 278, 278]
      madDeltaZeroMad = computeCrateMadSpikeDelta baselineSeries
      dispersedSeries = [10, 12, 14, 15, 16, 18, 20, 22, 25, 28, 30, 300, 320]
      madDeltaDispersed = computeCrateMadSpikeDelta dispersedSeries
  assert "computeCrateMadSpikeDelta removes spike excess on a zero-MAD baseline"
    (madDeltaZeroMad == 1453)
  assert "computeCrateMadSpikeDelta flags spike excess on positive-MAD series"
    (madDeltaDispersed > 0)
  assert "computeCrateMadSpikeDelta returns 0 for flat series"
    (computeCrateMadSpikeDelta (replicate 30 10) == 0)
  assert "aggregateDailyCrateDownloads sums multi-version rows per day"
    (null (aggregateDailyCrateDownloads [])
      && aggregateDailyCrateDownloads
           [ CrateDownloadsEntry "2026-12-01" 10
           , CrateDownloadsEntry "2026-12-01" 15
           , CrateDownloadsEntry "2026-12-02" 30
           ] == [25, 30])


  -- 38. Static raster asset contract, staging, manifest, and live verification
  assert "canonical site bundle includes hero-architecture.jpg in pasAssets and manifest"
    (Map.member "assets/hero-architecture.jpg" (pasAssets art)
      && Map.member "assets/hero-architecture.jpg" (computeManifest art))

  assert "validatePublicSite rejects missing referenced static asset"
    (isLeft (validatePublicSite pol (art { pasAssets = Map.empty })))

  assert "validatePublicSite rejects orphan unreferenced static asset"
    (isLeft (validatePublicSite pol (art { pasAssets = Map.insert "assets/orphan.jpg" (BS.pack [0xFF, 0xD8, 0xFF, 0xE0]) (pasAssets art) })))

  assert "validatePublicSite rejects non-raster magic bytes disguised as .jpg"
    (isLeft (validatePublicSite pol (art { pasAssets = Map.insert "assets/hero-architecture.jpg" "<svg></svg>" (pasAssets art) })))

  assert "validatePublicSite rejects non-allowlisted asset extension (.svg) in <img src>"
    (isLeft (validatePublicSite pol (art
      { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<img src=\"assets/bad.svg\" alt=\"\" />"
      , pasAssets = Map.insert "assets/bad.svg" "<svg></svg>" (pasAssets art)
      })))

  assert "validatePublicSite rejects path traversal in <img src>"
    (isLeft (validatePublicSite pol (art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<img src=\"assets/../secret.jpg\" alt=\"\" />" })))

  assert "validatePublicSite accepts a legacy 4-file bundle with no local asset references"
    (let legacyHtml = TE.encodeUtf8 (T.replace "<img class=\"monograph-photo\" src=\"assets/hero-architecture.jpg\" width=\"1200\" height=\"896\" alt=\"\" loading=\"eager\" decoding=\"async\" />" "<svg></svg>" (TE.decodeUtf8 (pasIndexHtml art)))
     in validatePublicSite pol (art { pasIndexHtml = legacyHtml, pasAssets = Map.empty }) == Right ())

  let avifHtml = TE.encodeUtf8 (T.replace "assets/hero-architecture.jpg" "assets/hero-architecture.avif" (TE.decodeUtf8 (pasIndexHtml art)))
      mkAvifArt bs = art { pasIndexHtml = avifHtml, pasAssets = Map.singleton "assets/hero-architecture.avif" bs }
      avifMajorBytes = BS.pack [0, 0, 0, 20] <> "ftypavif" <> BS.pack [0, 0, 0, 0] <> "mif1"
      avifCompatBytes = BS.pack [0, 0, 0, 24] <> "ftypmif1" <> BS.pack [0, 0, 0, 0] <> "mif1avif"
      heicDisguisedBytes = BS.pack [0, 0, 0, 24] <> "ftypmif1" <> BS.pack [0, 0, 0, 0] <> "mif1heic"
      truncatedAvifBytes = BS.pack [0, 0, 0, 32] <> "ftypavif" <> BS.pack [0, 0, 0, 0]
  assert "validatePublicSite accepts .avif with avif major brand or mif1+avif compatible brand"
    (validatePublicSite pol (mkAvifArt avifMajorBytes) == Right ()
      && validatePublicSite pol (mkAvifArt avifCompatBytes) == Right ())
  assert "validatePublicSite rejects HEIC (mif1+heic) or truncated ftyp disguised as .avif"
    (isLeft (validatePublicSite pol (mkAvifArt heicDisguisedBytes))
      && isLeft (validatePublicSite pol (mkAvifArt truncatedAvifBytes)))

  let pngHtml = TE.encodeUtf8 (T.replace "assets/hero-architecture.jpg" "assets/hero-architecture.png" (TE.decodeUtf8 (pasIndexHtml art)))
      mkPngArt bs = art { pasIndexHtml = pngHtml, pasAssets = Map.singleton "assets/hero-architecture.png" bs }
      pngSigBytes = BS.pack [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]
      webpHtml = TE.encodeUtf8 (T.replace "assets/hero-architecture.jpg" "assets/hero-architecture.webp" (TE.decodeUtf8 (pasIndexHtml art)))
      mkWebpArt bs = art { pasIndexHtml = webpHtml, pasAssets = Map.singleton "assets/hero-architecture.webp" bs }
      webpBytes = "RIFF" <> BS.pack [0x10, 0x00, 0x00, 0x00] <> "WEBP" <> "VP8 "
  assert "validatePublicSite validates PNG and WebP raster header signatures"
    (validatePublicSite pol (mkPngArt pngSigBytes) == Right ()
      && isLeft (validatePublicSite pol (mkPngArt "not-a-png"))
      && validatePublicSite pol (mkWebpArt webpBytes) == Right ()
      && isLeft (validatePublicSite pol (mkWebpArt "RIFF0000AVI ")))

  let dupAssetHtml = pasIndexHtml art <> TE.encodeUtf8 "<img src=\"assets/hero-architecture.jpg\" alt=\"\" />"
  assert "validatePublicSite rejects duplicate <img src> reference to the same local asset while live extractor deduplicates"
    (isLeft (validatePublicSite pol (art { pasIndexHtml = dupAssetHtml }))
      && extractReferencedLocalAssets dupAssetHtml == Right ["assets/hero-architecture.jpg"])

  withTempDir "ox0-test-assets-staging" $ \tmpDir -> do
    let stageDir = tmpDir </> "staged"
    eMan <- stagePublicArtifacts stageDir art
    case eMan of
      Left err -> putStrLn ("FAIL: stagePublicArtifacts with assets: " <> err) >> exitFailure
      Right man -> do
        assert "stagePublicArtifacts includes assets/hero-architecture.jpg in manifest"
          (Map.lookup "assets/hero-architecture.jpg" man == Just (sha256Hex (pasAssets art Map.! "assets/hero-architecture.jpg")))
        eReload <- loadPublicArtifacts maxLiveBytes stageDir
        assert "loadPublicArtifacts round-trips staged core files and static assets"
          (eReload == Right art)

    let emptyAssetsDir = tmpDir </> "empty-assets-site"
    createDirectoryIfMissing True (emptyAssetsDir </> "assets")
    BS.writeFile (emptyAssetsDir </> "index.html")  (pasIndexHtml art)
    BS.writeFile (emptyAssetsDir </> "styles.css")  (pasStylesCss art)
    BS.writeFile (emptyAssetsDir </> "robots.txt")  (pasRobotsTxt art)
    BS.writeFile (emptyAssetsDir </> "sitemap.xml") (pasSitemapXml art)
    eEmptyAssets <- loadPublicArtifacts maxLiveBytes emptyAssetsDir
    assert "loadPublicArtifacts rejects empty assets/ directory" (isLeft eEmptyAssets)

    let badExtSite = tmpDir </> "bad-ext-site"
    createDirectoryIfMissing True (badExtSite </> "assets")
    BS.writeFile (badExtSite </> "index.html")  (pasIndexHtml art)
    BS.writeFile (badExtSite </> "styles.css")  (pasStylesCss art)
    BS.writeFile (badExtSite </> "robots.txt")  (pasRobotsTxt art)
    BS.writeFile (badExtSite </> "sitemap.xml") (pasSitemapXml art)
    BS.writeFile (badExtSite </> "assets" </> "extra.html") "<html></html>"
    eBadExt <- loadPublicArtifacts maxLiveBytes badExtSite
    assert "loadPublicArtifacts rejects non-raster files in assets/" (isLeft eBadExt)

    let symAssetsSite = tmpDir </> "sym-assets-site"
        realAssets = tmpDir </> "real-assets"
    createDirectoryIfMissing True symAssetsSite
    createDirectoryIfMissing True realAssets
    BS.writeFile (realAssets </> "hero-architecture.jpg") (pasAssets art Map.! "assets/hero-architecture.jpg")
    BS.writeFile (symAssetsSite </> "index.html")  (pasIndexHtml art)
    BS.writeFile (symAssetsSite </> "styles.css")  (pasStylesCss art)
    BS.writeFile (symAssetsSite </> "robots.txt")  (pasRobotsTxt art)
    BS.writeFile (symAssetsSite </> "sitemap.xml") (pasSitemapXml art)
    createDirectoryLink realAssets (symAssetsSite </> "assets")
    eSymAssets <- loadPublicArtifacts maxLiveBytes symAssetsSite
    assert "loadPublicArtifacts rejects symlinked assets/ directory" (isLeft eSymAssets)

    let heroLen = BS.length (pasAssets art Map.! "assets/hero-architecture.jpg")
    eOverAssetSite <- loadPublicArtifacts (heroLen - 1) stageDir
    eOverAssetDir <- loadOptionalAssetsDir (heroLen - 1) (stageDir </> "assets")
    assert "loadPublicArtifacts and loadOptionalAssetsDir enforce max_live_file_bytes during bounded reads"
      (isLeft eOverAssetSite && isLeft eOverAssetDir)

    let symFileSite = tmpDir </> "sym-file-site"
    createDirectoryIfMissing True (symFileSite </> "assets")
    BS.writeFile (symFileSite </> "index.html")  (pasIndexHtml art)
    BS.writeFile (symFileSite </> "styles.css")  (pasStylesCss art)
    BS.writeFile (symFileSite </> "robots.txt")  (pasRobotsTxt art)
    BS.writeFile (symFileSite </> "sitemap.xml") (pasSitemapXml art)
    createFileLink (realAssets </> "hero-architecture.jpg") (symFileSite </> "assets" </> "hero-architecture.jpg")
    eSymAssetFile <- loadPublicArtifacts maxLiveBytes symFileSite
    assert "loadPublicArtifacts rejects symlinked asset file via O_NOFOLLOW" (isLeft eSymAssetFile)

    let missingAssetLive = HttpTransport $ \req ->
          case hreqUrl req of
            u | u == oxBase -> pure (Right (HttpResponse 200 [] (pasIndexHtml art)))
            u | u == oxBase <> "styles.css" -> pure (Right (HttpResponse 200 [] (pasStylesCss art)))
            u | u == oxBase <> "robots.txt" -> pure (Right (HttpResponse 200 [] (pasRobotsTxt art)))
            u | u == oxBase <> "sitemap.xml" -> pure (Right (HttpResponse 200 [] (pasSitemapXml art)))
            _ -> pure (Right (HttpResponse 404 [] "Not found"))
        missingAssetEnv = RuntimeEnv missingAssetLive (pure now) (const (pure ()))
    eMissingLiveAsset <- runVerifyLiveAndCommit "../config/curation.json" stageDir Nothing Nothing missingAssetEnv
    assert "runVerifyLiveAndCommit fails when live hero asset returns 404" (isLeft eMissingLiveAsset)

  putStrLn "PASS: all ox0-curation PwTP & contract tests passed."
