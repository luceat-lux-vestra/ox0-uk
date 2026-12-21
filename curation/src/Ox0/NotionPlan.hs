{-# LANGUAGE OverloadedStrings #-}
-- | Pure planning only: no Notion transport, secrets, or destructive operations.
module Ox0.NotionPlan (catalogPlan, catalogCollisionReadSummary, catalogStaleRowSummary, catalogPublicInventoryCount, validatePublicInventorySource, validSourceKey) where

import Control.Monad (unless, when)
import Data.Aeson (Value, object, withObject, (.:), (.=))
import Data.Aeson.Types (Parser, parseEither)
import Data.ByteString (ByteString)
import Data.Char (isAlphaNum, isAscii, isDigit, isHexDigit)
import Data.Map.Strict (Map)
import qualified Data.Map.Strict as Map
import Data.Maybe (catMaybes, maybeToList)
import qualified Data.Set as Set
import Data.Text (Text)
import qualified Data.Text as T
import Data.Time (UTCTime, diffUTCTime)
import Ox0.Codec.StrictJson (checkClosedKeys, decodeStrictJson)
import Ox0.Crypto.Sha256 (sha256Hex)
import Ox0.Policy (Policy, polOwner, polSite)
import Ox0.Site.Contract (containsForbiddenHost)

data Row = Row
  { rowKey :: !Text
  , rowName :: !Text
  , rowUrl :: !Text
  , rowLanguage :: !(Maybe Text)
  }

rowParser :: Value -> Parser Row
rowParser = withObject "managed project row" $ \o -> do
  checkClosedKeys ["source_id", "name", "repository", "language"] o
  key <- o .: "source_id"
  unless (validSourceKey key) $ fail "invalid canonical repository source ID"
  Row key <$> o .: "name" <*> o .: "repository" <*> o .: "language"

validSourceKey :: Text -> Bool
validSourceKey key = case T.stripPrefix "github-repository:" key of
  Just n -> not (T.null n) && not ("0" `T.isPrefixOf` n)
    && T.compareLength n 24 /= GT && T.all isDigit n
  Nothing -> False

uniqueRows :: [Value] -> Parser (Map Text Row)
uniqueRows values = do
  when (length values > 500) $ fail "too many managed rows"
  rows <- traverse rowParser values
  let byId = Map.fromList [(rowKey r, r) | r <- rows]
  unless (Map.size byId == length rows) $ fail "duplicate managed repository source ID"
  pure byId

publicRows :: UTCTime -> Policy -> Text -> Value -> Parser (Map Text Row)
publicRows now pol digest = fmap snd . publicRowsObserved now pol digest

publicRowsObserved :: UTCTime -> Policy -> Text -> Value -> Parser (UTCTime, Map Text Row)
publicRowsObserved now pol policyDigest = withObject "public catalog" $ \o -> do
  checkClosedKeys ["schema", "scope", "policy_sha256", "observed_at", "projects"] o
  schema <- o .: "schema"
  scope <- o .: "scope"
  digest <- o .: "policy_sha256"
  observed <- o .: "observed_at"
  unless (schema == ("ox0-public-catalog-v1" :: Text) && scope == ("ep-public-hub-v1" :: Text)
    && digest == policyDigest && T.compareLength digest 64 == EQ && T.all isHexDigit digest) $
      fail "unexpected catalog schema, scope, or policy"
  let age = diffUTCTime now observed
  unless (age >= 0 && age <= 3600) $ fail "catalog is stale or from the future"
  rows <- o .: "projects" >>= uniqueRows
  when (Map.null rows) $ fail "empty catalog may not drive a sync"
  let owner = polOwner pol
      validOwner = not (T.null owner) && T.compareLength owner 39 /= GT
                   && T.all (\c -> isAscii c && (isAlphaNum c || c == '-')) owner
      validName t = not (T.null t) && t `notElem` [".", ".."] && T.compareLength t 100 /= GT
                    && T.all (\c -> isAscii c && (isAlphaNum c || c `elem` (".-_" :: String))) t
      legalLanguage t = not (T.null t) && T.compareLength t 64 /= GT
                        && T.all (\c -> isAscii c && (isAlphaNum c || c `elem` ("#+-. " :: String))) t
      valid r = validName (rowName r)
        && rowUrl r == "https://github.com/" <> owner <> "/" <> rowName r
        && maybe True legalLanguage (rowLanguage r)
        && not (any (containsForbiddenHost (polSite pol)) ([rowName r, rowUrl r] <> maybeToList (rowLanguage r)))
  unless (validOwner && all valid rows) $ fail "catalog contains a noncanonical public repository projection"
  pure (observed, rows)

sandboxRows :: Value -> Parser (Map Text Row)
sandboxRows = withObject "normalized managed snapshot" $ \o -> do
  checkClosedKeys ["schema", "complete", "properties", "rows"] o
  schema <- o .: "schema"
  complete <- o .: "complete"
  properties <- o .: "properties"
  let expected = Map.fromList
        [ ("Name", "title"), ("Repository", "url")
        , ("Source ID", "rich_text"), ("Language", "rich_text")
        ] :: Map Text Text
  unless (schema == ("ox0-notion-managed-v1" :: Text) && complete && properties == expected) $
    fail "managed snapshot incomplete or managed property types differ"
  o .: "rows" >>= uniqueRows

propertyText :: Text -> Value
propertyText text = object ["type" .= ("text" :: Text), "text" .= object ["content" .= text]]

propertyList :: Text -> [Value] -> Value
propertyList kind values = object ["type" .= kind, (if kind == "title" then "title" else "rich_text") .= values]

planOne :: Map Text Row -> Row -> Value
planOne old row = object
  [ "source_id" .= rowKey row
  , "action" .= action
  , "properties" .= object changed
  ]
  where
    previous = Map.lookup (rowKey row) old
    changed =
      [ "Name" .= propertyList "title" [propertyText (rowName row)]
      | maybe True ((/= rowName row) . rowName) previous ]
      <> [ "Repository" .= object ["type" .= ("url" :: Text), "url" .= rowUrl row]
         | maybe True ((/= rowUrl row) . rowUrl) previous ]
      <> [ "Source ID" .= propertyList "rich_text" [propertyText (rowKey row)]
         | Map.notMember (rowKey row) old ]
      <> [ "Language" .= propertyList "rich_text" (maybe [] (pure . propertyText) (rowLanguage row))
         | maybe True ((/= rowLanguage row) . rowLanguage) previous ]
    action
      | Map.notMember (rowKey row) old = "create" :: Text
      | null changed = "noop"
      | otherwise = "update"

-- Source visibility/provenance originates in the catalog exporter. This parser
-- checks the allowlisted projection but cannot independently attest GitHub
-- visibility or a fixture's authenticity. No output may be applied as a write.
catalogPlan :: UTCTime -> Policy -> Text -> ByteString -> ByteString -> Either String Value
catalogPlan now pol digest catalog snapshot = do
  source <- decodeStrictJson 524288 catalog >>= parseEither (publicRows now pol digest)
  target <- decodeStrictJson 524288 snapshot >>= parseEither sandboxRows
  pure (object ["schema" .= ("ox0-notion-dry-run-v1" :: Text),
                "actions" .= map (planOne target) (Map.elems source)])

-- | Fixture-only publication readiness check. Inputs must independently
-- come from a complete source scan, a same-target unfiltered inventory, and
-- a trusted ownership ledger; the CLI cannot attest their authenticity.
-- A row's editable Source ID alone does not establish ownership.
-- The summary deliberately has no page/repository identifiers or mutations.
catalogStaleRowSummary
  :: UTCTime -> Policy -> Text -> Text -> Text -> ByteString -> ByteString -> ByteString
  -> Either String (Bool, Value)
catalogStaleRowSummary now pol digest expectedTarget pinnedLedgerSha catalog inventory ledger = do
  unless (validNotionId expectedTarget) $ Left "invalid expected target"
  unless (pinnedLedgerSha == sha256Hex ledger) $ Left "ownership ledger does not match its approved digest"
  (source, claims) <- publicInventoryInputs now pol digest expectedTarget catalog inventory
  owned <- decodeStrictJson 524288 ledger >>= parseEither ledgerBindings
  unless (all (\(page, key) -> Map.lookup page claims == Just (Just key)) (Map.toList owned)) $
    Left "inventory does not confirm every ledger binding"
  let unverified = Map.size (Map.filter (/= Nothing) (Map.difference claims owned))
      manual = Map.size (Map.filter (== Nothing) claims)
      stale = Map.size (Map.filter (`Map.notMember` source) owned)
      clear = stale == 0 && unverified == 0
  pure (clear, object
    [ "schema" .= ("ox0-notion-stale-row-counts-v1" :: Text)
    , "verified_managed" .= Map.size owned
    , "stale_managed" .= stale
    , "unverified_claims" .= unverified
    , "manual_rows" .= manual
    , "no_stale_or_unverified" .= clear
    ])
  where
    ledgerBindings = withObject "trusted ownership bindings" $ \o -> do
      checkClosedKeys ["schema", "target_id", "bindings"] o
      schema <- o .: "schema"
      target <- o .: "target_id"
      unless (schema == ("ox0-notion-ownership-ledger-v1" :: Text) && sameNotionId expectedTarget target) $
        fail "wrong ledger target or schema"
      rows <- o .: "bindings"
      bindings <- traverse (withObject "ownership binding" $ \row -> do
        checkClosedKeys ["page_id", "source_id"] row
        page <- T.toLower <$> row .: "page_id"
        key <- row .: "source_id"
        unless (validNotionId page && validSourceKey key) $ fail "invalid ownership binding"
        pure (page, key)) rows
      unless (Set.size (Set.fromList (map snd bindings)) == length bindings) $ fail "duplicate verified source ID"
      boundedClaims bindings

-- | First protected read: count the source and target without adopting
-- claims, checking URL collisions, attesting ledger ownership or writing.
catalogPublicInventoryCount
  :: UTCTime -> Policy -> Text -> Text -> ByteString -> ByteString -> Either String Value
catalogPublicInventoryCount now pol digest expectedTarget catalog inventory = do
  (source, claims) <- publicInventoryInputs now pol digest expectedTarget catalog inventory
  pure (object
    [ "schema" .= ("ox0-notion-public-inventory-counts-v1" :: Text)
    , "eligible" .= Map.size source
    , "rows_scanned" .= Map.size claims
    , "claims_requiring_provenance" .= Map.size (Map.filter (/= Nothing) claims)
    ])

validatePublicInventorySource :: UTCTime -> Policy -> Text -> ByteString -> Either String ()
validatePublicInventorySource now pol digest = fmap (const ()) . publicInventorySource now pol digest

publicInventorySource :: UTCTime -> Policy -> Text -> ByteString -> Either String (UTCTime, Map Text Row)
publicInventorySource now pol digest catalog = do
  (observed, source) <- decodeStrictJson 524288 catalog >>= parseEither (publicRowsObserved now pol digest)
  unless (diffUTCTime now observed <= 300) $ Left "public catalog observation is stale"
  unless (Set.size (Set.fromList (map (T.toLower . rowUrl) (Map.elems source))) == Map.size source) $
    Left "duplicate eligible repository URL"
  pure (observed, source)

publicInventoryInputs
  :: UTCTime -> Policy -> Text -> Text -> ByteString -> ByteString
  -> Either String (Map Text Row, Map Text (Maybe Text))
publicInventoryInputs now pol digest expectedTarget catalog inventory = do
  unless (validNotionId expectedTarget) $ Left "invalid expected target"
  (observed, source) <- publicInventorySource now pol digest catalog
  claims <- decodeStrictJson 524288 inventory >>= parseEither (inventoryClaims observed)
  pure (source, claims)
  where
    inventoryClaims observed = withObject "complete target claims" $ \o -> do
      checkClosedKeys ["schema", "target_id", "complete", "observed_at", "rows"] o
      schema <- o .: "schema"
      target <- o .: "target_id"
      complete <- o .: "complete"
      scanned <- o .: "observed_at"
      unless (schema == ("ox0-notion-public-claims-v1" :: Text) && sameNotionId expectedTarget target && complete
        && scanned >= observed && scanned <= now && diffUTCTime now observed <= 300) $
        fail "wrong target, stale, or incomplete claims"
      rows <- o .: "rows"
      claims <- traverse (withObject "target claim" $ \row -> do
        checkClosedKeys ["page_id", "claimed_source_id"] row
        page <- T.toLower <$> row .: "page_id"
        key <- row .: "claimed_source_id"
        unless (validNotionId page && maybe True validSourceKey key) $ fail "invalid target claim"
        pure (page, key)) rows
      boundedClaims claims

boundedClaims :: [(Text, a)] -> Parser (Map Text a)
boundedClaims rows = do
  when (length rows > 500) $ fail "too many target claims"
  let byPage = Map.fromList rows
  unless (Map.size byPage == length rows) $ fail "duplicate target page"
  pure byPage

sameNotionId :: Text -> Text -> Bool
sameNotionId expected observed = validNotionId observed && T.toLower observed == T.toLower expected

validNotionId :: Text -> Bool
validNotionId ident = map T.length (T.splitOn "-" ident) == [8,4,4,4,12]
  && T.all (\c -> c == '-' || (isAscii c && isHexDigit c)) ident

-- | Strict aggregate-only projection for the first independent collision read.
-- No ownership ledger is supplied, so any managed row aborts upstream.
catalogCollisionReadSummary
  :: UTCTime -> Policy -> Text -> ByteString -> ByteString -> Either String Value
catalogCollisionReadSummary now pol digest catalog inventory = do
  source <- decodeStrictJson 524288 catalog >>= parseEither (publicRows now pol digest)
  collision <- decodeStrictJson 524288 inventory >>= parseEither manualUrls
  let eligible = Set.fromList (map (urlKey . rowUrl) (Map.elems source))
      claimed = Set.fromList (map urlKey (catMaybes collision))
  unless (Set.size eligible == Map.size source) $ Left "duplicate eligible repository URL"
  pure (object ["schema" .= ("ox0-notion-collision-counts-v1" :: Text),
    "eligible" .= Set.size eligible, "rows_scanned" .= length collision,
    "conflicts" .= Set.size (Set.intersection eligible claimed)])
  where
    manualUrls = withObject "empty-ledger collision scan" $ \o -> do
      checkClosedKeys ["schema", "complete", "properties", "claims"] o
      schema <- o .: "schema"
      complete <- o .: "complete"
      props <- o .: "properties"
      _ <- sandboxRows (object ["schema" .= ("ox0-notion-managed-v1" :: Text),
        "complete" .= (complete :: Bool), "properties" .= (props :: Value),
        "rows" .= ([] :: [Value])])
      unless (schema == ("ox0-notion-write-inventory-v1" :: Text)) $ fail "wrong inventory schema"
      xs <- o .: "claims"
      when (length (xs :: [Value]) > 500) $ fail "unbounded inventory"
      claims <- traverse (withObject "manual URL claim" $ \claim -> do
        checkClosedKeys ["page_id", "repository", "managed"] claim
        ident <- T.toLower <$> claim .: "page_id"
        repo <- claim .: "repository"
        ownership <- claim .: "managed"
        unless (validNotionId ident
          && (ownership :: Maybe Value) == Nothing
          && maybe True ((<= 2048) . T.length) repo) $ fail "invalid manual URL claim"
        pure (ident, repo)) xs
      unless (Set.size (Set.fromList (map fst claims)) == length claims) $ fail "duplicate page"
      pure (map snd claims)
    urlKey = T.toLower . T.dropWhileEnd (== '/') . T.takeWhile (\c -> c /= '?' && c /= '#') . T.strip
