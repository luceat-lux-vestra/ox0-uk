"""Proposed isolated protected-main diagnostic; no artifact publication.

Only a dedicated disposable GitHub-hosted Linux runner may execute this.
It restores the original compiler even if the tentative round-trip fails.
No permanent repository, cache, or external service writes are involved.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import ghc_bundle as bundle

WORKFLOW = ".github/workflows/ghc-bundle-measure.yml"
# This is the observed fixed experimental tuple, not a managed release pin.
# The workflow resolver still decides whether that tuple is eligible.
MEASURED_GHC = "9.12.5"
MEASURED_PREFIX = Path("/usr/local/.ghcup/ghc") / MEASURED_GHC
GHC_BIN = str(MEASURED_PREFIX / "bin" / f"ghc-{MEASURED_GHC}")
GHC_PKG_BIN = str(MEASURED_PREFIX / "bin" / f"ghc-pkg-{MEASURED_GHC}")


def require_native_context():
    env = os.environ
    expected = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REF_PROTECTED": "true",
        "GITHUB_REPOSITORY": "luceat-lux-vestra/ox0-uk",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
        "GITHUB_WORKFLOW_REF": (
            f"{env.get('GITHUB_REPOSITORY', '')}/{WORKFLOW}@refs/heads/main"
        ),
    }
    if sys.platform != "linux" or any(env.get(k) != v for k, v in expected.items()):
        raise bundle.Reject("refuse diagnostic outside dedicated main runner")
    distro = {}
    for line in Path("/etc/os-release").read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            distro[key] = value.strip('"')
    if distro.get("ID") != "ubuntu" or distro.get("VERSION_ID") != "26.04":
        raise bundle.Reject("runner image not qualified for bounded measurement")


def report(**values):
    print(json.dumps(values, sort_keys=True), flush=True)


def compiler_proof(prefix, ghc, scratch):
    if prefix != MEASURED_PREFIX or ghc != MEASURED_GHC:
        raise bundle.Reject("compiler command outside measured tuple")
    if scratch.resolve(strict=True) != scratch or not scratch.is_dir() or any(scratch.iterdir()):
        raise bundle.Reject("compiler smoke requires an empty real scratch directory")

    # All command shapes are literal argv lists. Compiler paths derive only
    # from the fixed measured tuple; no input can choose an executable or flag.
    before = time.monotonic()
    version = subprocess.run(
        [GHC_BIN, "--numeric-version"], cwd=scratch, capture_output=True,
        text=True, check=True, timeout=120, shell=False,
    ).stdout.strip()
    if version != MEASURED_GHC:
        raise bundle.Reject("actual compiler version mismatch")
    libdir = Path(subprocess.run(
        [GHC_BIN, "--print-libdir"], cwd=scratch, capture_output=True,
        text=True, check=True, timeout=120, shell=False,
    ).stdout.strip()).resolve(strict=True)
    if not libdir.is_relative_to(MEASURED_PREFIX):
        raise bundle.Reject("compiler uses a libdir outside selected prefix")
    subprocess.run(
        [GHC_PKG_BIN, "check"], cwd=scratch, capture_output=True,
        text=True, check=True, timeout=120, shell=False,
    )
    packages = subprocess.run(
        [GHC_PKG_BIN, "list", "--simple-output"], cwd=scratch,
        capture_output=True, text=True, check=True, timeout=120, shell=False,
    ).stdout.strip()
    with (scratch / "Main.hs").open("x") as source:
        source.write('module Main where\nmain :: IO ()\nmain = putStrLn "ghc-bundle-ok"\n')
    subprocess.run(
        [GHC_BIN, "-Wall", "-Werror", "Main.hs", "-o", "probe"],
        cwd=scratch, capture_output=True, text=True, check=True,
        timeout=120, shell=False,
    )
    executable = scratch / "probe"
    info = bundle.require_regular(executable)
    if not info.st_mode & 0o100 or info.st_size == 0:
        raise bundle.Reject("smoke output is not a regular executable")
    output = subprocess.run(
        ["./probe"], cwd=scratch, capture_output=True, text=True,
        check=True, timeout=120, shell=False,
    ).stdout.strip()
    if output != "ghc-bundle-ok":
        raise bundle.Reject("native smoke binary returned unexpected output")
    report(phase="compiler_smoke", seconds=round(time.monotonic()-before, 3))
    return {"libdir": str(libdir),
            "packages_sha256": hashlib.sha256(packages.encode()).hexdigest()}


def path_identity(path):
    """Identify a directory entry itself, including an unexpected symlink."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def restore_original(prefix, candidate, original_identity, measured_identity):
    """Restore the original by identity; never delete an unknown entry."""
    current = path_identity(prefix)
    if current == original_identity:
        return
    if path_identity(candidate) != original_identity:
        raise bundle.Reject("original compiler identity unavailable; preserve recovery paths")
    if current is None:
        bundle.install_no_replace(candidate, prefix)
    else:
        # Preserve even an unexpected directory/link in the private recovery
        # slot. No unlink, traversal or overwrite of the unexpected object.
        bundle.exchange_paths(candidate, prefix)
    if path_identity(prefix) != original_identity:
        raise bundle.Reject("original compiler restoration could not be verified")
    report(phase="original_compiler_restored", result="PASS")
    if current != measured_identity or path_identity(candidate) != current:
        raise bundle.Reject("unexpected destination; original restored, recovery paths preserved")


def measure_staged_roundtrip(prefix, root, outer, ident, proof, original):
    # Fully verify and stage while the original compiler remains untouched.
    original_identity = path_identity(prefix)
    if original_identity is None or original_identity[2] != stat.S_IFDIR:
        raise bundle.Reject("original compiler is not a real directory")
    recovery = Path(tempfile.mkdtemp(prefix=".ghc-measure-", dir=prefix.parent))
    candidate = recovery / "candidate"
    measured_identity = None
    before = time.monotonic()
    try:
        bundle.restore_outer(outer, candidate, ident, proof)
        measured_identity = path_identity(candidate)
        if measured_identity is None or measured_identity[2] != stat.S_IFDIR:
            raise bundle.Reject("verified candidate directory unavailable")
        if path_identity(prefix) != original_identity:
            raise bundle.Reject("original compiler identity changed before measurement")
        try:
            # Both full trees exist before swapping. No missing prefix
            # window; the original becomes the private recovery entry.
            bundle.exchange_paths(prefix, candidate)
            if (path_identity(prefix) != measured_identity
                    or path_identity(candidate) != original_identity):
                raise bundle.Reject("atomic exchange identity mismatch")
            report(phase="local_restore", seconds=round(time.monotonic()-before, 3))
            restored_smoke = root / "restored-smoke"
            restored_smoke.mkdir()
            recovered = compiler_proof(prefix, ident["ghc"], restored_smoke)
            if (path_identity(prefix) != measured_identity
                    or path_identity(candidate) != original_identity):
                raise bundle.Reject("compiler exchange identity changed during smoke")
            if original != recovered:
                raise bundle.Reject("compiler proof differs after round-trip")
            report(phase="native_same_prefix_smoke", result="PASS", **recovered)
        finally:
            # Reconcile even if the exchange itself raised after completion.
            restore_original(prefix, candidate, original_identity, measured_identity)
    finally:
        # Cleanup only after original restoration, and only the exact measured
        # directory. If verification/restoration failed ambiguously or another
        # object was moved to recovery, leave it intact for diagnostics.
        if (measured_identity is not None
                and path_identity(prefix) == original_identity
                and path_identity(candidate) == measured_identity):
            shutil.rmtree(candidate)
        if not any(recovery.iterdir()):
            recovery.rmdir()
        else:
            report(phase="recovery_preserved", result="FAIL")


def measure(ghc):
    require_native_context()
    if ghc != MEASURED_GHC:
        raise bundle.Reject("unqualified measured compiler version")
    ident = bundle.identity(ghc, "X64", "ubuntu-26.04", os.environ["GITHUB_SHA"])
    prefix = Path(ident["prefix"])
    if prefix.resolve(strict=True) != prefix or not prefix.is_dir():
        raise bundle.Reject("compiler prefix is not exact real path")
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as tmp:
        root = Path(tmp)
        original_smoke = root / "original-smoke"
        original_smoke.mkdir()
        original = compiler_proof(prefix, ghc, original_smoke)
        payload = root / "compiler.zip"
        installed = sum(r["size"] for r in bundle.sorted_records(prefix)
                        if r["k"] == "f")
        report(phase="source_size", installed_bytes=installed,
               installed_cap=bundle.MAX_INSTALLED, transfer_cap=bundle.MAX_RAW)
        t0 = time.monotonic()
        try:
            bundle.seal(prefix, payload, ident)
        except bundle.BudgetExceeded as exc:
            report(phase="seal", result="NO_ADOPTION", reason=str(exc),
                   seconds=round(time.monotonic()-t0, 3))
            return
        report(phase="seal", seconds=round(time.monotonic()-t0, 3),
               installed_bytes=installed, payload_bytes=payload.stat().st_size)
        # Model outer raw artifact transport using a single stored entry.
        # This is not an uploaded artifact or a provider digest.
        outer = root / "raw.zip"
        with zipfile.ZipFile(outer, "x", compression=zipfile.ZIP_STORED) as archive:
            archive.write(payload, "compiler.zip")
        size = outer.stat().st_size
        if size > bundle.MAX_RAW:
            report(phase="local_raw_zip", result="NO_ADOPTION", bytes=size,
                   provider_artifact=False)
            return
        with outer.open("rb") as handle:
            digest = bundle.digest_stream(handle, None, size, bundle.MAX_RAW)
        proof = {"size": size, "digest": f"sha256:{digest}"}
        report(phase="local_raw_zip", bytes=size, provider_artifact=False)

        measure_staged_roundtrip(prefix, root, outer, ident, proof, original)

def main():
    args = argparse.ArgumentParser()
    args.add_argument("ghc")
    measure(args.parse_args().ghc)


if __name__ == "__main__":
    main()
