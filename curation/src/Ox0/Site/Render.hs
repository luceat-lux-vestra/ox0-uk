{-# LANGUAGE OverloadedStrings #-}
-- | Pure deterministic Zero-JS-except-GA HTML renderer hydrating @templates/index.html@
-- using single-pass template slot substitution (inserted content is never
-- re-scanned as template syntax).
module Ox0.Site.Render
  ( renderPublicSite
  , renderSafeShell
  , escapeHtml
  , formatWithCommas
  ) where

import Control.Monad (unless)
import Data.ByteString (ByteString)
import qualified Data.List as L
import Data.Map.Strict (Map)
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Text.Encoding as TE
import Data.Text.Foreign (lengthWord8)
import Ox0.Evidence.Types
import Ox0.Net.Uri (parseStrictHttpsUri, uriHostLower)
import Ox0.Policy (Policy (..), PublicationSource (..), PublicationsConfig (..), SitePolicy (..), publicationHosts)
import Ox0.Site.Contract (PublicArtifactSet (..))

requiredSlots :: [Text]
requiredSlots =
  [ siteCanonicalSlot
  , gaMeasurementSlot
  , "{{OVERVIEW_METRICS}}"
  , "{{FOCUS_ITEMS}}"
  , "{{FEATURED_ITEMS}}"
  , "{{PUBLICATION_ITEMS}}"
  , "{{IMPACT_ITEMS}}"
  ]

siteCanonicalSlot :: Text
siteCanonicalSlot = "{{SITE_CANONICAL_URL}}"

canonicalReplacement :: Policy -> (Text, Text)
canonicalReplacement pol = (siteCanonicalSlot, escapeHtml (siteCanonicalUrl (polSite pol)))

gaMeasurementSlot :: Text
gaMeasurementSlot = "{{GA_MEASUREMENT_ID}}"

-- | The policy-validated GA4 measurement ID (@G-@ + uppercase alphanumerics)
-- needs no HTML escaping; the contract validator pins the rendered pair.
gaReplacement :: Policy -> (Text, Text)
gaReplacement pol = (gaMeasurementSlot, siteGoogleAnalyticsId (polSite pol))

renderPublicSite
  :: Policy
  -> Text                     -- ^ Template HTML (@templates/index.html@)
  -> ByteString               -- ^ Static stylesheet (@site/styles.css@)
  -> Map FilePath ByteString  -- ^ Static verified assets (@site/assets/*@)
  -> CuratedSiteData
  -> Either String PublicArtifactSet
renderPublicSite pol tmpl cssBytes assets dat = do
  mapM_
    (\slot ->
      unless (slot `T.isInfixOf` tmpl) $
        Left ("template missing required slot: " <> T.unpack slot))
    requiredSlots
  let replacements =
        [ canonicalReplacement pol
        , gaReplacement pol
        , ("{{OVERVIEW_METRICS}}",  renderOverviewMetrics (csdOverview dat))
        , ("{{FOCUS_ITEMS}}",       renderFocusCards (polOwner pol) (csdFocus dat))
        , ("{{FEATURED_ITEMS}}",    renderFeaturedCards (polOwner pol) (csdFeatured dat))
        , ("{{PUBLICATION_ITEMS}}", renderPublicationRows pol (csdPublications dat))
        , ("{{IMPACT_ITEMS}}",      renderImpactRows (polOwner pol) (csdImpact dat))
        ]
      renderedHtml = substituteSlotsOnce replacements tmpl
  pure (assembleArtifactSet pol cssBytes assets renderedHtml)

-- | Render a dedicated SafeShell using strictly policy-approved static
-- links and neutral refresh-in-progress copy — zero collected cards, zero
-- collected repository links, and zero collected metrics.
renderSafeShell
  :: Policy
  -> Text                     -- ^ Template HTML (@templates/index.html@)
  -> ByteString               -- ^ Static stylesheet (@site/styles.css@)
  -> Map FilePath ByteString  -- ^ Static verified assets (@site/assets/*@)
  -> Either String PublicArtifactSet
renderSafeShell pol tmpl cssBytes assets = do
  mapM_
    (\slot ->
      unless (slot `T.isInfixOf` tmpl) $
        Left ("template missing required slot: " <> T.unpack slot))
    requiredSlots
  let owner = polOwner pol
      replacements =
        [ canonicalReplacement pol
        , gaReplacement pol
        , ("{{OVERVIEW_METRICS}}",  renderSafeShellOverview pol)
        , ("{{FOCUS_ITEMS}}",       renderFocusCards owner [])
        , ("{{FEATURED_ITEMS}}",    renderFeaturedCards owner [])
        , ("{{PUBLICATION_ITEMS}}", renderPublicationRows pol [])
        , ("{{IMPACT_ITEMS}}",      renderImpactRows owner [])
        ]
      renderedHtml = substituteSlotsOnce replacements tmpl
  pure (assembleArtifactSet pol cssBytes assets renderedHtml)

assembleArtifactSet :: Policy -> ByteString -> Map FilePath ByteString -> Text -> PublicArtifactSet
assembleArtifactSet pol cssBytes assets renderedHtml =
  let canonical = siteCanonicalUrl (polSite pol)
      smapNs = "http:" <> "//www." <> "sitemaps.org/schemas/sitemap/0.9"
      robots =
        T.unlines
          [ "User-agent: *"
          , "Allow: /"
          , "Sitemap: " <> canonical <> "sitemap.xml"
          ]
      sitemap =
        T.unlines
          [ "<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
          , "<urlset xmlns=\"" <> smapNs <> "\">"
          , "  <url><loc>" <> escapeHtml canonical <> "</loc></url>"
          , "</urlset>"
          ]
  in PublicArtifactSet
       { pasIndexHtml  = TE.encodeUtf8 renderedHtml
       , pasStylesCss  = cssBytes
       , pasRobotsTxt  = TE.encodeUtf8 robots
       , pasSitemapXml = TE.encodeUtf8 sitemap
       , pasAssets     = assets
       }

renderSafeShellOverview :: Policy -> Text
renderSafeShellOverview pol =
  let hosts = publicationHosts (polPublications pol)
      domainCount = toInteger (length hosts)
      domainNote =
        if null hosts
          then siteCanonicalUrl (polSite pol)
          else T.intercalate " · " hosts
  in T.unlines
       [ "          <div class=\"metric-cell\">"
       , "            <dt>Portfolio Projects</dt>"
       , "            <dd class=\"num\">—</dd>"
       , "            <dd class=\"metric-note\">Public sync pending</dd>"
       , "          </div>"
       , "          <div class=\"metric-cell\">"
       , "            <dt>Package &amp; Plugin Downloads</dt>"
       , "            <dd class=\"num\">—</dd>"
       , "            <dd class=\"metric-note\">Public sync pending</dd>"
       , "          </div>"
       , "          <div class=\"metric-cell\">"
       , "            <dt>Publishing Domains</dt>"
       , "            <dd class=\"num\">" <> escapeHtml (formatWithCommas domainCount) <> "</dd>"
       , "            <dd class=\"metric-note\">" <> escapeHtml domainNote <> "</dd>"
       , "          </div>"
       ] <> renderImpactOverviewCard

-- | Single-pass template substitution: scans only the original template text and
-- never re-scans substituted values for template slot tokens.
substituteSlotsOnce :: [(Text, Text)] -> Text -> Text
substituteSlotsOnce slots = go
  where
    go txt
      | T.null txt = ""
      | otherwise =
          case earliestMatch slots txt of
            Nothing -> txt
            Just (prefix, val, suffix) ->
              prefix <> val <> go suffix

data SlotMatch = SlotMatch !Int !Text !Text !Text

earliestMatch :: [(Text, Text)] -> Text -> Maybe (Text, Text, Text)
earliestMatch slots txt =
  let matches =
        [ SlotMatch (lengthWord8 pre) pre val suf
        | (key, val) <- slots
        , not (T.null key)
        , let (pre, rest) = T.breakOn key txt
        , Just suf <- [T.stripPrefix key rest]
        ]
  in case matches of
       [] -> Nothing
       (m:ms) ->
         let SlotMatch _ pre val suf =
               L.foldl'
                 (\best@(SlotMatch bestLen _ _ _) cur@(SlotMatch curLen _ _ _) ->
                   if curLen < bestLen then cur else best)
                 m
                 ms
         in Just (pre, val, suf)

formatWithCommas :: Integer -> Text
formatWithCommas n
  | n < 0     = "-" <> formatWithCommas (negate n)
  | otherwise =
      let digits = reverse (show n)
          grouped = T.intercalate "," (reverse (map (T.pack . reverse) (chunksOf3 digits)))
      in grouped
  where
    chunksOf3 [] = []
    chunksOf3 xs = take 3 xs : chunksOf3 (drop 3 xs)

formatCountPlus :: Integer -> Text
formatCountPlus n
  | n <= 0    = "0"
  | otherwise = formatWithCommas n <> "+"

httpsPrefix :: Text
httpsPrefix = "https:" <> "//"

githubProfileUrl :: Text -> Text
githubProfileUrl owner = httpsPrefix <> "github" <> ".com/" <> owner

renderOverviewMetrics :: OverviewMetrics -> Text
renderOverviewMetrics om =
  T.unlines
    [ "          <div class=\"metric-cell\">"
    , "            <dt>Portfolio Projects</dt>"
    , "            <dd class=\"num\">" <> escapeHtml (formatWithCommas (omActiveProjects om)) <> "</dd>"
    , "            <dd class=\"metric-note\">" <> escapeHtml (omProjectsNote om) <> "</dd>"
    , "          </div>"
    , "          <div class=\"metric-cell\">"
    , "            <dt>Package &amp; Plugin Downloads</dt>"
    , "            <dd class=\"num\">" <> escapeHtml (formatCountPlus (omTotalInstalls om)) <> "</dd>"
    , "            <dd class=\"metric-note\">" <> escapeHtml (omInstallsNote om) <> "</dd>"
    , "          </div>"
    , "          <div class=\"metric-cell\">"
    , "            <dt>Publishing Domains</dt>"
    , "            <dd class=\"num\">" <> escapeHtml (formatWithCommas (omPublishingDomains om)) <> "</dd>"
    , "            <dd class=\"metric-note\">" <> escapeHtml (omDomainsNote om) <> "</dd>"
    , "          </div>"
    ] <> renderImpactOverviewCard

renderImpactOverviewCard :: Text
renderImpactOverviewCard =
  T.unlines
    [ "          <div class=\"metric-cell\">"
    , "            <dt>Engineering Impact</dt>"
    , "            <dd class=\"metric-qualitative\">Fixes, reports &amp; benchmarks</dd>"
    , "            <dd class=\"metric-note\"><a class=\"text-link\" href=\"#impact\">View evidence <span aria-hidden=\"true\">→</span></a></dd>"
    , "          </div>"
    ]

joinMetaParts :: [Text] -> Text
joinMetaParts = T.intercalate " <span aria-hidden=\"true\">·</span> " . filter (not . T.null)

renderFocusCards :: Text -> [FocusCard] -> Text
renderFocusCards owner [] =
  T.unlines
    [ "            <article class=\"focus-card\">"
    , "              <p class=\"meta-line\">Status <span aria-hidden=\"true\">·</span> Updating</p>"
    , "              <h3><a href=\"" <> escapeHtml (githubProfileUrl owner) <> "\">Public activity refresh in progress <span aria-hidden=\"true\">↗</span></a></h3>"
    , "              <p class=\"card-desc\">Active engineering tracks will repopulate on the next verified public evidence sync.</p>"
    , "            </article>"
    ]
renderFocusCards _ cards = T.intercalate "\n" (map renderOne cards)
  where
    renderOne c =
      let metaLine =
            joinMetaParts
              ( [escapeHtml (fcardLanguage c) | not (T.null (fcardLanguage c))]
                <> [escapeHtml cat | Just cat <- [fcardCategory c], not (T.null cat)]
                <> ["Active Focus"]
              )
      in T.unlines
           [ "            <article class=\"focus-card\">"
           , "              <p class=\"meta-line\">" <> metaLine <> "</p>"
           , "              <h3><a href=\"" <> escapeHtml (fcardRepoUrl c) <> "\">"
               <> escapeHtml (fcardName c) <> " <span aria-hidden=\"true\">↗</span></a></h3>"
           ]
           <> T.unlines
                [ "              <p class=\"card-desc\">Recent commit: " <> escapeHtml (fcardRecentChange c) <> "</p>"
                | not (T.null (fcardRecentChange c))
                ]
           <> T.unlines
                [ "              <p class=\"card-desc\">" <> escapeHtml (fcardHighlight c) <> "</p>"
                , "              <a class=\"text-link\" href=\"" <> escapeHtml (fcardRepoUrl c <> "/commits")
                    <> "\">View commit history <span aria-hidden=\"true\">↗</span></a>"
                , "            </article>"
                ]

renderFeaturedCards :: Text -> [FeaturedCard] -> Text
renderFeaturedCards owner [] =
  T.unlines
    [ "            <article class=\"project-card\">"
    , "              <p class=\"meta-line\">Portfolio <span aria-hidden=\"true\">·</span> GitHub</p>"
    , "              <h3><a href=\"" <> escapeHtml (githubProfileUrl owner <> "?tab=repositories") <> "\">Public repositories <span aria-hidden=\"true\">↗</span></a></h3>"
    , "              <p class=\"card-desc\">Featured project cards will repopulate on the next verified public evidence sync.</p>"
    , "            </article>"
    ]
renderFeaturedCards _ cards = T.intercalate "\n" (map renderOne cards)
  where
    renderOne c =
      let relPart = case featReleaseTag c of
            Just tag | not (T.null tag) ->
              ["<span class=\"num\">" <> escapeHtml tag <> "</span>"]
            _ -> []
          adoptionMarkup =
            if featDownloads c > 0
              then
                let label = case featPackageSource c of
                      Just src | not (T.null src) -> escapeHtml src <> " downloads"
                      _                           -> "package downloads"
                in "<span class=\"num\">" <> escapeHtml (formatCountPlus (featDownloads c)) <> "</span> " <> label
              else "<span class=\"num\">" <> escapeHtml (formatWithCommas (featStars c)) <> "</span> GitHub stars"
          metaLine =
            joinMetaParts
              ( [escapeHtml (featLanguage c) | not (T.null (featLanguage c))]
                <> [escapeHtml cat | Just cat <- [featCategory c], not (T.null cat)]
                <> relPart
                <> [adoptionMarkup]
              )
      in T.unlines
           [ "            <article class=\"project-card\">"
           , "              <p class=\"meta-line\">" <> metaLine <> "</p>"
           , "              <h3><a href=\"" <> escapeHtml (featRepoUrl c) <> "\">"
               <> escapeHtml (featName c) <> " <span aria-hidden=\"true\">↗</span></a></h3>"
           , "              <p class=\"card-desc\">" <> escapeHtml (featDescription c) <> "</p>"
           , "            </article>"
           ]

renderPublicationRows :: Policy -> [PublicationCard] -> Text
renderPublicationRows pol [] =
  let (srcName, srcHost, srcUrl) = case pubSources (polPublications pol) of
        (s:_) -> (psName s, psHost s, httpsPrefix <> psHost s <> "/")
        []    ->
          let canonical = siteCanonicalUrl (polSite pol)
              host = either (const canonical) uriHostLower (parseStrictHttpsUri canonical)
          in ("Publications", host, canonical)
  in T.unlines
       [ "            <li class=\"index-row\">"
       , "              <a href=\"" <> escapeHtml srcUrl <> "\">"
       , "                <span class=\"meta-line\">"
           <> escapeHtml srcName
           <> " <span aria-hidden=\"true\">·</span> "
           <> escapeHtml srcHost
           <> "</span>"
       , "                <strong>Publication feed refresh in progress</strong>"
       , "              </a>"
       , "            </li>"
       ]
renderPublicationRows _ cards = T.intercalate "\n" (map renderOne cards)
  where
    renderOne p =
      T.unlines
        [ "            <li class=\"index-row\">"
        , "              <a href=\"" <> escapeHtml (pubUrl p) <> "\">"
        , "                <span class=\"meta-line\">"
            <> escapeHtml (pubSource p)
            <> " <span aria-hidden=\"true\">·</span> "
            <> escapeHtml (pubHost p)
            <> "</span>"
        , "                <strong" <> langAttr (pubLanguage p) <> ">" <> escapeHtml (pubTitle p) <> "</strong>"
        , "              </a>"
        , "            </li>"
        ]
      where
        langAttr rawLang =
          let trimmed = T.strip rawLang
           in if T.null trimmed then "" else " lang=\"" <> escapeHtml trimmed <> "\""

renderImpactRows :: Text -> [ImpactCard] -> Text
renderImpactRows owner [] =
  T.unlines
    [ "            <li class=\"index-row\">"
    , "              <a href=\"" <> escapeHtml (githubProfileUrl owner) <> "\">"
    , "                <span class=\"meta-line\">GitHub <span aria-hidden=\"true\">·</span> " <> escapeHtml owner <> "</span>"
    , "                <strong>Upstream contribution index refresh in progress</strong>"
    , "              </a>"
    , "            </li>"
    ]
renderImpactRows _ cards = T.intercalate "\n" (map renderOne cards)
  where
    renderOne i =
      T.unlines
        [ "            <li class=\"index-row\">"
        , "              <a href=\"" <> escapeHtml (impUrl i) <> "\">"
        , "                <span class=\"meta-line\">"
            <> escapeHtml (impKindLabel i)
            <> " <span aria-hidden=\"true\">·</span> "
            <> escapeHtml (impRepo i)
            <> " <span aria-hidden=\"true\">·</span> <span class=\"num\">"
            <> escapeHtml (impDate i)
            <> "</span></span>"
        , "                <strong>" <> escapeHtml (impTitle i) <> "</strong>"
        , "              </a>"
        , "            </li>"
        ]

escapeHtml :: Text -> Text
escapeHtml =
  T.concatMap $ \c -> case c of
    '&'  -> "&amp;"
    '<'  -> "&lt;"
    '>'  -> "&gt;"
    '"'  -> "&quot;"
    '\'' -> "&#39;"
    _    -> T.singleton c
