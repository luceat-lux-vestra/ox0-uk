{-# LANGUAGE OverloadedStrings #-}
-- | Pure-Haskell linear-time deterministic impact signal matcher.
--
-- Replaces C FFI @Pcre2.hsc@ completely:
--   * Strictly O(n) single-pass token and word-boundary matching.
--   * Zero backtracking and zero ReDoS attack surface by construction.
module Ox0.Text.Matcher
  ( ImpactSignalKey (..)
  , detectImpactSignals
  , hasWordPhrase
  ) where

import Data.Char (isAlphaNum, isDigit)
import Data.Text (Text)
import qualified Data.Text as T

data ImpactSignalKey
  = SigReproduction
  | SigExpectedActual
  | SigTechnicalAnalysis
  | SigEnvironment
  | SigEmpirical
  | SigCodeBlock
  | SigMeasurement
  deriving (Eq, Ord, Show)

-- | Linear-time detection of evidence quality signals in an upstream issue/PR body.
detectImpactSignals :: Text -> [ImpactSignalKey]
detectImpactSignals body =
  concat
    [ [SigReproduction      | any (`hasWordPhrase` body) ["steps to reproduce", "step to reproduce", "reproduction", "reproducer", "reproducible"]]
    , [SigExpectedActual    | hasExpectedActual body]
    , [SigTechnicalAnalysis | any (`hasWordPhrase` body) ["root cause", "source path", "source paths", "stack trace", "call stack", "lifecycle", "race condition", "memory leak"]]
    , [SigEnvironment       | any (`hasWordPhrase` body) ["environment", "version", "versions", "platform", "tested revision"]]
    , [SigEmpirical         | any (`hasWordPhrase` body) ["benchmark", "measurement", "measured", "experiment", "comparison"]]
    , [SigCodeBlock         | "```" `T.isInfixOf` body]
    , [SigMeasurement       | hasNumericMeasurement body]
    ]

-- | Case-insensitive whole-word phrase check in O(n) without regex backtracking.
hasWordPhrase :: Text -> Text -> Bool
hasWordPhrase phrase haystack =
  let needle = tokenize phrase
      tokens = tokenize haystack
  in not (null needle) && isSublist needle tokens

hasExpectedActual :: Text -> Bool
hasExpectedActual body =
  let tokens = tokenize body
  in "expected" `elem` tokens && "actual" `elem` tokens

-- | Detects concrete quantitative units such as "24ms", "38%", "412 MiB", "1.5 GB", "1200 rps".
hasNumericMeasurement :: Text -> Bool
hasNumericMeasurement txt = go (tokenizeWithPercent txt)
  where
    units =
      [ "kib", "mib", "gib"
      , "kb", "mb", "gb"
      , "ms", "us", "ns", "sec"
      , "rps", "qps", "hz", "khz", "mhz", "ghz"
      , "%"
      ]
    stripTrailingDot = T.dropWhileEnd (== '.')
    go [] = False
    go (tok:rest)
      | endsWithNumberAndUnit tok = True
      | isPureNumber tok =
          case rest of
            (u:_) | stripTrailingDot u `elem` units -> True
            _ -> go rest
      | otherwise = go rest

    endsWithNumberAndUnit tok =
      let (digits, suffix) = T.span (\c -> isDigit c || c == '.') tok
      in not (T.null digits) && any isDigit (T.unpack digits) && stripTrailingDot suffix `elem` units

    isPureNumber tok =
      not (T.null tok)
        && T.all (\c -> isDigit c || c == '.') tok
        && T.any isDigit tok

tokenize :: Text -> [Text]
tokenize =
  filter (not . T.null)
    . T.split (not . isAlphaNum)
    . T.toLower

tokenizeWithPercent :: Text -> [Text]
tokenizeWithPercent =
  filter (not . T.null)
    . T.split (\c -> not (isAlphaNum c || c == '.' || c == '%'))
    . T.toLower

isSublist :: Eq a => [a] -> [a] -> Bool
isSublist needle = go
  where
    go [] = False
    go xs@(_:rest)
      | needle `startsWith` xs = True
      | otherwise              = go rest

    startsWith [] _          = True
    startsWith _ []          = False
    startsWith (a:as) (b:bs) = a == b && startsWith as bs
