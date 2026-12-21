{-# LANGUAGE OverloadedStrings #-}
-- | Unit & contract verification test suite for ox0-curation (Layer 1 + Layer 2).
module Main (main) where

import Control.Exception (IOException, finally, try)
import Control.Monad (forM_, unless, when)
import Data.Aeson (Value (..))
import qualified Data.Aeson as Aeson
import qualified Data.Aeson.Key as Key
import qualified Data.Aeson.KeyMap as KM
import Data.Aeson.Types (parseEither)
import qualified Data.ByteString as BS
import qualified Data.ByteString.Lazy as BL
import Data.Char (isDigit)
import Data.Foldable (toList)
import Data.IORef (atomicModifyIORef', modifyIORef', newIORef, readIORef, writeIORef)
import Data.List (sort)
import Data.Maybe (isJust, isNothing, maybeToList)
import Data.Scientific (scientific)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Data.Time (UTCTime (..), addDays, addUTCTime, fromGregorian, getCurrentTime, secondsToDiffTime)
import Data.Time.Clock.POSIX (getPOSIXTime)
import Data.Time.Format (defaultTimeLocale, formatTime)
import Ox0.Codec.StrictJson (decodeStrictJson, requireExactInteger, requireStrictlyAscending)
import Ox0.Codec.StrictXml (FeedEntry (..), parseFeedEntries, parseFeedEntriesFrom, parseSitemapUrls)
import Ox0.Crypto.Sha256 (sha256, sha256Hex)
import Data.Map.Strict (Map)
import qualified Data.Map.Strict as Map
import Ox0.Evidence.Collectors
  ( EpRepoMeta (..)
  , collectCuratedData
  , collectCuratedDataWithEnv
  , collectPublicCatalog
  , deduplicateBilingualEntries
  , extractEpPublicRepoMeta
  , extractJetBrainsLocator
  , extractLiveOwnerRepos
  , formatDomainHosts
  , isEligibleFeedEntry
  , isHubFeedUrl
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
import Ox0.Net.Uri (validateCanonicalUrl, validateHostOnly)
import Ox0.NotionPlan (catalogCollisionReadSummary, catalogPlan, catalogPublicInventoryCount, catalogStaleRowSummary, validatePublicInventorySource)
import Ox0.NotionRead (notionReadCode, readCollisionInventory, readNotionSnapshot, readPublicClaimsInventory)
import Ox0.Policy
  ( ImpactConfig (impMinScore)
  , Policy (..)
  , PublicationsConfig (..)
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
import Ox0.Site.Contract (PublicArtifactSet (..), validatePublicSite)
import Ox0.Site.Render (formatWithCommas, renderPublicSite, renderSafeShell)
import Ox0.Site.Staging (loadPublicArtifacts, stagePublicArtifacts, writeAtomic)
import Ox0.Text.Matcher
  ( ImpactSignalKey (..)
  , detectImpactSignals
  , hasWordPhrase
  )
import System.Directory (createDirectoryIfMissing, createDirectoryLink, createFileLink, doesDirectoryExist, doesFileExist, getTemporaryDirectory, listDirectory, removeDirectoryRecursive)
import System.Exit (exitFailure)
import System.FilePath ((</>))
import Text.Read (readMaybe)

assert :: String -> Bool -> IO ()
assert label ok =
  unless ok $ do
    putStrLn ("FAIL: " <> label)
    exitFailure

withTempDir :: String -> (FilePath -> IO a) -> IO a
withTempDir prefix action = do
  tmpRoot <- getTemporaryDirectory
  nowMicros <- round . (* (1000000 :: Double)) . realToFrac <$> getPOSIXTime :: IO Integer
  let dir = tmpRoot </> (prefix <> "-" <> show nowMicros)
  createDirectoryIfMissing True dir
  action dir `finally` do
    ex <- doesDirectoryExist dir
    when ex (removeDirectoryRecursive dir)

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

  let cdataFeed = "<rss><channel><item><title><![CDATA[Glossary: <!DOCTYPE and <!ENTITY]]></title><link>https://blog.ox0.uk/report/</link></item></channel></rss>"
      lowercaseCdataFeed = "<rss><channel><item><title><![cdata[Report]]></title><link>https://blog.ox0.uk/report/</link></item></channel></rss>"
  assert "RSS CDATA is case-sensitive and declaration words in ordinary CDATA remain text"
    (case (parseFeedEntries 65536 10 cdataFeed, parseFeedEntries 65536 10 lowercaseCdataFeed) of
       (Right [e], Left _) -> feTitle e == "Glossary: <!DOCTYPE and <!ENTITY"
       _ -> False)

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
        [ (SigEmpirical, "Benchmark has not been measured.")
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

  let overlapSignals = detectImpactSignals "We measured memory leak growth."
      deniedOverlapSignals = detectImpactSignals "No measured memory leak evidence was provided."
  assert "overlapping affirmative terms survive without reviving denied subphrases"
    (all (`elem` overlapSignals) [SigEmpirical, SigTechnicalAnalysis]
      && all (`notElem` deniedOverlapSignals) [SigEmpirical, SigTechnicalAnalysis])

  -- 12. Single-pass template slot substitution (no re-scanning inserted content)
  tmplRaw <- BS.readFile "../templates/index.html"
  cssRaw  <- BS.readFile "../site/styles.css"
  tmplTxt <- case TE.decodeUtf8' tmplRaw of
    Right t  -> pure t
    Left err -> putStrLn ("FAIL: template utf8: " <> show err) >> exitFailure
  let sampleOverview = OverviewMetrics 12 "EP public repos" 7245 "crates.io · JetBrains Marketplace" 3 "ek · r2a · blog.ox0.uk" 105
      maliciousData = CuratedSiteData
        { csdGeneratedAt  = "2026-12-17T00:00:00Z"
        , csdOverview     = sampleOverview
        , csdFocus        = [FocusCard "OxideBatch" "https://github.com/luceat-lux-vestra/oxide-batch" "Rust" Nothing "Fix <recovery>" "Verified activity" 4000]
        , csdFeatured     = [FeaturedCard "OxideBatch" "https://github.com/luceat-lux-vestra/oxide-batch" "Rust" (Just "Systems") "Desc" (Just "v0.7.0") (Just "crates.io") 10 4 0 5144]
        , csdPublications = [PublicationCard "Writing" "blog.ox0.uk" "Literal {{FOCUS_ITEMS}} Title" "https://blog.ox0.uk/post/" "2026-12-17" "en"]
        , csdImpact       = []
        }
  case renderPublicSite pol tmplTxt cssRaw maliciousData of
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
    (case renderPublicSite pol tmplTxt cssRaw maliciousData of
       Right a -> either (const False) impactOverviewCheck (TE.decodeUtf8' (pasIndexHtml a))
       Left _  -> False)
  assert "SafeShell preserves the same qualitative Impact navigation"
    (case renderSafeShell pol tmplTxt cssRaw of
       Right a -> either (const False) impactOverviewCheck (TE.decodeUtf8' (pasIndexHtml a))
       Left _  -> False)

  -- 13. Public 4-File Site Contract validation + entity/split-tag obfuscation + extra-file rejection
  eArt <- loadPublicArtifacts "../site"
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

  let splitTagArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<p>stats<span>&#46;</span>ox0.uk</p>" }
  assert "validatePublicSite rejects forbidden ops host split across inline HTML tags"
    (case validatePublicSite pol splitTagArt of Left _ -> True; Right _ -> False)

  let scriptArt = art { pasIndexHtml = pasIndexHtml art <> TE.encodeUtf8 "<script>alert(1)</script>" }
  assert "validatePublicSite rejects <script> in Zero-JS public output"
    (case validatePublicSite pol scriptArt of Left _ -> True; Right _ -> False)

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
    BS.writeFile (extraDir </> "extra.txt")   "should fail"
    loadPublicArtifacts extraDir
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
  case renderPublicSite pol tmplTxt cssRaw emptySiteData of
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
      setNativeId (Object row) | renameTarget (Object row) = Object (KM.insert "id" (Number 101) row)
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
  assert "portfolio publishes one Featured card per native repository ID after listing rename"
    (omActiveProjects (csdOverview (ebSiteData bRenamed)) == 2
      && length (filter ((`elem` aliases) . featRepoUrl) (csdFeatured (ebSiteData bRenamed))) == 1)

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

  -- Catalog exports verified public repository properties, not private EP labels
  -- or the rendered Focus/Featured subset. A rename preserves the REST id.
  let catalogOwner = "luceat-lux-vestra" :: T.Text
      repoUrl name = httpsP <> ghHost <> catalogOwner <> "/" <> name
      catalogRepo name uri ident visibility archived isFork = Aeson.object
        [ "id" Aeson..= (ident :: Integer), "name" Aeson..= (name :: T.Text)
        , "html_url" Aeson..= (uri :: T.Text), "language" Aeson..= ("Kotlin" :: T.Text)
        , "private" Aeson..= (visibility :: Bool), "archived" Aeson..= (archived :: Bool)
        , "fork" Aeson..= (isFork :: Bool)
        , "description" Aeson..= ("Do not include raw REST description" :: T.Text)
        ]
      catalogItem more name = epItemWithPage more
        [ epTextField "Source Repository" (catalogOwner <> "/" <> name)
        , epTextField "Display Name" "private EP portfolio label"
        , epTextField "Category" "private EP initiative"
        ]
      fixtureRepo name = catalogRepo name (repoUrl name) 9007199254740993 False False False
      catalogFixtures name =
        [ fixtureRepo name
        , catalogRepo "private-entry" (repoUrl "private-entry") 2 True False False
        , catalogRepo "archived-entry" (repoUrl "archived-entry") 3 False True False
        , catalogRepo "fork-entry" (repoUrl "fork-entry") 4 False False True
        , catalogRepo "unenrolled-entry" (repoUrl "unenrolled-entry") 5 False False False
        , catalogRepo "engineering-knowledge" (repoUrl "engineering-knowledge") 6 False False False
        , catalogRepo "oxide-batch-workloads" (repoUrl "oxide-batch-workloads") 7 False False False
        , catalogRepo "live-actions" (repoUrl "live-actions") 8 False False True
        , omitCatalogFlag "archived" (catalogRepo "missing-archived" (repoUrl "missing-archived") 9 False False False)
        , omitCatalogFlag "fork" (catalogRepo "missing-fork" (repoUrl "missing-fork") 10 False False False)
        ]
      omitCatalogFlag field (Object fields) = Object (KM.delete field fields)
      omitCatalogFlag _ value = value
      catalogNames name =
        [name, "private-entry", "archived-entry", "fork-entry", "engineering-knowledge",
         "oxide-batch-workloads", "live-actions", "missing-archived", "missing-fork"]
      restReply = Right . HttpResponse 200 [] . BL.toStrict . Aeson.encode
      unexpectedCatalogRequest label = putStrLn ("FAIL: " <> label) >> exitFailure
      catalogTransport rest nested = HttpTransport $ \req ->
        case hreqUrl req of
          u | "/repos?type=owner" `T.isInfixOf` u -> pure rest
            | "/graphql" `T.isInfixOf` u -> pure (Right (HttpResponse 200 [] (epResponse nested)))
            | otherwise -> unexpectedCatalogRequest "catalog attempted enrichment or external publication"
      catalogCall transport =
        collectPublicCatalog pol "fixture-policy-digest" (RuntimeEnv transport (pure now) (\_ -> pure ())) Nothing
      enrolled name = map (catalogItem (Just False)) (catalogNames name)
      expectedCatalog name = Aeson.object
        [ "schema" Aeson..= ("ox0-public-catalog-v1" :: T.Text)
        , "scope" Aeson..= ("ep-public-hub-v1" :: T.Text)
        , "policy_sha256" Aeson..= ("fixture-policy-digest" :: T.Text)
        , "observed_at" Aeson..= now
        , "projects" Aeson..=
            [ catalogExpectedRow "6" "engineering-knowledge", catalogExpectedRow "7" "oxide-batch-workloads"
            , catalogExpectedRow "8" "live-actions", catalogExpectedRow "9007199254740993" name ]
        ]
      catalogExpectedRow ident name = Aeson.object
        [ "source_id" Aeson..= ("github-repository:" <> ident :: T.Text)
        , "name" Aeson..= name, "repository" Aeson..= repoUrl name
        , "language" Aeson..= ("Kotlin" :: T.Text) ]
      disabledFork archived privateRepo = catalogTransport
        (restReply [fixtureRepo "original", catalogRepo "live-actions" (repoUrl "live-actions") 8 privateRepo archived True])
        (enrolled "original")
      withoutForkEnrollment = catalogTransport (restReply
        [fixtureRepo "original", catalogRepo "live-actions" (repoUrl "live-actions") 8 False False True])
        [catalogItem (Just False) "original"]
      catalogProjects result = case result of
        Right (Object o) -> KM.lookup "projects" o
        _ -> Nothing
      onlyOriginal = Just (Aeson.toJSON [catalogExpectedRow "9007199254740993" "original"])
      fakeToken = Just "fake-ep-token"
      oldCatalog = catalogTransport (restReply (catalogFixtures "original")) (enrolled "original")
      newCatalog = catalogTransport (restReply (catalogFixtures "renamed")) (enrolled "renamed")
      nestedIncomplete = catalogTransport (restReply (catalogFixtures "original"))
        [catalogItem (Just True) "original"]
      apiUnavailable = HttpTransport $ \req ->
        if "&page=1" `T.isSuffixOf` hreqUrl req
          then pure (restReply (replicate 100 (fixtureRepo "original")))
          else if "&page=2" `T.isSuffixOf` hreqUrl req
            then pure (Right (HttpResponse 503 [] "unavailable"))
            else unexpectedCatalogRequest "partial public REST listing must not query EP"
      wrongUrl = catalogTransport (restReply [catalogRepo "original" "https://github.com/elsewhere/original" 1 False False False])
        (enrolled "original")
      noNetwork = HttpTransport (const (unexpectedCatalogRequest "catalog used transport without EP token"))
  assert "catalog emits only minimal verified public metadata from complete enrollment"
    . (== Right (expectedCatalog "original")) =<< catalogCall oldCatalog fakeToken
  assert "managed forks are never eligible when archived, private, or unenrolled"
    . all ((== onlyOriginal) . catalogProjects)
      =<< traverse (`catalogCall` fakeToken) [disabledFork True False, disabledFork False True, withoutForkEnrollment]
  assert "catalog uses exact decimal string ID above 2^53 and preserves it through rename"
    . (== Right (expectedCatalog "renamed")) =<< catalogCall newCatalog fakeToken
  assert "catalog fails closed when inner EP field pagination is incomplete"
    . (== Left "Engineering Portfolio catalog discovery is incomplete") =<< catalogCall nestedIncomplete fakeToken
  assert "catalog refuses partial public REST listings"
    . (== Left "public repository catalog listing is incomplete") =<< catalogCall apiUnavailable fakeToken
  assert "catalog refuses mismatching public repository identity"
    . (== Left "public GitHub repository identity is inconsistent") =<< catalogCall wrongUrl fakeToken
  assert "catalog never falls back or contacts GitHub if EP token is absent"
    . (== Left "EP_READ_TOKEN is required for catalog discovery") =<< catalogCall noNetwork Nothing


  let catalogDigest = T.replicate 64 "a"
      stableId = "github-repository:9007199254740993" :: T.Text
      notionRow sid name url lang = Aeson.object
        [ "source_id" Aeson..= (sid :: T.Text), "name" Aeson..= (name :: T.Text)
        , "repository" Aeson..= (url :: T.Text), "language" Aeson..= (lang :: Maybe T.Text)
        ]
      desired = notionRow stableId "renamed" (repoUrl "renamed") (Just "Kotlin")
      before = notionRow stableId "original" (repoUrl "original") (Just "Kotlin")
      unmatched = notionRow "github-repository:99" "manual note" "not-for-output" Nothing
      publicManifest observed rows = Aeson.object
        [ "schema" Aeson..= ("ox0-public-catalog-v1" :: T.Text)
        , "scope" Aeson..= ("ep-public-hub-v1" :: T.Text)
        , "policy_sha256" Aeson..= catalogDigest
        , "observed_at" Aeson..= (observed :: UTCTime)
        , "projects" Aeson..= (rows :: [Value])
        ]
      types = Map.fromList [("Name","title"),("Repository","url"),("Source ID","rich_text"),("Language","rich_text")] :: Map T.Text T.Text
      notionSnapshot complete schema rows = Aeson.object
        [ "schema" Aeson..= ("ox0-notion-managed-v1" :: T.Text)
        , "complete" Aeson..= (complete :: Bool), "properties" Aeson..= schema
        , "rows" Aeson..= (rows :: [Value])
        ]
      toBytes = BL.toStrict . Aeson.encode
      plan manifest target = catalogPlan now pol catalogDigest (toBytes manifest) (toBytes target)
      wanted = publicManifest now [desired]
      previousHomepageScope = case wanted of
        Object o -> Object (KM.insert "scope" (String "ep-public-owned-v1") o)
        value -> value
      sandbox = notionSnapshot True types
      canonicalPlan action props = Aeson.object
        [ "schema" Aeson..= ("ox0-notion-dry-run-v1" :: T.Text)
        , "actions" Aeson..= [Aeson.object
            [ "source_id" Aeson..= stableId, "action" Aeson..= (action :: T.Text)
            , "properties" Aeson..= Aeson.object props ]] ]
      updatedProps =
        [ "Name" Aeson..= Aeson.object
            [ "type" Aeson..= ("title" :: T.Text)
            , "title" Aeson..= [Aeson.object ["type" Aeson..= ("text" :: T.Text),
                "text" Aeson..= Aeson.object ["content" Aeson..= ("renamed" :: T.Text)]]] ]
        , "Repository" Aeson..= Aeson.object
            [ "type" Aeson..= ("url" :: T.Text), "url" Aeson..= repoUrl "renamed" ]
        ]
      isRejected e = case e of Left _ -> True; Right _ -> False
  assert "Notion dry-run rename changes only managed Name and Repository, with stable key and no unrelated row"
    (plan wanted (sandbox [before, unmatched]) == Right (canonicalPlan "update" updatedProps))
  assert "Notion dry-run already-synced rerun produces no patch and cannot act on omitted rows"
    (plan wanted (sandbox [desired, unmatched]) == Right (canonicalPlan "noop" []))
  assert "Notion dry-run missing stable key plans create, without emitting existing row content"
    (case plan wanted (sandbox [unmatched]) of
      Right result -> let output = toBytes result
                      in "create" `BS.isInfixOf` output && "Source ID" `BS.isInfixOf` output
                          && not ("not-for-output" `BS.isInfixOf` output)
      Left _ -> False)
  assert "Notion catalog denies stale, duplicate, outside-owner URL, incomplete or wrong property type"
    (all isRejected
      [ plan previousHomepageScope (sandbox [])
      , plan (publicManifest (addUTCTime (-3601) now) [desired]) (sandbox [])
      , plan (publicManifest now [desired, desired]) (sandbox [])
      , plan (publicManifest now [notionRow stableId "renamed" "https://github.com/another-owner/renamed" Nothing]) (sandbox [])
      , plan (publicManifest now [notionRow stableId "renamed" (repoUrl "renamed") (Just "stats.ox0.uk")]) (sandbox [])
      , plan wanted (sandbox [before, desired])
      , plan wanted (notionSnapshot False types [before])
      , plan wanted (notionSnapshot True (Map.insert "Repository" "rich_text" types) [before])
      ])


  let targetId = "11111111-2222-3333-4444-000000000001" :: T.Text
      wrongTargetId = "11111111-2222-3333-4444-000000000002" :: T.Text
      activePage = "11111111-2222-3333-4444-000000000003" :: T.Text
      stalePage = "11111111-2222-3333-4444-000000000004" :: T.Text
      manualPage = "11111111-2222-3333-4444-000000000005" :: T.Text
      unverifiedPage = "11111111-2222-3333-4444-000000000006" :: T.Text
      inactiveKey = "github-repository:19" :: T.Text
      claim page key = Aeson.object
        [ "page_id" Aeson..= (page :: T.Text), "claimed_source_id" Aeson..= (key :: Maybe T.Text) ]
      binding page key = Aeson.object
        [ "page_id" Aeson..= (page :: T.Text), "source_id" Aeson..= (key :: T.Text) ]
      claimsOn target complete timestamp rows = Aeson.object
        [ "schema" Aeson..= ("ox0-notion-public-claims-v1" :: T.Text), "target_id" Aeson..= (target :: T.Text)
        , "complete" Aeson..= (complete :: Bool), "observed_at" Aeson..= (timestamp :: UTCTime)
        , "rows" Aeson..= (rows :: [Value]) ]
      ledgerOn target rows = Aeson.object
        [ "schema" Aeson..= ("ox0-notion-ownership-ledger-v1" :: T.Text), "target_id" Aeson..= (target :: T.Text)
        , "bindings" Aeson..= (rows :: [Value]) ]
      report manifest inventory ledger = catalogStaleRowSummary now pol catalogDigest targetId (sha256Hex (toBytes ledger))
        (toBytes manifest) (toBytes inventory) (toBytes ledger)
      staleResult verified stale unowned manual clear = (clear, Aeson.object
        [ "schema" Aeson..= ("ox0-notion-stale-row-counts-v1" :: T.Text)
        , "verified_managed" Aeson..= (verified :: Int), "stale_managed" Aeson..= (stale :: Int)
        , "unverified_claims" Aeson..= (unowned :: Int), "manual_rows" Aeson..= (manual :: Int)
        , "no_stale_or_unverified" Aeson..= (clear :: Bool) ])
      sourceClaims = [claim activePage (Just stableId), claim manualPage Nothing]
      matchedBindings = [binding activePage stableId]
      current = claimsOn targetId True now
      bindings = ledgerOn targetId
      claimsWithStale = sourceClaims <> [claim stalePage (Just inactiveKey)]
      claimWithCopy = claimsWithStale <> [claim unverifiedPage (Just inactiveKey)]
      ownedWithStale = matchedBindings <> [binding stalePage inactiveKey]
  let readinessCount manifest inventory = catalogPublicInventoryCount now pol catalogDigest targetId
        (toBytes manifest) (toBytes inventory)
      countRows eligible rows claimsRequiringProvenance = Aeson.object
        [ "schema" Aeson..= ("ox0-notion-public-inventory-counts-v1" :: T.Text)
        , "eligible" Aeson..= (eligible :: Int), "rows_scanned" Aeson..= (rows :: Int)
        , "claims_requiring_provenance" Aeson..= (claimsRequiringProvenance :: Int) ]
  assert "public Notion count emits aggregate scope, rows, and unverified claim counts without any ledger"
    (readinessCount wanted (current claimWithCopy) == Right (countRows 1 4 3))
  assert "public Notion count confirms an empty inventory without claiming ownership or collision safety"
    (readinessCount wanted (current []) == Right (countRows 1 0 0))
  assert "public Notion count rejects the old scope and validates fresh source before live reading"
    (isRejected (readinessCount previousHomepageScope (current []))
      && isRejected (validatePublicInventorySource now pol catalogDigest
        (toBytes (publicManifest (addUTCTime (-301) now) [desired]))))
  assert "public Notion count rejects wrong target or incomplete inventory"
    (all isRejected
      [ readinessCount wanted (claimsOn wrongTargetId True now sourceClaims)
      , readinessCount wanted (claimsOn targetId False now sourceClaims)
      ])
  assert "Notion public stale dry-run only flags rows paired to a matching target ownership ledger"
    (report wanted (current claimWithCopy) (bindings ownedWithStale) == Right (staleResult 2 1 1 1 False))
  assert "Notion public stale dry-run never adopts copied Source IDs or counts them as owned"
    (report wanted (current claimsWithStale) (bindings matchedBindings) == Right (staleResult 1 0 1 1 False))
  assert "Notion public stale dry-run leaves manual rows alone and identifies no outstanding managed claims"
    (report wanted (current sourceClaims) (bindings matchedBindings) == Right (staleResult 1 0 0 1 True))
  assert "Notion public stale dry-run rejects wrong or incomplete target, stale source, empty source, or uncertain identity"
    (all isRejected
      [ report wanted (claimsOn wrongTargetId True now sourceClaims) (bindings matchedBindings)
      , report wanted (current sourceClaims) (ledgerOn wrongTargetId matchedBindings)
      , report wanted (claimsOn targetId False now sourceClaims) (bindings matchedBindings)
      , report wanted (claimsOn targetId True (addUTCTime (-1) now) sourceClaims) (bindings matchedBindings)
      , report wanted (claimsOn targetId True (addUTCTime 1 now) sourceClaims) (bindings matchedBindings)
      , report (publicManifest (addUTCTime (-301) now) [desired]) (current sourceClaims) (bindings matchedBindings)
      , report (publicManifest now []) (current claimsWithStale) (bindings ownedWithStale)
      , report wanted (current (claim activePage (Just stableId) : sourceClaims)) (bindings matchedBindings)
      , report wanted (current sourceClaims) (bindings (matchedBindings <> [binding manualPage stableId]))
      , report wanted (current sourceClaims) (bindings ownedWithStale)
      , catalogStaleRowSummary now pol catalogDigest targetId (sha256Hex (toBytes (bindings [])))
          (toBytes wanted) (toBytes (current sourceClaims)) (toBytes (bindings matchedBindings))
      , report wanted (current [claim activePage (Just inactiveKey)]) (bindings matchedBindings)
      , report (publicManifest now [desired, notionRow inactiveKey "renamed" (repoUrl "renamed") Nothing])
          (current sourceClaims) (bindings matchedBindings)
      ])

  let notionSource = "12345678-1234-1234-1234-123456789abc" :: T.Text
      otherSource = "12345678-1234-1234-1234-123456789abd" :: T.Text
      sourceMeta ident repositoryType = Aeson.object
        [ "object" Aeson..= ("data_source" :: T.Text), "id" Aeson..= (ident :: T.Text)
        , "properties" Aeson..= Aeson.object
            [ "Name" Aeson..= schemaProp "title" "title"
            , "Repository" Aeson..= schemaProp "rep" repositoryType
            , "Source ID" Aeson..= schemaProp "src" "rich_text"
            , "Language" Aeson..= schemaProp "lang" "rich_text"
            , "Human notes" Aeson..= schemaProp "human" "rich_text"
            ]
        ]
      schemaProp ident typ = Aeson.object ["id" Aeson..= (ident :: T.Text), "type" Aeson..= (typ :: T.Text)]
      managedProp ident typ form value = Aeson.object
        ["id" Aeson..= (ident :: T.Text), "type" Aeson..= (typ :: T.Text), form Aeson..= (value :: Value)]
      plain t = Aeson.toJSON [Aeson.object ["plain_text" Aeson..= (t :: T.Text)]]
      notionPage sourceId identity = Aeson.object
        [ "object" Aeson..= ("page" :: T.Text), "in_trash" Aeson..= False
        , "parent" Aeson..= Aeson.object
            ["type" Aeson..= ("data_source_id" :: T.Text), "data_source_id" Aeson..= (sourceId :: T.Text)]
        , "properties" Aeson..= Aeson.object
            [ "Name" Aeson..= managedProp "title" "title" "title" (plain "renamed")
            , "Repository" Aeson..= managedProp "rep" "url" "url" (Aeson.toJSON (repoUrl "renamed"))
            , "Source ID" Aeson..= managedProp "src" "rich_text" "rich_text" (plain identity)
            , "Language" Aeson..= managedProp "lang" "rich_text" "rich_text" (plain "Kotlin")
            , "Human notes" Aeson..= ("Never include manual text" :: T.Text)
            ]
        ]
      apiPage more cursor rows = Aeson.object
        [ "object" Aeson..= ("list" :: T.Text), "has_more" Aeson..= (more :: Bool)
        , "next_cursor" Aeson..= (cursor :: Maybe T.Text), "results" Aeson..= (rows :: [Value]) ]
      notionReply value = Right (HttpResponse 200 [] (toBytes value))
      notionSchemaRequest req =
        hreqMethod req == "GET"
          && hreqUrl req == "https://api.notion.com/v1/data_sources/" <> notionSource
          && hreqBody req == Nothing
          && hreqHeaders req == [("Authorization", "Bearer fixture-token"), ("Notion-Version", "2026-12-01")]
      notionApi meta first next = HttpTransport $ \req ->
        if notionSchemaRequest req
          then pure (notionReply meta)
          else if hreqMethod req == "POST" && ("/" <> notionSource <> "/query?filter_properties=title&filter_properties=rep&filter_properties=src&filter_properties=lang") `T.isSuffixOf` hreqUrl req
               && lookup "Notion-Version" (hreqHeaders req) == Just "2026-12-01"
               && lookup "Authorization" (hreqHeaders req) == Just "Bearer fixture-token"
               && maybe False (\b -> "github-repository:" `BS.isInfixOf` b && "\"result_type\":\"page\"" `BS.isInfixOf` b) (hreqBody req)
            then pure (notionReply (if maybe False (BS.isInfixOf "start_cursor") (hreqBody req) then next else first))
            else unexpectedCatalogRequest "Notion fixture attempted an unapproved API request"
      emptyNotion = apiPage False Nothing []
      frontNotion = apiPage True (Just "cursor-1") [notionPage notionSource stableId]
      mockedNotion = notionApi (sourceMeta notionSource "url") frontNotion
        (apiPage False Nothing [notionPage notionSource "human-owned"])
      readMock t = readNotionSnapshot t notionSource "fixture-token"

  scans <- newIORef (0 :: Int)
  queryLog <- newIORef ([] :: [Value])
  let claimsPage pid ident parentId = Aeson.object
        [ "object" Aeson..= ("page" :: T.Text), "id" Aeson..= (pid :: T.Text), "in_trash" Aeson..= False
        , "parent" Aeson..= Aeson.object [ "type" Aeson..= ("data_source_id" :: T.Text)
          , "data_source_id" Aeson..= (parentId :: T.Text) ]
        , "properties" Aeson..= Aeson.object ["Source ID" Aeson..= managedProp "src" "rich_text" "rich_text" (plain ident)]
        ]
      claimOne = claimsPage activePage stableId notionSource
      claimTwo = claimsPage manualPage "synthetic private marker, do not emit" notionSource
      queryA = Aeson.object ["page_size" Aeson..= (100 :: Int), "result_type" Aeson..= ("page" :: T.Text)]
      queryB = Aeson.object ["page_size" Aeson..= (100 :: Int), "result_type" Aeson..= ("page" :: T.Text),
        "start_cursor" Aeson..= ("cursor-1" :: T.Text)]
      firstClaims = apiPage True (Just "cursor-1") [claimOne]
      endClaims = apiPage False Nothing [claimTwo]
      publicInventoryTransport batches = HttpTransport $ \req -> do
        if notionSchemaRequest req then do
          modifyIORef' scans (+1)
          pure (notionReply (sourceMeta notionSource "url"))
        else if hreqMethod req == "POST"
          && hreqUrl req == "https://api.notion.com/v1/data_sources/" <> notionSource <> "/query?filter_properties=src"
          && lookup "Notion-Version" (hreqHeaders req) == Just "2026-12-01"
          && lookup "Authorization" (hreqHeaders req) == Just "Bearer fixture-token"
          then case hreqBody req >>= either (const Nothing) Just . Aeson.eitherDecodeStrict' of
            Just body | body == queryA || body == queryB -> do
              modifyIORef' queryLog (<> [body])
              n <- readIORef scans
              pure (notionReply (batches n (body == queryB)))
            _ -> unexpectedCatalogRequest "public claims request has a row filter or unexpected shape"
          else unexpectedCatalogRequest "public claims attempted an unapproved URL/method"
      replayClaims = publicInventoryTransport (\_ next -> if next then endClaims else firstClaims)
      validPublicInventory = claimsOn notionSource True now
        [ claim activePage (Just stableId), claim manualPage Nothing ]
      runPublicInventory t = do
        writeIORef scans 0
        writeIORef queryLog []
        readPublicClaimsInventory (pure now) t notionSource "fixture-token"
      publicInventoryError label result = case result of
        Left code -> notionReadCode code == label
        Right _ -> False
  assert "public Hub inventory scans twice with only projected Source ID; normalizes manual text away"
    . (== Right validPublicInventory) =<< runPublicInventory replayClaims
  assert "public Hub requests exact unfiltered pagination, no details or write routes"
    . (== [queryA, queryB, queryA, queryB]) =<< readIORef queryLog
  assert "stable live-read shape feeds the dry-run verifier without publishing identifiers"
    (case catalogStaleRowSummary now pol catalogDigest notionSource (sha256Hex (toBytes (ledgerOn notionSource matchedBindings)))
      (toBytes wanted) (toBytes validPublicInventory) (toBytes (ledgerOn notionSource matchedBindings)) of
       Right (True, summary) -> summary == snd (staleResult 1 0 0 1 True)
       _ -> False)
  let drift = publicInventoryTransport (\n next -> case (n, next) of
        (2, True) -> apiPage False Nothing [claimsPage manualPage inactiveKey notionSource]
        (_, True) -> endClaims
        _ -> firstClaims)
      duplicatePage = publicInventoryTransport (\_ next -> if next then apiPage False Nothing [claimOne] else firstClaims)
      cursorRepeat = publicInventoryTransport (\_ next -> if next then apiPage True (Just "cursor-1") [claimTwo] else firstClaims)
      wrongParentClaims = publicInventoryTransport (\_ _ -> apiPage False Nothing [claimsPage activePage stableId otherSource])
      badReserved = publicInventoryTransport (\_ _ -> apiPage False Nothing [claimsPage activePage " github-repository:0" notionSource])
      claimOverProjection = case claimOne of
        Object row | Just (Object props) <- KM.lookup "properties" row ->
          Object (KM.insert "properties" (Object (KM.insert "Name" (String "must never be projected") props)) row)
        row -> row
      extraProperties = publicInventoryTransport (\_ _ -> apiPage False Nothing [claimOverProjection])
      rateLimited = HttpTransport (\req ->
        if notionSchemaRequest req then pure (notionReply (sourceMeta notionSource "url"))
        else pure (Right (HttpResponse 429 [] "synthetic withheld response body")))
  assert "public Hub inventory rejects observed drift between complete scans"
    . publicInventoryError "notion_public_claims_not_stable" =<< runPublicInventory drift
  assert "public Hub inventory rejects duplicate page, repeated cursor, wrong parent, or unexpected projection"
    . all (publicInventoryError "notion_public_claims_invalid") =<< traverse runPublicInventory
      [duplicatePage, cursorRepeat, wrongParentClaims, badReserved, extraProperties]
  assert "public Hub inventory returns only coarse diagnostics for rate limits"
    . publicInventoryError "notion_public_claims_query_rate_limited" =<< runPublicInventory rateLimited
  assert "public Hub inventory rejects invalid source before requests"
    . publicInventoryError "notion_public_claims_invalid"
    =<< readPublicClaimsInventory (pure now) noNetwork "invalid-source" "fixture-token"

  calls <- newIORef ([] :: [T.Text])
  let firstManual = "12345678-1234-1234-1234-123456789aaa" :: T.Text
      laterManual = "12345678-1234-1234-1234-123456789aab" :: T.Text
      projectedManual pid repo ident = Aeson.object
        [ "object" Aeson..= ("page" :: T.Text), "id" Aeson..= (pid :: T.Text)
        , "in_trash" Aeson..= False
        , "parent" Aeson..= Aeson.object ["type" Aeson..= ("data_source_id" :: T.Text),
          "data_source_id" Aeson..= notionSource]
        , "properties" Aeson..= Aeson.object
          [ "Repository" Aeson..= managedProp "rep" "url" "url" (Aeson.toJSON (repo :: T.Text))
          , "Source ID" Aeson..= managedProp "src" "rich_text" "rich_text" (plain ident) ]]
      primary = projectedManual firstManual "https://example.invalid/" "fixture-private-manual"
      secondary = projectedManual laterManual (T.toUpper (repoUrl "renamed") <> "/") "human-owned"
      exactSchema = "https://api.notion.com/v1/data_sources/" <> notionSource
      projectedQuery = exactSchema <> "/query?filter_properties=rep&filter_properties=src"
      inventoryTransport second = HttpTransport $ \req ->
        let acceptedHeaders = lookup "Authorization" (hreqHeaders req) == Just "Bearer fixture-token"
              && lookup "Notion-Version" (hreqHeaders req) == Just "2026-12-01"
            reply label value = modifyIORef' calls (<> [label]) >> pure (notionReply value)
        in if not acceptedHeaders then unexpectedCatalogRequest "wrong inventory fixture headers"
        else case (hreqMethod req, hreqUrl req, hreqBody req) of
          ("GET", url, Nothing) | url == exactSchema ->
            reply "schema" (sourceMeta notionSource "url")
          ("POST", url, Just body) | url == projectedQuery && not ("\"filter\"" `BS.isInfixOf` body) ->
            if "\"start_cursor\":\"next\"" `BS.isInfixOf` body then reply "second-query" second
            else reply "first-query" (apiPage True (Just "next") [primary])
          _ -> unexpectedCatalogRequest "inventory fixture read unexpected fields, endpoint or method"
      inventoryRun second = readCollisionInventory (inventoryTransport second) notionSource "fixture-token"
      failedInventory = either ((== "notion_inventory_invalid") . notionReadCode) (const False)
  currentInventory <- inventoryRun (apiPage False Nothing [secondary])
  assert "empty-ledger transport counts collisions but exposes no manual identifier or URL"
    (case currentInventory of
       Right snapshot ->
         catalogCollisionReadSummary now pol catalogDigest (toBytes wanted) (toBytes snapshot)
           == Right (Aeson.object [ "schema" Aeson..= ("ox0-notion-collision-counts-v1" :: T.Text),
             "eligible" Aeson..= (1 :: Int), "rows_scanned" Aeson..= (2 :: Int), "conflicts" Aeson..= (1 :: Int) ])
          && not ("fixture-private-manual" `BS.isInfixOf` toBytes snapshot)
       _ -> False)
  assert "schema then narrow queries only, never page detail or mutation"
    . (== ["schema", "first-query", "second-query"]) =<< readIORef calls
  cycleResult <- inventoryRun (apiPage True (Just "next") [secondary])
  unexpectedOwnership <- inventoryRun (apiPage False Nothing
    [projectedManual laterManual (repoUrl "renamed") stableId])
  assert "collision run fails closed for cyclic cursor or unowned reserved identity"
    (all failedInventory [cycleResult, unexpectedOwnership])

  assert "read-only Notion normalization pins property IDs and pagination and ignores private manual fields"
    . (== Right (sandbox [desired])) =<< readMock mockedNotion
  invalidSources <- traverse readMock
    [ notionApi (sourceMeta otherSource "url") emptyNotion emptyNotion
    , notionApi (sourceMeta notionSource "rich_text") emptyNotion emptyNotion
    , notionApi (sourceMeta notionSource "url") (apiPage True Nothing []) emptyNotion
    , notionApi (sourceMeta notionSource "url") frontNotion frontNotion
    , notionApi (sourceMeta notionSource "url") (apiPage False Nothing [notionPage otherSource stableId]) emptyNotion
    ]
  assert "Notion read refuses mismatched source IDs/types, missing or repeating cursors and wrong row ownership"
    (all isRejected invalidSources)

  let observedCode = either notionReadCode (const "success")
      fixedResponse status = HttpTransport (const (pure (Right (HttpResponse status [] "fixture-private-body"))))
      unauthorizedSchemaRequest = HttpTransport $ \req ->
        if notionSchemaRequest req
          then pure (Right (HttpResponse 401 [] "fixture-private-body"))
          else unexpectedCatalogRequest "Notion schema 401 must not query or change the source"
  codes <- traverse (fmap observedCode . readMock)
    [ unauthorizedSchemaRequest, fixedResponse 403, fixedResponse 200
    , HttpTransport (const (pure (Left "fixture-private-transport")))
    , HttpTransport (\req -> if hreqMethod req == "GET"
        then pure (notionReply (sourceMeta notionSource "url"))
        else pure (Right (HttpResponse 404 [] "fixture-private-body")))
    ]
  assert "Notion diagnostics expose fixed phases and never return response or transport text"
    (codes == ["notion_schema_unauthorized", "notion_schema_forbidden", "notion_schema_invalid_json",
      "notion_schema_transport", "notion_query_not_found"]
      && map observedCode invalidSources == ["notion_schema_mismatch", "notion_schema_mismatch",
        "notion_query_pagination", "notion_query_pagination", "notion_query_invalid_response"])

  invalidConfig <- readNotionSnapshot
    (HttpTransport (const (unexpectedCatalogRequest "invalid Notion configuration reached transport")))
    "fixture-invalid-id" "fixture-token"
  assert "Notion invalid source is distinguished before external transport"
    (observedCode invalidConfig == "notion_config_invalid_source")
  positivePlan <- readMock mockedNotion
  assert "Notion fixture emits one equal no-op intent and excludes the manually owned row"
    (either (const False) (\snapshot -> plan wanted snapshot == Right (canonicalPlan "noop" [])) positivePlan)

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
              , "<item><title>Upper API Research</title><link>", httpsP, "r2a.ox0.uk/API</link><pubDate>Sat, 19 Dec 2026 02:30:00 GMT</pubDate></item>"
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
          && (httpsP <> "r2a.ox0.uk/API") `elem` urls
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
      withSyntheticCommits times = HttpTransport $ \req ->
        case hreqUrl req of
          u | "/commits?" `T.isInfixOf` u && "&page=1" `T.isSuffixOf` u ->
            pure (Right (HttpResponse 200 [] (commitPayload times)))
          u | "/commits?" `T.isInfixOf` u ->
            pure (Left "unexpected further page after guaranteed Focus saturation")
          _ -> runHttpRequest mockCollectorTransport req
      collectSynthetic times =
        let env = RuntimeEnv (withSyntheticCommits times) (pure now) (const (pure ()))
        in collectCuratedDataWithEnv pol env (addUTCTime 60 now) Nothing Nothing Nothing Nothing
      focusEvidence bundle = map fcardHighlight (csdFocus (ebSiteData bundle))
  (mixedCommits, _) <- collectSynthetic mixedTimes
  assert "Focus excludes old and future commit timestamps from published counts"
    (not (null (focusEvidence mixedCommits))
      && all (T.isInfixOf "2 commits in the last") (focusEvidence mixedCommits))
  assert "Focus selects the newest in-window commit subject, never its body or a future subject"
    (all ((== "Verify dashboard recovery <report>") . fcardRecentChange) (csdFocus (ebSiteData mixedCommits)))
  assert "Focus does not publish cumulative downloads"
    (not (any (T.isInfixOf "downloads") (focusEvidence mixedCommits)))
  let saturatedTimes = concatMap (\day -> replicate 10 (addUTCTime (negate (fromIntegral day) * 86400) now)) [0 .. 9 :: Int]
  (saturatedCommits, _) <- collectSynthetic saturatedTimes
  assert "completed-work base plus ten active days saturates Focus while count stays a lower bound"
    (not (null (focusEvidence saturatedCommits))
      && all (T.isInfixOf "100+ commits in the last") (focusEvidence saturatedCommits)
      && not (any (T.isInfixOf "unexpected further page" . cwReason) (ebWarnings saturatedCommits)))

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
    staged <- loadPublicArtifacts stageDir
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
    staged <- loadPublicArtifacts stageDir
    pure (res, staged)
  case (eBootBytes, bootArt, renderSafeShell pol tmplTxt cssRaw) of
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
    Right publishedA <- pure (renderPublicSite pol tmplTxt cssRaw maliciousData)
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

        Right candidateB <- loadPublicArtifacts stageBDir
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
            Right stagedBArt <- loadPublicArtifacts stageCDir
            Right firstCandidate <- loadPublicArtifacts stageBDir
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
            Right statelessArtifact <- loadPublicArtifacts statelessStage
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
  assert "parseSitemapUrls rejects missing whitespace between XML declaration pseudo-attributes"
    (case parseSitemapUrls 4096 10 (TE.encodeUtf8 ("<?xml version=\"1.0\"encoding=\"UTF-8\"?><urlset xmlns=\"" <> smapNs <> "\"><url><loc>" <> oxBase <> "</loc></url></urlset>")) of Left _ -> True; Right _ -> False)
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

  -- The Impact search currently has 105 real results. Exercise two pages,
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

  putStrLn "PASS: all ox0-curation PwTP & contract tests passed."
