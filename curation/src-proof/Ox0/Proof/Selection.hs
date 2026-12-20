{-# LANGUAGE NoImplicitPrelude #-}
-- | LiquidHaskell-verified deterministic Top-N selection core.
--
-- Proved properties:
--   1. Cardinality bound:  @len v <= n@
--   2. Subset soundness:   @Set_sub (itemSet v) (itemSet xs)@
--   3. Strict descending:  @isDesc v@ (strict, asymmetric, transitive order on score/source/url)
--   4. Key uniqueness:     @uniqueKeys v@ (no duplicate sourceKey or urlKey)
module Ox0.Proof.Selection
  ( SelectItem (..)
  , beats
  , beatsOrEq
  , itemSet
  , sourceKeys
  , urlKeys
  , allBeats
  , isDesc
  , allBeatsOrEq
  , isDescPre
  , uniqueKeys
  , insertDesc
  , sortDesc
  , pickDistinct
  , selectTopDistinct
  ) where

import Prelude (Bool (..), Eq (..), Integer, Ord (..), (&&), (||), (-), not, otherwise)
import qualified Data.Set as Set

data SelectItem = SelectItem
  { siId        :: !Integer
  , siScore     :: !Integer
  , siSourceKey :: !Integer
  , siUrlKey    :: !Integer
  } deriving (Eq, Ord)

{-@ data SelectItem = SelectItem
      { siId        :: Integer
      , siScore     :: Integer
      , siSourceKey :: Integer
      , siUrlKey    :: Integer
      } @-}

{-@ reflect itemSet @-}
itemSet :: [SelectItem] -> Set.Set SelectItem
itemSet []     = Set.empty
itemSet (x:xs) = Set.singleton x `Set.union` itemSet xs

{-@ reflect sourceKeys @-}
sourceKeys :: [SelectItem] -> Set.Set Integer
sourceKeys []     = Set.empty
sourceKeys (x:xs) = Set.singleton (siSourceKey x) `Set.union` sourceKeys xs

{-@ reflect urlKeys @-}
urlKeys :: [SelectItem] -> Set.Set Integer
urlKeys []     = Set.empty
urlKeys (x:xs) = Set.singleton (siUrlKey x) `Set.union` urlKeys xs

-- | Strict, asymmetric, transitive deterministic ranking order:
-- higher score first; ties broken by ascending sourceKey, then strictly ascending urlKey.
{-@ reflect beats @-}
beats :: SelectItem -> SelectItem -> Bool
beats x y =
  siScore x > siScore y
    || (siScore x == siScore y && siSourceKey x < siSourceKey y)
    || (siScore x == siScore y && siSourceKey x == siSourceKey y && siUrlKey x < siUrlKey y)

-- | Reflexive total preorder closure of 'beats' used strictly during intermediate sorting
-- before duplicate keys are eliminated by 'pickDistinct'.
{-@ reflect beatsOrEq @-}
beatsOrEq :: SelectItem -> SelectItem -> Bool
beatsOrEq x y =
  beats x y
    || (siScore x == siScore y && siSourceKey x == siSourceKey y && siUrlKey x == siUrlKey y)

{-@ reflect allBeats @-}
allBeats :: SelectItem -> [SelectItem] -> Bool
allBeats _ []     = True
allBeats x (y:ys) = beats x y && allBeats x ys

{-@ reflect isDesc @-}
isDesc :: [SelectItem] -> Bool
isDesc []     = True
isDesc (x:xs) = allBeats x xs && isDesc xs

{-@ reflect allBeatsOrEq @-}
allBeatsOrEq :: SelectItem -> [SelectItem] -> Bool
allBeatsOrEq _ []     = True
allBeatsOrEq x (y:ys) = beatsOrEq x y && allBeatsOrEq x ys

{-@ reflect isDescPre @-}
isDescPre :: [SelectItem] -> Bool
isDescPre []     = True
isDescPre (x:xs) = allBeatsOrEq x xs && isDescPre xs

{-@ reflect uniqueKeys @-}
uniqueKeys :: [SelectItem] -> Bool
uniqueKeys []     = True
uniqueKeys (x:xs) =
  not (Set.member (siSourceKey x) (sourceKeys xs))
    && not (Set.member (siUrlKey x) (urlKeys xs))
    && uniqueKeys xs

-- | Pure reflected insertion helper (no embedded proof calls).
{-@ reflect insertDesc @-}
{-@ insertDesc :: SelectItem -> ys:[SelectItem] -> [SelectItem] / [len ys] @-}
insertDesc :: SelectItem -> [SelectItem] -> [SelectItem]
insertDesc x [] = [x]
insertDesc x (y:ys)
  | beatsOrEq x y = x : y : ys
  | otherwise     = y : insertDesc x ys

{-@ lemmaInsertSet :: x:SelectItem -> ys:[SelectItem]
      -> {v:() | itemSet (insertDesc x ys) == Set_cup (Set_sng x) (itemSet ys)} / [len ys] @-}
lemmaInsertSet :: SelectItem -> [SelectItem] -> ()
lemmaInsertSet _ [] = ()
lemmaInsertSet x (y:ys)
  | beatsOrEq x y = ()
  | otherwise     = lemmaInsertSet x ys

{-@ lemmaAllBeatsOrEqTrans :: x:SelectItem -> y:{SelectItem | beatsOrEq x y}
      -> ys:{[SelectItem] | allBeatsOrEq y ys}
      -> {v:() | allBeatsOrEq x ys} / [len ys] @-}
lemmaAllBeatsOrEqTrans :: SelectItem -> SelectItem -> [SelectItem] -> ()
lemmaAllBeatsOrEqTrans _ _ []     = ()
lemmaAllBeatsOrEqTrans x y (_:ys) = lemmaAllBeatsOrEqTrans x y ys

{-@ lemmaInsertAllBeatsOrEq :: z:SelectItem -> x:{SelectItem | beatsOrEq z x}
      -> ys:{[SelectItem] | allBeatsOrEq z ys}
      -> {v:() | allBeatsOrEq z (insertDesc x ys)} / [len ys] @-}
lemmaInsertAllBeatsOrEq :: SelectItem -> SelectItem -> [SelectItem] -> ()
lemmaInsertAllBeatsOrEq _ _ [] = ()
lemmaInsertAllBeatsOrEq z x (y:ys)
  | beatsOrEq x y = ()
  | otherwise     = lemmaInsertAllBeatsOrEq z x ys

{-@ lemmaInsertDesc :: x:SelectItem -> ys:{[SelectItem] | isDescPre ys}
      -> {v:() | isDescPre (insertDesc x ys)} / [len ys] @-}
lemmaInsertDesc :: SelectItem -> [SelectItem] -> ()
lemmaInsertDesc _ [] = ()
lemmaInsertDesc x (y:ys)
  | beatsOrEq x y = lemmaAllBeatsOrEqTrans x y ys
  | otherwise =
      case lemmaInsertAllBeatsOrEq y x ys of
        () -> lemmaInsertDesc x ys

{-@ sortDesc :: xs:[SelectItem]
      -> {v:[SelectItem] | itemSet v == itemSet xs && isDescPre v} / [len xs] @-}
sortDesc :: [SelectItem] -> [SelectItem]
sortDesc []     = []
sortDesc (x:xs) =
  let ys = sortDesc xs
  in case lemmaInsertSet x ys of
       () -> case lemmaInsertDesc x ys of
               () -> insertDesc x ys

{-@ type NonNeg = {v:Integer | 0 <= v} @-}

-- | Pure reflected bounded deduplication helper (no embedded proof calls).
{-@ reflect pickDistinct @-}
{-@ pickDistinct :: n:NonNeg -> usedS:Set.Set Integer -> usedU:Set.Set Integer -> xs:[SelectItem]
      -> [SelectItem] / [len xs] @-}
pickDistinct
  :: Integer -> Set.Set Integer -> Set.Set Integer -> [SelectItem] -> [SelectItem]
pickDistinct _ _ _ [] = []
pickDistinct n usedS usedU (x:xs)
  | n <= 0 = []
  | Set.member (siSourceKey x) usedS || Set.member (siUrlKey x) usedU =
      pickDistinct n usedS usedU xs
  | otherwise =
      x : pickDistinct (n - 1) (Set.insert (siSourceKey x) usedS) (Set.insert (siUrlKey x) usedU) xs

-- | Because @siUrlKey z@ is already in @usedU@, every element picked from @xs@
-- has a distinct @siUrlKey@, strengthening @beatsOrEq z y@ into strict @beats z y@.
{-@ lemmaPickAllStrictBeats :: z:SelectItem -> n:NonNeg
      -> usedS:Set.Set Integer
      -> usedU:{Set.Set Integer | Set_mem (siUrlKey z) usedU}
      -> xs:{[SelectItem] | allBeatsOrEq z xs}
      -> {v:() | allBeats z (pickDistinct n usedS usedU xs)} / [len xs] @-}
lemmaPickAllStrictBeats
  :: SelectItem -> Integer -> Set.Set Integer -> Set.Set Integer -> [SelectItem] -> ()
lemmaPickAllStrictBeats _ _ _ _ [] = ()
lemmaPickAllStrictBeats z n usedS usedU (x:xs)
  | n <= 0 = ()
  | Set.member (siSourceKey x) usedS || Set.member (siUrlKey x) usedU =
      lemmaPickAllStrictBeats z n usedS usedU xs
  | otherwise =
      lemmaPickAllStrictBeats
        z
        (n - 1)
        (Set.insert (siSourceKey x) usedS)
        (Set.insert (siUrlKey x) usedU)
        xs

{-@ pickDistinctVerified :: n:NonNeg -> usedS:Set.Set Integer -> usedU:Set.Set Integer
      -> xs:{[SelectItem] | isDescPre xs}
      -> {v:[SelectItem] | v == pickDistinct n usedS usedU xs
                        && len v <= n
                        && Set_sub (itemSet v) (itemSet xs)
                        && isDesc v
                        && uniqueKeys v
                        && Set_emp (Set_cap (sourceKeys v) usedS)
                        && Set_emp (Set_cap (urlKeys v) usedU)}
      / [len xs] @-}
pickDistinctVerified
  :: Integer -> Set.Set Integer -> Set.Set Integer -> [SelectItem] -> [SelectItem]
pickDistinctVerified _ _ _ [] = []
pickDistinctVerified n usedS usedU (x:xs)
  | n <= 0 = []
  | Set.member (siSourceKey x) usedS || Set.member (siUrlKey x) usedU =
      pickDistinctVerified n usedS usedU xs
  | otherwise =
      let usedS' = Set.insert (siSourceKey x) usedS
          usedU' = Set.insert (siUrlKey x) usedU
          rest   = pickDistinctVerified (n - 1) usedS' usedU' xs
      in case lemmaPickAllStrictBeats x (n - 1) usedS' usedU' xs of
           () -> x : rest

-- | Top-N deterministic selection with proved cardinality, subset, strict descending
-- order, and dual-key uniqueness invariants.
{-@ selectTopDistinct :: n:NonNeg -> xs:[SelectItem]
      -> {v:[SelectItem] | len v <= n
                        && Set_sub (itemSet v) (itemSet xs)
                        && isDesc v
                        && uniqueKeys v} @-}
selectTopDistinct :: Integer -> [SelectItem] -> [SelectItem]
selectTopDistinct n xs = pickDistinctVerified n Set.empty Set.empty (sortDesc xs)
