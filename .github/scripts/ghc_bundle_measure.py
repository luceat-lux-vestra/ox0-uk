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

        backup_root = Path(tempfile.mkdtemp(prefix=".ghc-measure-", dir=prefix.parent))
        backup = backup_root / "original"
        bundle.install_no_replace(prefix, backup)
        restored = False
        try:
            t0 = time.monotonic()
            bundle.restore_compiler(outer, ident, proof)
            restored = True
            report(phase="local_restore", seconds=round(time.monotonic()-t0, 3))
            recovered_smoke = root / "restored-smoke"
            recovered_smoke.mkdir()
            recovered = compiler_proof(prefix, ghc, recovered_smoke)
            if original != recovered:
                raise bundle.Reject("compiler proof differs after round-trip")
            report(phase="native_same_prefix_smoke", result="PASS", **recovered)
        finally:
            # Only delete our known new directory. If an unexpected destination
            # appeared despite the atomic fence, refuse to touch it and retain
            # the original under its unique backup on this disposable runner.
            if restored:
                if prefix.resolve(strict=True) != prefix or prefix.is_symlink():
                    raise bundle.Reject("refuse unexpected restore destination")
                shutil.rmtree(prefix)
            if os.path.lexists(prefix):
                raise bundle.Reject("unexpected destination; original preserved")
            bundle.install_no_replace(backup, prefix)
            backup_root.rmdir()
            report(phase="original_compiler_restored", result="PASS")


def main():
    args = argparse.ArgumentParser()
    args.add_argument("ghc")
    measure(args.parse_args().ghc)


if __name__ == "__main__":
    main()
