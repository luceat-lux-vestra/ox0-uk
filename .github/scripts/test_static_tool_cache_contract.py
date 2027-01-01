from __future__ import annotations
import json, struct, tempfile, unittest
from pathlib import Path
from unittest import mock
import static_tool_cache_contract as c

class CacheContract(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.d=self.root/'tools'; self.d.mkdir()
        self.f=self.root/'freeze'; self.f.write_text('constraints: hlint ==3.10,\n             base ==4.21.0.0\n')
        self.i=c.identity("lts-25.3","9.12.5","X64",self.f)
        self.calls=[]
        for x in c.TOOLS: self.elf(x)

    def tearDown(self): self.tmp.cleanup()
    def elf(self,x,machine=62):
        raw=bytearray(64)
        raw[:7]=b'\x7fELF\x02\x01\x01'
        struct.pack_into('<HH',raw,16,3,machine)
        p=self.d/x; p.write_bytes(raw+x.encode()); p.chmod(0o700)
    def ver(self,t,p):
        self.calls.append(t)
        return {"hlint":"HLint v3.10, (C) Neil Mitchell","weeder":"weeder version 2.11.0","stan":"\x1b[94m\x1b[1mStan v0.2.1.0\x1b[0m"}[t]
    def sealed(self):
        c.seal(self.d,self.i,version=self.ver)
        self.calls.clear()

    def test_roundtrip(self):
        self.sealed(); c.verify(self.d,self.i,version=self.ver)
        self.assertEqual(self.calls,list(c.TOOLS))
    def test_metadata_only_inspection_never_executes_cache_or_ghc(self):
        self.sealed()
        argv = ["inspect", str(self.d), "lts-25.3", "9.12.5", "X64", str(self.f)]
        with (mock.patch("platform.system", return_value="Linux"),
              mock.patch("platform.machine", return_value="x86_64"),
              mock.patch.object(c.subprocess, "check_output", side_effect=AssertionError("unexpected compiler")),
              mock.patch.object(c.subprocess, "run", side_effect=AssertionError("unexpected executable"))):
            c.main(argv)
        self.assertEqual(self.calls, [])

    def test_full_consumer_still_requires_actual_compiler(self):
        self.sealed()
        argv = ["verify", str(self.d), "lts-25.3", "9.12.5", "X64", str(self.f)]
        with (mock.patch("platform.system", return_value="Linux"),
              mock.patch("platform.machine", return_value="x86_64"),
              mock.patch.object(c.shutil, "which", return_value="/opt/ghc/bin/ghc"),
              mock.patch.object(c.subprocess, "check_output", return_value="9.10.3\n"),
              mock.patch.object(c.subprocess, "run", side_effect=AssertionError("unexpected executable")),
              self.assertRaisesRegex(SystemExit, "actual compiler mismatch")):
            c.main(argv)
        self.assertEqual(self.calls, [])

    def test_eligibility_does_not_require_installed_compiler(self):
        argv = ["eligible", str(self.d), "lts-25.3", "9.12.5", "X64", str(self.f)]
        with (mock.patch("platform.system", return_value="Linux"),
              mock.patch("platform.machine", return_value="x86_64"),
              mock.patch.object(c.subprocess, "check_output", side_effect=AssertionError("unexpected compiler"))):
            c.main(argv)

    def test_empty_cache_fails_before_run(self):
        for p in self.d.iterdir(): p.unlink()
        with self.assertRaises(c.Invalid): c.verify(self.d,self.i,version=self.ver)
        self.assertEqual(self.calls,[])
    def test_missing_one_fails_before_run(self):
        self.sealed(); (self.d/'stan').unlink()
        with self.assertRaises(c.Invalid): c.verify(self.d,self.i,version=self.ver)
        self.assertEqual(self.calls,[])
    def test_extra_file_rejected(self):
        self.sealed(); (self.d/'rogue').touch()
        with self.assertRaises(c.Invalid): c.verify(self.d,self.i,version=self.ver)
        self.assertEqual(self.calls,[])
    def test_wrong_arch_rejected(self):
        self.sealed(); self.elf('weeder',183)
        with self.assertRaises(c.Invalid): c.verify(self.d,self.i,version=self.ver)
        self.assertEqual(self.calls,[])
    def test_non_executable_rejected(self):
        self.sealed(); (self.d/'hlint').chmod(0o600)
        with self.assertRaises(c.Invalid): c.verify(self.d,self.i,version=self.ver)
        self.assertEqual(self.calls,[])
    def test_symlink_rejected(self):
        self.sealed(); (self.d/'stan').unlink(); (self.d/'stan').symlink_to('hlint')
        with self.assertRaises(c.Invalid): c.verify(self.d,self.i,version=self.ver)
        self.assertEqual(self.calls,[])
    def test_corrupt_binary_rejected(self):
        self.sealed()
        with (self.d/'hlint').open('ab') as w: w.write(b'bad')
        with self.assertRaises(c.Invalid): c.verify(self.d,self.i,version=self.ver)
        self.assertEqual(self.calls,[])
    def test_manifest_tamper_rejected(self):
        self.sealed(); m=self.d/'manifest.json'; text=json.loads(m.read_text())
        text["identity"]["snapshot"]="lts-25.2"; m.write_text(json.dumps(text))
        with self.assertRaises(c.Invalid): c.verify(self.d,self.i,version=self.ver)
        self.assertEqual(self.calls,[])
    def test_freeze_changed_rejected(self):
        self.sealed(); self.f.write_text(self.f.read_text()+'foo ==2\n')
        wrong=c.identity("lts-25.3","9.12.5","X64",self.f)
        with self.assertRaises(c.Invalid): c.verify(self.d,wrong,version=self.ver)
        self.assertEqual(self.calls,[])
    def test_bad_version_rejected(self):
        self.sealed()
        def bad(t,p): return "HLint v4.0" if t=="hlint" else self.ver(t,p)
        with self.assertRaises(c.Invalid): c.verify(self.d,self.i,version=bad)
    def test_incomplete_seal_never_creates_manifest(self):
        (self.d/'stan').unlink()
        with self.assertRaises(c.Invalid): c.seal(self.d,self.i,version=self.ver)
        self.assertFalse((self.d/'manifest.json').exists())
    def test_non_ascii_version_digits_are_not_accepted(self):
        with self.assertRaises(c.Invalid):
            c.assert_version("hlint", "HLint v３.１０, test")
        with self.assertRaises(c.Unsupported):
            c.identity("lts-25.３", "9.12.5", "X64", self.f)

    def test_unqualified_fallback_and_pin_drift_are_fresh_only(self):
        with self.assertRaises(c.Unsupported): c.identity("lts-24.73","9.10.3","X64",self.f)
        self.f.write_text('constraints: hlint ==3.11,\n')
        with self.assertRaises(c.Unsupported): c.identity("lts-25.3","9.12.5","X64",self.f)

if __name__ == '__main__': unittest.main()
