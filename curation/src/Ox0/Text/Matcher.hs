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
import qualified Data.IntSet as IntSet
import Data.List (intercalate, isPrefixOf, stripPrefix, tails)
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
  let clauses = map tokenizeClause (T.split (`elem` (".;!?\n\r" :: String)) body)
      tokenizeClause = intercalate [":"] . map commaList . T.splitOn ":"
      commaList = intercalate [","] . map tokenize . T.splitOn ","
      -- Contrast starts a new evidence clause. Neither lookahead nor a
      -- pending denial from the previous clause can cross that boundary.
      evidenceClauses = concatMap splitContrast clauses
      splitContrast = collect []
      collect acc [] = [reverse acc]
      collect acc ("while":rest)
        | independent = reverse acc : splitContrast rest
        | null predicate = collect ("while":acc) rest
        | otherwise = collect acc (drop consumed rest)
        where
          -- Keep the outer predicate on the evidence. A reduced activity
          -- can mention evidence as its object, whereas an independent
          -- assertion ("while we captured a stack trace") starts afresh.
          context = takeWhile (`notElem` stops) (take 16 rest)
          (subject, predicate) = break (`elem` finite) context
          reduced = case dropWhile adverb subject of
            verb:_ -> "ing" `T.isSuffixOf` verb
            [] -> False
          independent = not (any namesEvidence (tails (reverse (take 16 acc))))
                        || (not reduced && any namesEvidence (tails subject))
          namesEvidence suffix = any (`isPrefixOf` suffix) allNeedles
          -- A finite condition ("while the UI is not responding") ends
          -- before a second predicate. With a reduced condition ("while
          -- offline") the first predicate already belongs to the evidence.
          outer = case predicate of
            [] -> []
            _:detail -> dropWhile (`notElem` finite) detail
          consumed
            | not (null outer) || (not reduced && explicitSubject subject) =
                length context - length outer
            | otherwise = length subject
      collect acc (word:rest)
        | word `elem` contrasts = reverse acc : splitContrast rest
        | otherwise = collect (word : acc) rest
      explicitSubject [] = False
      explicitSubject (word:_) =
        word `elem` ["a", "an", "the", "this", "that", "these", "those", "our", "their",
                     "we", "i", "you", "it", "they", "he", "she"]
      finite = ["is", "are", "was", "were", "has", "have", "had", "remains"]
      adverb word = word == "not" || "ly" `T.isSuffixOf` word
      contrasts = ["but", "whereas", "though", "although", "however"]
      stops = [",", ":", "and", "or", "nor", "while"] <> contrasts
      reproduction = ["steps to reproduce", "step to reproduce", "reproduction", "reproducer", "reproducible"]
      technical = ["root cause", "source path", "source paths", "stack trace", "call stack", "lifecycle analysis", "lifecycle trace", "race condition", "memory leak"]
      environment = ["environment", "operating system", "platform details", "tested revision", "tested version", "runtime version", "tested on"]
      empirical = ["benchmark", "measurement", "controlled experiment", "measured latency", "measured throughput", "measured memory"]
      allNeedles = map tokenize (reproduction <> technical <> environment <> empirical)
      matches phrases =
        let needles = map tokenize phrases
        in any (hasAffirmativePhrase allNeedles needles) evidenceClauses
  in concat
    [ [SigReproduction      | matches reproduction]
    , [SigExpectedActual    | hasExpectedActual (concatMap (filter (`notElem` [":", ","])) clauses)]
    , [SigTechnicalAnalysis | matches technical]
    , [SigEnvironment       | matches environment]
    , [SigEmpirical         | matches empirical]
    , [SigCodeBlock         | "```" `T.isInfixOf` body]
    , [SigMeasurement       | hasNumericMeasurement body]
    ]

-- Recognize direct denials and pending evidence in the same short clause.
-- This is deliberately a local deterministic heuristic, not a prose classifier:
-- an explicitly absent occurrence must not hide a separate, affirmative one.
hasAffirmativePhrase :: [[Text]] -> [[Text]] -> [Text] -> Bool
hasAffirmativePhrase allNeedles needles = go 0 [] IntSet.empty
  where
    -- Walk every token so overlapping terms can provide distinct signals.
    -- A denied term can suppress its interior and the next coordinated term.
    -- Keep separators for list positions, but inspect the surrounding words
    -- for negation without counting commas against the lookaround window.
    go _ _ _ [] = False
    go pos previous pending wordsHere@(word:rest) =
      let inherited = IntSet.member pos pending
          hits =
            [ (term, extent, inherited || negativeBefore previous || negativeAfter term (filter (/= ",") after))
            | term <- allNeedles, Just extent@(_, after) <- [matchEvidence wordsHere term]
            ]
          deniedStarts =
            [ nextPos
            | (_, (width, after), True) <- hits
            , let end = pos + width
            , nextPos <- [pos + 1 .. end - 1] <> coordinatedStart end after
            ]
          previousNext = if word == "," then previous else word : take 1 previous
          pendingNext = IntSet.delete pos pending `IntSet.union` IntSet.fromList deniedStarts
      in any (\(term, _, denied) -> not denied && term `elem` needles) hits
         || go (pos + 1) previousNext pendingNext rest

    conjunctions = ["or", "nor", "and"]
    coordinatedStart end (",":conjunction:_) | conjunction `elem` conjunctions = [end + 2]
    coordinatedStart end (",":rest)
      | any (hasOwnPredicate rest) allNeedles = []
      | otherwise = [end + 1]
    coordinatedStart end (separator:_) | separator `elem` conjunctions = [end + 1]
    coordinatedStart _ _ = []

    -- A prepositional qualifier belongs to its evidence item. Use the
    -- same endpoint for inherited denial, local status and list position.
    -- Bound the lookahead even for repeated, overlapping evidence phrases.
    matchEvidence input term = do
      rest <- stripPrefix term input
      let qualifier
            | prep:detail <- rest, prep `elem` prepositions =
                1 + modifierLength True (take 12 detail)
            | otherwise = 0
      pure (length term + qualifier, drop qualifier rest)

    prepositions =
      [ "from", "of", "for", "on", "in", "at", "by", "with", "about"
      , "while", "during", "after", "before", "under", "to", "against", "regarding"
      ]
    -- "For the missing data" names the subject of a benchmark. In
    -- "from the run missing", missing instead describes its status.
    modifierLength _ [] = 0
    modifierLength nounStart (word:rest)
      | modifierWord word = 1 + modifierLength (word `elem` determiners) rest
      | nounStart, word `elem` statusAdjectives, noun:_ <- rest, modifierWord noun =
          1 + modifierLength False rest
      | otherwise = 0
    determiners = ["a", "an", "the", "this", "that", "these", "those", "our", "their"]
    statusAdjectives = ["unknown", "unavailable", "pending", "missing", "absent"]
    modifierWord word =
      word `notElem` ("," : ":" : conjunctions <> auxiliary)
      && not (startsNegative [word])
      && word `notElem` ["shows", "reveals", "follows", "attached", "captured", "provided", "available"]

    -- A bare list item ends at a separator or the end of the clause.
    -- Let negativeAfter classify any independent predicate or diagnosis.
    hasOwnPredicate rest term =
      case matchEvidence rest term of
        Just (_, after) ->
          case dropWhile (`elem` auxiliary) (take 6 (fromMaybe after (stripPrefix [":"] after))) of
            word:_ -> word `notElem` ("," : ":" : conjunctions)
            [] -> False
        Nothing -> False

    negativeBefore reversed =
      any (`isPrefixOf` reversed)
        [ ["no"], ["without"], ["not"]
        , ["reliable", "no"], ["known", "no"], ["available", "no"]
        ]

    -- A root-cause heading can introduce an absent system component, as
    -- opposed to explicitly reporting that the analysis itself is absent.
    negativeAfter ["root", "cause"] (":":"no":"longer":rest) =
      negativeStatus ("no":"longer":rest)
    negativeAfter ["root", "cause"] (":":absent:detail:rest)
      | absent `elem` ["missing", "no", "absent"]
      , detail `notElem` ["currently", "yet", "now", "today", "here"] =
          detail `elem` ["information", "details", "data", "evidence", "analysis", "diagnosis"]
            && describesEvidenceStatus rest
    negativeAfter _ (":":rest) = negativeStatus rest
    negativeAfter _ rest = negativeStatus rest

    -- In contrast, "missing data validation" names a concrete component.
    describesEvidenceStatus [] = True
    describesEvidenceStatus (word:_) =
      word `elem` (auxiliary <> ["about", "on", "regarding", "so", "available", "provided", "known", "found"])

    auxiliary = ["is", "are", "was", "were", "has", "have", "had", "been", "yet", "still", "remains"]
    negativeStatus = startsNegative . dropWhile (`elem` auxiliary) . take 6
    -- A leading negator is already evidence of denial; the following verb can
    -- vary. Temporal "no longer occurs" describes a known problem, but "no
    -- longer available" describes missing evidence. Additive "not only" and
    -- "not just" do not deny the evidence they introduce.
    startsNegative ("not":additive:_) | additive `elem` ["only", "just"] = False
    startsNegative ("no":"longer":status:_) = status `elem` ["available", "known", "included"]
    startsNegative (word:_) = word `elem` ("no" : "not" : "never" : statusAdjectives)
    startsNegative [] = False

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
