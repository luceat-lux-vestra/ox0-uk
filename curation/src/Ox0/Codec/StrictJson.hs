{-# LANGUAGE OverloadedStrings #-}
-- | Strict JSON decoding utilities enforcing:
--   * Closed-key objects (unknown keys fail closed)
--   * Bounded nesting depth and byte length
--   * Exact bounded integer extraction (full Integer precision, DoS-safe exponent cap)
module Ox0.Codec.StrictJson
  ( decodeStrictJson
  , checkClosedKeys
  , requireExactInt
  , requireExactInteger
  , requireNonEmptyText
  , requireStrictlyAscending
  ) where

import Control.Monad (unless)
import Data.Aeson (FromJSON, Object, Value (..))
import qualified Data.Aeson as Aeson
import qualified Data.Aeson.Key as Key
import qualified Data.Aeson.KeyMap as KM
import Data.Aeson.Types (Parser, parseEither)
import qualified Data.ByteString as BS
import Data.Scientific (Scientific, base10Exponent, coefficient, isInteger, toBoundedInteger)
import qualified Data.Set as Set
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Vector as V

maxJsonDepth :: Int
maxJsonDepth = 32

maxScientificExponent :: Int
maxScientificExponent = 100

-- | Decode UTF-8 JSON bytes with strict byte cap and nesting depth bound.
decodeStrictJson :: FromJSON a => Int -> BS.ByteString -> Either String a
decodeStrictJson maxBytes raw
  | BS.length raw > maxBytes =
      Left ("JSON payload exceeds byte cap of " <> show maxBytes)
  | otherwise = do
      val <- Aeson.eitherDecodeStrict' raw
      checkDepth 0 val
      parseEither Aeson.parseJSON val

checkDepth :: Int -> Value -> Either String ()
checkDepth depth _
  | depth > maxJsonDepth = Left ("JSON nesting depth exceeds limit " <> show maxJsonDepth)
checkDepth depth (Object obj) =
  mapM_ (checkDepth (depth + 1)) (KM.elems obj)
checkDepth depth (Array arr) =
  V.mapM_ (checkDepth (depth + 1)) arr
checkDepth _ _ = Right ()

-- | Reject any JSON object containing keys outside the allowed set.
checkClosedKeys :: [Text] -> Object -> Parser ()
checkClosedKeys allowed obj = do
  let allowedSet = Set.fromList allowed
      present    = map Key.toText (KM.keys obj)
      unknown    = filter (`Set.notMember` allowedSet) present
  unless (null unknown) $
    fail ("unknown policy key(s): " <> T.unpack (T.intercalate ", " unknown))

requireExactInt :: Int -> Int -> Value -> Parser Int
requireExactInt lo hi (Number s) =
  case toBoundedInteger s of
    Just n | n >= lo && n <= hi -> pure n
    _ -> fail ("expected exact integer in [" <> show lo <> ", " <> show hi <> "]")
requireExactInt _ _ _ = fail "expected integer number"

-- | Extract an exact arbitrary-precision 'Integer' within @[lo, hi]@ without
-- truncating through machine 'Int' and while bounding exponent expansion.
requireExactInteger :: Integer -> Integer -> Value -> Parser Integer
requireExactInteger lo hi (Number s) =
  case scientificToExactInteger s of
    Just n | n >= lo && n <= hi -> pure n
    Just _ -> fail ("integer out of range [" <> show lo <> ", " <> show hi <> "]")
    Nothing -> fail "expected exact integer"
requireExactInteger _ _ _ = fail "expected integer number"

scientificToExactInteger :: Scientific -> Maybe Integer
scientificToExactInteger s
  | not (isInteger s) = Nothing
  | e < negate maxScientificExponent || e > maxScientificExponent = Nothing
  | e >= 0 = Just (coefficient s * ((10 :: Integer) ^ e))
  | otherwise =
      let denom = (10 :: Integer) ^ negate e
          (q, r) = coefficient s `quotRem` denom
      in if r == 0 then Just q else Nothing
  where
    e = base10Exponent s

requireNonEmptyText :: Text -> Parser Text
requireNonEmptyText t
  | T.null (T.strip t) = fail "expected non-empty string"
  | otherwise          = pure t

requireStrictlyAscending :: [Integer] -> Parser [Integer]
requireStrictlyAscending [] = fail "expected non-empty threshold list"
requireStrictlyAscending xs = go xs >> pure xs
  where
    go [] = pure ()
    go [a] =
      unless (a > 0) $
        fail "thresholds must be positive and strictly ascending"
    go (a:b:rs) = do
      unless (a > 0 && b > a) $
        fail "thresholds must be positive and strictly ascending"
      go (b:rs)
