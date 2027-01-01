"""Exact static-tool bundle integrity; main is the trusted producer.

A manifest/hash detects corruption, not an adversarial signature. The separate
artifact contract verifies successful main provenance and raw archive bytes
before extraction. Inspecting alone is not runtime qualification; consumers
must verify actual compiler/tool versions and execute the native analyzers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import struct
import subprocess
import sys
from pathlib import Path

TOOLS = ("hlint", "weeder", "stan")
MANIFEST = "manifest.json"
REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_SLOTS = {"cache": "ox0-static-tools", "fresh": "ox0-static-tools-fresh"}
# Actual successful GHC 9.12.5 run 51818380258. Other GHC versions stay fresh-only.
VERSION_PARTS = {"hlint": (3, 10), "weeder": (2, 11, 0), "stan": (0, 2, 1, 0)}
PINNED = {tool: ".".join(map(str, parts)) for tool, parts in VERSION_PARTS.items()}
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


def repository_freeze() -> Path:
    """Use only the resolver-produced freeze inside this repository."""
    freeze = REPO_ROOT / "curation" / "cabal.project.freeze"
    if freeze.parent.resolve() != REPO_ROOT / "curation" or freeze.is_symlink():
        raise Invalid("freeze must be inside the repository, not a symlink")
    if not freeze.is_file():
        raise Invalid("resolver-generated Cabal freeze is missing or invalid")
    return freeze


def cache_directory(slot: str) -> Path:
    """Select a fixed child of the native job's isolated temporary directory."""
    raw = os.environ.get("RUNNER_TEMP")
    if not raw or not Path(raw).is_absolute():
        raise Invalid("RUNNER_TEMP must be an existing absolute directory")
    root = Path(raw).resolve(strict=True)
    if not root.is_dir():
        raise Invalid("RUNNER_TEMP must be an existing absolute directory")
    directory = root / CACHE_SLOTS[slot]
    if directory.is_symlink():
        raise Invalid("cache slot must not be a symlink")
    return directory


def freeze_constraint_entries(freeze: str) -> list[str]:
    """Read the comma-separated Stackage constraints field, excluding comments."""
    uncommented = "\n".join(
        filter(str.strip, (raw.partition("--")[0] for raw in freeze.splitlines()))
    )
    fields = re.findall(r"(?m)^constraints:([^\n]*(?:\n[ \t]+[^\n]*)*)", uncommented)
    return [
        entry.strip() for field in fields for entry in field.split(",") if entry.strip()
    ]


def validate_pinned_constraints(freeze: str) -> None:
    """Reject incompatible explicit pins; Stackage may omit external tools."""
    entries = freeze_constraint_entries(freeze)
    for tool, version in PINNED.items():
        # Match complete package names, including Cabal's any. qualifier.
        pattern = re.compile(rf"(?:any\.)?{re.escape(tool)}(?=[ \t<>=])[ \t]*(.+)")
        explicit = [
            match.group(1) for entry in entries if (match := pattern.fullmatch(entry))
        ]
        if not explicit:
            if tool == "hlint":
                raise Unsupported("HLint pin is missing from the resolved freeze")
            # Weeder and Stan are not in the verified Stackage LTS; their
            # explicit installation pins are independently qualified by CI.
            continue
        exact = rf"==\s*{re.escape(version)}"
        if any(not re.fullmatch(exact, item.strip()) for item in explicit):
            raise Unsupported(f"Conflicting {tool} constraint; keep fresh-install path")


def identity(snapshot: str, ghc: str, arch: str, freeze: Path) -> dict:
    if (
        ghc != "9.12.5"
        or arch not in ELF_MACHINE
        or not re.fullmatch(r"lts-25\.\d+", snapshot, re.ASCII)
    ):
        raise Unsupported("unsupported cache tuple; keep fresh-install path")
    raw = freeze.read_bytes()
    validate_pinned_constraints(raw.decode("utf-8"))
    return {
        "schema": 1,
        "snapshot": snapshot,
        "ghc": ghc,
        "arch": arch,
        "freeze_sha256": hashlib.sha256(raw).hexdigest(),
        "tool_versions": PINNED.copy(),
    }


def check_directory(directory: Path, expected: set[str]) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise Invalid("cache directory is not a real directory")
    if {p.name for p in directory.iterdir()} != expected:
        raise Invalid("missing/unexpected cache entries")


def executable_hash(p: Path, arch: str) -> str:
    s = p.lstat()
    if not stat.S_ISREG(s.st_mode) or not (s.st_mode & stat.S_IXUSR):
        raise Invalid("not a regular executable: " + p.name)
    with p.open("rb") as handle:
        header = handle.read(64)
        if (
            len(header) != 64
            or header[:4] != b"\x7fELF"
            or header[4:6] != b"\x02\x01"
            or header[6] != 1
        ):
            raise Invalid("not a 64-bit little-endian ELF: " + p.name)
        kind, machine = struct.unpack_from("<HH", header, 16)
        if kind not in (2, 3) or machine != ELF_MACHINE[arch]:
            raise Invalid("wrong ELF architecture/type: " + p.name)
        handle.seek(0)
        return hashlib.file_digest(handle, "sha256").hexdigest()


def command_version(tool: str, p: Path) -> str:
    # Callers check the fixed cache slot, file type and (on restore) every
    # manifest digest before requesting a tool's literal --version receipt.
    if tool not in TOOLS or p.name != tool or p.is_symlink():
        raise Invalid("unexpected static tool executable")
    result = subprocess.run(
        [str(p.resolve()), "--version"],
        check=True,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=15,
        text=True,
    )
    return result.stdout


def assert_version(tool: str, raw: str) -> None:
    line = ANSI.sub("", raw).strip().splitlines()[0] if raw.strip() else ""
    match = VERSIONS[tool].match(line)
    if not match or match.group(1) != PINNED[tool]:
        raise Invalid("unexpected or unparseable version: " + tool)


def want_outputs(directory: Path, ident: dict) -> dict:
    return {t: executable_hash(directory / t, ident["arch"]) for t in TOOLS}


def manifest_data(ident: dict, hashes: dict) -> dict:
    return {"identity": ident, "hashes": hashes}


def seal(directory: Path, ident: dict, *, version=command_version) -> None:
    # Seal validates bytes and version only; the workflow MUST separately
    # gate publication on successful real analyzer execution.
    check_directory(directory, set(TOOLS))
    hashes = want_outputs(directory, ident)
    for t in TOOLS:
        assert_version(t, version(t, directory / t))
    (directory / MANIFEST).write_text(
        json.dumps(manifest_data(ident, hashes), sort_keys=True) + "\n"
    )


def inspect(directory: Path, ident: dict) -> None:
    """Check all bytes and identity without invoking cache executables."""
    check_directory(directory, {*TOOLS, MANIFEST})
    meta = directory / MANIFEST
    if (
        meta.is_symlink()
        or not stat.S_ISREG(meta.lstat().st_mode)
        or meta.stat().st_size > 32768
    ):
        raise Invalid("invalid manifest")
    hashes = want_outputs(directory, ident)
    # Check all cached bytes, exact tuple, and manifest before invoking anything.
    if json.loads(meta.read_text()) != manifest_data(ident, hashes):
        raise Invalid("cache manifest/identity/hash mismatch")


def verify(directory: Path, ident: dict, *, version=command_version) -> None:
    inspect(directory, ident)
    for t in TOOLS:
        assert_version(t, version(t, directory / t))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("eligible", "inspect", "seal", "verify"))
    ap.add_argument("slot", choices=CACHE_SLOTS)
    ap.add_argument("snapshot")
    ap.add_argument("ghc")
    ap.add_argument("arch", choices=ELF_MACHINE)
    ns = ap.parse_args(argv)
    try:
        # Linux-only. The metadata-only seed path can inspect an existing
        # exact cache before installing GHC; sealing or consuming still requires
        # the actual exact compiler and all tool version commands.
        host_arch = {"x86_64": "X64", "aarch64": "ARM64"}.get(platform.machine())
        if platform.system() != "Linux" or host_arch != ns.arch:
            raise Invalid("actual host architecture/OS mismatch")
        ident = identity(ns.snapshot, ns.ghc, ns.arch, repository_freeze())
        if ns.mode == "inspect":
            inspect(cache_directory(ns.slot), ident)
        elif ns.mode != "eligible":
            compiler = shutil.which("ghc")
            if not compiler or not Path(compiler).is_absolute():
                raise Invalid("actual compiler not found")
            if (
                subprocess.check_output(
                    [compiler, "--numeric-version"], text=True, timeout=15, shell=False
                ).strip()
                != ns.ghc
            ):
                raise Invalid("actual compiler mismatch")
            (seal if ns.mode == "seal" else verify)(cache_directory(ns.slot), ident)
    except Unsupported as exc:
        if ns.mode == "eligible":
            print("FRESH_ONLY: " + str(exc), file=sys.stderr)
            raise SystemExit(3) from None
        raise SystemExit("INVALID_STATIC_TOOLS_CACHE: " + str(exc)) from None
    except (OSError, ValueError, subprocess.SubprocessError, IndexError) as exc:
        raise SystemExit("INVALID_STATIC_TOOLS_CACHE: " + str(exc)) from None
    print(
        {
            "eligible": "STATIC_TOOLS_TUPLE_ELIGIBLE",
            "inspect": "STATIC_TOOLS_CACHE_BYTES_VALID",
            "seal": "STATIC_TOOLS_CACHE_SEALED",
            "verify": "STATIC_TOOLS_CACHE_RUNTIME_VALID",
        }[ns.mode]
    )


if __name__ == "__main__":
    main()
