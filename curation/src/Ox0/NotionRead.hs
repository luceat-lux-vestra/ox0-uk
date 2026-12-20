{-# LANGUAGE OverloadedStrings #-}
-- | Narrow, read-only adapter. POST is used only for Notion's query endpoint.
module Ox0.NotionRead (readNotionSnapshot) where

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

readNotionSnapshot :: HttpTransport -> Text -> BS.ByteString -> IO (Either String Value)
readNotionSnapshot transport source token
  | not (validId source) = pure (Left "invalid Notion data-source ID")
  | BS.null token || BS.length token > 512 || BS.any (\b -> b <= 32 || b >= 127) token =
      pure (Left "invalid Notion read credential")
  | otherwise = do
      meta <- request (mkGetRequest endpoint headers maxBytes timeout)
      case meta >>= parseEither (parseSchema source) of
        Left _ -> pure (Left "Notion source schema not available or mismatched")
        Right fields -> pages fields 1 Set.empty Nothing []
  where
    endpoint = "https://api.notion.com/v1/data_sources/" <> source
    headers = [("Authorization", "Bearer " <> token), ("Notion-Version", "2026-12-01")]
    timeout = 8000000
    maxBytes = 524288
    request req = do
      res <- runHttpRequest transport req
      pure $ case res of
        Right response | hresStatus response == 200 -> decodeStrictJson maxBytes (hresBody response)
        _ -> Left "Notion read did not succeed"
    pages :: [(Text, Text, Text)] -> Int -> Set Text -> Maybe Text -> [Value] -> IO (Either String Value)
    pages fields n seen cursor old = do
      let params = T.intercalate "&" ["filter_properties=" <> urlEncodeSegment pid | (_, _, pid) <- fields]
          managedOnly =
            [ "filter" .= object ["property" .= pid,
                 "rich_text" .= object ["starts_with" .= ("github-repository:" :: Text)]]
            | (name, _, pid) <- fields, name == "Source ID" ]
          body = object (["page_size" .= (100 :: Int)] <> managedOnly <> ["start_cursor" .= c | Just c <- [cursor]])
      res <- request (mkPostJsonRequest (endpoint <> "/query?" <> params) headers (BL.toStrict (encode body)) maxBytes timeout)
      case res >>= parseEither (parseBatch source fields) of
        Right (rows, False, Nothing) ->
          pure (Right (object ["schema" .= ("ox0-notion-managed-v1" :: Text), "complete" .= True,
            "properties" .= object [Key.fromText name .= typ | (name, typ) <- managed],
            "rows" .= (old <> catMaybes rows)]))
        Right (rows, True, Just next)
          | n < 5 && sensible next && Set.notMember next seen ->
              pages fields (n+1) (Set.insert next seen) (Just next) (old <> catMaybes rows)
        _ -> pure (Left "Notion query incomplete or returned invalid managed rows")
