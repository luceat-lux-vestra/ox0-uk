from __future__ import annotations

import copy
import hashlib
import http.client
import json
import os
import stat
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import static_tool_artifact as a
import static_tool_cache_contract as c
import static_tool_provenance as p

REPO = 1500628408
RUN = 234
CURRENT = 567
KEY = "static-tools-v7-Linux-X64-ghc-9.12.5-lts-25.3-" + "a" * 64
NAME = KEY + "-a2"
SHA = "b" * 40
DIGEST = "sha256:" + "c" * 64


def run_row():
    return {
        "id": RUN,
        "workflow_id": 42,
        "run_attempt": 2,
        "path": p.WORKFLOW,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "repository": {"id": REPO},
        "head_repository": {"id": REPO},
        "head_sha": SHA,
    }


def artifact_row():
    return {
        "id": 56,
        "name": NAME,
        "size_in_bytes": 2000,
        "digest": DIGEST,
        "expired": False,
        "expires_at": "2099-01-01T00:00:00Z",
        "workflow_run": {
            "id": RUN,
            "repository_id": REPO,
            "head_repository_id": REPO,
            "head_branch": "main",
            "head_sha": SHA,
        },
    }


def page(field, rows, count=None):
    return {"total_count": len(rows) if count is None else count, field: rows}


class ProvenanceContract(unittest.TestCase):
    def setUp(self):
        self.run = run_row()
        self.artifact = artifact_row()
        self.calls = []
        self.runs = page("workflow_runs", [self.run])
        self.artifacts = page("artifacts", [self.artifact])

    def get(self, path):
        self.calls.append(path)
        if path.startswith(f"/workflows/{p.WORKFLOW_FILE}/runs?"):
            return self.runs
        if path.startswith(f"/runs/{RUN}/artifacts?"):
            self.assertIn(f"name={NAME}", path)
            return self.artifacts
        if path == f"/runs/{RUN}":
            return self.run
        if path == "/artifacts/56":
            return self.artifact
        self.fail("unexpected metadata request: " + path)

    def discover(self):
        return p.discover(KEY, REPO, CURRENT, self.get)

    def test_exact_successful_main_and_artifact_identity(self):
        proof = self.discover()
        self.assertEqual(proof["name"], NAME)
        self.assertEqual(proof["run"]["id"], RUN)
        self.assertEqual(proof["artifact_id"], 56)
        self.assertEqual(proof["digest"], DIGEST)
        self.assertEqual(len(self.calls), 2)
        p.confirm(proof, KEY, self.get)
        self.assertEqual(len(self.calls), 4)

    def test_untrusted_run_variants_rejected_before_artifact_query(self):
        for key, value in (
            ("event", "pull_request"),
            ("head_branch", "feature"),
            ("head_branch", "refs/pull/1/merge"),
            ("conclusion", "failure"),
            ("status", "in_progress"),
            ("path", ".github/workflows/other.yml"),
            ("head_repository", {"id": REPO + 1}),
            ("repository", {"id": REPO + 1}),
            ("head_sha", "../wrong"),
            ("run_attempt", 0),
        ):
            with self.subTest(key=key, value=value):
                self.run.clear()
                self.run.update(run_row())
                self.run[key] = value
                self.calls.clear()
                with self.assertRaises(a.Unavailable):
                    self.discover()
                self.assertEqual(len(self.calls), 1)

    def test_forged_exact_name_wrong_source_rejected(self):
        for key, value in (
            ("id", RUN + 1),
            ("repository_id", REPO + 1),
            ("head_repository_id", REPO + 1),
            ("head_branch", "refs/pull/1/merge"),
            ("head_sha", "0" * 40),
        ):
            with self.subTest(key=key):
                self.artifact["workflow_run"] = artifact_row()["workflow_run"]
                self.artifact["workflow_run"][key] = value
                with self.assertRaises(a.Unavailable):
                    self.discover()

    def test_expired_wrong_name_bad_digest_and_size_are_misses(self):
        for key, value in (
            ("expired", True),
            ("expired", 0),
            ("expires_at", "2000-01-01T00:00:00Z"),
            ("name", KEY + "-a1"),
            ("digest", "sha256:garbage"),
            ("digest", None),
            ("size_in_bytes", a.MAX_RAW_ARCHIVE + 1),
            ("size_in_bytes", 0),
        ):
            with self.subTest(key=key):
                self.artifact.clear()
                self.artifact.update(artifact_row())
                self.artifact[key] = value
                with self.assertRaises(a.Unavailable):
                    self.discover()

    def test_incomplete_or_duplicate_run_pages_rejected(self):
        for value in (
            page("workflow_runs", [self.run], 9),
            page("workflow_runs", [self.run, self.run]),
            {"total_count": "1", "workflow_runs": [self.run]},
        ):
            with self.subTest(value=value):
                self.runs = value
                with self.assertRaises(a.Unavailable):
                    self.discover()

    def test_incomplete_ambiguous_or_duplicate_artifacts_rejected(self):
        another = copy.deepcopy(self.artifact)
        another["id"] = 57
        for value in (
            page("artifacts", [self.artifact], 2),
            page("artifacts", [self.artifact, another]),
            page("artifacts", [self.artifact, self.artifact]),
        ):
            with self.subTest(value=value):
                self.artifacts = value
                with self.assertRaises(a.Unavailable):
                    self.discover()

    def test_absent_artifact_and_bounded_main_history(self):
        rows = [dict(run_row(), id=RUN + i) for i in range(p.RUN_LIMIT)]
        calls = []

        def get(path):
            calls.append(path)
            return (
                page("workflow_runs", rows, 200)
                if path.startswith("/workflows/")
                else page("artifacts", [])
            )

        with self.assertRaisesRegex(a.Unavailable, "bounded recent main runs"):
            p.discover(KEY, REPO, CURRENT, get)
        self.assertEqual(len(calls), 1 + p.RUN_LIMIT)

    def test_current_run_is_never_its_own_qualification(self):
        with self.assertRaises(a.Unavailable):
            p.discover(KEY, REPO, RUN, self.get)
        self.assertEqual(len(self.calls), 1)

    def test_run_rerun_or_artifact_mutation_after_download_is_rejected(self):
        proof = self.discover()
        self.run["run_attempt"] = 3
        with self.assertRaisesRegex(a.Unavailable, "run changed"):
            p.confirm(proof, KEY, self.get)
        self.run["run_attempt"] = 2
        self.artifact["digest"] = "sha256:" + "d" * 64
        with self.assertRaisesRegex(a.Unavailable, "metadata changed"):
            p.confirm(proof, KEY, self.get)

    def test_restoration_rebinds_current_exact_key_and_attempt(self):
        proof = self.discover()
        calls_before = len(self.calls)
        different = KEY[:-1] + "b"
        with self.assertRaisesRegex(a.Unavailable, "exact key/attempt mismatch"):
            p.confirm(proof, different, self.get)
        proof["name"] = KEY + "-a1"
        with self.assertRaisesRegex(a.Unavailable, "exact key/attempt mismatch"):
            p.confirm(proof, KEY, self.get)
        self.assertEqual(len(self.calls), calls_before)

    def test_api_status_and_network_failure_never_select(self):
        for error in (
            TimeoutError(),
            http.client.HTTPException(),
            a.Unavailable("HTTP 403"),
        ):
            with (
                self.subTest(error=error),
                mock.patch.object(a, "select", side_effect=error),
                mock.patch.object(a, "emit") as emit,
            ):
                with mock.patch("sys.argv", ["script", "discover", KEY]):
                    a.main()
                emit.assert_called_once_with(found="false")

    def test_api_host_is_fixed_anonymous_and_response_bound(self):
        with (
            mock.patch.dict(
                os.environ, {"GITHUB_REPOSITORY": "luceat-lux-vestra/ox0-uk"}
            ),
            mock.patch.object(p.http.client, "HTTPSConnection") as connect,
        ):
            conn = connect.return_value
            response = conn.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({"ok": True}).encode()
            self.assertEqual(p.github_json("/runs/234"), {"ok": True})
            connect.assert_called_once_with("api.github.com", timeout=6)
            self.assertEqual(
                conn.request.call_args.args,
                ("GET", "/repos/luceat-lux-vestra/ox0-uk/actions/runs/234"),
            )
            self.assertNotIn("Authorization", conn.request.call_args.kwargs["headers"])
            response.read.assert_called_once_with(p.MAX_METADATA + 1)
            response.status = 302
            with self.assertRaises(a.Unavailable):
                p.github_json("/runs/234")


class ArchiveContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.raw = self.root / a.DOWNLOAD_NAME
        self.raw.mkdir()
        self.archive = self.raw / "tool.zip"
        self.slot = self.root / "ox0-static-tools"
        freeze = self.root / "freeze"
        freeze.write_text("constraints: hlint ==3.10\n")
        self.ident = c.identity("lts-25.3", "9.12.5", "X64", freeze)
        self.files = {}
        for tool in c.TOOLS:
            raw = bytearray(64)
            raw[:7] = b"\x7fELF\x02\x01\x01"
            struct.pack_into("<HH", raw, 16, 3, 62)
            self.files[tool] = bytes(raw) + tool.encode()
        hashes = {
            tool: hashlib.sha256(data).hexdigest() for tool, data in self.files.items()
        }
        self.files[c.MANIFEST] = json.dumps(
            c.manifest_data(self.ident, hashes)
        ).encode()

    def write_zip(self, files=None, extra=None):
        with zipfile.ZipFile(self.archive, "w") as archive:
            for key, value in (self.files if files is None else files).items():
                archive.writestr(key, value)
            if extra is not None:
                archive.writestr(*extra)
        raw = self.archive.read_bytes()
        return {"size": len(raw), "digest": "sha256:" + hashlib.sha256(raw).hexdigest()}

    def test_exact_bundle_only_fixed_files_without_any_execution(self):
        proof = self.write_zip()
        with mock.patch.object(
            c.subprocess, "run", side_effect=AssertionError("unexpected execution")
        ):
            a.unpack(proof, self.raw, self.slot, self.ident)
        self.assertEqual({p.name for p in self.slot.iterdir()}, set(self.files))
        for name, content in self.files.items():
            path = self.slot / name
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(
                stat.S_IMODE(path.stat().st_mode),
                0o600 if name == c.MANIFEST else 0o700,
            )

    def test_forged_self_consistent_bundle_fails_trusted_archive_digest_before_zip_open(
        self,
    ):
        proof = self.write_zip()
        malicious = dict(self.files)
        malicious["hlint"] += b"forged binary"
        hashes = {tool: hashlib.sha256(malicious[tool]).hexdigest() for tool in c.TOOLS}
        malicious[c.MANIFEST] = json.dumps(c.manifest_data(self.ident, hashes)).encode()
        self.write_zip(malicious)
        proof["size"] = self.archive.stat().st_size
        with (
            mock.patch.object(
                a.zipfile,
                "ZipFile",
                side_effect=AssertionError("untrusted archive opened"),
            ),
            self.assertRaisesRegex(a.Unavailable, "digest mismatch"),
        ):
            a.unpack(proof, self.raw, self.slot, self.ident)
        self.assertFalse(self.slot.exists())

    def test_extra_traversal_absolute_and_duplicate_members_rejected(self):
        for name in ("../overwrite", str(self.root / "overwrite-absolute"), "hlint"):
            with self.subTest(name=name):
                proof = self.write_zip(extra=(name, b"forged"))
                with self.assertRaises(a.Unavailable):
                    a.unpack(proof, self.raw, self.slot, self.ident)
                self.assertFalse(self.slot.exists())
        self.assertFalse((self.root / "overwrite").exists())
        self.assertFalse((self.root / "overwrite-absolute").exists())

    def test_symlink_member_rejected_before_execution_slot_exists(self):
        files = dict(self.files)
        del files["hlint"]
        link = zipfile.ZipInfo("hlint")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        proof = self.write_zip(files, (link, "../outside"))
        with self.assertRaisesRegex(a.Unavailable, "link"):
            a.unpack(proof, self.raw, self.slot, self.ident)
        self.assertFalse(self.slot.exists())

    def test_missing_manifest_wrong_elf_and_inconsistent_manifest_do_not_promote(self):
        missing = dict(self.files)
        del missing[c.MANIFEST]
        bad_elf = dict(self.files, hlint=b"not an executable")
        wrong_hash = dict(self.files, hlint=self.files["hlint"] + b"modified")
        for files in (missing, bad_elf, wrong_hash):
            with self.subTest(files=list(files)):
                proof = self.write_zip(files)
                with self.assertRaises((a.Unavailable, c.Invalid)):
                    a.unpack(proof, self.raw, self.slot, self.ident)
                self.assertFalse(self.slot.exists())

    def test_raw_download_link_multiple_file_and_size_mismatch_rejected(self):
        proof = self.write_zip()
        (self.raw / "second").touch()
        with self.assertRaises(a.Unavailable):
            a.unpack(proof, self.raw, self.slot, self.ident)
        (self.raw / "second").unlink()
        proof["size"] += 1
        with self.assertRaises(a.Unavailable):
            a.unpack(proof, self.raw, self.slot, self.ident)
        real = self.root / "other.zip"
        self.archive.rename(real)
        self.archive.symlink_to(real)
        proof["size"] -= 1
        with self.assertRaises(a.Unavailable):
            a.unpack(proof, self.raw, self.slot, self.ident)

    def test_installed_bundle_size_shares_consumer_cap_and_reports_boundary(self):
        a.unpack(self.write_zip(), self.raw, self.slot, self.ident)
        total = sum(len(content) for content in self.files.values())
        self.assertEqual(a.installed_bundle_size(self.slot), total)
        with (
            mock.patch.object(c, "cache_directory", return_value=self.slot),
            mock.patch.object(a, "emit") as emit,
        ):
            with mock.patch.object(a, "MAX_INSTALLED_BUNDLE", total):
                a.measure("cache")
                emit.assert_called_once_with(bundle_fits="true")
            emit.reset_mock()
            with mock.patch.object(a, "MAX_INSTALLED_BUNDLE", total - 1):
                a.measure("fresh")
                emit.assert_called_once_with(bundle_fits="false")

    def test_measured_hosted_bundle_fits_new_installed_cap_not_raw_cap(self):
        measured = 136_438_375  # actual native CI 53153810876
        self.assertEqual(a.MAX_RAW_ARCHIVE, 128 * 1024 * 1024)
        self.assertEqual(a.MAX_INSTALLED_BUNDLE, 144 * 1024 * 1024)
        self.assertGreater(measured, a.MAX_RAW_ARCHIVE)
        self.assertLessEqual(measured, a.MAX_INSTALLED_BUNDLE)
        members = [zipfile.ZipInfo(name) for name in (*c.TOOLS, c.MANIFEST)]
        for member in members:
            member.file_size = 1
        members[0].file_size = measured - 3
        archive = mock.Mock()
        archive.infolist.return_value = members
        self.assertEqual(a.zip_members(archive), members)
        members[0].file_size = a.MAX_INSTALLED_BUNDLE - 3
        self.assertEqual(a.zip_members(archive), members)
        members[0].file_size += 1
        with self.assertRaisesRegex(a.Unavailable, "contents too large"):
            a.zip_members(archive)

    def test_diagnostic_zip_is_bounded_local_only_and_optional(self):
        a.unpack(self.write_zip(), self.raw, self.slot, self.ident)
        before = set(self.root.iterdir())
        estimate = a.diagnostic_zip_size(self.slot)
        self.assertGreater(estimate, 0)
        self.assertEqual(set(self.root.iterdir()), before)
        with (
            mock.patch.object(c, "cache_directory", return_value=self.slot),
            mock.patch.object(
                a, "diagnostic_zip_size", side_effect=OSError("diagnostic unavailable")
            ),
            mock.patch.object(a, "emit") as emit,
        ):
            a.measure("cache")
            emit.assert_called_once_with(bundle_fits="true")

    def test_installed_measurement_rejects_link_and_does_not_qualify(self):
        a.unpack(self.write_zip(), self.raw, self.slot, self.ident)
        (self.slot / "stan").unlink()
        (self.slot / "stan").symlink_to("hlint")
        with (
            mock.patch.object(c, "cache_directory", return_value=self.slot),
            mock.patch.object(a, "emit") as emit,
        ):
            with self.assertRaises(a.Unavailable):
                a.measure("cache")
            emit.assert_not_called()

    def test_existing_execution_slot_is_never_overwritten(self):
        proof = self.write_zip()
        self.slot.mkdir()
        sentinel = self.slot / "existing"
        sentinel.write_text("preserve")
        with self.assertRaisesRegex(a.Unavailable, "slot already exists"):
            a.unpack(proof, self.raw, self.slot, self.ident)
        self.assertEqual(sentinel.read_text(), "preserve")


if __name__ == "__main__":
    unittest.main()
