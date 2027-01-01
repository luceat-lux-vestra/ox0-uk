import hashlib
import json
import os
import stat
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

import ghc_bundle as g
import ghc_bundle_measure as measure


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.src = self.base / "source"
        self.src.mkdir()
        (self.src / "bin").mkdir()
        (self.src / "lib").mkdir()
        (self.src / "lib/compiler").write_bytes(b"synthetic GHC binary")
        (self.src / "lib/compiler").chmod(0o755)
        (self.src / "lib/package").write_bytes(b"package fixture")
        (self.src / "bin/ghc-9.12.5").symlink_to("../lib/compiler")
        (self.src / "bin/ghc-pkg-9.12.5").write_bytes(b"synthetic ghc-pkg")
        (self.src / "bin/ghc-pkg-9.12.5").chmod(0o755)
        self.ident = g.identity("9.12.5", "X64", "ubuntu-26.04", "a" * 40)
        self.payload = self.base / "compiler.zip"
        g.seal(self.src, self.payload, self.ident)
        self.raw = self.base / "raw.zip"
        self.dst = self.base / "destination"
        self.wrap()

    def wrap(self, *, name="compiler.zip", more=False):
        with zipfile.ZipFile(self.raw, "w") as z:
            z.write(self.payload, name)
            if more:
                z.writestr("unexpected", b"x")
        self.proof = {
            "size": self.raw.stat().st_size,
            "digest": "sha256:" + hashlib.sha256(self.raw.read_bytes()).hexdigest()
        }

    def rewrite(self, change):
        with zipfile.ZipFile(self.payload) as z:
            members = {i.filename: z.read(i) for i in z.infolist()}
        manifest = json.loads(members["manifest.json"])
        change(members, manifest)
        if "manifest.json" in members:
            members["manifest.json"] = json.dumps(manifest).encode()
        with zipfile.ZipFile(self.payload, "w") as z:
            for path, data in members.items():
                z.writestr(path, data)
        self.wrap()

    def assert_reject(self, *, proof=None, ident=None):
        with self.assertRaises((ValueError, OSError, RuntimeError, zipfile.BadZipFile)):
            g.restore_outer(
                self.raw, self.dst, ident or self.ident, proof or self.proof
            )
        self.assertFalse(os.path.lexists(self.dst))
        self.assertFalse(list(self.base.glob(".ghc-verify-*")))

    def find(self, manifest, path):
        return next(row for row in manifest["records"] if row["p"] == path)

    def test_exact_roundtrip(self):
        g.restore_outer(self.raw, self.dst, self.ident, self.proof)
        self.assertEqual((self.dst / "lib/compiler").read_bytes(),
                         (self.src / "lib/compiler").read_bytes())
        self.assertEqual(os.readlink(self.dst / "bin/ghc-9.12.5"), "../lib/compiler")
        self.assertTrue((self.dst / "bin/ghc-9.12.5").stat().st_mode & stat.S_IXUSR)
        self.assertFalse((self.dst / "lib/package").stat().st_mode & 0o111)
        self.assertFalse(list(self.base.glob(".ghc-verify-*")))
        self.assertEqual((self.dst / "lib/compiler").stat().st_mtime_ns,
                         (self.src / "lib/compiler").stat().st_mtime_ns)
        self.assertEqual((self.dst / "lib").stat().st_mtime_ns,
                         (self.src / "lib").stat().st_mtime_ns)

    def test_mutual_no_replace(self):
        # Destination may appear after the preliminary existence check.
        src = self.base / "staging"
        src.mkdir()
        (src / "new").write_text("new")
        self.dst.mkdir()
        with self.assertRaises(OSError):
            g.install_no_replace(src, self.dst)
        self.assertFalse((self.dst / "new").exists())
        self.assertTrue((src / "new").exists())

    def test_linked_parent_reject(self):
        target = self.base / "real"
        target.mkdir()
        link = self.base / "linked"
        link.symlink_to(target, target_is_directory=True)
        with self.assertRaises(g.Reject):
            g.restore_outer(self.raw, link / "dest", self.ident, self.proof)
        self.assertFalse((target / "dest").exists())

    def test_bad_timestamp(self):
        self.rewrite(lambda m, d: self.find(d, "lib/compiler").update(mtime_ns=-1))
        self.assert_reject()

    def test_raw_tamper(self):
        self.assert_reject(proof={**self.proof, "digest": "sha256:"+"0"*64})

    def test_raw_tamper_rejected_before_zip_parser(self):
        with patch("ghc_bundle.zipfile.ZipFile", side_effect=AssertionError("parsed")):
            self.assert_reject(proof={**self.proof, "digest": "sha256:"+"0"*64})

    def test_raw_size(self):
        self.assert_reject(proof={**self.proof, "size": self.proof["size"]+1})

    def test_raw_caps(self):
        with patch.object(g, "MAX_RAW", 2):
            self.assert_reject()

    def test_identity_mismatch(self):
        self.assert_reject(ident={**self.ident, "arch": "ARM64"})

    def test_extra_outer_member(self):
        self.wrap(more=True)
        self.assert_reject()

    def test_outer_slip(self):
        self.wrap(name="../compiler.zip")
        self.assert_reject()

    def test_outer_symlink(self):
        with zipfile.ZipFile(self.raw, "w") as z:
            info = zipfile.ZipInfo("compiler.zip")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, self.payload.read_bytes())
        self.proof = {
            "size": self.raw.stat().st_size,
            "digest": "sha256:" + hashlib.sha256(self.raw.read_bytes()).hexdigest()
        }
        self.assert_reject()

    def test_duplicate_outer(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with zipfile.ZipFile(self.raw, "a") as z:
                z.write(self.payload, "compiler.zip")
        self.proof = {
            "size": self.raw.stat().st_size,
            "digest": "sha256:" + hashlib.sha256(self.raw.read_bytes()).hexdigest()
        }
        self.assert_reject()

    def test_missing_manifest(self):
        self.rewrite(lambda members, manifest: members.pop("manifest.json"))
        self.assert_reject()

    def test_manifest_absolute(self):
        self.rewrite(lambda m, d: self.find(d, "lib/package").update(p="/tmp/escape"))
        self.assert_reject()

    def test_manifest_control_and_backslash(self):
        for bad in ("lib/a\x00b", "lib/a\nb", "lib/a\\b"):
            with self.subTest(bad=bad), self.assertRaises(g.Reject):
                g.path_parts(bad)

    def test_unicode_and_punctuation_are_inert_names(self):
        self.assertEqual(g.path_parts("lib/a#b:한글"), ("lib", "a#b:한글"))

    def test_manifest_dotdot(self):
        self.rewrite(lambda m, d: self.find(d, "lib/package").update(p="../escape"))
        self.assert_reject()

    def test_duplicate_path(self):
        self.rewrite(lambda m, d: self.find(d, "lib/package").update(p="lib/compiler"))
        self.assert_reject()

    def test_link_ancestor(self):
        self.rewrite(lambda m, d: self.find(d, "lib").update(k="l", target="bin"))
        self.assert_reject()

    def test_outward_relative_symlink(self):
        self.rewrite(lambda m, d: self.find(d, "bin/ghc-9.12.5").update(target="../../escape"))
        self.assert_reject()

    def test_absolute_symlink(self):
        self.rewrite(lambda m, d: self.find(d, "bin/ghc-9.12.5").update(target="/usr/bin/true"))
        self.assert_reject()

    def test_missing_link_target(self):
        self.rewrite(lambda m, d: self.find(d, "bin/ghc-9.12.5").update(target="../lib/absent"))
        self.assert_reject()

    def test_cyclic_link(self):
        self.rewrite(lambda m, d: self.find(d, "bin/ghc-9.12.5").update(target="ghc-9.12.5"))
        self.assert_reject()

    def test_extra_inner_entry(self):
        self.rewrite(lambda m, d: m.update({"../owned": b"evil"}))
        self.assert_reject()

    def test_file_digest(self):
        def corrupt(m, d):
            index = next(i for i, row in enumerate(d["records"]) if row["p"] == "lib/compiler")
            key = f"f/{index:06d}"
            m[key] = b"X" * len(m[key])
        self.rewrite(corrupt)
        self.assert_reject()

    def test_file_size(self):
        self.rewrite(lambda m, d: self.find(d, "lib/compiler").update(size=999))
        self.assert_reject()

    def test_installed_size_cap(self):
        with patch.object(g, "MAX_INSTALLED", 2):
            self.assert_reject()

    def test_non_executable_required_binary(self):
        self.rewrite(lambda m, d: self.find(d, "lib/compiler").update(exec=False))
        self.assert_reject()

    def test_preexisting_destination_preserved(self):
        self.dst.mkdir()
        sentinel = self.dst / "sentinel"
        sentinel.write_text("original")
        with self.assertRaises(g.Reject):
            g.restore_outer(self.raw, self.dst, self.ident, self.proof)
        self.assertEqual(sentinel.read_text(), "original")

    def test_no_publish_mode(self):
        g.restore_outer(self.raw, self.dst, self.ident, self.proof, publish=False)
        self.assertFalse(self.dst.exists())

    def test_producer_rejects_unsupported_files(self):
        os.mkfifo(self.src / "fifo")
        extra = self.base / "extra.zip"
        with self.assertRaises(g.Reject):
            g.seal(self.src, extra, self.ident)
        self.assertFalse(extra.exists())

    def test_producer_rejects_outside_link(self):
        (self.src / "escape").symlink_to("../escape")
        extra = self.base / "extra.zip"
        with self.assertRaises((g.Reject, OSError)):
            g.seal(self.src, extra, self.ident)
        self.assertFalse(extra.exists())

    def test_producer_budget_no_payload(self):
        extra = self.base / "extra.zip"
        with patch.object(g, "MAX_RAW", 1), self.assertRaises(g.BudgetExceeded):
            g.seal(self.src, extra, self.ident)
        self.assertFalse(extra.exists())

    def test_compiler_proof_rejects_arbitrary_prefix_before_execution(self):
        scratch = self.base / "scratch"
        scratch.mkdir()
        with patch.object(measure.subprocess, "run") as execute:
            with self.assertRaises(g.Reject):
                measure.compiler_proof(self.src, "9.12.5", scratch)
            execute.assert_not_called()

    def test_smoke_uses_only_fixed_argv_and_verified_output(self):
        scratch = self.base / "scratch"
        scratch.mkdir()
        commands = []
        def fake_run(argv, **kwargs):
            self.assertEqual(kwargs["cwd"], scratch)
            self.assertIs(kwargs["shell"], False)
            commands.append(argv)
            if argv[-1] == "--numeric-version":
                output = "9.12.5"
            elif argv[-1] == "--print-libdir":
                output = str(self.src / "lib")
            elif argv[-1] == "--simple-output":
                output = "base-4.21.0.0"
            elif argv[-1] == "probe":
                probe = scratch / "probe"
                probe.write_bytes(b"trusted synthetic executable")
                probe.chmod(0o700)
                output = ""
            elif argv == ["./probe"]:
                output = "ghc-bundle-ok"
            else:
                output = ""
            return measure.subprocess.CompletedProcess(argv, 0, stdout=output)
        with patch.object(measure, "MEASURED_PREFIX", self.src), patch.object(
            measure.subprocess, "run", side_effect=fake_run
        ):
            result = measure.compiler_proof(self.src, "9.12.5", scratch)
        self.assertEqual(result["libdir"], str(self.src / "lib"))
        self.assertEqual(commands, [
            [measure.GHC_BIN, "--numeric-version"],
            [measure.GHC_BIN, "--print-libdir"],
            [measure.GHC_PKG_BIN, "check"],
            [measure.GHC_PKG_BIN, "list", "--simple-output"],
            [measure.GHC_BIN, "-Wall", "-Werror", "Main.hs", "-o", "probe"],
            ["./probe"],
        ])

    def test_smoke_rejects_linked_output_before_execution(self):
        scratch = self.base / "scratch"
        scratch.mkdir()
        commands = []
        def fake_run(argv, **kwargs):
            commands.append(argv)
            outputs = {"--numeric-version": "9.12.5",
                       "--print-libdir": str(self.src / "lib")}
            if argv[-1] == "probe":
                (scratch / "probe").symlink_to(self.src / "lib/compiler")
            return measure.subprocess.CompletedProcess(argv, 0, stdout=outputs.get(argv[-1], ""))
        with patch.object(measure, "MEASURED_PREFIX", self.src), patch.object(
            measure.subprocess, "run", side_effect=fake_run
        ):
            with self.assertRaises(g.Reject):
                measure.compiler_proof(self.src, "9.12.5", scratch)
        self.assertNotIn(["./probe"], commands)

    def test_smoke_rejects_nonempty_scratch_before_execution(self):
        scratch = self.base / "scratch"
        scratch.mkdir()
        (scratch / "probe").write_bytes(b"preexisting")
        with patch.object(measure, "MEASURED_PREFIX", self.src), patch.object(
            measure.subprocess, "run"
        ) as execute:
            with self.assertRaises(g.Reject):
                measure.compiler_proof(self.src, "9.12.5", scratch)
        execute.assert_not_called()

    def test_measure_rejects_unqualified_version_before_identity(self):
        with patch.dict(os.environ, {"GITHUB_SHA": "a" * 40}), patch.object(
            measure, "require_native_context"
        ), patch.object(
            measure.bundle, "identity", side_effect=AssertionError("identity called")
        ):
            with self.assertRaises(g.Reject):
                measure.measure("9.14.2")

    def test_measure_context_rejects_non_ci_before_work(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(g.Reject):
            measure.require_native_context()

    def test_same_bytes_not_trusted_without_receipt(self):
        with self.assertRaises(g.Reject):
            g.restore_outer(self.raw, self.dst, self.ident, {})

    def test_extra_source_record_field(self):
        self.rewrite(lambda m, d: self.find(d, "lib/package").update(uid=0))
        self.assert_reject()


if __name__ == "__main__":
    unittest.main(verbosity=2)
