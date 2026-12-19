{-# LANGUAGE OverloadedStrings #-}
-- | FIPS 180-4 SHA-256 hashing backed by the audited @crypton@ and @memory@ libraries.
module Ox0.Crypto.Sha256
  ( sha256
  , sha256Hex
  ) where

import Crypto.Hash (Digest, SHA256 (..), hashWith)
import Data.ByteArray (convert)
import Data.ByteArray.Encoding (Base (Base16), convertToBase)
import Data.ByteString (ByteString)
import Data.Text (Text)
import qualified Data.Text.Encoding as TE

-- | Compute the 32-byte FIPS 180-4 SHA-256 digest of a strict 'ByteString'.
sha256 :: ByteString -> ByteString
sha256 bs =
  let digest :: Digest SHA256
      digest = hashWith SHA256 bs
  in convert digest

-- | Compute the lowercase 64-character hexadecimal SHA-256 digest.
sha256Hex :: ByteString -> Text
sha256Hex bs =
  let digest :: Digest SHA256
      digest = hashWith SHA256 bs
      hexBytes :: ByteString
      hexBytes = convertToBase Base16 digest
  in TE.decodeLatin1 hexBytes
