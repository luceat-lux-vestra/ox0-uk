{-# LANGUAGE OverloadedStrings #-}
-- | Pure planning only: no Notion transport, secrets, or destructive operations.
module Ox0.NotionPlan (catalogPlan, catalogCollisionReadSummary) where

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
  case T.stripPrefix "github-repository:" key of
    Just n | not (T.null n), not ("0" `T.isPrefixOf` n),
             T.compareLength n 24 /= GT, T.all isDigit n -> pure ()
    _ -> fail "invalid canonical repository source ID"
  Row key <$> o .: "name" <*> o .: "repository" <*> o .: "language"

uniqueRows :: [Value] -> Parser (Map Text Row)
uniqueRows values = do
  when (length values > 500) $ fail "too many managed rows"
  rows <- traverse rowParser values
  let byId = Map.fromList [(rowKey r, r) | r <- rows]
  unless (Map.size byId == length rows) $ fail "duplicate managed repository source ID"
  pure byId

publicRows :: UTCTime -> Policy -> Text -> Value -> Parser (Map Text Row)
publicRows now pol policyDigest = withObject "public catalog" $ \o -> do
  checkClosedKeys ["schema", "scope", "policy_sha256", "observed_at", "projects"] o
  schema <- o .: "schema"
  scope <- o .: "scope"
  digest <- o .: "policy_sha256"
  observed <- o .: "observed_at"
  unless (schema == ("ox0-public-catalog-v1" :: Text) && scope == ("ep-public-owned-v1" :: Text)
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
  pure rows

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
        unless (map T.length (T.splitOn "-" ident) == [8,4,4,4,12]
          && T.all (\c -> c == '-' || (isAscii c && isHexDigit c)) ident
          && (ownership :: Maybe Value) == Nothing
          && maybe True ((<= 2048) . T.length) repo) $ fail "invalid manual URL claim"
        pure (ident, repo)) xs
      unless (Set.size (Set.fromList (map fst claims)) == length claims) $ fail "duplicate page"
      pure (map snd claims)
    urlKey = T.toLower . T.dropWhileEnd (== '/') . T.takeWhile (\c -> c /= '?' && c /= '#') . T.strip
