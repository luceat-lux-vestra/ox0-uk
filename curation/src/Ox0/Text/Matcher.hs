{-# LANGUAGE OverloadedStrings #-}
-- | Pure-Haskell linear-time deterministic impact signal matcher.
--
-- Replaces C FFI @Pcre2.hsc@ completely:
--   * O(n) token and word-boundary matching, with tokens shared by phrase probes.
--   * Zero backtracking and zero ReDoS attack surface by construction.
module Ox0.Text.Matcher
  ( ImpactSignalKey (..)
  , detectImpactSignals
  , hasWordPhrase
  ) where

import Data.Char (isAlphaNum, isDigit)
import Data.Maybe (fromMaybe)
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
  let tokens = tokenize body
      matches phrase = phraseInTokens phrase tokens
  in concat
    [ [SigReproduction      | any matches ["steps to reproduce", "step to reproduce", "reproduction", "reproducer", "reproducible"]]
    , [SigExpectedActual    | hasExpectedActual tokens]
    , [SigTechnicalAnalysis | any matches ["root cause", "source path", "source paths", "stack trace", "call stack", "lifecycle analysis", "lifecycle trace", "race condition", "memory leak"]]
    , [SigEnvironment       | any matches ["environment", "operating system", "platform details", "tested revision", "tested version", "runtime version", "tested on"]]
    , [SigEmpirical         | any matches ["benchmark", "measurement", "controlled experiment", "measured latency", "measured throughput", "measured memory", "before and after"]]
    , [SigCodeBlock         | "```" `T.isInfixOf` body]
    , [SigMeasurement       | hasNumericMeasurement body]
    ]

-- | Case-insensitive whole-word phrase check in O(n) without regex backtracking.
hasWordPhrase :: Text -> Text -> Bool
hasWordPhrase phrase = phraseInTokens phrase . tokenize

phraseInTokens :: Text -> [Text] -> Bool
phraseInTokens phrase tokens =
  let needle = tokenize phrase
  in not (null needle) && isSublist needle tokens

-- Treat these words as paired evidence only when 'actual' follows 'expected'
-- within a short description, not when the words appear independently.
hasExpectedActual :: [Text] -> Bool
hasExpectedActual = go (0 :: Int)
  where
    go _ [] = False
    go _ ("expected":rest) = go 24 rest
    go remaining ("actual":_) | remaining > 0 = True
    go remaining (_:rest) = go (max 0 (remaining - 1)) rest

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
    stripSentenceDot t = fromMaybe t (T.stripSuffix "." t)
    go [] = False
    go (tok:rest)
      | endsWithNumberAndUnit tok = True
      | isPureNumber tok =
          case rest of
            (u:_) | stripSentenceDot u `elem` units -> True
            _ -> go rest
      | otherwise = go rest

    endsWithNumberAndUnit tok =
      let (digits, suffix) = T.span (\c -> isDigit c || c == '.') (stripSentenceDot tok)
      in isPureNumber digits && suffix `elem` units

    isPureNumber tok =
      case T.splitOn "." tok of
        [whole] -> digitsOnly whole
        [whole, fraction] -> (T.null whole || digitsOnly whole) && digitsOnly fraction
        _ -> False

    digitsOnly chunk = not (T.null chunk) && T.all isDigit chunk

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
