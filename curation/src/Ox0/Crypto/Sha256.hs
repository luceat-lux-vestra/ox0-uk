{-# LANGUAGE CPP #-}
{-# LANGUAGE PackageImports #-}
-- | FIPS 180-4 SHA-256 hashing backed by @crypton@.
module Ox0.Crypto.Sha256
  ( sha256
  , sha256Hex
  ) where

import Crypto.Hash (Digest, SHA256 (..), hashWith)
-- Both packages expose the same modules but their typeclasses are distinct.
-- Match the provider used by the selected crypton version.
#if MIN_VERSION_crypton(2,0,0)
import "ram" Data.ByteArray (convert)
import "ram" Data.ByteArray.Encoding (Base (Base16), convertToBase)
#else
import "memory" Data.ByteArray (convert)
import "memory" Data.ByteArray.Encoding (Base (Base16), convertToBase)
#endif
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
