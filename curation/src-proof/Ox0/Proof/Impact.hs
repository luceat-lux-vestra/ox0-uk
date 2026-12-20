{-# LANGUAGE NoImplicitPrelude #-}
-- | LiquidHaskell-verified Open-Source Impact selection.
--
-- Proved properties:
--   1. Outcomes bounded by @ipOutcomeSlots@, reports bounded by @ipReportSlots@.
--   2. Every selected report satisfies @icScore >= ipMinScore@.
--   3. When @ipExcludeNotPlanned@ is True, zero @NotPlanned@ reports are selected.
--   4. Outcomes and reports are strictly disjoint in both repository key and URL key.
--   5. Both lists contain strictly unique repositories and URLs.
--   6. Both lists are strictly descending under 'impactBeats' ('isDescImpact').
module Ox0.Proof.Impact
  ( ImpactKind (..)
  , StateReason (..)
  , ImpactPolicy (..)
  , ImpactItem (..)
  , ImpactSelection (..)
  , impactRepos
  , impactUrls
  , uniqueImpact
  , allReportEligible
  , impactBeats
  , impactBeatsOrEq
  , allImpactBeats
  , allImpactBeatsOrEq
  , isDescImpact
  , isDescImpactPre
  , pickImpactRaw
  , selectImpact
  ) where

import Prelude
  ( Bool (..)
  , Eq (..)
  , Integer
  , Ord (..)
  , (&&)
  , (||)
  , (-)
  , not
  , otherwise
  )
import qualified Data.Set as Set

data ImpactKind = KindReport | KindOutcome
  deriving (Eq)

data StateReason = ReasonCompleted | ReasonOpen | ReasonNotPlanned
  deriving (Eq)

data ImpactPolicy = ImpactPolicy
  { ipOutcomeSlots      :: !Integer
  , ipReportSlots       :: !Integer
  , ipMinScore          :: !Integer
  , ipExcludeNotPlanned :: !Bool
  } deriving (Eq)

{-@ type NonNeg = {v:Integer | 0 <= v} @-}

{-@ data ImpactPolicy = ImpactPolicy
      { ipOutcomeSlots      :: NonNeg
      , ipReportSlots       :: NonNeg
      , ipMinScore          :: NonNeg
      , ipExcludeNotPlanned :: Bool
      } @-}

data ImpactItem = ImpactItem
  { icKind        :: !ImpactKind
  , icStateReason :: !StateReason
  , icRepoKey     :: !Integer
  , icUrlKey      :: !Integer
  , icScore       :: !Integer
  , icTimeRank    :: !Integer
  } deriving (Eq)

{-@ data ImpactItem = ImpactItem
      { icKind        :: ImpactKind
      , icStateReason :: StateReason
      , icRepoKey     :: Integer
      , icUrlKey      :: Integer
      , icScore       :: NonNeg
      , icTimeRank    :: Integer
      } @-}

data ImpactSelection = ImpactSelection
  { isOutcomes :: ![ImpactItem]
  , isReports  :: ![ImpactItem]
  } deriving (Eq)

{-@ data ImpactSelection = ImpactSelection
      { isOutcomes :: [ImpactItem]
      , isReports  :: [ImpactItem]
      } @-}

{-@ reflect impactRepos @-}
impactRepos :: [ImpactItem] -> Set.Set Integer
impactRepos []     = Set.empty
impactRepos (x:xs) = Set.singleton (icRepoKey x) `Set.union` impactRepos xs

{-@ reflect impactUrls @-}
impactUrls :: [ImpactItem] -> Set.Set Integer
impactUrls []     = Set.empty
impactUrls (x:xs) = Set.singleton (icUrlKey x) `Set.union` impactUrls xs

{-@ reflect uniqueImpact @-}
uniqueImpact :: [ImpactItem] -> Bool
uniqueImpact []     = True
uniqueImpact (x:xs) =
  not (Set.member (icRepoKey x) (impactRepos xs))
    && not (Set.member (icUrlKey x) (impactUrls xs))
    && uniqueImpact xs

{-@ reflect reportEligible @-}
reportEligible :: ImpactPolicy -> ImpactItem -> Bool
reportEligible pol item =
  icKind item == KindReport
    && icScore item >= ipMinScore pol
    && (not (ipExcludeNotPlanned pol) || icStateReason item /= ReasonNotPlanned)

{-@ reflect allReportEligible @-}
allReportEligible :: ImpactPolicy -> [ImpactItem] -> Bool
allReportEligible _ []     = True
allReportEligible pol (x:xs) = reportEligible pol x && allReportEligible pol xs

-- | Strict, asymmetric deterministic ranking order on impact items:
-- higher score first, then newer timeRank, then strictly ascending urlKey.
{-@ reflect impactBeats @-}
impactBeats :: ImpactItem -> ImpactItem -> Bool
impactBeats a b =
  icScore a > icScore b
    || (icScore a == icScore b && icTimeRank a > icTimeRank b)
    || (icScore a == icScore b && icTimeRank a == icTimeRank b && icUrlKey a < icUrlKey b)

-- | Reflexive preorder closure used during intermediate sorting before URL deduplication.
{-@ reflect impactBeatsOrEq @-}
impactBeatsOrEq :: ImpactItem -> ImpactItem -> Bool
impactBeatsOrEq a b =
  impactBeats a b
    || (icScore a == icScore b && icTimeRank a == icTimeRank b && icUrlKey a == icUrlKey b)

{-@ reflect allImpactBeats @-}
allImpactBeats :: ImpactItem -> [ImpactItem] -> Bool
allImpactBeats _ []     = True
allImpactBeats x (y:ys) = impactBeats x y && allImpactBeats x ys

{-@ reflect isDescImpact @-}
isDescImpact :: [ImpactItem] -> Bool
isDescImpact []     = True
isDescImpact (x:xs) = allImpactBeats x xs && isDescImpact xs

{-@ reflect allImpactBeatsOrEq @-}
allImpactBeatsOrEq :: ImpactItem -> [ImpactItem] -> Bool
allImpactBeatsOrEq _ []     = True
allImpactBeatsOrEq x (y:ys) = impactBeatsOrEq x y && allImpactBeatsOrEq x ys

{-@ reflect isDescImpactPre @-}
isDescImpactPre :: [ImpactItem] -> Bool
isDescImpactPre []     = True
isDescImpactPre (x:xs) = allImpactBeatsOrEq x xs && isDescImpactPre xs

{-@ reflect insertImpact @-}
{-@ insertImpact :: ImpactItem -> xs:[ImpactItem] -> [ImpactItem] / [len xs] @-}
insertImpact :: ImpactItem -> [ImpactItem] -> [ImpactItem]
insertImpact x [] = [x]
insertImpact x (y:ys)
  | impactBeatsOrEq x y = x : y : ys
  | otherwise           = y : insertImpact x ys

{-@ lemmaAllImpactTrans :: x:ImpactItem -> y:{ImpactItem | impactBeatsOrEq x y}
      -> ys:{[ImpactItem] | allImpactBeatsOrEq y ys}
      -> {v:() | allImpactBeatsOrEq x ys} / [len ys] @-}
lemmaAllImpactTrans :: ImpactItem -> ImpactItem -> [ImpactItem] -> ()
lemmaAllImpactTrans _ _ []     = ()
lemmaAllImpactTrans x y (_:ys) = lemmaAllImpactTrans x y ys

{-@ lemmaInsertAllImpact :: z:ImpactItem -> x:{ImpactItem | impactBeatsOrEq z x}
      -> ys:{[ImpactItem] | allImpactBeatsOrEq z ys}
      -> {v:() | allImpactBeatsOrEq z (insertImpact x ys)} / [len ys] @-}
lemmaInsertAllImpact :: ImpactItem -> ImpactItem -> [ImpactItem] -> ()
lemmaInsertAllImpact _ _ [] = ()
lemmaInsertAllImpact z x (y:ys)
  | impactBeatsOrEq x y = ()
  | otherwise           = lemmaInsertAllImpact z x ys

{-@ lemmaInsertImpactDesc :: x:ImpactItem -> ys:{[ImpactItem] | isDescImpactPre ys}
      -> {v:() | isDescImpactPre (insertImpact x ys)} / [len ys] @-}
lemmaInsertImpactDesc :: ImpactItem -> [ImpactItem] -> ()
lemmaInsertImpactDesc _ [] = ()
lemmaInsertImpactDesc x (y:ys)
  | impactBeatsOrEq x y = lemmaAllImpactTrans x y ys
  | otherwise =
      case lemmaInsertAllImpact y x ys of
        () -> lemmaInsertImpactDesc x ys

{-@ lemmaInsertImpactEligible :: pol:ImpactPolicy
      -> x:{ImpactItem | reportEligible pol x}
      -> ys:{[ImpactItem] | allReportEligible pol ys}
      -> {v:() | allReportEligible pol (insertImpact x ys)} / [len ys] @-}
lemmaInsertImpactEligible :: ImpactPolicy -> ImpactItem -> [ImpactItem] -> ()
lemmaInsertImpactEligible _ _ [] = ()
lemmaInsertImpactEligible pol x (y:ys)
  | impactBeatsOrEq x y = ()
  | otherwise           = lemmaInsertImpactEligible pol x ys

{-@ sortImpact :: xs:[ImpactItem]
      -> {v:[ImpactItem] | isDescImpactPre v} / [len xs] @-}
sortImpact :: [ImpactItem] -> [ImpactItem]
sortImpact [] = []
sortImpact (x:xs) =
  let ys = sortImpact xs
  in case lemmaInsertImpactDesc x ys of
       () -> insertImpact x ys

{-@ sortEligibleReports :: pol:ImpactPolicy
      -> xs:{[ImpactItem] | allReportEligible pol xs}
      -> {v:[ImpactItem] | allReportEligible pol v && isDescImpactPre v} / [len xs] @-}
sortEligibleReports :: ImpactPolicy -> [ImpactItem] -> [ImpactItem]
sortEligibleReports _ [] = []
sortEligibleReports pol (x:xs) =
  let ys = sortEligibleReports pol xs
  in case lemmaInsertImpactDesc x ys of
       () -> case lemmaInsertImpactEligible pol x ys of
               () -> insertImpact x ys

{-@ filterOutcomes :: xs:[ImpactItem] -> [ImpactItem] / [len xs] @-}
filterOutcomes :: [ImpactItem] -> [ImpactItem]
filterOutcomes [] = []
filterOutcomes (x:xs)
  | icKind x == KindOutcome = x : filterOutcomes xs
  | otherwise               = filterOutcomes xs

{-@ filterReports :: pol:ImpactPolicy -> xs:[ImpactItem]
      -> {v:[ImpactItem] | allReportEligible pol v} / [len xs] @-}
filterReports :: ImpactPolicy -> [ImpactItem] -> [ImpactItem]
filterReports _ [] = []
filterReports pol (x:xs)
  | reportEligible pol x = x : filterReports pol xs
  | otherwise            = filterReports pol xs

{-@ reflect pickImpactRaw @-}
{-@ pickImpactRaw :: n:NonNeg -> usedR:Set.Set Integer -> usedU:Set.Set Integer
      -> xs:[ImpactItem] -> [ImpactItem] / [len xs] @-}
pickImpactRaw
  :: Integer -> Set.Set Integer -> Set.Set Integer -> [ImpactItem] -> [ImpactItem]
pickImpactRaw _ _ _ [] = []
pickImpactRaw n usedR usedU (x:xs)
  | n <= 0 = []
  | Set.member (icRepoKey x) usedR || Set.member (icUrlKey x) usedU =
      pickImpactRaw n usedR usedU xs
  | otherwise =
      x : pickImpactRaw
            (n - 1)
            (Set.insert (icRepoKey x) usedR)
            (Set.insert (icUrlKey x) usedU)
            xs

{-@ lemmaPickAllStrictImpact :: z:ImpactItem -> n:NonNeg
      -> usedR:Set.Set Integer
      -> usedU:{Set.Set Integer | Set_mem (icUrlKey z) usedU}
      -> xs:{[ImpactItem] | allImpactBeatsOrEq z xs}
      -> {v:() | allImpactBeats z (pickImpactRaw n usedR usedU xs)} / [len xs] @-}
lemmaPickAllStrictImpact
  :: ImpactItem -> Integer -> Set.Set Integer -> Set.Set Integer -> [ImpactItem] -> ()
lemmaPickAllStrictImpact _ _ _ _ [] = ()
lemmaPickAllStrictImpact z n usedR usedU (x:xs)
  | n <= 0 = ()
  | Set.member (icRepoKey x) usedR || Set.member (icUrlKey x) usedU =
      lemmaPickAllStrictImpact z n usedR usedU xs
  | otherwise =
      lemmaPickAllStrictImpact
        z
        (n - 1)
        (Set.insert (icRepoKey x) usedR)
        (Set.insert (icUrlKey x) usedU)
        xs

{-@ pickImpact :: n:NonNeg -> usedR:Set.Set Integer -> usedU:Set.Set Integer
      -> xs:{[ImpactItem] | isDescImpactPre xs}
      -> {v:[ImpactItem] | v == pickImpactRaw n usedR usedU xs
                        && len v <= n
                        && uniqueImpact v
                        && isDescImpact v
                        && Set_emp (Set_cap (impactRepos v) usedR)
                        && Set_emp (Set_cap (impactUrls v) usedU)}
      / [len xs] @-}
pickImpact :: Integer -> Set.Set Integer -> Set.Set Integer -> [ImpactItem] -> [ImpactItem]
pickImpact _ _ _ [] = []
pickImpact n usedR usedU (x:xs)
  | n <= 0 = []
  | Set.member (icRepoKey x) usedR || Set.member (icUrlKey x) usedU =
      pickImpact n usedR usedU xs
  | otherwise =
      let usedR' = Set.insert (icRepoKey x) usedR
          usedU' = Set.insert (icUrlKey x) usedU
          rest   = pickImpact (n - 1) usedR' usedU' xs
      in case lemmaPickAllStrictImpact x (n - 1) usedR' usedU' xs of
           () -> x : rest

{-@ pickEligibleReports :: pol:ImpactPolicy -> n:NonNeg
      -> usedR:Set.Set Integer -> usedU:Set.Set Integer
      -> xs:{[ImpactItem] | allReportEligible pol xs && isDescImpactPre xs}
      -> {v:[ImpactItem] | v == pickImpactRaw n usedR usedU xs
                        && len v <= n
                        && uniqueImpact v
                        && allReportEligible pol v
                        && isDescImpact v
                        && Set_emp (Set_cap (impactRepos v) usedR)
                        && Set_emp (Set_cap (impactUrls v) usedU)}
      / [len xs] @-}
pickEligibleReports
  :: ImpactPolicy
  -> Integer
  -> Set.Set Integer
  -> Set.Set Integer
  -> [ImpactItem]
  -> [ImpactItem]
pickEligibleReports _ _ _ _ [] = []
pickEligibleReports pol n usedR usedU (x:xs)
  | n <= 0 = []
  | Set.member (icRepoKey x) usedR || Set.member (icUrlKey x) usedU =
      pickEligibleReports pol n usedR usedU xs
  | otherwise =
      let usedR' = Set.insert (icRepoKey x) usedR
          usedU' = Set.insert (icUrlKey x) usedU
          rest   = pickEligibleReports pol (n - 1) usedR' usedU' xs
      in case lemmaPickAllStrictImpact x (n - 1) usedR' usedU' xs of
           () -> x : rest

-- | Select bounded, unique, strictly descending, mutually disjoint Outcomes and Reports.
{-@ selectImpact :: pol:ImpactPolicy -> xs:[ImpactItem]
      -> {v:ImpactSelection |
            len (isOutcomes v) <= ipOutcomeSlots pol
         && len (isReports v) <= ipReportSlots pol
         && uniqueImpact (isOutcomes v)
         && uniqueImpact (isReports v)
         && isDescImpact (isOutcomes v)
         && isDescImpact (isReports v)
         && allReportEligible pol (isReports v)
         && Set_emp (Set_cap (impactRepos (isOutcomes v)) (impactRepos (isReports v)))
         && Set_emp (Set_cap (impactUrls (isOutcomes v)) (impactUrls (isReports v)))} @-}
selectImpact :: ImpactPolicy -> [ImpactItem] -> ImpactSelection
selectImpact pol xs =
  let outcomes =
        pickImpact (ipOutcomeSlots pol) Set.empty Set.empty (sortImpact (filterOutcomes xs))
      reports =
        pickEligibleReports
          pol
          (ipReportSlots pol)
          (impactRepos outcomes)
          (impactUrls outcomes)
          (sortEligibleReports pol (filterReports pol xs))
  in ImpactSelection outcomes reports
