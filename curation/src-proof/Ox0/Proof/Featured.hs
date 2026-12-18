{-# LANGUAGE NoImplicitPrelude #-}
-- | LiquidHaskell-verified Featured portfolio scoring and bounded selection.
--
-- Proved properties:
--   1. Adoption band is strictly bounded: @0 <= band <= maxBand@.
--   2. Every selected project satisfies @frScore >= fpMinScore@.
--   3. Selected count never exceeds @fpSlots@.
--   4. Output is deterministically ordered descending by score (then ascending ID).
module Ox0.Proof.Featured
  ( FeaturedPolicy (..)
  , ProductMetrics (..)
  , FeaturedResult (..)
  , adoptionBand
  , evalFeatured
  , allMinScore
  , isDescFeatured
  , takeBounded
  , selectFeatured
  ) where

import Prelude
  ( Bool (..)
  , Eq (..)
  , Integer
  , Maybe (..)
  , Ord (..)
  , (&&)
  , (||)
  , (+)
  , (-)
  , (*)
  , not
  , otherwise
  )

data FeaturedPolicy = FeaturedPolicy
  { fpSlots          :: !Integer
  , fpMinScore       :: !Integer
  , fpDocumentedPts  :: !Integer
  , fpStablePts      :: !Integer
  , fpAdoptionPts    :: !Integer
  , fpMaxBand        :: !Integer
  , fpStarThresholds :: ![Integer]
  , fpDownThresholds :: ![Integer]
  } deriving (Eq)

{-@ type NonNeg = {v:Integer | 0 <= v} @-}

{-@ data FeaturedPolicy = FeaturedPolicy
      { fpSlots          :: NonNeg
      , fpMinScore       :: NonNeg
      , fpDocumentedPts  :: NonNeg
      , fpStablePts      :: NonNeg
      , fpAdoptionPts    :: NonNeg
      , fpMaxBand        :: NonNeg
      , fpStarThresholds :: [NonNeg]
      , fpDownThresholds :: [NonNeg]
      } @-}

data ProductMetrics = ProductMetrics
  { pmId            :: !Integer
  , pmEligible      :: !Bool
  , pmDocumented    :: !Bool
  , pmStableRelease :: !Bool
  , pmMarketplace   :: !Bool
  , pmStars         :: !Integer
  , pmDownloads     :: !Integer
  } deriving (Eq)

{-@ data ProductMetrics = ProductMetrics
      { pmId            :: {v:Integer | v > 0}
      , pmEligible      :: Bool
      , pmDocumented    :: Bool
      , pmStableRelease :: Bool
      , pmMarketplace   :: Bool
      , pmStars         :: NonNeg
      , pmDownloads     :: NonNeg
      } @-}

data FeaturedResult = FeaturedResult
  { frProduct      :: !ProductMetrics
  , frScore        :: !Integer
  , frAdoptionBand :: !Integer
  } deriving (Eq)

{-@ data FeaturedResult = FeaturedResult
      { frProduct      :: ProductMetrics
      , frScore        :: NonNeg
      , frAdoptionBand :: NonNeg
      } @-}

{-@ countReached :: val:NonNeg -> ts:[NonNeg] -> NonNeg / [len ts] @-}
countReached :: Integer -> [Integer] -> Integer
countReached _ [] = 0
countReached val (t:ts)
  | val >= t  = 1 + countReached val ts
  | otherwise = countReached val ts

{-@ adoptionBand :: maxBand:NonNeg -> val:NonNeg -> ts:[NonNeg] -> {v:Integer | 0 <= v && v <= maxBand} @-}
adoptionBand :: Integer -> Integer -> [Integer] -> Integer
adoptionBand maxBand val ts =
  let raw = countReached val ts
  in if raw > maxBand then maxBand else raw

{-@ evalFeatured :: pol:FeaturedPolicy -> pm:ProductMetrics
      -> Maybe {v:FeaturedResult | frScore v >= fpMinScore pol && frAdoptionBand v <= fpMaxBand pol} @-}
evalFeatured :: FeaturedPolicy -> ProductMetrics -> Maybe FeaturedResult
evalFeatured pol pm
  | not (pmEligible pm) = Nothing
  | not (pmDocumented pm && (pmStableRelease pm || pmMarketplace pm)) = Nothing
  | otherwise =
      let sBand     = adoptionBand (fpMaxBand pol) (pmStars pm) (fpStarThresholds pol)
          dBand     = adoptionBand (fpMaxBand pol) (pmDownloads pm) (fpDownThresholds pol)
          band      = if sBand >= dBand then sBand else dBand
          stablePts = if pmStableRelease pm then fpStablePts pol else 0
          score     = fpDocumentedPts pol + stablePts + band * fpAdoptionPts pol
      in if score < fpMinScore pol
           then Nothing
           else Just (FeaturedResult pm score band)

{-@ reflect featuredBeats @-}
featuredBeats :: FeaturedResult -> FeaturedResult -> Bool
featuredBeats a b =
  frScore a > frScore b
    || (frScore a == frScore b && pmId (frProduct a) < pmId (frProduct b))

{-@ reflect allFeaturedBeats @-}
allFeaturedBeats :: FeaturedResult -> [FeaturedResult] -> Bool
allFeaturedBeats _ []     = True
allFeaturedBeats x (y:ys) = featuredBeats x y && allFeaturedBeats x ys

{-@ reflect isDescFeatured @-}
isDescFeatured :: [FeaturedResult] -> Bool
isDescFeatured []     = True
isDescFeatured (x:xs) = allFeaturedBeats x xs && isDescFeatured xs

{-@ reflect allMinScore @-}
allMinScore :: Integer -> [FeaturedResult] -> Bool
allMinScore _ []     = True
allMinScore m (x:xs) = frScore x >= m && allMinScore m xs

-- | Pure reflected insertion helper (no embedded proof calls).
{-@ reflect insertFeatured @-}
{-@ insertFeatured :: FeaturedResult -> ys:[FeaturedResult] -> [FeaturedResult] / [len ys] @-}
insertFeatured :: FeaturedResult -> [FeaturedResult] -> [FeaturedResult]
insertFeatured x [] = [x]
insertFeatured x (y:ys)
  | featuredBeats x y = x : y : ys
  | featuredBeats y x = y : insertFeatured x ys
  | otherwise         = y : ys

{-@ lemmaFeaturedTrans :: x:FeaturedResult -> y:{FeaturedResult | featuredBeats x y}
      -> ys:{[FeaturedResult] | allFeaturedBeats y ys}
      -> {v:() | allFeaturedBeats x ys} / [len ys] @-}
lemmaFeaturedTrans :: FeaturedResult -> FeaturedResult -> [FeaturedResult] -> ()
lemmaFeaturedTrans _ _ []     = ()
lemmaFeaturedTrans x y (_:ys) = lemmaFeaturedTrans x y ys

{-@ lemmaInsertFeaturedBeats :: z:FeaturedResult -> x:{FeaturedResult | featuredBeats z x}
      -> ys:{[FeaturedResult] | allFeaturedBeats z ys}
      -> {v:() | allFeaturedBeats z (insertFeatured x ys)} / [len ys] @-}
lemmaInsertFeaturedBeats :: FeaturedResult -> FeaturedResult -> [FeaturedResult] -> ()
lemmaInsertFeaturedBeats _ _ []     = ()
lemmaInsertFeaturedBeats z x (y:ys)
  | featuredBeats x y = ()
  | featuredBeats y x = lemmaInsertFeaturedBeats z x ys
  | otherwise         = ()

{-@ lemmaInsertFeaturedDesc :: x:FeaturedResult -> ys:{[FeaturedResult] | isDescFeatured ys}
      -> {v:() | isDescFeatured (insertFeatured x ys)} / [len ys] @-}
lemmaInsertFeaturedDesc :: FeaturedResult -> [FeaturedResult] -> ()
lemmaInsertFeaturedDesc _ [] = ()
lemmaInsertFeaturedDesc x (y:ys)
  | featuredBeats x y = lemmaFeaturedTrans x y ys
  | featuredBeats y x =
      case lemmaInsertFeaturedBeats y x ys of
        () -> lemmaInsertFeaturedDesc x ys
  | otherwise = ()

{-@ lemmaInsertMinScore :: m:NonNeg -> x:{FeaturedResult | frScore x >= m}
      -> ys:{[FeaturedResult] | allMinScore m ys}
      -> {v:() | allMinScore m (insertFeatured x ys)} / [len ys] @-}
lemmaInsertMinScore :: Integer -> FeaturedResult -> [FeaturedResult] -> ()
lemmaInsertMinScore _ _ [] = ()
lemmaInsertMinScore m x (y:ys)
  | featuredBeats x y = ()
  | featuredBeats y x = lemmaInsertMinScore m x ys
  | otherwise         = ()

{-@ evalAndSort :: pol:FeaturedPolicy -> rows:[ProductMetrics]
      -> {v:[FeaturedResult] | allMinScore (fpMinScore pol) v && isDescFeatured v}
      / [len rows] @-}
evalAndSort :: FeaturedPolicy -> [ProductMetrics] -> [FeaturedResult]
evalAndSort _ [] = []
evalAndSort pol (pm:rest) =
  let sortedRest = evalAndSort pol rest
  in case evalFeatured pol pm of
       Nothing -> sortedRest
       Just r  ->
         case lemmaInsertFeaturedDesc r sortedRest of
           () -> case lemmaInsertMinScore (fpMinScore pol) r sortedRest of
                   () -> insertFeatured r sortedRest

-- | Pure reflected prefix truncation helper (no embedded proof calls).
{-@ reflect takeBounded @-}
{-@ takeBounded :: n:NonNeg -> xs:[FeaturedResult] -> [FeaturedResult] / [len xs] @-}
takeBounded :: Integer -> [FeaturedResult] -> [FeaturedResult]
takeBounded _ [] = []
takeBounded n (x:xs)
  | n <= 0    = []
  | otherwise = x : takeBounded (n - 1) xs

{-@ lemmaAllBeatsSubset :: z:FeaturedResult -> n:NonNeg
      -> xs:{[FeaturedResult] | allFeaturedBeats z xs}
      -> {v:() | allFeaturedBeats z (takeBounded n xs)} / [len xs] @-}
lemmaAllBeatsSubset :: FeaturedResult -> Integer -> [FeaturedResult] -> ()
lemmaAllBeatsSubset _ _ [] = ()
lemmaAllBeatsSubset z n (_:xs)
  | n <= 0    = ()
  | otherwise = lemmaAllBeatsSubset z (n - 1) xs

{-@ takeBoundedVerified :: n:NonNeg -> m:NonNeg
      -> xs:{[FeaturedResult] | allMinScore m xs && isDescFeatured xs}
      -> {v:[FeaturedResult] | v == takeBounded n xs
                            && len v <= n
                            && allMinScore m v
                            && isDescFeatured v}
      / [len xs] @-}
takeBoundedVerified :: Integer -> Integer -> [FeaturedResult] -> [FeaturedResult]
takeBoundedVerified _ _ [] = []
takeBoundedVerified n m (x:xs)
  | n <= 0    = []
  | otherwise =
      let tailRes = takeBoundedVerified (n - 1) m xs
      in case lemmaAllBeatsSubset x (n - 1) xs of
           () -> x : tailRes

-- | Deterministically evaluate, threshold-filter, rank, and cap Featured projects.
{-@ selectFeatured :: pol:FeaturedPolicy -> rows:[ProductMetrics]
      -> {v:[FeaturedResult] | len v <= fpSlots pol
                            && allMinScore (fpMinScore pol) v
                            && isDescFeatured v} @-}
selectFeatured :: FeaturedPolicy -> [ProductMetrics] -> [FeaturedResult]
selectFeatured pol rows =
  takeBoundedVerified (fpSlots pol) (fpMinScore pol) (evalAndSort pol rows)
