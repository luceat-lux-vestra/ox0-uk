"""Bind the raw immutable artifact archive to independently verified main provenance.

PR-scoped cache archives are not an executable trust source. The native action
fetches the exact selected ID as raw bytes; this module checks GitHub's archive
digest and safely unpacks only the fixed manifest and executable names.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import os
import re
import stat
import tempfile
import zipfile
import zlib
from pathlib import Path

import static_tool_cache_contract as contract
import static_tool_provenance as provenance
from static_tool_provenance import MAX_RAW_ARCHIVE, Unavailable

PROOF_NAME = "ox0-static-tool-source.json"
DOWNLOAD_NAME = "ox0-static-tool-download"
# Native CI 53153810876 measured 136,438,375 installed bytes (130.12 MiB).
# 144 MiB retains at least 10% headroom without widening the raw ZIP limit.
MAX_INSTALLED_BUNDLE = 144 * 1024 * 1024


def root_dir():
    # The shared slot helper enforces real, fixed runner-temp children.
    return contract.cache_directory("cache").parent


def raw_archive(directory, proof):
    if directory.is_symlink() or not directory.is_dir():
        raise Unavailable("raw download directory is invalid")
    entries = list(directory.iterdir())
    if len(entries) != 1:
        raise Unavailable("expected exactly one raw artifact")
    archive = entries[0]
    info = archive.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != proof["size"]:
        raise Unavailable("raw artifact size/type mismatch")
    if info.st_size > MAX_RAW_ARCHIVE:
        raise Unavailable("raw artifact too large")
    with archive.open("rb") as stream:
        raw = stream.read(MAX_RAW_ARCHIVE + 1)
    if len(raw) != proof["size"]:
        raise Unavailable("raw artifact changed while reading")
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if digest != proof["digest"]:
        raise Unavailable("raw artifact digest mismatch before extraction")
    return raw


def zip_members(archive):
    members = archive.infolist()
    expected = {*contract.TOOLS, contract.MANIFEST}
    if (
        len(members) != len(expected)
        or {member.filename for member in members} != expected
    ):
        raise Unavailable("unexpected or duplicate artifact entries")
    if sum(member.file_size for member in members) > MAX_INSTALLED_BUNDLE:
        raise Unavailable("artifact contents too large")
    for member in members:
        mode = stat.S_IFMT(member.external_attr >> 16)
        if member.is_dir() or mode not in (0, stat.S_IFREG) or member.flag_bits & 1:
            raise Unavailable("artifact contains a link, directory, or encrypted entry")
        if member.orig_filename != member.filename:
            raise Unavailable("artifact entry contains a truncated name")
        maximum = (
            32768 if member.filename == contract.MANIFEST else MAX_INSTALLED_BUNDLE
        )
        if not 0 < member.file_size <= maximum:
            raise Unavailable("invalid artifact member size")
    return members


def unpack(proof, raw_dir, directory, ident):
    raw = raw_archive(raw_dir, proof)
    if directory.exists() or directory.is_symlink():
        raise Unavailable("bundle slot already exists")
    # No generic extraction; only four exact filenames and locally assigned
    # permissions. Partial or invalid bytes never reach the execution slot.
    with tempfile.TemporaryDirectory(
        prefix="ox0-artifact-", dir=directory.parent
    ) as tmp:
        staging = Path(tmp) / "bundle"
        staging.mkdir()
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for member in zip_members(archive):
                content = archive.read(member)
                if len(content) != member.file_size:
                    raise Unavailable("artifact member size mismatch")
                output = staging / member.filename
                output.write_bytes(content)
                output.chmod(0o600 if member.filename == contract.MANIFEST else 0o700)
        contract.inspect(staging, ident)
        staging.rename(directory)


def installed_bundle_size(directory):
    """Measure exactly the four files which the consumer can admit."""
    expected = {*contract.TOOLS, contract.MANIFEST}
    contract.check_directory(directory, expected)
    sizes = []
    for name in expected:
        info = (directory / name).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise Unavailable("installed bundle member is not a nonempty regular file")
        sizes.append(info.st_size)
    return sum(sizes)


def diagnostic_zip_size(directory):
    """Measure a temporary deflated ZIP, not the provider's actual archive."""
    with tempfile.TemporaryFile(dir=directory.parent) as raw:
        with zipfile.ZipFile(
            raw, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
        ) as archive:
            for name in (*contract.TOOLS, contract.MANIFEST):
                archive.write(directory / name, arcname=name)
        return raw.tell()


def measure(slot):
    directory = contract.cache_directory(slot)
    total = installed_bundle_size(directory)
    fits = total <= MAX_INSTALLED_BUNDLE
    print(
        f"STATIC_TOOL_BUNDLE_BYTES={total}; MAX_INSTALLED_BYTES={MAX_INSTALLED_BUNDLE}; FITS={str(fits).lower()}"
    )
    if fits:
        # A cold local ZIP estimate provides evidence of transport size without
        # uploading any PR bytes. The actual immutable ZIP is checked on restore.
        try:
            estimate = diagnostic_zip_size(directory)
            print(
                f"STATIC_TOOL_DIAGNOSTIC_ZIP_BYTES={estimate}; MAX_RAW_ARCHIVE_BYTES={MAX_RAW_ARCHIVE} (not provider archive)"
            )
        except (OSError, RuntimeError, zlib.error):
            print(
                "::notice::Diagnostic ZIP size unavailable; original native validation remains required."
            )
    else:
        print(
            "::notice::Qualified analyzer bundle exceeds reuse cap; retain native fresh validation."
        )
    emit(bundle_fits=str(fits).lower())


def emit(**outputs):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in outputs.items())


def numeric_env(name):
    value = os.environ.get(name, "")
    if not re.fullmatch(r"[1-9]\d*", value, re.ASCII):
        raise Unavailable("invalid runner identity")
    return int(value)


def select(key):
    # Always make the exact publication name available to the main seed,
    # even on API misses. Workflow conditions permit only its trusted job.
    emit(publish_name=provenance.bundle_name(key, numeric_env("GITHUB_RUN_ATTEMPT")))
    proof = provenance.discover(
        key, numeric_env("GITHUB_REPOSITORY_ID"), numeric_env("GITHUB_RUN_ID")
    )
    with (root_dir() / PROOF_NAME).open("x") as handle:
        json.dump(proof, handle)
    emit(found="true", artifact_id=proof["artifact_id"], run_id=proof["run"]["id"])
    print("Exact successful main artifact selected.")


def restore(key, snapshot, ghc, arch):
    path = root_dir() / PROOF_NAME
    if (
        path.is_symlink()
        or not stat.S_ISREG(path.lstat().st_mode)
        or path.stat().st_size > 4096
    ):
        raise Unavailable("invalid local provenance receipt")
    proof = json.loads(path.read_text())
    if not provenance.fields_match(
        proof, {"repo_id": numeric_env("GITHUB_REPOSITORY_ID")}
    ):
        raise Unavailable("local receipt repository mismatch")
    provenance.confirm(proof, key)
    ident = contract.identity(snapshot, ghc, arch, contract.repository_freeze())
    unpack(proof, root_dir() / DOWNLOAD_NAME, contract.cache_directory("cache"), ident)
    emit(valid="true")
    print("Verified exact successful main artifact and manifest bytes.")


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_subparsers(dest="mode", required=True)
    lookup = modes.add_parser("discover")
    lookup.add_argument("key")
    extract = modes.add_parser("restore")
    extract.add_argument("key")
    extract.add_argument("snapshot")
    extract.add_argument("ghc")
    extract.add_argument("arch", choices=contract.ELF_MACHINE)
    measurement = modes.add_parser("measure")
    measurement.add_argument("slot", choices=contract.CACHE_SLOTS)
    args = parser.parse_args()
    if args.mode == "measure":
        # A malformed producer bundle is a real failure, not an artifact miss.
        measure(args.slot)
        return
    try:
        if args.mode == "discover":
            select(args.key)
        else:
            restore(args.key, args.snapshot, args.ghc, args.arch)
    except (
        OSError,
        ValueError,
        http.client.HTTPException,
        zipfile.BadZipFile,
        zlib.error,
        RuntimeError,
        KeyError,
        TypeError,
        EOFError,
    ) as exc:
        # API unavailable, expired, corrupt, or unqualified means cold. The
        # native proof/test/analyzer steps are never skipped because of a miss.
        reason = str(exc) if isinstance(exc, Unavailable) else type(exc).__name__
        print(f"Static tool artifact unavailable ({reason}); use fresh tools.")
        emit(**({"found": "false"} if args.mode == "discover" else {"valid": "false"}))


if __name__ == "__main__":
    main()
