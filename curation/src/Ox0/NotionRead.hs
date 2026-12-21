{-# LANGUAGE OverloadedStrings #-}
-- | Narrow, read-only adapter. POST is used only for Notion's query endpoint.
module Ox0.NotionRead
  ( NotionReadCode, notionReadCode, readNotionSnapshot, readCollisionInventory, readPublicClaimsInventory
  ) where

import Control.Monad (unless, when)
import Data.Aeson (Value, encode, object, withObject, (.:), (.=))
import qualified Data.Aeson.Key as Key
import Data.Aeson.Types (Parser, parseEither)
import qualified Data.ByteString as BS
import qualified Data.ByteString.Lazy as BL
import Data.Char (isControl, isHexDigit)
import qualified Data.Map.Strict as Map
import Data.Maybe (catMaybes, fromMaybe)
import Data.Set (Set)
import qualified Data.Set as Set
import Data.Text (Text)
import qualified Data.Text as T
import Data.Time (UTCTime, diffUTCTime)
import Ox0.Codec.StrictJson (checkClosedKeys, decodeStrictJson)
import Ox0.Net.Http
import Ox0.Net.Uri (urlEncodeSegment)
import Ox0.NotionPlan (validSourceKey)

managed :: [(Text, Text)]
managed = [("Name", "title"), ("Repository", "url"), ("Source ID", "rich_text"), ("Language", "rich_text")]

validId :: Text -> Bool
validId t = map T.length (T.splitOn "-" t) == [8,4,4,4,12] && T.all (\c -> c == '-' || isHexDigit c) t

sameId :: Text -> Text -> Bool
sameId a b = validId a && T.toLower a == T.toLower b

parseSchema :: Text -> Value -> Parser [(Text, Text, Text)]
parseSchema source = withObject "Notion source" $ \o -> do
  ident <- o .: "id"
  kind <- o .: "object"
  unless (sameId ident source && kind == ("data_source" :: Text)) $ fail "wrong data source"
  props <- o .: "properties"
  definitions <- traverse (readDef props) managed
  let ids = [pid | (_, _, pid) <- definitions]
  unless (Set.size (Set.fromList ids) == length ids) $ fail "duplicate managed property"
  pure definitions
  where
    readDef props (name, typ) = do
      val <- props .: Key.fromText name
      withObject "property definition" (\o -> do
        pid <- o .: "id"
        actual <- o .: "type"
        unless (actual == typ && sensible pid) $ fail "bad managed property definition"
        pure (name, typ, pid)) val

sensible :: Text -> Bool
sensible t = not (T.null t) && T.compareLength t 256 /= GT && not (T.any isControl t)

decodePage :: Text -> [(Text, Text, Text)] -> Value -> Parser (Maybe Value)
decodePage source fields = withObject "Notion row" $ \o -> do
  pageType <- o .: "object"
  parent <- o .: "parent"
  parentType <- parent .: "type"
  ident <- parent .: "data_source_id"
  unless (pageType == ("page" :: Text) && parentType == ("data_source_id" :: Text) && sameId ident source) $
    fail "unexpected row parent"
  trash <- o .: "in_trash"
  when (trash :: Bool) $ fail "unexpected trashed row"
  props <- o .: "properties"
  pairs <- traverse (readValue props) fields
  let field key = lookup key pairs
  case field "Source ID" of
    Just (Just sourceId) | "github-repository:" `T.isPrefixOf` sourceId -> do
      title <- required "Name" field
      repo <- required "Repository" field
      pure (Just (object ["source_id" .= sourceId, "name" .= title, "repository" .= repo,
                         "language" .= fromMaybe Nothing (field "Language")]))
    _ -> pure Nothing -- Human rows never enter the managed snapshot.
  where
    required key find = case find key of
      Just (Just t) -> pure t
      _ -> fail "missing managed row value"
    readValue props (name, typ, ident) = do
      val <- props .: Key.fromText name
      content <- withObject "managed property value" (\o -> do
        actualType <- o .: "type"
        actualId <- o .: "id"
        unless (actualType == typ && actualId == ident) $ fail "property identity changed"
        if typ == "url" then o .: "url" else do
          chunks <- o .: Key.fromText typ
          t <- T.concat <$> traverse (withObject "Notion plain text" (.: "plain_text")) chunks
          pure (if T.null t then Nothing else Just t)) val
      pure (name, content)

parseBatch :: Text -> [(Text, Text, Text)] -> Value -> Parser ([Maybe Value], Bool, Maybe Text)
parseBatch source fields = withObject "Notion pagination" $ \o -> do
  kind <- o .: "object"
  unless (kind == ("list" :: Text)) $ fail "expected list"
  rows <- o .: "results"
  when (length rows > 100) $ fail "too many rows in response"
  items <- traverse (decodePage source fields) rows
  (,,) items <$> o .: "has_more" <*> o .: "next_cursor"

-- The constructor is private: callers can render only allowlisted diagnostics.
newtype NotionReadCode = NotionReadCode { notionReadCode :: String }
  deriving (Eq)

data Phase = Schema | Query

phaseCode :: Phase -> String -> NotionReadCode
phaseCode Schema suffix = NotionReadCode ("notion_schema_" <> suffix)
phaseCode Query suffix = NotionReadCode ("notion_query_" <> suffix)

statusCode :: Int -> String
statusCode status = case status of
  400 -> "bad_request"
  401 -> "unauthorized"
  403 -> "forbidden"
  404 -> "not_found"
  409 -> "conflict"
  429 -> "rate_limited"
  500 -> "server_error"
  502 -> "server_error"
  503 -> "server_error"
  504 -> "server_error"
  529 -> "server_error"
  _ -> "unexpected_status"

readNotionSnapshot :: HttpTransport -> Text -> BS.ByteString -> IO (Either NotionReadCode Value)
readNotionSnapshot transport source token
  | not (validId source) = pure (Left (NotionReadCode "notion_config_invalid_source"))
  | BS.null token || BS.length token > 512 || BS.any (\b -> b <= 32 || b >= 127) token =
      pure (Left (NotionReadCode "notion_config_invalid_credential"))
  | otherwise = do
      meta <- request Schema (mkGetRequest endpoint headers maxBytes timeout)
      case meta of
        Left code -> pure (Left code)
        Right value -> case parseEither (parseSchema source) value of
          Left _ -> pure (Left (phaseCode Schema "mismatch"))
          Right fields -> pages fields 1 Set.empty Nothing []
  where
    endpoint = "https://api.notion.com/v1/data_sources/" <> source
    headers = [("Authorization", "Bearer " <> token), ("Notion-Version", "2026-12-01")]
    timeout = 8000000
    maxBytes = 524288
    request phase req = do
      res <- runHttpRequest transport req
      pure $ case res of
        Left _ -> Left (phaseCode phase "transport")
        Right response
          | hresStatus response /= 200 -> Left (phaseCode phase (statusCode (hresStatus response)))
          | otherwise -> case decodeStrictJson maxBytes (hresBody response) of
              Left _ -> Left (phaseCode phase "invalid_json")
              Right value -> Right value
    pages :: [(Text, Text, Text)] -> Int -> Set Text -> Maybe Text -> [Value] -> IO (Either NotionReadCode Value)
    pages fields n seen cursor old = do
      let params = T.intercalate "&" ["filter_properties=" <> urlEncodeSegment pid | (_, _, pid) <- fields]
          managedOnly =
            [ "filter" .= object ["property" .= pid,
                 "rich_text" .= object ["starts_with" .= ("github-repository:" :: Text)]]
            | (name, _, pid) <- fields, name == "Source ID" ]
          body = object (["page_size" .= (100 :: Int), "result_type" .= ("page" :: Text)] <> managedOnly
            <> ["start_cursor" .= c | Just c <- [cursor]])
      res <- request Query (mkPostJsonRequest (endpoint <> "/query?" <> params) headers (BL.toStrict (encode body)) maxBytes timeout)
      case res of
        Left code -> pure (Left code)
        Right value -> case parseEither (parseBatch source fields) value of
          Left _ -> pure (Left (phaseCode Query "invalid_response"))
          Right (rows, False, Nothing) ->
            pure (Right (object ["schema" .= ("ox0-notion-managed-v1" :: Text), "complete" .= True,
              "properties" .= object [Key.fromText name .= typ | (name, typ) <- managed],
              "rows" .= (old <> catMaybes rows)]))
          Right (rows, True, Just next)
            | n < 5 && sensible next && Set.notMember next seen ->
                pages fields (n+1) (Set.insert next seen) (Just next) (old <> catMaybes rows)
          _ -> pure (Left (phaseCode Query "pagination"))

-- | Read-only initial collision scan: never adopts existing managed claims
-- and has no read-detail or mutation endpoint. The only POST is Notion query.
readCollisionInventory :: HttpTransport -> Text -> BS.ByteString -> IO (Either NotionReadCode Value)
readCollisionInventory transport source token
  | not (validId source) || BS.null token || BS.length token > 512
      || BS.any (\b -> b <= 32 || b >= 127) token = pure bad
  | otherwise = do
    response <- request "schema" (mkGetRequest uri headers cap timeout)
    case response >>= result (parseSchema source) of
      Left err -> pure (Left err)
      Right fields -> pages fields Nothing Set.empty Set.empty [] (5 :: Int)
  where
    bad = Left (NotionReadCode "notion_inventory_invalid")
    uri = "https://api.notion.com/v1/data_sources/" <> source
    headers = [("Authorization", "Bearer " <> token), ("Notion-Version", "2026-12-01")]
    cap = 524288
    timeout = 8000000
    result parser body = either (const bad) Right (decodeStrictJson cap body >>= parseEither parser)
    request phase req = do
      r <- runHttpRequest transport req
      pure $ case r of
        Left _ -> Left (NotionReadCode ("notion_inventory_" <> phase <> "_transport"))
        Right res | hresStatus res == 200 -> Right (hresBody res)
                  | otherwise -> Left (NotionReadCode ("notion_inventory_" <> phase <> "_" <> statusCode (hresStatus res)))
    pages fields cur cursors seen prior remaining = do
      let projected = [(n, ty, p) | (n, ty, p) <- fields, n == "Repository" || n == "Source ID"]
          target = uri <> "/query?" <> T.intercalate "&"
            ["filter_properties=" <> urlEncodeSegment p | (_, _, p) <- projected]
          query = object (["page_size" .= (100 :: Int), "result_type" .= ("page" :: Text)] <>
                    ["start_cursor" .= x | Just x <- [cur]])
      reply <- request "query" (mkPostJsonRequest target headers (BL.toStrict (encode query)) cap timeout)
      case reply >>= result (collisionPage source projected) of
        Left err -> pure (Left err)
        Right (current, more, after) -> do
          let ids = Set.fromList (map fst current)
              accumulated = prior <> map snd current
          if Set.size ids /= length current || not (Set.disjoint seen ids)
            then pure bad
            else case (more, after) of
              (False, Nothing) -> pure (Right (object
                ["schema" .= ("ox0-notion-write-inventory-v1" :: Text), "complete" .= True,
                  "properties" .= object [Key.fromText n .= ty | (n, ty, _) <- fields],
                  "claims" .= accumulated]))
              (True, Just next) | remaining > 1 && sensible next && Set.notMember next cursors ->
                pages fields (Just next) (Set.insert next cursors) (Set.union seen ids) accumulated (remaining - 1)
              _ -> pure bad

collisionPage
  :: Text -> [(Text, Text, Text)] -> Value -> Parser ([(Text, Value)], Bool, Maybe Text)
collisionPage source fields = withObject "collision query list" $ \o -> do
  kind <- o .: "object"
  rows <- o .: "results"
  unless (kind == ("list" :: Text) && length (rows :: [Value]) <= 100) $ fail "invalid collision page"
  claims <- traverse (withObject "collision row" $ \row -> do
    page <- T.toLower <$> row .: "id"
    parent <- row .: "parent"
    parentType <- parent .: "type"
    parentId <- parent .: "data_source_id"
    pageType <- row .: "object"
    trashed <- row .: "in_trash"
    unless (validId page && pageType == ("page" :: Text) && not trashed
      && parentType == ("data_source_id" :: Text) && sameId source parentId) $ fail "invalid collision row parent"
    props <- row .: "properties"
    checkClosedKeys ["Repository", "Source ID"] props
    pairs <- traverse (readProperty props) fields
    when (maybe False ("github-repository:" `T.isPrefixOf`) (lookup "Source ID" pairs >>= id)) $
      fail "reserved repository identity without provenance"
    pure (page, object ["page_id" .= page, "repository" .= (lookup "Repository" pairs >>= id),
      "managed" .= (Nothing :: Maybe Value)])) rows
  (,,) claims <$> o .: "has_more" <*> o .: "next_cursor"
  where
    readProperty props (name, kind, ident) = do
      val <- props .: Key.fromText name
      content <- withObject "projected collision property" (\o -> do
        ty <- o .: "type"
        pid <- o .: "id"
        unless (ty == kind && pid == ident) $ fail "wrong projected property"
        if kind == "url" then o .: "url" else do
          chunks <- o .: Key.fromText kind
          T.concat <$> traverse (withObject "Notion projected text" (.: "plain_text")) chunks >>= pure . Just) val
      pure (name, content)


-- | Internal read adapter for the fixture-only public-Hub readiness contract.
-- Both complete, unfiltered, minimally projected scans must agree. Notion
-- pagination is not transactional; this detects observed drift or ambiguity,
-- not a change that begins and ends invisibly between reads.
-- Its caller must keep the inventory internal and expose aggregate counts only.
readPublicClaimsInventory
  :: IO UTCTime -> HttpTransport -> Text -> BS.ByteString -> IO (Either NotionReadCode Value)
readPublicClaimsInventory clock transport source token
  | not (validId source) || BS.null token || BS.length token > 512
      || BS.any (\b -> b <= 32 || b >= 127) token = pure bad
  | otherwise = do
    started <- clock
    first <- scan
    case first of
      Left err -> pure (Left err)
      Right a -> do
        second <- scan
        finished <- clock
        pure $ case second of
          Left err -> Left err
          Right b | a == b && finished >= started && diffUTCTime finished started <= 120 ->
            Right (object
              [ "schema" .= ("ox0-notion-public-claims-v1" :: Text), "target_id" .= T.toLower source
              , "complete" .= True, "observed_at" .= finished
              , "rows" .= map claim (Map.toAscList (snd b)) ])
          _ -> Left (NotionReadCode "notion_public_claims_not_stable")
  where
    bad = Left (NotionReadCode "notion_public_claims_invalid")
    uri = "https://api.notion.com/v1/data_sources/" <> source
    headers = [("Authorization", "Bearer " <> token), ("Notion-Version", "2026-12-01")]
    cap = 524288
    timeout = 8000000
    request phase req parser = do
      reply <- runHttpRequest transport req
      pure $ case reply of
        Left _ -> Left (NotionReadCode ("notion_public_claims_" <> phase <> "_transport"))
        Right res | hresStatus res == 200 ->
          either (const bad) Right (decodeStrictJson cap (hresBody res) >>= parseEither parser)
        Right res -> Left (NotionReadCode ("notion_public_claims_" <> phase <> "_" <> statusCode (hresStatus res)))
    scan = do
      meta <- request "schema" (mkGetRequest uri headers cap timeout) (parseSchema source)
      case meta of
        Left err -> pure (Left err)
        Right fields -> case [pid | (name, typ, pid) <- fields, name == "Source ID", typ == "rich_text"] of
          [pid] -> fmap (fmap (\rows -> (pid, rows))) (pages pid Nothing Set.empty Map.empty (5 :: Int))
          _ -> pure bad
    pages pid current cursors prior remaining = do
      let target = uri <> "/query?filter_properties=" <> urlEncodeSegment pid
          body = object (["page_size" .= (100 :: Int), "result_type" .= ("page" :: Text)]
            <> ["start_cursor" .= cursor | Just cursor <- [current]])
      result <- request "query" (mkPostJsonRequest target headers (BL.toStrict (encode body)) cap timeout)
        (publicClaimsPage source pid)
      case result of
        Left err -> pure (Left err)
        Right (rows, more, after) -> do
          let currentPage = Map.fromList rows
              allRows = Map.union prior currentPage
          if Map.size currentPage /= length rows || not (Map.disjoint prior currentPage)
            then pure bad
            else case (more, after) of
              (False, Nothing) -> pure (Right allRows)
              (True, Just next)
                | remaining > 1 && not (null rows) && sensible next && Set.notMember next cursors ->
                    pages pid (Just next) (Set.insert next cursors) allRows (remaining - 1)
              _ -> pure bad
    claim (page, key) = object ["page_id" .= page, "claimed_source_id" .= key]

publicClaimsPage :: Text -> Text -> Value -> Parser ([(Text, Maybe Text)], Bool, Maybe Text)
publicClaimsPage source propertyId = withObject "public Hub claims page" $ \o -> do
  kind <- o .: "object"
  rows <- o .: "results"
  unless (kind == ("list" :: Text) && length (rows :: [Value]) <= 100) $ fail "invalid claims page"
  claims <- traverse (withObject "public Hub claim" $ \row -> do
    page <- T.toLower <$> row .: "id"
    parent <- row .: "parent"
    parentType <- parent .: "type"
    parentId <- parent .: "data_source_id"
    pageType <- row .: "object"
    trashed <- row .: "in_trash"
    unless (validId page && pageType == ("page" :: Text) && not trashed
      && parentType == ("data_source_id" :: Text) && sameId source parentId) $ fail "invalid claim parent"
    props <- row .: "properties"
    checkClosedKeys ["Source ID"] props
    property <- props .: "Source ID"
    key <- withObject "projected Source ID" (\p -> do
      pid <- p .: "id"
      typ <- p .: "type"
      chunks <- p .: "rich_text"
      unless (pid == propertyId && typ == ("rich_text" :: Text) && length (chunks :: [Value]) < 25) $
        fail "bad Source ID property or possibly truncated text"
      raw <- T.concat <$> traverse (withObject "Notion plain text" (.: "plain_text")) chunks
      if "github-repository:" `T.isPrefixOf` T.strip raw
        then if validSourceKey raw then pure (Just raw) else fail "malformed managed claim"
        else pure Nothing) property
    pure (page, key)) rows
  (,,) claims <$> o .: "has_more" <*> o .: "next_cursor"
