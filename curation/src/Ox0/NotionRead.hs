{-# LANGUAGE OverloadedStrings #-}
-- | Narrow, read-only adapter. POST is used only for Notion's query endpoint.
module Ox0.NotionRead (NotionReadCode, notionReadCode, readNotionSnapshot) where

import Control.Monad (unless, when)
import Data.Aeson (Value, encode, object, withObject, (.:), (.=))
import qualified Data.Aeson.Key as Key
import Data.Aeson.Types (Parser, parseEither)
import qualified Data.ByteString as BS
import qualified Data.ByteString.Lazy as BL
import Data.Char (isControl, isHexDigit)
import Data.Maybe (catMaybes, fromMaybe)
import Data.Set (Set)
import qualified Data.Set as Set
import Data.Text (Text)
import qualified Data.Text as T
import Ox0.Codec.StrictJson (decodeStrictJson)
import Ox0.Net.Http
import Ox0.Net.Uri (urlEncodeSegment)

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
