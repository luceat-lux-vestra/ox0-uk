#!/usr/bin/env python3
"""Exact static-tool cache integrity; main is the trusted producer.

A manifest/hash detects corruption, not an adversarial signature. Inspecting
bytes alone is not runtime qualification; consumers must verify actual compiler
and tool versions and execute the native analyzers.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import re
import shutil
import stat
import struct
import subprocess
from pathlib import Path

TOOLS = ("hlint", "weeder", "stan")
MANIFEST = "manifest.json"
# Actual successful GHC 9.12.5 run 51818380258. Other GHC versions stay fresh-only.
PINNED = {"hlint": "3.10", "weeder": "2.11.0", "stan": "0.2.1.0"}
ELF_MACHINE = {"X64": 62, "ARM64": 183}
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
VERSIONS = {
    "hlint": re.compile(r"^HLint v(\d+(?:\.\d+)+)(?:,|\s|$)", re.ASCII),
    "weeder": re.compile(r"^weeder version (\d+(?:\.\d+)+)(?:\s|$)", re.ASCII),
    "stan": re.compile(r"^Stan v(\d+(?:\.\d+)+)(?:\s|$)", re.ASCII),
}

class Invalid(ValueError):
    pass

class Unsupported(Invalid):
    pass

def digest(p: Path) -> str:
    with p.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()

def identity(snapshot: str, ghc: str, arch: str, freeze: Path) -> dict:
    if ghc != "9.12.5" or arch not in ELF_MACHINE or not re.fullmatch(r"lts-25\.\d+", snapshot, re.ASCII):
        raise Unsupported("unsupported cache tuple; keep fresh-install path")
    raw = freeze.read_text()
    if not re.search(r"(?:^|[\s,])hlint\s*==\s*3\.10\s*(?:,|$)", raw, re.M):
        raise Unsupported("HLint pin is not present in resolved freeze; keep fresh-install path")
    return {"schema": 1, "snapshot": snapshot, "ghc": ghc, "arch": arch,
            "freeze_sha256": digest(freeze), "tool_versions": PINNED.copy()}

def check_directory(directory: Path, expected: set[str]) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise Invalid("cache directory is not a real directory")
    if {p.name for p in directory.iterdir()} != expected:
        raise Invalid("missing/unexpected cache entries")

def executable_hash(p: Path, arch: str) -> str:
    s = p.lstat()
    if not stat.S_ISREG(s.st_mode) or not (s.st_mode & stat.S_IXUSR):
        raise Invalid("not a regular executable: "+p.name)
    with p.open("rb") as handle:
        header = handle.read(64)
    if len(header) != 64 or header[:4] != b"\x7fELF" or header[4:6] != b"\x02\x01" or header[6] != 1:
        raise Invalid("not a 64-bit little-endian ELF: "+p.name)
    kind, machine = struct.unpack_from("<HH", header, 16)
    if kind not in (2, 3) or machine != ELF_MACHINE[arch]:
        raise Invalid("wrong ELF architecture/type: "+p.name)
    return digest(p)

def command_version(tool: str, p: Path) -> str:
    result = subprocess.run([str(p.resolve()), "--version"], check=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=15, text=True)
    return result.stdout

def assert_version(tool: str, raw: str) -> None:
    line = ANSI.sub("", raw).strip().splitlines()[0] if raw.strip() else ""
    match = VERSIONS[tool].match(line)
    if not match or match.group(1) != PINNED[tool]:
        raise Invalid("unexpected or unparseable version: "+tool)

def want_outputs(directory: Path, ident: dict) -> dict:
    return {t: executable_hash(directory/t, ident["arch"]) for t in TOOLS}

def manifest_data(ident: dict, hashes: dict) -> dict:
    return {"identity": ident, "hashes": hashes}

def seal(directory: Path, ident: dict, *, version=command_version) -> None:
    # Seal validates bytes and version only; the workflow MUST separately
    # gate publication on successful real analyzer execution.
    check_directory(directory, set(TOOLS))
    hashes = want_outputs(directory, ident)
    for t in TOOLS:
        assert_version(t, version(t, directory/t))
    (directory/MANIFEST).write_text(json.dumps(manifest_data(ident, hashes), sort_keys=True)+"\n")

def inspect(directory: Path, ident: dict) -> None:
    """Check all bytes and identity without invoking cache executables."""
    check_directory(directory, {*TOOLS, MANIFEST})
    meta = directory/MANIFEST
    if meta.is_symlink() or not stat.S_ISREG(meta.lstat().st_mode) or meta.stat().st_size > 32768:
        raise Invalid("invalid manifest")
    hashes = want_outputs(directory, ident)
    # Check all cached bytes, exact tuple, and manifest before invoking anything.
    if json.loads(meta.read_text()) != manifest_data(ident, hashes):
        raise Invalid("cache manifest/identity/hash mismatch")


def verify(directory: Path, ident: dict, *, version=command_version) -> None:
    inspect(directory, ident)
    for t in TOOLS:
        assert_version(t, version(t, directory/t))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("eligible", "inspect", "seal", "verify"))
    ap.add_argument("directory", type=Path)
    ap.add_argument("snapshot")
    ap.add_argument("ghc")
    ap.add_argument("arch", choices=ELF_MACHINE)
    ap.add_argument("freeze", type=Path)
    ns = ap.parse_args(argv)
    try:
        # Linux-only. The metadata-only seed path can inspect an existing
        # exact cache before installing GHC; sealing or consuming still requires
        # the actual exact compiler and all tool version commands.
        import platform
        host_arch={"x86_64":"X64","aarch64":"ARM64"}.get(platform.machine())
        if platform.system()!="Linux" or host_arch!=ns.arch:
            raise Invalid("actual host architecture/OS mismatch")
        ident = identity(ns.snapshot, ns.ghc, ns.arch, ns.freeze)
        if ns.mode == "inspect":
            inspect(ns.directory, ident)
        elif ns.mode != "eligible":
            compiler = shutil.which("ghc")
            if not compiler or not Path(compiler).is_absolute():
                raise Invalid("actual compiler not found")
            if subprocess.check_output([compiler, "--numeric-version"], text=True, timeout=15).strip() != ns.ghc:
                raise Invalid("actual compiler mismatch")
            (seal if ns.mode == "seal" else verify)(ns.directory, ident)
    except Unsupported as exc:
        if ns.mode == "eligible":
            import sys
            print("FRESH_ONLY: "+str(exc), file=sys.stderr)
            raise SystemExit(3) from None
        raise SystemExit("INVALID_STATIC_TOOLS_CACHE: "+str(exc)) from None
    except (OSError, ValueError, subprocess.SubprocessError, IndexError) as exc:
        raise SystemExit("INVALID_STATIC_TOOLS_CACHE: "+str(exc)) from None
    print({"eligible": "STATIC_TOOLS_TUPLE_ELIGIBLE",
           "inspect": "STATIC_TOOLS_CACHE_BYTES_VALID",
           "seal": "STATIC_TOOLS_CACHE_SEALED",
           "verify": "STATIC_TOOLS_CACHE_RUNTIME_VALID"}[ns.mode])

if __name__ == "__main__":
    main()
