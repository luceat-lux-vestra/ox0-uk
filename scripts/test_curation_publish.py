"""Independent publication-decision fixtures; never contact the live site."""
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import contribution_source as contributions
import portfolio_source as portfolio
import publication_source as publications
import repository_source as repositories
import curation_preview as cp
import curation_publish as pub
import curation_core as core
import focus_curation as fc
from test_curation_preview import fixture, NOW, snapshot_test_policy
import validate_site as vs


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.p = snapshot_test_policy()
        self.s = fixture(self.p)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.target = self.root / "output"
        self.state = self.root / "state" / "state.json"

    def build(self, p, api, client, now, target, previous, *, isolate=False, before_commit=None):
        with patch.object(cp, "collect", return_value=(self.s, {})):
            return self.real_build(p, api, client, now, target, previous, isolate=isolate,
                                   before_commit=before_commit)

    def fresh(self, matches):
        self.real_build = cp.build
        with patch.object(cp, "build", side_effect=self.build), \
             patch.object(pub, "live_matches", return_value=matches):
            return pub.refresh(self.p, None, None, NOW, self.target, self.state)

    def test_fresh_changed_and_cache_state(self):
        result = self.fresh(False)
        self.assertEqual(result["mode"], "fresh")
        self.assertTrue(result["deploy"])
        self.assertTrue(result["fresh"])
        self.assertEqual(set(result["files"]), set(vs.PUBLIC))
        state = pub.load_state(self.p, self.state, NOW)
        self.assertEqual(state["snapshot"], self.s)
        self.assertEqual(state["files"], result["files"])

    def test_rendered_html_bytes_match_retention_hash_on_every_platform(self):
        self.fresh(False)
        html = cp.render(self.p, self.s, NOW, cp.TEMPLATE.read_text(encoding="utf-8"))
        self.assertEqual((self.target / "public" / "index.html").read_bytes(), html.encode("utf-8"))
        shell = self.root / "shell"
        pub.safe_shell(self.p, NOW, shell)
        self.assertNotIn(b"\r\n", (shell / "index.html").read_bytes())

    def test_public_file_cap_blocks_fresh_and_safe_shell_before_commit(self):
        self.p["publication"]["max_live_file_bytes"] = 1
        self.s = fixture(self.p)
        with self.assertRaisesRegex(cp.PreviewCommitError, "live verification size cap"):
            self.fresh(False)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())
        with patch.object(cp, "build", side_effect=core.CollectionError("source")), \
             patch.object(pub, "live_matches") as live, \
             self.assertRaisesRegex(cp.PreviewCommitError, "live verification size cap"):
            pub.refresh(self.p, None, None, NOW, self.target, self.state)
        live.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())
        public = self.root / "size-boundary"
        pub.safe_shell(self.p, NOW, public)
        self.p["publication"]["max_live_file_bytes"] = max(path.stat().st_size for path in public.iterdir())
        cp.require_live_readable(self.p, public)

    def test_fresh_unchanged_skips_deploy(self):
        result = self.fresh(True)
        self.assertFalse(result["deploy"])
        self.assertTrue(result["fresh"])
        self.assertTrue(self.state.is_file())

    def test_failed_first_refresh_publishes_safe_shell(self):
        with patch.object(cp, "build", side_effect=core.CollectionError("source")), \
             patch.object(pub, "live_matches", return_value=False):
            result = pub.refresh(self.p, None, None, NOW, self.target, self.state)
        self.assertEqual(result["mode"], "safe_shell")
        self.assertTrue(result["deploy"])
        self.assertFalse(result["fresh"])
        self.assertFalse(self.state.exists())
        html = (self.target / "public" / "index.html").read_text(encoding="utf-8")
        self.assertEqual(html.count("Automatic updates are temporarily unavailable."), 4)
        self.assertNotIn("upstream/project", html)
        self.assertEqual(set(result["files"]), set(vs.PUBLIC))

    def test_transient_failure_retains_only_verified_live_bytes(self):
        first = self.fresh(False)
        target = self.root / "second"
        old = self.state.read_bytes()
        with patch.object(cp, "build", side_effect=core.CollectionError("temporary")), \
             patch.object(pub, "revalidate_prior", return_value=True) as check:
            result = pub.refresh(self.p, None, None, NOW, target, self.state)
        check.assert_called_once()
        self.assertEqual(result, {"mode": "retained", "deploy": False, "fresh": False,
                                  "files": first["files"]})
        self.assertFalse(target.exists())
        self.assertEqual(self.state.read_bytes(), old)

    def test_destination_conflict_never_falls_back_or_advances_state(self):
        for source_failure in (False, True):
            with self.subTest(source_failure=source_failure):
                target = self.root / ("collision-" + str(source_failure))
                real_commit = cp.commit_directory

                def collide(source, destination):
                    destination.mkdir()
                    return real_commit(source, destination)

                with patch.object(cp, "collect", return_value=(self.s, {})), \
                     patch.object(cp, "commit_directory", side_effect=collide), \
                     patch.object(pub, "live_matches") as live:
                    if source_failure:
                        with patch.object(cp, "build", side_effect=core.CollectionError("temporary")), \
                             self.assertRaises(cp.PreviewCommitError):
                            pub.refresh(self.p, None, None, NOW, target, self.state)
                    else:
                        with patch.object(pub, "safe_shell") as shell, self.assertRaises(cp.PreviewCommitError):
                            pub.refresh(self.p, None, None, NOW, target, self.state)
                        shell.assert_not_called()
                    live.assert_not_called()
                self.assertEqual(list(target.iterdir()), [])
                self.assertEqual(list(self.root.glob(".curation-*")), [])
                self.assertFalse(self.state.exists())

    def test_invalid_state_destinations_fail_before_collection(self):
        directory = self.root / "directory"
        directory.mkdir()
        for state in (self.target, self.target / "public" / "index.html", directory):
            with self.subTest(state=state), patch.object(cp, "collect") as collect, \
                 self.assertRaises(cp.PreviewCommitError):
                pub.refresh(self.p, None, None, NOW, self.target, state)
            collect.assert_not_called()
            self.assertFalse(self.target.exists())
        self.assertTrue(self.fresh(False)["fresh"])

    def test_successful_state_replace_does_not_unlink_reused_path(self):
        original = pub.os.replace
        reused = []

        def replace(source, destination):
            original(source, destination)
            if destination == self.state:
                Path(source).write_text("untouched", encoding="utf-8")
                reused.append(Path(source))

        with patch.object(pub.os, "replace", side_effect=replace):
            self.assertTrue(self.fresh(False)["fresh"])
        self.assertEqual(len(reused), 1)
        self.assertEqual(reused[0].read_text(encoding="utf-8"), "untouched")

    def test_state_preparation_failure_keeps_output_retryable(self):
        blocked = self.root / "blocked"
        blocked.write_text("unchanged")
        with patch.object(cp, "collect", return_value=(self.s, {})), \
             patch.object(pub, "recover_after_collection_failure") as recover, \
             self.assertRaises(cp.PreviewCommitError):
            pub.refresh(self.p, None, None, NOW, self.target, blocked / "child" / "state.json")
        recover.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertEqual(blocked.read_text(), "unchanged")
        with patch.object(pub, "prepare_observation", side_effect=OSError("disk full")), \
             self.assertRaises(cp.PreviewCommitError):
            self.fresh(False)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.fresh(False)["fresh"])

    def test_late_destination_permission_error_never_recovers_as_source_outage(self):
        original = Path.exists

        def exists(path):
            if path == self.target and collect.called:
                raise PermissionError("late output access failure")
            return original(path)

        with patch.object(Path, "exists", exists), \
             patch.object(cp, "collect", return_value=(self.s, {})) as collect, \
             patch.object(pub, "recover_after_collection_failure") as recover, \
             self.assertRaisesRegex(cp.PreviewCommitError, "local destination check failed"):
            pub.refresh(self.p, None, None, NOW, self.target, self.state)
        collect.assert_called_once()
        recover.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())

    def test_local_staging_failure_never_publishes_safe_shell(self):
        with patch.object(cp, "collect", return_value=(self.s, {})), \
             patch.object(cp.tempfile, "mkdtemp", side_effect=OSError("disk unavailable")), \
             patch.object(pub, "safe_shell") as shell, patch.object(pub, "live_matches") as live, \
             self.assertRaises(cp.PreviewCommitError):
            pub.refresh(self.p, None, None, NOW, self.target, self.state)
        shell.assert_not_called()
        live.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())

    def test_local_artifact_validation_never_enters_source_fallback(self):
        for error in (SystemExit("invalid sitemap"), ValueError("malformed XML")):
            with self.subTest(error=type(error)), \
                 patch.object(cp, "collect", return_value=(self.s, {})), \
                 patch.object(vs, "validate", side_effect=error), \
                 patch.object(pub, "safe_shell") as shell, \
                 patch.object(pub, "live_matches") as live, \
                 self.assertRaisesRegex(cp.PreviewCommitError, "local staged artifact validation"):
                pub.refresh(self.p, None, None, NOW, self.target, self.state)
            shell.assert_not_called()
            live.assert_not_called()
            self.assertFalse(self.target.exists())
            self.assertFalse(self.state.exists())

    def test_local_manifest_preparation_failure_never_enters_source_fallback(self):
        self.fresh(False)
        target = self.root / "second"
        old = self.state.read_bytes()
        with patch.object(cp, "collect", return_value=(self.s, {})), \
             patch.object(pub, "manifest", side_effect=core.CollectionError("invalid local artifact")), \
             patch.object(pub, "revalidate_prior") as retain, \
             patch.object(pub, "safe_shell") as shell, \
             patch.object(pub, "live_matches") as live, \
             self.assertRaisesRegex(cp.PreviewCommitError, "local publication preparation failed"):
            pub.refresh(self.p, None, None, NOW, target, self.state)
        retain.assert_not_called()
        shell.assert_not_called()
        live.assert_not_called()
        self.assertFalse(target.exists())
        self.assertEqual(self.state.read_bytes(), old)
        self.assertEqual(list(self.root.glob(".curation-*")), [])

    def test_oversize_state_fails_before_output_commit_and_can_retry(self):
        original = self.p["publication"]["max_state_bytes"]
        self.p["publication"]["max_state_bytes"] = 1
        self.s = fixture(self.p)
        with patch.object(pub, "safe_shell") as shell, self.assertRaisesRegex(
                cp.PreviewCommitError, "state size exceeded"):
            self.fresh(False)
        shell.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(list(self.root.glob(".curation-*")), [])
        self.p["publication"]["max_state_bytes"] = original
        self.s = fixture(self.p)
        self.assertTrue(self.fresh(False)["fresh"])

    def test_visibility_failure_cannot_retain(self):
        self.fresh(False)
        target = self.root / "second"
        old = self.state.read_bytes()
        with patch.object(cp, "build", side_effect=core.VisibilityError("revoked")), \
             patch.object(pub, "revalidate_prior") as check, \
             patch.object(pub, "live_matches", return_value=False):
            result = pub.refresh(self.p, None, None, NOW, target, self.state)
        check.assert_not_called()
        self.assertEqual(result["mode"], "safe_shell")
        self.assertEqual(self.state.read_bytes(), old)

    def test_retention_rejects_expired_or_unbound_manifest(self):
        self.fresh(False)
        state = pub.load_state(self.p, self.state, NOW)
        with patch.object(pub, "live_matches", return_value=True) as live:
            self.assertFalse(pub.revalidate_prior(self.p, None, None, state,
                                                 NOW + timedelta(hours=49)))
            state["files"]["index.html"] = "0" * 64
            self.assertFalse(pub.revalidate_prior(self.p, None, None, state, NOW))
            live.assert_not_called()

    def test_revalidation_error_fails_closed_and_no_state_advance(self):
        self.fresh(False)
        target = self.root / "second"
        old = self.state.read_bytes()
        with patch.object(cp, "build", side_effect=core.CollectionError("temporary")), \
             patch.object(pub, "revalidate_prior", side_effect=core.CollectionError("unknown")), \
             patch.object(pub, "live_matches", return_value=True):
            result = pub.refresh(self.p, None, None, NOW, target, self.state)
        self.assertEqual(result["mode"], "safe_shell")
        self.assertFalse(result["deploy"])
        self.assertEqual(self.state.read_bytes(), old)

    def test_real_retention_requires_both_live_checks(self):
        self.fresh(False)
        state = pub.load_state(self.p, self.state, NOW)
        sections = self.s["sections"]
        upstream = sections["notable"][0]
        item = {"number": upstream["number"], "html_url": upstream["url"],
                "user": {"login": self.p["owner"]}, "title": upstream["title"],
                "created_at": upstream["created"]}
        class API:
            def get(self, path):
                return item
        for matches, expected in (([False], False), ([True, False], False), ([True, True], True)):
            with self.subTest(matches=matches), \
                 patch.object(pub, "live_matches", side_effect=matches) as live, \
                 patch.object(fc, "metadata", return_value=(True, {})), \
                 patch.object(portfolio, "collect_featured", return_value=[]), \
                 patch.object(cp, "featured_cards", return_value=sections["featured"]), \
                 patch.object(publications, "collect_latest", return_value=([], {})), \
                 patch.object(cp, "latest_cards", return_value=sections["latest"]), \
                 patch.object(repositories, "repo_meta", return_value={"id": 123, "fork": False, "archived": False}), \
                 patch.object(contributions, "verified_fix", return_value={"fix_url": upstream["fix_url"], "merged": upstream["outcome_at"]}):
                self.assertEqual(pub.revalidate_prior(self.p, API(), None, state, NOW), expected)
                self.assertEqual(live.call_count, len(matches))

    def test_retention_rechecks_origins_even_when_latest_empty(self):
        for section in cp.SECTIONS:
            self.s["sections"][section] = []
        self.s["selection"]["selected"] = []
        self.s["content_sha256"] = cp.digest(self.s["sections"])
        self.fresh(False)
        state = pub.load_state(self.p, self.state, NOW)
        with patch.object(pub, "live_matches", return_value=True), \
             patch.object(publications, "collect_latest", return_value=([], {})) as collect:
            self.assertTrue(pub.revalidate_prior(self.p, None, None, state, NOW))
            collect.assert_called_once_with(None, self.p, NOW, None)
        with patch.object(pub, "live_matches", return_value=False), \
             patch.object(cp, "build", side_effect=core.CollectionError("outage")), \
             patch.object(publications, "collect_latest", side_effect=core.CollectionError("origin outage")) as collect:
            # Initial retained-byte check must match, but safe-shell comparison must not.
            with patch.object(pub, "live_matches", side_effect=[True, False]):
                result = pub.refresh(self.p, None, None, NOW, self.root / "retry-empty", self.state)
            self.assertEqual(result["mode"], "safe_shell")
            collect.assert_called_once()

    def test_retention_rechecks_focus_and_featured_after_other_collectors(self):
        sections = self.s["sections"]
        focus_id = self.s["selection"]["selected"][0]
        featured_id = next(i for i, row in cp.catalogue(self.p).items()
                           if i != focus_id and row["featured"])
        sections["featured"] = [{**cp.project_card(self.p, featured_id, "featured"), "channels": ["GitHub Release"]}]
        # Both selections are deliberately disjoint. The previous bug let a
        # Focus-only archived repository survive a matching Featured result.
        sections["notable"] = []
        self.s["content_sha256"] = cp.digest(sections)
        self.fresh(False)
        state = pub.load_state(self.p, self.state, NOW)
        old = self.state.read_bytes()
        for index, revoked in enumerate((None, focus_id, featured_id)):
            with self.subTest(revoked=revoked):
                phase = []
                def metadata(api, p, row):
                    phase.append(("metadata", row["id"]))
                    return (not ("latest" in phase and row["id"] == revoked), "main")
                def latest(*args):
                    phase.append("latest")
                    return [], {}
                def featured(*args):
                    phase.append("featured")
                    return []
                with patch.object(pub, "live_matches", return_value=True) as live, \
                     patch.object(fc, "metadata", side_effect=metadata), \
                     patch.object(portfolio, "collect_featured", side_effect=featured), \
                     patch.object(cp, "featured_cards", return_value=sections["featured"]), \
                     patch.object(publications, "collect_latest", side_effect=latest), \
                     patch.object(cp, "latest_cards", return_value=sections["latest"]):
                    self.assertEqual(pub.revalidate_prior(self.p, None, None, state, NOW), revoked is None)
                    self.assertEqual(live.call_count, 2 if revoked is None else 1)
                    self.assertIn(("metadata", focus_id), phase[:phase.index("featured")])
                    self.assertIn(("metadata", featured_id), phase[:phase.index("featured")])
                    phase.clear()
                    with patch.object(cp, "build", side_effect=core.CollectionError("temporary")):
                        result = pub.refresh(self.p, None, None, NOW, self.root / ("retry-" + str(index)), self.state)
                    self.assertEqual(result["mode"], "retained" if revoked is None else "safe_shell")
                    self.assertEqual(self.state.read_bytes(), old)

    def test_retention_reapplies_merged_pr_recency(self):
        # Valid snapshot just inside the contribution-age boundary, independent
        # of the much shorter snapshot retention window.
        row = self.s["sections"]["notable"][0]
        days = self.p["advanced"]["impact"]["recent_fix_days"]
        merged = NOW - timedelta(days=days) + timedelta(hours=1)
        row.update(kind="merged_pr", url="https://github.com/upstream/project/pull/12",
                   fix_url=None, created=(merged - timedelta(days=1)).isoformat(),
                   outcome_at=merged.isoformat())
        self.s["content_sha256"] = cp.digest(self.s["sections"])
        self.fresh(False)
        state = pub.load_state(self.p, self.state, NOW)
        sections = self.s["sections"]
        item = {"number": row["number"], "html_url": row["url"],
                "user": {"login": self.p["owner"]}, "title": row["title"],
                "created_at": row["created"], "merged": True, "merged_at": merged.isoformat()}
        class API:
            def get(self, path):
                return item
        for age, expected in ((timedelta(0), True), (timedelta(hours=1), True),
                              (timedelta(hours=1, seconds=1), False)):
            with self.subTest(age=age), \
                 patch.object(pub, "live_matches", return_value=True), \
                 patch.object(fc, "metadata", return_value=(True, {})), \
                 patch.object(portfolio, "collect_featured", return_value=[]), \
                 patch.object(cp, "featured_cards", return_value=sections["featured"]), \
                 patch.object(publications, "collect_latest", return_value=([], {})), \
                 patch.object(cp, "latest_cards", return_value=sections["latest"]), \
                 patch.object(repositories, "repo_meta", return_value={"id": 123, "fork": False, "archived": False}):
                self.assertEqual(pub.revalidate_prior(self.p, API(), None, state, NOW + age), expected)

    def test_invalid_cache_is_not_authority(self):
        self.state.parent.mkdir()
        self.state.write_text(json.dumps({"snapshot": self.s, "files": {"index.html": "bad"}}))
        self.assertIsNone(pub.load_state(self.p, self.state, NOW))

    def test_nested_cache_is_discarded_before_fresh_collection(self):
        self.state.parent.mkdir()
        depth = core.MAX_JSON_DEPTH + 1
        self.state.write_text("[" * depth + "0" + "]" * depth, encoding="utf-8")
        self.assertIsNone(pub.load_state(self.p, self.state, NOW))
        self.assertEqual(self.fresh(False)["mode"], "fresh")
        self.assertIsNotNone(pub.load_state(self.p, self.state, NOW))

    def test_symlink_state_is_replaced_not_followed(self):
        self.state.parent.mkdir()
        unrelated = self.root / "unrelated"
        unrelated.write_text("unchanged")
        try:
            self.state.symlink_to(unrelated)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            self.skipTest("Windows symlink privilege unavailable")
        self.fresh(False)
        self.assertFalse(self.state.is_symlink())
        self.assertEqual(unrelated.read_text(), "unchanged")

    def test_verification_deadline_bounds_retries_and_late_success(self):
        self.p["publication"].update(verification_attempts=5, verification_interval_seconds=10)
        expected = {name: "0" * 64 for name in vs.PUBLIC}
        for match, clock in ((False, [0, 0, 471]), (True, [0, 0, 480, 480])):
            with self.subTest(match=match), patch.object(pub.time, "monotonic", side_effect=clock), \
                 patch.object(pub, "live_matches", return_value=match) as live, \
                 patch.object(pub.time, "sleep") as sleep, self.assertRaisesRegex(SystemExit, "VERIFICATION=FAIL"):
                pub.verify(self.p, expected, budget_seconds=480)
            live.assert_called_once_with(self.p, expected, deadline=480)
            sleep.assert_not_called()

    def test_post_deployment_verification_retries_then_passes(self):
        self.p["publication"].update(verification_attempts=2, verification_interval_seconds=1)
        expected = {name: "0" * 64 for name in vs.PUBLIC}
        with patch.object(pub, "live_matches", side_effect=[False, True]) as matches, \
             patch.object(pub.time, "sleep") as sleep:
            pub.verify(self.p, expected, budget_seconds=480)
        self.assertEqual(matches.call_count, 2)
        sleep.assert_called_once()

    def test_post_deployment_verification_fails_on_mismatch(self):
        expected = {name: "0" * 64 for name in vs.PUBLIC}
        with patch.object(pub, "live_matches", return_value=False), \
             patch.object(pub.time, "sleep"), self.assertRaises(SystemExit):
            pub.verify(self.p, expected, budget_seconds=480)


if __name__ == "__main__":
    unittest.main()
