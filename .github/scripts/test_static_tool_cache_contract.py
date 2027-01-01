from __future__ import annotations

import hashlib
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import static_tool_cache_contract as c


class CacheContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.d = self.root / c.CACHE_SLOTS["cache"]
        self.d.mkdir()
        self.f = self.root / "curation" / "cabal.project.freeze"
        self.f.parent.mkdir()
        self.f.write_text("constraints: hlint ==3.10,\n             base ==4.21.0.0\n")
        self.repo = mock.patch.object(c, "REPO_ROOT", self.root)
        self.repo.start()
        self.addCleanup(self.repo.stop)
        self.temp = mock.patch.dict(os.environ, {"RUNNER_TEMP": str(self.root)})
        self.temp.start()
        self.addCleanup(self.temp.stop)
        self.i = c.identity("lts-25.3", "9.12.5", "X64", self.f)
        self.calls = []
        for x in c.TOOLS:
            self.elf(x)

    def tearDown(self):
        self.tmp.cleanup()

    def elf(self, x, machine=62):
        raw = bytearray(64)
        raw[:7] = b"\x7fELF\x02\x01\x01"
        struct.pack_into("<HH", raw, 16, 3, machine)
        p = self.d / x
        p.write_bytes(raw + x.encode())
        p.chmod(0o700)

    def ver(self, t, p):
        self.calls.append(t)
        return {
            "hlint": "HLint v3.10, (C) Neil Mitchell",
            "weeder": "weeder version 2.11.0",
            "stan": "\x1b[94m\x1b[1mStan v0.2.1.0\x1b[0m",
        }[t]

    def sealed(self):
        c.seal(self.d, self.i, version=self.ver)
        self.calls.clear()

    def test_roundtrip(self):
        self.sealed()
        c.verify(self.d, self.i, version=self.ver)
        self.assertEqual(self.calls, list(c.TOOLS))

    def test_metadata_only_inspection_never_executes_cache_or_ghc(self):
        self.sealed()
        argv = ["inspect", "cache", "lts-25.3", "9.12.5", "X64"]
        with (
            mock.patch("platform.system", return_value="Linux"),
            mock.patch("platform.machine", return_value="x86_64"),
            mock.patch.object(
                c.subprocess,
                "check_output",
                side_effect=AssertionError("unexpected compiler"),
            ),
            mock.patch.object(
                c.subprocess, "run", side_effect=AssertionError("unexpected executable")
            ),
        ):
            c.main(argv)
        self.assertEqual(self.calls, [])

    def test_full_consumer_still_requires_actual_compiler(self):
        self.sealed()
        argv = ["verify", "cache", "lts-25.3", "9.12.5", "X64"]
        with (
            mock.patch("platform.system", return_value="Linux"),
            mock.patch("platform.machine", return_value="x86_64"),
            mock.patch.object(c.shutil, "which", return_value="/opt/ghc/bin/ghc"),
            mock.patch.object(c.subprocess, "check_output", return_value="9.10.3\n"),
            mock.patch.object(
                c.subprocess, "run", side_effect=AssertionError("unexpected executable")
            ),
            self.assertRaisesRegex(SystemExit, "actual compiler mismatch"),
        ):
            c.main(argv)
        self.assertEqual(self.calls, [])

    def test_eligibility_does_not_require_installed_compiler(self):
        argv = ["eligible", "cache", "lts-25.3", "9.12.5", "X64"]
        with (
            mock.patch("platform.system", return_value="Linux"),
            mock.patch("platform.machine", return_value="x86_64"),
            mock.patch.object(
                c.subprocess,
                "check_output",
                side_effect=AssertionError("unexpected compiler"),
            ),
        ):
            c.main(argv)

    def test_cli_rejects_arbitrary_cache_path_and_freeze_argument(self):
        for args in (
            ["verify", "../outside", "lts-25.3", "9.12.5", "X64"],
            [
                "eligible",
                "cache",
                "lts-25.3",
                "9.12.5",
                "X64",
                str(self.root.parent / "other.freeze"),
            ],
        ):
            with self.assertRaises(SystemExit) as caught:
                c.main(args)
            self.assertEqual(caught.exception.code, 2)

    def test_fixed_cache_slots_reject_symlinks(self):
        fresh = c.cache_directory("fresh")
        self.assertEqual(fresh, self.root / c.CACHE_SLOTS["fresh"])
        fresh.symlink_to(self.d, target_is_directory=True)
        with self.assertRaisesRegex(c.Invalid, "must not be a symlink"):
            c.cache_directory("fresh")

    def test_repository_freeze_rejects_symlink(self):
        self.assertEqual(c.repository_freeze(), self.f)
        self.f.unlink()
        external = self.root / "outside.freeze"
        external.write_text("not a repository freeze")
        self.f.symlink_to(external)
        with self.assertRaisesRegex(c.Invalid, "not a symlink"):
            c.repository_freeze()

    def test_runner_temp_relative_path_rejected(self):
        with (
            mock.patch.dict(os.environ, {"RUNNER_TEMP": "../outside"}),
            self.assertRaises(c.Invalid),
        ):
            c.cache_directory("cache")

    def test_command_version_rejects_wrong_executable_before_process(self):
        with (
            mock.patch.object(
                c.subprocess, "run", side_effect=AssertionError("unexpected executable")
            ),
            self.assertRaisesRegex(c.Invalid, "unexpected static tool executable"),
        ):
            c.command_version("hlint", self.d / "weeder")

    def test_command_version_uses_absolute_executable_and_literal_flag(self):
        result = mock.Mock(stdout="HLint v3.10")
        with mock.patch.object(c.subprocess, "run", return_value=result) as run:
            self.assertEqual(
                c.command_version("hlint", self.d / "hlint"), "HLint v3.10"
            )
        self.assertEqual(
            run.call_args.args, ([str((self.d / "hlint").resolve()), "--version"],)
        )
        self.assertFalse(run.call_args.kwargs["shell"])

    def test_empty_cache_fails_before_run(self):
        for p in self.d.iterdir():
            p.unlink()
        with self.assertRaises(c.Invalid):
            c.verify(self.d, self.i, version=self.ver)
        self.assertEqual(self.calls, [])

    def test_missing_one_fails_before_run(self):
        self.sealed()
        (self.d / "stan").unlink()
        with self.assertRaises(c.Invalid):
            c.verify(self.d, self.i, version=self.ver)
        self.assertEqual(self.calls, [])

    def test_extra_file_rejected(self):
        self.sealed()
        (self.d / "rogue").touch()
        with self.assertRaises(c.Invalid):
            c.verify(self.d, self.i, version=self.ver)
        self.assertEqual(self.calls, [])

    def test_wrong_arch_rejected(self):
        self.sealed()
        self.elf("weeder", 183)
        with self.assertRaises(c.Invalid):
            c.verify(self.d, self.i, version=self.ver)
        self.assertEqual(self.calls, [])

    def test_non_executable_rejected(self):
        self.sealed()
        (self.d / "hlint").chmod(0o600)
        with self.assertRaises(c.Invalid):
            c.verify(self.d, self.i, version=self.ver)
        self.assertEqual(self.calls, [])

    def test_symlink_rejected(self):
        self.sealed()
        (self.d / "stan").unlink()
        (self.d / "stan").symlink_to("hlint")
        with self.assertRaises(c.Invalid):
            c.verify(self.d, self.i, version=self.ver)
        self.assertEqual(self.calls, [])

    def test_corrupt_binary_rejected(self):
        self.sealed()
        with (self.d / "hlint").open("ab") as w:
            w.write(b"bad")
        with self.assertRaises(c.Invalid):
            c.verify(self.d, self.i, version=self.ver)
        self.assertEqual(self.calls, [])

    def test_manifest_tamper_rejected(self):
        self.sealed()
        m = self.d / "manifest.json"
        text = json.loads(m.read_text())
        text["identity"]["snapshot"] = "lts-25.2"
        m.write_text(json.dumps(text))
        with self.assertRaises(c.Invalid):
            c.verify(self.d, self.i, version=self.ver)
        self.assertEqual(self.calls, [])

    def test_freeze_changed_rejected(self):
        self.sealed()
        self.assertEqual(
            self.i["freeze_sha256"], hashlib.sha256(self.f.read_bytes()).hexdigest()
        )
        self.f.write_text(self.f.read_text() + "foo ==2\n")
        wrong = c.identity("lts-25.3", "9.12.5", "X64", self.f)
        self.assertEqual(
            wrong["freeze_sha256"], hashlib.sha256(self.f.read_bytes()).hexdigest()
        )
        self.assertNotEqual(wrong["freeze_sha256"], self.i["freeze_sha256"])
        with self.assertRaises(c.Invalid):
            c.verify(self.d, wrong, version=self.ver)
        self.assertEqual(self.calls, [])

    def test_bad_version_rejected(self):
        self.sealed()

        def bad(t, p):
            return "HLint v4.0" if t == "hlint" else self.ver(t, p)

        with self.assertRaises(c.Invalid):
            c.verify(self.d, self.i, version=bad)

    def test_incomplete_seal_never_creates_manifest(self):
        (self.d / "stan").unlink()
        with self.assertRaises(c.Invalid):
            c.seal(self.d, self.i, version=self.ver)
        self.assertFalse((self.d / "manifest.json").exists())

    def test_non_ascii_version_digits_are_not_accepted(self):
        with self.assertRaises(c.Invalid):
            c.assert_version("hlint", "HLint v３.１０, test")
        with self.assertRaises(c.Unsupported):
            c.identity("lts-25.３", "9.12.5", "X64", self.f)

    def test_absent_or_matching_external_constraints_are_eligible(self):
        c.identity("lts-25.3", "9.12.5", "X64", self.f)
        pins = ", ".join(
            f"any.{tool} == {version}" for tool, version in c.PINNED.items()
        )
        self.f.write_text(f"constraints: {pins}\n")
        c.identity("lts-25.3", "9.12.5", "X64", self.f)

    def test_comments_and_unrelated_names_are_not_analyzer_constraints(self):
        self.f.write_text(
            "-- constraints: stan ==99.0\n"
            "constraints: hlint ==3.10, stan-core ==99.0,\n"
            "             weeder ==2.11.0 -- stan ==99.0\n"
            "index-state: 2026-12-30T00:00:00Z\n"
        )
        c.identity("lts-25.3", "9.12.5", "X64", self.f)

    def test_each_explicit_analyzer_pin_drift_is_fresh_only(self):
        for drift in c.PINNED:
            with self.subTest(tool=drift):
                pins = ",\n             ".join(
                    f"{tool} =={'99.0' if tool == drift else version}"
                    for tool, version in c.PINNED.items()
                )
                self.f.write_text(f"constraints: {pins}\n")
                with self.assertRaisesRegex(c.Unsupported, f"Conflicting {drift}"):
                    c.identity("lts-25.3", "9.12.5", "X64", self.f)

    def test_ambiguous_external_constraint_is_fresh_only(self):
        for constraint in ("stan >= 1.0", "weeder ==2.11.0, weeder ==99.0"):
            with self.subTest(constraint=constraint):
                self.f.write_text(f"constraints: hlint ==3.10, {constraint}\n")
                with self.assertRaises(c.Unsupported):
                    c.identity("lts-25.3", "9.12.5", "X64", self.f)

    def test_unqualified_fallback_and_pin_drift_are_fresh_only(self):
        with self.assertRaises(c.Unsupported):
            c.identity("lts-24.73", "9.10.3", "X64", self.f)
        self.f.write_text("constraints: hlint ==3.11,\n")
        with self.assertRaises(c.Unsupported):
            c.identity("lts-25.3", "9.12.5", "X64", self.f)


if __name__ == "__main__":
    unittest.main()
