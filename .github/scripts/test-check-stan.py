"""Exercise the Stan gate through its actual CLI, using an inert Stan fixture."""

from pathlib import Path
import json
import re
import subprocess
import sys
import tempfile
import unittest


GATE = Path(__file__).with_name("check-stan.py").resolve()


class StanGateTests(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.workdir / "src").mkdir()
        (self.workdir / "src/Main.hs").touch()
        (self.workdir / ".stan.toml").write_text('[[ignore]]\nid = "known-id"\n')
        self.stan = self.workdir / "stan"
        self.stan.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "from pathlib import Path\n"
            "sys.stdout.buffer.write(Path('stdout').read_bytes())\n"
            "sys.stderr.buffer.write(Path('stderr').read_bytes())\n"
            "sys.exit(int(Path('exit').read_text()))\n"
        )
        self.stan.chmod(0o700)

    def clean_report(self):
        return {
            "modulesNum": 1,
            "inspections": ["STAN-0213"],
            "fileMap": [["src/Main.hs", {"path": "src/Main.hs", "observations": []}]],
            "observations": [],
            "ignoredObservations": [{"file": "src/Main.hs", "id": "known-id"}],
        }

    def run_gate(self, stdout, *, stderr=b"", status=0):
        if isinstance(stdout, dict):
            stdout = json.dumps(stdout).encode()
        (self.workdir / "stdout").write_bytes(stdout)
        (self.workdir / "stderr").write_bytes(stderr)
        (self.workdir / "exit").write_text(str(status))
        return subprocess.run(
            [sys.executable, str(GATE), str(self.stan), "src"],
            cwd=self.workdir, text=True, capture_output=True, check=False,
        )

    def test_configured_ignore_metadata_is_not_a_finding(self):
        result = self.run_gate(self.clean_report())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1 configured ignores", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_clean_report_preserves_stan_warnings(self):
        result = self.run_gate(self.clean_report(), stderr=b"Stan HIE warning\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Stan passed", result.stdout)
        self.assertEqual(result.stderr, "Stan stderr (tail): Stan HIE warning\\n\n")

    def test_nonzero_with_complete_report_preserves_diagnostics(self):
        report = self.clean_report()
        finding = {"file": "src/Main.hs", "id": "new-report"}
        report["observations"] = [finding]
        report["fileMap"][0][1]["observations"] = [finding]
        result = self.run_gate(report, stderr=b"Analysis completed with findings", status=2)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Stan passed", result.stdout)
        self.assertIn("Stan exited with status 2", result.stderr)
        self.assertIn("Stan stdout (tail): {", result.stderr)
        self.assertIn("new-report", result.stderr)
        self.assertIn("Stan stderr (tail): Analysis completed with findings", result.stderr)

    def test_active_findings_are_still_rejected(self):
        report = self.clean_report()
        report["observations"] = [{"file": "src/Main.hs", "id": "new-report"}]
        result = self.run_gate(report)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Stan reported findings", result.stderr)
        self.assertNotIn("Stan passed", result.stdout)

    def test_long_findings_keep_the_summary_start(self):
        report = self.clean_report()
        report["observations"] = [
            {"file": "src/Main.hs", "id": "first-finding"},
            {"file": "src/Main.hs", "id": "later-" + "n" * 5000},
        ]
        result = self.run_gate(report)
        self.assertEqual(result.returncode, 1)
        headline = result.stderr.splitlines()[0]
        self.assertIn("Stan reported findings:", headline)
        self.assertIn("first-finding", headline)
        self.assertIn("[truncated]", headline)

    def test_stderr_excerpt_does_not_cut_escape_sequences(self):
        result = self.run_gate(self.clean_report(), stderr=b"\x01" * 4096 + b"done")
        self.assertEqual(result.returncode, 0, result.stderr)
        prefix = "Stan stderr (tail) [truncated]: "
        (line,) = result.stderr.splitlines()
        self.assertTrue(line.startswith(prefix))
        excerpt = line[len(prefix):]
        self.assertLessEqual(len(excerpt), 2048)
        decoded = json.loads('"' + excerpt + '"')
        self.assertTrue(decoded.endswith("done"))
        self.assertEqual(set(decoded[:-4]), {"\x01"})

    def test_incomplete_inventory_is_still_rejected(self):
        report = self.clean_report()
        report["fileMap"][0][0] = "src/Other.hs"
        report["fileMap"][0][1]["path"] = "src/Other.hs"
        result = self.run_gate(report)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Stan source coverage mismatch", result.stderr)

    def test_malformed_report_preserves_bounded_tool_context(self):
        result = self.run_gate(b"not json", stderr=b"rendering interrupted")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Stan stdout (tail): not json", result.stderr)
        self.assertIn("Stan stderr (tail): rendering interrupted", result.stderr)

    def test_nonzero_exit_preserves_escaped_and_bounded_streams(self):
        result = self.run_gate(
            b"A" * 4096 + b"\nlast stdout\x00\xff",
            stderr=b"B" * 4096 + b"\r\nlast stderr\x1b",
            status=2,
        )
        self.assertEqual(result.returncode, 1)
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 3, result.stderr)
        self.assertIn("Stan exited with status 2", lines[0])
        self.assertRegex(lines[1], re.escape(r"\nlast stdout\u0000\ufffd") + "$")
        self.assertRegex(lines[2], re.escape(r"\r\nlast stderr\u001b") + "$")
        for line, label in zip(lines[1:], ("stdout", "stderr")):
            prefix = f"Stan {label} (tail) [truncated]: "
            self.assertTrue(line.startswith(prefix))
            self.assertLessEqual(len(line) - len(prefix), 2048)


if __name__ == "__main__":
    unittest.main()
