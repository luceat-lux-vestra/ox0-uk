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
  let (input, comparisons) = answeredLines allNeedles body
      clauses = map tokenizeClause (T.split (`elem` (".;!?\n\r" :: String)) input)
      sentences = filter (not . null) (map (intercalate [";"] . map tokenizeClause . T.splitOn ";") (comparisonSentences comparisons))
      pairClauses = concatMap (splitContrast ("while" : contrasts)) (pairLabels sentences)
      tokenizeClause = intercalate [":"] . map commaList . T.splitOn ":"
      commaList = intercalate [","] . map tokenize . T.splitOn ","
      -- Contrast starts a new evidence clause. Neither lookahead nor a
      -- pending denial from the previous clause can cross that boundary.
      evidenceClauses = concatMap (splitContrast contrasts) clauses
      contrasts = ["but", "whereas", "though", "although", "however"]
      splitContrast boundaries wordsHere =
        let (before, rest) = break (`elem` boundaries) wordsHere
        in before : case rest of
             [] -> []
             _:after -> splitContrast boundaries after
      reproduction = ["steps to reproduce", "step to reproduce", "reproduction", "reproducer", "reproducible"]
      technical = ["root cause", "source path", "source paths", "stack trace", "call stack", "lifecycle analysis", "lifecycle trace", "race condition", "memory leak"]
      environment = ["environment", "operating system", "platform details", "tested revision", "tested version", "runtime version", "tested on"]
      empirical = ["benchmark", "measurement", "controlled experiment", "measured latency", "measured throughput", "measured memory"]
      allNeedles = map tokenize (reproduction <> technical <> environment <> empirical)
      matches phrases =
        let needles = map tokenize phrases
        in not (all (null . affirmativePositions allNeedles needles) evidenceClauses)
  in concat
    [ [SigReproduction      | matches reproduction]
    , [SigExpectedActual    | any (hasExpectedActual allNeedles) pairClauses]
    , [SigTechnicalAnalysis | matches technical]
    , [SigEnvironment       | matches environment]
    , [SigEmpirical         | matches empirical]
    , [SigCodeBlock         | "```" `T.isInfixOf` body]
    , [SigMeasurement       | hasNumericMeasurement body]
    ]

-- Issue forms put headings and answers on separate lines. Keep the
-- association across blank lines without borrowing a later section.
answeredLines :: [[Text]] -> Text -> (Text, Text)
answeredLines needles body =
  let (prose, comparisons) = unzip (go (filter (not . T.null) (map T.strip (T.lines body))))
  in (T.unlines prose, T.unlines comparisons)
  where
    fields = [key : suffix | key <- ["expected", "actual"], suffix <- pairSuffixes]
    labels = needles <> fields <> [["expected", "and", "actual"], ["expected", "vs", "actual"], ["expected", "actual"]]
    markdown line = "#" `T.isPrefixOf` line && " " `T.isPrefixOf` T.dropWhile (== '#') line
    title line
      | markdown line = tokenize (T.takeWhile (/= '(') line)
      | otherwise = tokenize line
    heading line = markdown line || title (T.takeWhile (/= ':') line) `elem` labels
    plain line = (line, line)
    go [] = []
    go (line:rest)
      | name `elem` labels, not inline =
          let (values, more) = section rest
          in answer name values <> go more
      | markdown line, not inline, next:more <- rest, placeholder (tokenize next) = go more
      | otherwise = plain line : go rest
      where
        name = title line
        inline = not (T.null (T.strip (T.drop 1 (snd (T.breakOn ":" line)))))

    -- Consume fenced content as one value. A line beginning with '#' in
    -- a diagnostic or a shell example is not a new issue-form section.
    section [] = ([], [])
    section linesHere@(line:rest)
      | Just marker <- fence line =
          let (code, remaining) = break (closes marker) rest
              (values, more) = section (drop 1 remaining)
          in (T.unwords code : values, more)
      | heading line = ([], linesHere)
      | otherwise = let (values, more) = section rest in (line : values, more)

    -- Keep sentence boundaries for ordinary evidence. Only explicitly
    -- paired form fields can span multiple sentences of answer text.
    answer _ [] = []
    answer name (first:others)
      | null tokens || placeholder tokens = map plain others
      | name `elem` fields = [(prose, prefix <> T.unwords (tokenize value))]
      | otherwise = [plain prose]
      where
        tokens = tokenize first
        prefix = T.unwords name <> ": "
        value = T.intercalate "\n" (first:others)
        prose = prefix <> value

    -- A fenced answer starts after the info string and ends at a
    -- matching fence of at least the opening width.
    fence line = do
      (c, _) <- T.uncons line
      let (marker, info) = T.span (== c) line
      if c `elem` ['`', '~'] && T.replicate 3 (T.singleton c) `T.isPrefixOf` marker && not (T.any (== c) info)
        then Just (c, marker)
        else Nothing
    closes (c, marker) line = marker `T.isPrefixOf` line && T.all (== c) line

finite, auxiliary :: [Text]
finite = ["is", "are", "was", "were", "has", "have", "had", "remains", "do", "does", "did"]
auxiliary = finite <> ["been", "yet", "still"]

-- Match a whole form marker, including short qualifications. A sentence
-- starting with the same words can describe a concrete failure.
placeholder :: [Text] -> Bool
placeholder wordsHere =
  any (\marker -> maybe False qualified (stripPrefix marker wordsHere))
    [["no", "response"], ["n", "a"], ["none"], ["not", "applicable"]]
  where
    qualified rest =
      case dropWhile (`elem` auxiliary) rest of
        action:more | action `elem` ("performed" : "completed" : reportingActions) -> qualifier more
        remaining -> qualifier remaining
    -- A report qualifier names the form or its scope. In contrast,
    -- "no response for the request" describes an operation.
    inapplicable = any (`isPrefixOf` wordsHere) [["n", "a"], ["not", "applicable"]]
    qualifier ["for", scope] = inapplicable || scope == "now"
    qualifier ["for", scope, noun] =
      inapplicable || (scope `elem` ["this", "that", "the", "my", "our"]
        && noun `elem` ["issue", "report", "field", "question", "section", "platform", "version", "environment"])
    qualifier rest = rest `elem`
      [ [], ["yet"], ["here"], ["at", "this", "time"], ["optional"], ["required"] ]

-- Reporting and verification verbs describe whether a result was obtained.
-- A failed application action such as "not saved" is itself an observation.
reportingActions :: [Text]
reportingActions =
  [ "available", "known", "recorded", "provided", "reported", "supplied", "specified"
  , "included", "documented", "given", "captured", "measured", "collected", "submitted"
  , "stated", "shared", "described", "applicable", "attached", "entered", "listed"
  , "tested", "verified", "checked", "observed", "confirmed", "evaluated", "validated"
  ]

pairSuffixes :: [[Text]]
pairSuffixes = [[], ["behavior"], ["behaviour"], ["result"], ["output"], ["outcome"]]

-- Count each decimal as one position in the comparison window. Only
-- the measurement scanner reads the number itself from the original body.
comparisonSentences :: Text -> [Text]
comparisonSentences = T.split (`elem` (".!?\n\r" :: String)) . T.pack . go . T.unpack
  where
    go (a:'.':b:rest) | isDigit a && isDigit b = a : go (b:rest)
    go ('.':b:rest) | isDigit b = ' ' : go (b:rest)
    go (c:rest) = c : go rest
    go [] = []

-- Adjacent, explicitly labelled report fields are a single comparison.
pairLabels :: [[Text]] -> [[Text]]
pairLabels (first@("expected":_):second@("actual":rest):more)
  | any (\suffix -> (suffix <> [":"]) `isPrefixOf` rest) pairSuffixes =
      (first <> second) : pairLabels more
pairLabels (sentence:rest) = sentence : pairLabels rest
pairLabels [] = []

-- Recognize direct denials and pending evidence in the same short clause.
-- This is deliberately a local deterministic heuristic, not a prose classifier:
-- an explicitly absent occurrence must not hide a separate, affirmative one.
affirmativePositions :: [[Text]] -> [[Text]] -> [Text] -> [Int]
affirmativePositions allNeedles needles = go 0 [] IntSet.empty
  where
    -- Walk every token so overlapping terms can provide distinct signals.
    -- A denied term can suppress its interior and the next coordinated term.
    -- Keep separators for list positions, but inspect the surrounding words
    -- for negation without counting commas against the lookaround window.
    go _ _ _ [] = []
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
            , let inheritedWidth = denialWidth (take width wordsHere)
            , nextPos <- [pos + 1 .. pos + inheritedWidth - 1] <> coordinatedStart end after
            ]
          previousNext = if word == "," then previous else word : take 1 previous
          pendingNext = IntSet.delete pos pending `IntSet.union` IntSet.fromList deniedStarts
          positive = any (\(term, _, denied) -> not denied && term `elem` needles) hits
      in [pos | positive] <> go (pos + 1) previousNext pendingNext rest

    -- A relative assertion has its own polarity. A determiner directly
    -- after the activity ("running that benchmark") stays in the noun phrase.
    denialWidth tokens
      | (prefix, "while":_:_:rest) <- break (== "while") tokens
      , (object, _:assertion) <- break (`elem` relatives) rest
      , not (any (`elem` ["no", "not", "never", "without"]) assertion) =
          length prefix + 3 + length object
      | otherwise = length tokens
    relatives = ["that", "which", "who", "whose", "where"]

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
          width = qualifier + temporalWidth (drop qualifier rest)
      pure (length term + width, drop width rest)

    -- Compute a span for this occurrence only. The main scan still visits
    -- every token, including other evidence inside a temporal activity.
    -- An inherited denial covers the span only when this item is denied.
    temporalWidth ("while":rest)
      | not activity && any namesEvidence (tails subject) = 0
      | null predicate = 1 + modifierLength True context
      | null outer && runtimeHeading = 1 + length context
      | activity && (not relative || lexicalRelative) = 1 + length subject
      | finiteCondition = 1 + length context - length outer
      | otherwise = 1 + length subject
      where
        (context, boundary) = break (`elem` stops) (take 16 rest)
        (subject, predicate) = break (`elem` finite) context
        namesEvidence suffix = any (`isPrefixOf` suffix) allNeedles
        activity = case dropWhile adverb subject of
          verb:_ -> "ing" `T.isSuffixOf` verb
          [] -> False
        adverb word = word == "not" || "ly" `T.isSuffixOf` word
        -- Preserve both finite predicates when the relative has a
        -- subject, including bare plurals ("that users have configured").
        -- A causal explanation following an already denied observation
        -- cannot supply an outer predicate ("not performed as ...").
        relativeTail = dropWhile (`notElem` relatives) (drop 2 subject)
        relative = not (null relativeTail)
        (description, outer) = break (`elem` finite) (drop 1 predicate)
        -- Use subject agreement across the two predicates. In
        -- "users were not using ... was recorded" the plural predicate
        -- cannot describe the singular benchmark. In "crashes has not
        -- completed as ..." the denial already applies to the benchmark.
        embeddedPlural = case (predicate, outer) of
          (first:_, second:_) -> first `elem` ["are", "were", "have", "has", "had", "do", "does", "did"]
            && second `elem` ["is", "was", "has", "does", "remains"]
            && not (null subject && first `elem` ["are", "were"])
          ([], _) -> False
          (_:_, []) -> False
        explanation = "as" `elem` description && negativeStatus predicate && not embeddedPlural
        lexicalRelative = (null outer || explanation) && case relativeTail of
          pronoun:wordsAfter -> pronoun `elem` ["that", "which", "who"]
            && case dropWhile adverb wordsAfter of
                 [] -> False
                 word:_ -> not (subjectStart word)
          [] -> False
        finiteCondition = relative || explicitSubject || not (null outer)
        subjectStart word = word `elem` (determiners <> ["we", "i", "you", "it", "they", "he", "she"])
        explicitSubject = case subject of
          word:_ -> subjectStart word
          [] -> False
        -- A neutral condition can introduce an explicit status after a
        -- colon. Preserve a denial before the colon unless the predicate
        -- describes a service outage in a diagnostic heading.
        runtimeHeading =
          let status = dropWhile (`elem` auxiliary) predicate
              outage = any (`isPrefixOf` status)
                [["unavailable"], ["offline"], ["down"], ["not", "responding"], ["not", "running"]]
          in [":"] `isPrefixOf` boundary && (not (negativeStatus predicate) || outage)
        stops = [",", ":", "while", "because", "since", "so", "if", "when", "until"] <> conjunctions
    temporalWidth [] = 0
    temporalWidth (_:_) = 0

    prepositions =
      [ "from", "of", "for", "on", "in", "at", "by", "with", "about"
      , "during", "after", "before", "under", "to", "against", "regarding"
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
      word `notElem` ("," : ":" : "while" : conjunctions <> auxiliary)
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
    negativeAfter [key] rest | key `elem` ["expected", "actual"] =
      -- A following field cannot supply the missing value. An observed
      -- absence ("no callback") is a value, unlike missing report data.
      let value = takeWhile (`notElem` [";", "expected", "actual"]) $
                    take 24 (fromMaybe rest (stripPrefix [":"] rest))
          -- A heading may repeat the field noun after a colon. Limit
          -- this check to reporting nouns so a failed callback remains
          -- an observation even when its predicate is negative.
          reportNouns = ["data", "evidence", "details", "information", "result", "results",
                         "comparison", "report", "value", "output", "outcome", "behavior", "behaviour"]
          predicate = case dropWhile (`elem` determiners) value of
            noun:restValue | noun `elem` reportNouns -> restValue
            [] -> value
            _:_ -> value
          -- For a reported outcome, a negated action is still an
          -- observation. Missing evidence concerns reporting itself.
          -- Passive voice can name the application performing the
          -- action. A reporter who did not verify a result is different.
          actorBoundary word = word `elem` (prepositions <> conjunctions <>
            ["when", "while", "if", "unless", "because", "since", "until", "once", "as", "so", "then"])
          applicationActor ("by":agent) =
            -- The head noun distinguishes "the backend team" from
            -- "the backend" and "the API server on startup".
            case dropWhile (T.isSuffixOf "ly") (reverse (takeWhile (not . actorBoundary) agent)) of
              [] -> False
              actor:_ -> actor `elem`
                ["server", "client", "application", "app", "service", "browser", "backend",
                 "frontend", "api", "system", "validator", "parser", "compiler", "worker"]
          applicationActor [] = False
          applicationActor (_:_) = False
          denied = case dropWhile (`elem` auxiliary) predicate of
            neg:actions | neg `elem` ["not", "never"] ->
              case dropWhile (`elem` (auxiliary <> ["currently", "actually", "ever"])) actions of
                [] -> True
                action:agent -> action `elem` reportingActions && not (applicationActor agent)
            "no":"longer":_ -> negativeStatus predicate
            "no":noun:_ -> noun `elem` ["data", "evidence", "details", "information", "result", "results",
                                      "comparison", "report", "value"]
            _:_ -> negativeStatus predicate
            [] -> null value
      in placeholder value || all (`elem` [":", "vs", "versus", "and", "or"]) value || denied
    negativeAfter _ (":":value@("no":"response":source:_))
      | source `elem` ["from", "after", "when", "on", "to", "for"] = placeholder value
    negativeAfter _ (":":rest) = placeholder rest || negativeStatus rest
    negativeAfter _ rest = negativeStatus rest

    -- In contrast, "missing data validation" names a concrete component.
    describesEvidenceStatus [] = True
    describesEvidenceStatus (word:_) =
      word `elem` (auxiliary <> ["about", "on", "regarding", "so", "available", "provided", "known", "found"])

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

-- Both fields must survive the same denial checks as other evidence.
-- Merge the two ordered position lists without rescanning the sentence.
hasExpectedActual :: [[Text]] -> [Text] -> Bool
hasExpectedActual needles sentence = nearby (positions "expected") (positions "actual")
  where
    fields (key:label:rest)
      | key `elem` ["expected", "actual"], [label] `elem` pairSuffixes = key : fields rest
    fields (word:rest) = word : fields rest
    fields [] = []
    allTerms = ["expected"] : ["actual"] : needles
    normalized = fields sentence
    positions key = affirmativePositions allTerms [[key]] normalized
    nearby [] _ = False
    nearby _ [] = False
    nearby starts@(start:more) ends@(end:later)
      | end <= start = nearby starts later
      | end - start > 24 = nearby more ends
      | otherwise = True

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
