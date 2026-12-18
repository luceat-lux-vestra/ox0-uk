-- | Pure-Haskell FIPS 180-4 SHA-256 implementation with zero C FFI dependencies.
module Ox0.Crypto.Sha256
  ( sha256
  , sha256Hex
  ) where

import Data.Bits (complement, rotateR, shiftL, shiftR, xor, (.&.), (.|.))
import Data.ByteString (ByteString)
import qualified Data.ByteString as BS
import Data.Char (intToDigit)
import qualified Data.List as L
import Data.Text (Text)
import qualified Data.Text as T
import qualified Data.Vector.Unboxed as VU
import Data.Word (Word32, Word64, Word8)

-- | Compute the 32-byte FIPS 180-4 SHA-256 digest of a strict 'ByteString'.
sha256 :: ByteString -> ByteString
sha256 msg =
  let padded = padMessage msg
      blocks = chunk64 padded
      finalH = L.foldl' compressBlock initH blocks
  in encodeDigest finalH

-- | Compute the lowercase 64-character hexadecimal SHA-256 digest.
sha256Hex :: ByteString -> Text
sha256Hex bs =
  let bytes = BS.unpack (sha256 bs)
      hexByte w =
        let hi = fromIntegral (shiftR w 4)
            lo = fromIntegral (w .&. 0x0f)
        in [intToDigit hi, intToDigit lo]
  in T.pack (concatMap hexByte bytes)

data HState = HState !Word32 !Word32 !Word32 !Word32 !Word32 !Word32 !Word32 !Word32

initH :: HState
initH =
  HState
    0x6a09e667
    0xbb67ae85
    0x3c6ef372
    0xa54ff53a
    0x510e527f
    0x9b05688c
    0x1f83d9ab
    0x5be0cd19

roundK :: VU.Vector Word32
roundK = VU.fromList
  [ 0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5
  , 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174
  , 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da
  , 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967
  , 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85
  , 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070
  , 0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3
  , 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
  ]

padMessage :: ByteString -> ByteString
padMessage bs =
  let lenBytes = BS.length bs
      bitLen :: Word64
      bitLen = fromIntegral lenBytes * 8
      remMod = (lenBytes + 1) `mod` 64
      zeroCount = if remMod <= 56 then 56 - remMod else 120 - remMod
      lenBe = BS.pack
        [ fromIntegral (shiftR bitLen 56)
        , fromIntegral (shiftR bitLen 48)
        , fromIntegral (shiftR bitLen 40)
        , fromIntegral (shiftR bitLen 32)
        , fromIntegral (shiftR bitLen 24)
        , fromIntegral (shiftR bitLen 16)
        , fromIntegral (shiftR bitLen 8)
        , fromIntegral bitLen
        ]
  in BS.concat [bs, BS.singleton 0x80, BS.replicate zeroCount 0x00, lenBe]

chunk64 :: ByteString -> [ByteString]
chunk64 bs
  | BS.null bs = []
  | otherwise  =
      let (blk, rest) = BS.splitAt 64 bs
      in blk : chunk64 rest

word32Be :: ByteString -> Int -> Word32
word32Be bs off =
  let b0 = fromIntegral (BS.index bs off)       :: Word32
      b1 = fromIntegral (BS.index bs (off + 1)) :: Word32
      b2 = fromIntegral (BS.index bs (off + 2)) :: Word32
      b3 = fromIntegral (BS.index bs (off + 3)) :: Word32
  in shiftL b0 24 .|. shiftL b1 16 .|. shiftL b2 8 .|. b3

expandSchedule :: ByteString -> VU.Vector Word32
expandSchedule blk = VU.constructN 64 $ \v ->
  let i = VU.length v
  in if i < 16
       then word32Be blk (i * 4)
       else
         let w15 = v VU.! (i - 15)
             w2  = v VU.! (i - 2)
             s0  = rotateR w15 7 `xor` rotateR w15 18 `xor` shiftR w15 3
             s1  = rotateR w2 17 `xor` rotateR w2 19 `xor` shiftR w2 10
         in (v VU.! (i - 16)) + s0 + (v VU.! (i - 7)) + s1

compressBlock :: HState -> ByteString -> HState
compressBlock h0@(HState a0 b0 c0 d0 e0 f0 g0 h0') blk =
  let w = expandSchedule blk
      HState a b c d e f g h = go 0 h0 w
  in HState (a0 + a) (b0 + b) (c0 + c) (d0 + d) (e0 + e) (f0 + f) (g0 + g) (h0' + h)
  where
    go :: Int -> HState -> VU.Vector Word32 -> HState
    go 64 st _ = st
    go i (HState a b c d e f g h) w =
      let bigS1 = rotateR e 6 `xor` rotateR e 11 `xor` rotateR e 25
          ch    = (e .&. f) `xor` (complement e .&. g)
          temp1 = h + bigS1 + ch + (roundK VU.! i) + (w VU.! i)
          bigS0 = rotateR a 2 `xor` rotateR a 13 `xor` rotateR a 22
          maj   = (a .&. b) `xor` (a .&. c) `xor` (b .&. c)
          temp2 = bigS0 + maj
          next  = HState (temp1 + temp2) a b c (d + temp1) e f g
      in go (i + 1) next w

encodeDigest :: HState -> ByteString
encodeDigest (HState a b c d e f g h) =
  BS.pack (concatMap w32Bytes [a, b, c, d, e, f, g, h])
  where
    w32Bytes :: Word32 -> [Word8]
    w32Bytes w =
      [ fromIntegral (shiftR w 24)
      , fromIntegral (shiftR w 16)
      , fromIntegral (shiftR w 8)
      , fromIntegral w
      ]
