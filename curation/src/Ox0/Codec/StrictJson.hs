{-# LANGUAGE OverloadedStrings #-}
-- | Strict JSON decoding utilities enforcing:
--   * Duplicate object-key rejection (fail-closed)
--   * Closed-key objects (unknown keys fail closed)
--   * Bounded nesting depth and byte length
--   * Raw exponent overflow rejection before Aeson narrows exponents to Int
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
import Data.Aeson.Decoding.ByteString (bsToTokens)
import Data.Aeson.Decoding.Tokens (TkArray (..), TkRecord (..), Tokens (..))
import qualified Data.Aeson.Key as Key
import qualified Data.Aeson.KeyMap as KM
import Data.Aeson.Types (Parser, parseEither)
import qualified Data.ByteString as BS
import Data.Scientific (Scientific, base10Exponent, coefficient, isInteger, toBoundedInteger)
import qualified Data.Set as Set
import Data.Text (Text)
import qualified Data.Text as T
import Data.Word (Word8)

maxJsonDepth :: Int
maxJsonDepth = 32

maxScientificExponent :: Int
maxScientificExponent = 100

-- | Decode UTF-8 JSON bytes with strict byte cap, raw exponent overflow check,
-- duplicate-key rejection, and nesting depth bound enforced before constructing
-- the 'Value' tree.
decodeStrictJson :: FromJSON a => Int -> BS.ByteString -> Either String a
decodeStrictJson maxBytes raw
  | BS.length raw > maxBytes =
      Left ("JSON payload exceeds byte cap of " <> show maxBytes)
  | otherwise = do
      checkRawExponents raw
      _ <- validateTokens 0 (bsToTokens raw)
      val <- Aeson.eitherDecodeStrict' raw
      parseEither Aeson.parseJSON val

-- | Reject scientific-notation exponents outside @[-maxScientificExponent, maxScientificExponent]@
-- on raw bytes outside JSON string literals before Aeson's tokenizer can narrow
-- an oversized exponent from 'Integer' to machine 'Int'.
checkRawExponents :: BS.ByteString -> Either String ()
checkRawExponents bs = go 0
  where
    len = BS.length bs
    isDigitByte w = w >= 48 && w <= 57 -- '0'..'9'
    isExpByte w   = w == 101 || w == 69 -- 'e' or 'E'

    go i
      | i >= len = Right ()
      | otherwise =
          let b = BS.index bs i
          in if b == 34 -- '"'
               then skipString (i + 1)
               else if isExpByte b
                 then checkExpAt (i + 1)
                 else go (i + 1)

    skipString i
      | i >= len = Right ()
      | otherwise =
          let b = BS.index bs i
          in if b == 92 -- '\\'
               then skipString (i + 2)
               else if b == 34 -- '"'
                 then go (i + 1)
                 else skipString (i + 1)

    checkExpAt i =
      let j = if i < len && (BS.index bs i == 43 || BS.index bs i == 45) -- '+' or '-'
                then i + 1
                else i
          (val, nextIdx, hasDigits) = scanExpDigits j 0 False
      in if not hasDigits
           then go i
           else if val > maxScientificExponent
             then Left "scientific exponent exceeds safe bound"
             else go nextIdx

    scanExpDigits :: Int -> Int -> Bool -> (Int, Int, Bool)
    scanExpDigits idx acc seen
      | idx >= len = (acc, idx, seen)
      | otherwise =
          let w :: Word8
              w = BS.index bs idx
          in if isDigitByte w
               then
                 let d = fromIntegral (w - 48) :: Int
                     nextAcc = if acc > maxScientificExponent
                                 then acc
                                 else acc * 10 + d
                 in scanExpDigits (idx + 1) nextAcc True
               else (acc, idx, seen)

validateTokens :: Int -> Tokens k String -> Either String k
validateTokens depth _
  | depth > maxJsonDepth = Left ("JSON nesting depth exceeds limit " <> show maxJsonDepth)
validateTokens _ (TkLit _ rest)       = Right rest
validateTokens _ (TkText _ rest)      = Right rest
validateTokens _ (TkNumber _ rest)    = Right rest
validateTokens depth (TkArrayOpen a)
  | depth + 1 > maxJsonDepth = Left ("JSON nesting depth exceeds limit " <> show maxJsonDepth)
  | otherwise                = validateArr (depth + 1) a
validateTokens depth (TkRecordOpen r)
  | depth + 1 > maxJsonDepth = Left ("JSON nesting depth exceeds limit " <> show maxJsonDepth)
  | otherwise                = validateRec (depth + 1) Set.empty r
validateTokens _ (TkErr err)          = Left err

validateArr :: Int -> TkArray k String -> Either String k
validateArr depth (TkItem valToks) = validateTokens depth valToks >>= validateArr depth
validateArr _ (TkArrayEnd rest)    = Right rest
validateArr _ (TkArrayErr err)     = Left err

validateRec :: Int -> Set.Set Key.Key -> TkRecord k String -> Either String k
validateRec depth seen (TkPair key valToks)
  | Set.member key seen = Left ("duplicate JSON object key: " <> T.unpack (Key.toText key))
  | otherwise           = validateTokens depth valToks >>= validateRec depth (Set.insert key seen)
validateRec _ _ (TkRecordEnd rest) = Right rest
validateRec _ _ (TkRecordErr err)  = Left err

-- | Reject any JSON object containing keys outside the allowed set.
checkClosedKeys :: [Text] -> Object -> Parser ()
checkClosedKeys allowed obj = do
  let allowedSet = Set.fromList allowed
      present    = map Key.toText (KM.keys obj)
      unknown    = filter (`Set.notMember` allowedSet) present
  unless (null unknown) $
    fail ("unknown policy key(s): " <> T.unpack (T.intercalate ", " unknown))

requireExactInt :: Int -> Int -> Value -> Parser Int
requireExactInt lo hi (Number s)
  | not (exponentWithinCap s) =
      fail "scientific exponent exceeds safe bound"
  | otherwise =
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

exponentWithinCap :: Scientific -> Bool
exponentWithinCap s =
  let e = base10Exponent s
  in e >= negate maxScientificExponent && e <= maxScientificExponent

scientificToExactInteger :: Scientific -> Maybe Integer
scientificToExactInteger s
  | not (exponentWithinCap s) = Nothing
  | not (isInteger s)         = Nothing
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
