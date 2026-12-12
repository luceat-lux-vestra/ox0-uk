"""Independent offline fixtures for public collection and ranking."""
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import curation_core as core
import github_source as gh
import curation_rank as ranking
import focus_curation as fc
import portfolio_source as portfolio
import repository_source as repositories


NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)


def fixture_policy():
    p = core.policy_load()
    p["owner"] = "example"
    # Synthetic cases deliberately do not depend on shipped editorial rules.
    p["classification"] = {
        "noise_title": r"^(?:ci|build|chore|governance)(?:\([^)]*\))?:|\((?:ci|deps|governance|qodana|codeql|workflow|security|release)[^)]*\):",
        "proof_title": r"\b(?:test|proof|verify|validation|validate|benchmark|probe|reproduc|correctness|recovery|conformance|contract|fixture)",
        "proof_noise_title": r"\b(?:warm|cache|shard|consolidat|deduplicat|share|reuse|bootstrap|setup|cadence|runner|retention|indexing)",
        "product_path": r"(?:^|/)(?:src/(?!test(?:s|Fixtures)?/|integrationTest/)|(?:app|apps|Sources|sources|lib|engine|runtime|extension|extensions|protocol)/)",
        "proof_path": r"(?:^|/)(?:tests?|integrationTest|testFixtures|e2e|benchmarks?|proof|fixtures)(?:/|$)|(?:^|/)(?:test_[^/]+|[^/]+_test)\.py$",
        "excluded_path": r"^(?:\.github/|docs/|scripts/|tools/|AGENTS\.md$|README(?:\.|$))|(?:^|/)(?:build|target|node_modules)(?:/|$)|(?:^|/)(?:Cargo\.lock|package-lock\.json|pnpm-lock\.yaml|gradle\.lockfile|build\.gradle(?:\.kts)?|Cargo\.toml|package\.json)$",
        "support_path": r"(?:^|/)(?:workloads?|benchmarks?|scenarios?|tests?|proof)(?:/|$)",
    }
    p["projects"] = [
        {"id": 101, "name": "alpha", "family": 101, "role": "product", "focus": True},
        {"id": 102, "name": "beta", "family": 102, "role": "product", "focus": True},
        {"id": 103, "name": "gamma", "family": 103, "role": "product", "focus": True},
        {"id": 104, "name": "alpha-proof", "family": 101, "role": "support", "focus": True},
        {"id": 105, "name": "paused", "family": 105, "role": "product", "focus": False},
    ]
    return p


def event(repo=101, number=1, days=0, kind="merged", family=None):
    name = {101: "alpha", 102: "beta", 103: "gamma", 104: "alpha-proof", 105: "paused"}[repo]
    source = "release" if kind == "release" else "pr"
    route = "releases/tag/v1" if source == "release" else "pull/" + str(number)
    return fc.Activity(repo, family or (101 if repo == 104 else repo), source, number,
                       kind, (NOW - timedelta(days=days)).isoformat(),
                       "https://github.com/example/" + name + "/" + route)


class Scripted(gh.GitHub):
    def __init__(self, responses):
        p = fixture_policy()
        p["collection"]["page_size"] = 2
        p["collection"]["max_pages"] = 2
        p["collection"]["max_search_results"] = 1000
        super().__init__(p)
        self.responses = list(responses)
        self.calls = []

    def get(self, path, **query):
        self.calls.append((path, query))
        if not self.responses:
            raise AssertionError("unexpected request")
        return self.responses.pop(0)


def search_page(count, *ids, incomplete=False):
    return {"total_count": count, "incomplete_results": incomplete,
            "items": [{"id": identity} for identity in ids]}


class PaginationTest(unittest.TestCase):
    def test_search_all_pages(self):
        api = Scripted([search_page(3, 1, 2), search_page(3, 3)])
        self.assertEqual([x["id"] for x in api.search("repo:example/alpha")], [1, 2, 3])
        self.assertEqual([q["page"] for _, q in api.calls], [1, 2])

    def test_complete_empty_search(self):
        self.assertEqual(Scripted([search_page(0)]).search("q"), [])

    def test_incomplete_search_fails(self):
        with self.assertRaisesRegex(core.CollectionError, "incomplete search"):
            Scripted([search_page(2, 1, incomplete=True)]).search("q")

    def test_search_cap_fails(self):
        with self.assertRaisesRegex(core.CollectionError, "supported bounds"):
            Scripted([search_page(1001, 1, 2)]).search("q")

    def test_missing_search_page_fails(self):
        with self.assertRaisesRegex(core.CollectionError, "incomplete search page"):
            Scripted([search_page(3, 1, 2), search_page(3)]).search("q")

    def test_duplicate_search_result_fails(self):
        with self.assertRaisesRegex(core.CollectionError, "duplicate search result"):
            Scripted([search_page(3, 1, 2), search_page(3, 2)]).search("q")

    def test_changing_total_fails(self):
        with self.assertRaisesRegex(core.CollectionError, "search total changed"):
            Scripted([search_page(3, 1, 2), search_page(4, 3, 4)]).search("q")

    def test_search_rejects_malformed_members(self):
        for value in (None, [], "entry", 1, True):
            with self.subTest(value=value), self.assertRaisesRegex(core.CollectionError, "invalid search page"):
                Scripted([{"total_count": 1, "incomplete_results": False,
                           "items": [value]}]).search("q")

    def test_complete_file_pages(self):
        rows = [{"id": 1}, {"id": 2}, {"id": 3}]
        api = Scripted([rows[:2], rows[2:]])
        self.assertEqual(api.pages("/files", expected=3), rows)

    def test_malformed_list_entry_fails_at_transport_boundary(self):
        for value in (None, [], 1, "entry"):
            with self.subTest(value=value), self.assertRaisesRegex(core.CollectionError, "invalid list page"):
                Scripted([[value]]).pages("/files")

    def test_incomplete_file_pages_fail(self):
        with self.assertRaisesRegex(core.CollectionError, "incomplete list"):
            Scripted([[{"id": 1}]]).pages("/files", expected=2)

    def test_unknown_list_end_fails_closed_at_cap(self):
        with self.assertRaisesRegex(core.CollectionError, "pagination cap"):
            Scripted([[{"id": 1}, {"id": 2}], [{"id": 3}, {"id": 4}]]).pages("/releases")


class PolicyTest(unittest.TestCase):
    def test_actual_policy_valid(self):
        self.assertEqual(core.policy_load()["schema"], 1)

    def test_current_catalogue_admits_only_product_activity(self):
        # Re-admission of supporting evidence requires a deliberate policy review.
        p = core.policy_load()
        self.assertTrue(all(row["role"] == "product" for row in p["projects"] if row["focus"]))

    def test_previous_cli_requires_exact_integer_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path(tmp) / "previous.json"
            argv = ["focus_curation.py", "--previous", str(previous)]
            p = fixture_policy()
            for version in (True, 1.0, "1", None):
                previous.write_text(json.dumps({"schema": version, "selection": {}}), encoding="utf-8")
                with self.subTest(version=version), patch("sys.argv", argv), \
                     patch.object(fc, "policy_load", return_value=p), \
                     patch.object(fc, "collect") as collect, \
                     self.assertRaisesRegex(SystemExit, "prior snapshot schema mismatch"):
                    fc.main()
                collect.assert_not_called()
            for prior in ({"schema": 1, "selection": {}}, {"schema": 1, "selection": None},
                          {}, None, {"selected": None}):
                previous.write_text(json.dumps(prior), encoding="utf-8")
                with self.subTest(prior=prior), patch("sys.argv", argv), \
                     patch.object(fc, "policy_load", return_value=p), \
                     patch.object(fc, "collect") as collect, \
                     self.assertRaisesRegex(SystemExit, "invalid prior selection"):
                    fc.main()
                collect.assert_not_called()
            for prior in ({"schema": 1, "selection": {"selected": []}}, {"selected": []}):
                previous.write_text(json.dumps(prior), encoding="utf-8")
                with patch("sys.argv", argv), patch.object(fc, "policy_load", return_value=p), \
                     patch.object(fc, "collect", side_effect=core.CollectionError("collection reached")), \
                     self.assertRaisesRegex(SystemExit, "collection reached"):
                    fc.main()

    def test_previous_cli_bounds_input_before_collection(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path(tmp) / "previous.json"
            argv = ["focus_curation.py", "--previous", str(previous)]
            p = fixture_policy()
            p["collection"]["max_response_bytes"] = 128
            previous.write_bytes(b" " * 129)
            with patch("sys.argv", argv), patch.object(fc, "policy_load", return_value=p), \
                 patch.object(fc, "collect") as collect, \
                 self.assertRaisesRegex(SystemExit, "previous selection size exceeded"):
                fc.main()
            collect.assert_not_called()

    def test_duplicate_identity_rejected(self):
        p = fixture_policy()
        p["projects"].append(deepcopy(p["projects"][0]))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            path.write_text(json.dumps(p), encoding="utf-8")
            with self.assertRaisesRegex(core.CollectionError, "duplicate project"):
                core.policy_load(path)

    def test_product_path(self):
        p = fixture_policy()
        self.assertEqual(fc.classify("feat(core): improve runtime",
                                    ["crates/core/src/lib.rs"], p, "product"), "merged")
        self.assertEqual(fc.classify("fix(parser): correct query",
                                    ["core/src/main/kotlin/Parser.kt"], p, "product"), "merged")

    def test_noise_and_unknown(self):
        p = fixture_policy()
        for title, paths in [
            ("fix(ci): warm cache", ["src/main/kotlin/Runtime.kt"]),
            ("feat: new documentation", ["docs/architecture.md", "README.md"]),
            ("fix: update dependencies", ["Cargo.lock", "Cargo.toml"]),
            ("fix: unclear work", ["misc/data.txt"]),
            ("test(e2e): consolidate host sessions", ["src/integrationTest/kotlin/Test.kt"]),
        ]:
            with self.subTest(title=title):
                self.assertIsNone(fc.classify(title, paths, p, "product"))

    def test_product_proof_and_support(self):
        p = fixture_policy()
        self.assertEqual(fc.classify("test(materialization): probe SQL correctness",
                                    ["src/test/kotlin/MaterializerTest.kt"], p, "product"), "proof")
        self.assertEqual(fc.classify("fix(benchmark): verify measured recovery",
                                    ["postgres/benchmark/four_way.py"], p, "support"), "proof")
        self.assertIsNone(fc.classify("feat: add unrelated feature",
                                     ["src/main.rs"], p, "support"))


class CollectorFixture:
    """Separate issue and PR IDs match GitHub's real REST contract."""
    def __init__(self, policy):
        self.policy = policy
        self.calls = []
        self.meta_count = 0
        self.private = False
        self.revoke = False
        self.archived = False
        self.wrong_pr = False
        self.draft = False
        self.open_only = False
        self.empty = False
        self.failure = False

    def get(self, path, **query):
        self.calls.append(path)
        if path == "/repos/example/alpha":
            if query:
                raise AssertionError("metadata must use the scoped collector transport")
            self.meta_count += 1
            private = self.private or (self.revoke and self.meta_count > 1)
            return {"id": 101, "full_name": "example/alpha",
                    "private": private, "visibility": "private" if private else "public",
                    "archived": self.archived, "fork": False, "default_branch": "main"}
        if path == "/repos/example/alpha/pulls/7":
            return {"id": 999, "number": 7, "user": {"login": "bot" if self.wrong_pr else "example"},
                    "base": {"repo": {"id": 101}, "ref": "main"},
                    "state": "open" if self.open_only else "closed",
                    "draft": self.draft, "merged": not self.open_only,
                    "created_at": NOW.isoformat(),
                    "merged_at": None if self.open_only else NOW.isoformat(),
                    "title": "feat: public product improvement",
                    "body": "RAW BODY MUST NOT BE PERSISTED",
                    "changed_files": 1}
        raise AssertionError(path)

    def search(self, query):
        self.calls.append(query)
        if self.failure:
            raise core.CollectionError("incomplete search response")
        if self.empty or (("is:open" in query) != self.open_only):
            return []
        return [{"id": 123, "number": 7, "repository_url": gh.API + "/repos/example/alpha",
                 "pull_request": {"url": gh.API + "/repos/example/alpha/pulls/7"}}]

    def pages(self, path, *, expected=None):
        self.calls.append(path)
        if path.endswith("/files"):
            if expected != 1:
                raise AssertionError("wrong expected file count")
            return [{"filename": "src/runtime.rs", "patch": "RAW PATCH"}]
        if path.endswith("/releases"):
            return [] if self.empty or self.open_only else [
                {"id": 22, "draft": False, "prerelease": False,
                 "published_at": NOW.isoformat(), "tag_name": "v1"},
                {"id": 23, "draft": True, "prerelease": False,
                 "published_at": None, "tag_name": "draft"},
            ]
        raise AssertionError(path)


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.p = fixture_policy()
        self.p["projects"] = [self.p["projects"][0], self.p["projects"][-1]]
        self.api = CollectorFixture(self.p)

    def test_public_collection_and_safe_projection(self):
        eligible, events, coverage = fc.collect(self.api, self.p, NOW)
        self.assertEqual(eligible, {101})
        self.assertEqual({e.kind for e in events}, {"merged", "release"})
        self.assertEqual(coverage["101"]["classified"], 1)
        self.assertEqual(coverage["101"]["releases"], 1)
        self.assertEqual(self.api.meta_count, 2)
        self.assertNotIn("paused", str(self.api.calls))
        snapshot = json.dumps([asdict(e) for e in events])
        self.assertNotIn("RAW BODY", snapshot)
        self.assertNotIn("RAW PATCH", snapshot)
        self.assertNotIn("feat:", snapshot)

    def test_release_observation_shared_by_real_focus_and_featured_collectors(self):
        row = self.p["projects"][0]
        row.update(featured=True, display_name="Alpha", description="Synthetic product.")
        self.p["projects"][1]["featured"] = False
        self.p["advanced"]["portfolio"].update(slots=1, min_score=6,
                                               weights={"documented": 2, "stable_release": 4, "adoption": 1})
        original = self.api.get
        def get(path, **query):
            if path.endswith("/readme"):
                self.api.calls.append(path)
                return {"size": 1}
            return original(path, **query)
        self.api.get = get
        evidence = repositories.ReleaseEvidence(self.api)
        _, events, _ = fc.collect(self.api, self.p, NOW, evidence)
        selected = portfolio.collect_featured(self.api, self.p, NOW, releases=evidence)
        self.assertEqual([r["id"] for r in selected], [101])
        self.assertTrue(any(e.kind == "release" for e in events))
        self.assertEqual(self.api.calls.count("/repos/example/alpha/releases"), 1)
        self.assertEqual(self.api.meta_count, 5)
        self.api.private = True
        with self.assertRaises(core.VisibilityError):
            portfolio.collect_featured(self.api, self.p, NOW, releases=evidence)
        self.assertEqual(self.api.calls.count("/repos/example/alpha/releases"), 1)
        self.api.private = False
        portfolio.collect_featured(self.api, self.p, NOW)
        self.assertEqual(self.api.calls.count("/repos/example/alpha/releases"), 2)

    def test_release_observation_does_not_cache_failed_or_partial_reads(self):
        evidence = repositories.ReleaseEvidence(self.api)
        original = self.api.pages
        valid = {"id": 22, "draft": False, "prerelease": False,
                 "published_at": NOW.isoformat(), "tag_name": "v1"}
        with patch.object(self.api, "pages", side_effect=[[valid, valid], [valid]]) as pages:
            with self.assertRaisesRegex(core.CollectionError, "duplicate release"):
                evidence.get(101, "example/alpha")
            rows = evidence.get(101, "example/alpha")
            self.assertEqual(rows[0].identity, 22)
            self.assertIs(evidence.get(101, "example/alpha"), rows)
            self.assertEqual(pages.call_count, 2)
        self.api.pages = original
        evidence.clear()
        self.assertEqual(evidence.get(101, "example/alpha")[0].identity, 22)
        self.assertEqual(self.api.calls.count("/repos/example/alpha/releases"), 1)

    def test_private_repo_rejected_before_activity_requests(self):
        self.api.private = True
        with self.assertRaises(core.VisibilityError):
            fc.collect(self.api, self.p, NOW)
        self.assertEqual(self.api.calls, ["/repos/example/alpha"])

    def test_visibility_revocation_discards_collection(self):
        self.api.revoke = True
        with self.assertRaises(core.VisibilityError):
            fc.collect(self.api, self.p, NOW)

    def test_archived_excluded(self):
        self.api.archived = True
        eligible, events, coverage = fc.collect(self.api, self.p, NOW)
        self.assertEqual((eligible, events), (set(), []))
        self.assertEqual(coverage, {"101": {"eligible": False, "default_branch": "main"}})
        self.assertEqual(self.api.meta_count, 2)

    def test_wrong_pr_author_rejected(self):
        self.api.wrong_pr = True
        with self.assertRaisesRegex(core.CollectionError, "PR identity mismatch"):
            fc.collect(self.api, self.p, NOW)

    def test_open_pr_and_draft_exclusion(self):
        self.api.open_only = True
        _, events, _ = fc.collect(self.api, self.p, NOW)
        self.assertEqual([e.kind for e in events], ["open"])
        self.api.draft = True
        _, events, _ = fc.collect(self.api, self.p, NOW)
        self.assertEqual(events, [])

    def test_genuine_empty_distinct_from_failure(self):
        self.api.empty = True
        self.assertEqual(fc.collect(self.api, self.p, NOW)[1], [])
        self.api.failure = True
        with self.assertRaises(core.CollectionError):
            fc.collect(self.api, self.p, NOW)


class RankingTest(unittest.TestCase):
    def setUp(self):
        self.p = fixture_policy()
        self.p["focus"].update(slots=2, lookback_days=30, half_life_days=10,
                               recent_days=14, minimum_completed=1, daily_cap=12,
                               active_day_weight=0.3, open_limit=2,
                               weights={"merged": 5, "proof": 3, "release": 8, "open": 1},
                               switch_margin=0.15, confirm_days=2)
        self.eligible = {101, 102, 103}

    def rank(self, events):
        return ranking.focus_rank(self.p, self.eligible, events, NOW)

    def test_independent_score_oracle_and_decay(self):
        current = self.rank([event()])[0]["score"]
        older = self.rank([event(days=10)])[0]["score"]
        self.assertAlmostEqual(current, math.log(6) + 0.3)
        self.assertAlmostEqual(older, (math.log(6) + 0.3) / 2)

    def test_daily_cap_and_sustained_activity(self):
        burst = self.rank([event(number=i) for i in range(1, 51)])[0]["score"]
        capped = math.log(13) + 0.3
        self.assertAlmostEqual(burst, capped)
        sustained = self.rank([event(number=i + 1, days=i) for i in range(3)])[0]["score"]
        self.assertGreater(sustained, burst)

    def test_group_support_without_independent_card(self):
        result = self.rank([event(104, kind="proof"), event(101, number=2)])
        self.assertEqual([row["family"] for row in result], [101])
        self.assertAlmostEqual(result[0]["score"], math.log(9) + 0.3)
        self.assertEqual(result[0]["completed"], 2)

    def test_open_only_cannot_qualify_and_cap(self):
        opens = [event(number=i + 2, kind="open") for i in range(9)]
        self.assertEqual(self.rank(opens), [])
        result = self.rank([event()] + opens)[0]
        self.assertEqual(len(result["evidence"]), 3)
        self.assertAlmostEqual(result["score"], math.log(8) + 0.3)

    def test_duplicates_deduplicated_conflicts_rejected(self):
        a = event()
        self.assertEqual(self.rank([a, a]), self.rank([a]))
        with self.assertRaisesRegex(core.CollectionError, "conflicting activity"):
            self.rank([a, event(kind="open")])

    def test_old_and_future_not_eligible(self):
        self.assertEqual(self.rank([event(days=15), event(number=2, days=-1)]), [])

    def test_invalid_eligible_family_rejected(self):
        with self.assertRaisesRegex(core.CollectionError, "invalid eligible family"):
            ranking.focus_rank(self.p, {105}, [], NOW)

    def test_ineligible_project_never_ranked(self):
        with self.assertRaisesRegex(core.CollectionError, "invalid activity evidence"):
            self.rank([event(105)])

    def test_ties_and_input_order(self):
        a, b = event(102), event(101)
        self.assertEqual(self.rank([a, b]), self.rank([b, a]))
        self.assertEqual([row["family"] for row in self.rank([a, b])], [101, 102])

    def test_hysteresis_and_same_day_retry(self):
        ranked = [{"family": 103, "score": 9}, {"family": 101, "score": 8},
                  {"family": 102, "score": 5}]
        previous = {"selected": [101, 102], "challenge": None, "date": "2026-12-09"}
        first = ranking.focus_select(self.p, ranked, NOW, previous)
        self.assertEqual(first["selected"], [101, 102])
        self.assertEqual(first["challenge"]["count"], 1)
        self.assertEqual(ranking.focus_select(self.p, ranked, NOW, first), first)
        later = ranking.focus_select(self.p, ranked, NOW + timedelta(days=1), first)
        self.assertEqual(later["selected"], [103, 101])
        self.assertIsNone(later["challenge"])

    def test_challenge_requires_full_prior_selection_and_resets_on_vacancy(self):
        self.p["focus"].update(slots=2, switch_margin=0.15, confirm_days=2)
        ranked = [{"family": 102, "score": 10}, {"family": 103, "score": 9},
                  {"family": 101, "score": 2}]
        prior = {"selected": [101], "challenge": {"challenger": 103, "incumbent": 101, "count": 1},
                 "date": "2026-12-09"}
        with self.assertRaisesRegex(core.CollectionError, "invalid challenge state"):
            ranking.focus_select(self.p, ranked, NOW, prior)
        prior["selected"].append(105)
        result = ranking.focus_select(self.p, ranked, NOW, prior)
        self.assertEqual(result["selected"], [102, 101])
        self.assertEqual(result["challenge"], prior["challenge"])

    def test_ineligible_incumbent_replaced_immediately(self):
        ranked = [{"family": 103, "score": 2}, {"family": 102, "score": 1}]
        old = {"selected": [101, 102], "challenge": None, "date": "2026-12-09"}
        self.assertEqual(ranking.focus_select(self.p, ranked, NOW, old)["selected"], [103, 102])

    def test_margin_prevents_churn(self):
        ranked = [{"family": 101, "score": 9}, {"family": 103, "score": 5.5},
                  {"family": 102, "score": 5}]
        old = {"selected": [101, 102], "challenge": None, "date": "2026-12-09"}
        result = ranking.focus_select(self.p, ranked, NOW, old)
        self.assertEqual(result["selected"], [101, 102])
        self.assertIsNone(result["challenge"])


if __name__ == "__main__":
    unittest.main()
