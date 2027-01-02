"""Local prototype: inert manifest-indexed compiler archive.

Not wired to any workflow. A real consumer must first authenticate a
successful protected-main producer and raw outer ZIP digest. Only then
can it call restore_outer(). No compiler or archive code is executed.
For this same-owner diagnostic, file content, timestamps and relative
symlinks are preserved; permissions are intentionally normalized to owner-only
read/write and executable state. No group/other permissions, ownership or
special mode bits are restored; full metadata/other-user parity is unverified.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import zipfile
from pathlib import Path

CHUNK = 1024 * 1024
# Provisional prototype caps; actual hosted measurement must determine
# production admission. No increase on an unqualified/cache-miss path.
MAX_RAW = 512 * 1024**2
MAX_INSTALLED = 3 * 1024**3
MAX_MANIFEST = 32 * 1024**2
MAX_RECORDS = 100_000
MAX_FILE = MAX_INSTALLED
VERSION = re.compile(r"[1-9][0-9]*\.[0-9]+\.[0-9]+", re.ASCII)
IMAGE = re.compile(r"ubuntu-[0-9]{2}\.[0-9]{2}", re.ASCII)
SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)
MAX_PATH = 1024
MAX_MTIME_NS = 2**63 - 1


class Reject(ValueError):
    """Unqualified artifact. Never execute or publish partial content."""


class BudgetExceeded(Reject):
    """Well-formed candidate exceeds bounded diagnostic budget."""


def identity(ghc, arch, image, source_sha):
    if not (
        VERSION.fullmatch(ghc)
        and arch in {"X64", "ARM64"}
        and IMAGE.fullmatch(image)
        and re.fullmatch(r"[0-9a-f]{40}", source_sha, re.ASCII)
    ):
        raise Reject("unqualified compiler tuple")
    return {
        "schema": 1,
        "ghc": ghc,
        "arch": arch,
        "image": image,
        "prefix": f"/usr/local/.ghcup/ghc/{ghc}",
        "setup": "9f3ac506801e8cf9661c4418b85eac599d33e426",
        "source_sha": source_sha,
    }


def path_bytes(value):
    if not isinstance(value, str):
        raise Reject("filename is not text")
    try:
        return len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise Reject("filename has invalid Unicode") from exc


def valid_component(value):
    return (
        0 < path_bytes(value) <= 255
        and value not in {".", ".."}
        and not any(c in "/\\" or ord(c) < 32 or ord(c) == 127 for c in value)
    )


def path_parts(value):
    if path_bytes(value) > MAX_PATH or not all(
        valid_component(part) for part in value.split("/")
    ):
        raise Reject("unsafe relative path")
    return tuple(value.split("/"))


def link_destination(path, target):
    # Permit relative '..' only if every hop stays within the selected tree.
    if not isinstance(target, str) or not target or path_bytes(target) > MAX_PATH:
        raise Reject("invalid link")
    current = list(path_parts(path)[:-1])
    for component in target.split("/"):
        if component == ".":
            continue
        if component == "..":
            if not current:
                raise Reject("link escapes compiler prefix")
            current.pop()
        elif valid_component(component):
            current.append(component)
        else:
            raise Reject("unsafe link target")
    if not current:
        raise Reject("link to prefix root")
    return "/".join(current)


def require_regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise Reject("expected non-link regular file")
    return info


def digest_stream(source, sink, expected_size, maximum):
    if type(expected_size) is not int or not 0 <= expected_size <= maximum:
        raise Reject("file size exceeds budget")
    total = 0
    digest = hashlib.sha256()
    while chunk := source.read(min(CHUNK, expected_size - total + 1)):
        total += len(chunk)
        if total > expected_size:
            raise Reject("file exceeds claimed size")
        digest.update(chunk)
        if sink is not None:
            sink.write(chunk)
    if total != expected_size:
        raise Reject("file shorter than claimed size")
    return digest.hexdigest()


def zip_entry(info, *, maximum):
    mode = stat.S_IFMT(info.external_attr >> 16)
    if (
        info.is_dir()
        or mode not in {0, stat.S_IFREG}
        or info.flag_bits & 1
        or type(info.file_size) is not int
        or not 0 <= info.file_size <= maximum
        or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
    ):
        raise Reject("invalid/oversized or non-regular ZIP entry")


def unique_members(archive):
    result = {}
    for entry in archive.infolist():
        if entry.filename in result or entry.filename != entry.orig_filename:
            raise Reject("duplicate or ambiguous ZIP member")
        result[entry.filename] = entry
        if len(result) > MAX_RECORDS + 1:
            raise Reject("too many ZIP members")
    return result


def reject_walk_error(error):
    raise Reject("compiler tree enumeration failed") from error


def sorted_records(root):
    result = []
    if root.is_symlink() or not root.is_dir():
        raise Reject("source root must be real directory")
    for parent, dirs, files in os.walk(root, followlinks=False, onerror=reject_walk_error):
        for name in sorted(dirs + files):
            item = Path(parent) / name
            path = item.relative_to(root).as_posix()
            path_parts(path)
            st = item.lstat()
            if stat.S_ISLNK(st.st_mode):
                result.append({"p": path, "k": "l", "target": os.readlink(item),
                               "mtime_ns": st.st_mtime_ns})
            elif stat.S_ISDIR(st.st_mode):
                result.append({"p": path, "k": "d", "mtime_ns": st.st_mtime_ns})
            elif stat.S_ISREG(st.st_mode):
                result.append(
                    {"p": path, "k": "f", "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                     "exec": bool(st.st_mode & 0o111)}
                )
            else:
                raise Reject("unsupported filesystem object")
            if len(result) > MAX_RECORDS:
                raise Reject("too many source members")
    return sorted(result, key=lambda row: row["p"])


def json_no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Reject("duplicate JSON field")
        result[key] = value
    return result


def load_manifest(archive, entry, ident):
    zip_entry(entry, maximum=MAX_MANIFEST)
    with archive.open(entry) as handle:
        raw = handle.read(MAX_MANIFEST + 1)
    if len(raw) != entry.file_size:
        raise Reject("manifest size mismatch")
    doc = json.loads(raw, object_pairs_hook=json_no_duplicates)
    if not isinstance(doc, dict) or set(doc) != {"identity", "records"}:
        raise Reject("invalid manifest")
    if (not isinstance(doc["identity"], dict)
            or type(doc["identity"].get("schema")) is not int
            or doc["identity"] != ident):
        raise Reject("compiler identity mismatch")
    return validate_records(doc["records"], ident)


def validate_records(records, ident):
    if not isinstance(records, list) or not 0 < len(records) <= MAX_RECORDS:
        raise Reject("invalid record count")
    paths = {}
    expected_members = {"manifest.json"}
    installed = 0
    for index, row in enumerate(records):
        if not isinstance(row, dict):
            raise Reject("invalid record")
        parts = path_parts(row.get("p"))
        path = "/".join(parts)
        if path in paths:
            raise Reject("duplicate manifest path")
        kind = row.get("k")
        mtime = row.get("mtime_ns")
        if type(mtime) is not int or not 0 <= mtime <= MAX_MTIME_NS:
            raise Reject("invalid source timestamp")
        if kind == "f":
            if (
                set(row) != {"p", "k", "size", "exec", "sha256", "mtime_ns"}
                or type(row["size"]) is not int
                or not 0 <= row["size"] <= MAX_FILE
                or type(row["exec"]) is not bool
                or not isinstance(row["sha256"], str)
                or not SHA256.fullmatch(row["sha256"])
            ):
                raise Reject("invalid regular file record")
            installed += row["size"]
            if installed > MAX_INSTALLED:
                raise Reject("installed bytes exceed budget")
            expected_members.add(f"f/{index:06d}")
        elif kind == "d":
            if set(row) != {"p", "k", "mtime_ns"}:
                raise Reject("invalid directory record")
        elif kind == "l":
            if set(row) != {"p", "k", "target", "mtime_ns"}:
                raise Reject("invalid link record")
            link_destination(path, row["target"])
        else:
            raise Reject("unsupported manifest object")
        paths[path] = row
    for path, row in paths.items():
        parent = path.rpartition("/")[0]
        if parent and paths.get(parent, {}).get("k") != "d":
            raise Reject("missing directory or link used as ancestor")
        if row["k"] == "l":
            target = link_destination(path, row["target"])
            if target not in paths:
                raise Reject("link target not an explicit member")
    # Both executables must exist, directly or via validated links.
    for family in ("ghc", "ghc-pkg"):
        executable = f"bin/{family}-{ident['ghc']}"
        if paths.get(executable, {}).get("k") not in {"f", "l"}:
            raise Reject("required versioned compiler entry missing")
    return records, expected_members


def check_links_and_binaries(root, records, ident):
    resolved_root = root.resolve(strict=True)
    for row in records:
        if row["k"] == "l":
            resolved = (root / row["p"]).resolve(strict=True)
            if not resolved.is_relative_to(resolved_root):
                raise Reject("symlink chain escapes staging")
    for family in ("ghc", "ghc-pkg"):
        required = root / f"bin/{family}-{ident['ghc']}"
        resolved = required.resolve(strict=True)
        if not resolved.is_relative_to(resolved_root):
            raise Reject("compiler binary escapes staging")
        st = require_regular(resolved)
        if not st.st_mode & stat.S_IXUSR or st.st_size == 0:
            raise Reject("compiler entry is not executable")


def seal(source, payload, ident):
    """Archive only a privately staged fresh qualified producer tree."""
    records = sorted_records(source)
    if sum(row["size"] for row in records if row["k"] == "f") > MAX_INSTALLED:
        raise BudgetExceeded("source exceeds provisional installed cap")
    check_links_and_binaries(source, records, ident)
    # No partial payload is published on failure. Exclusive temp beside output.
    with tempfile.TemporaryDirectory(dir=payload.parent) as tmp:
        temporary = Path(tmp) / "compiler.zip"
        with zipfile.ZipFile(
            temporary, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=1
        ) as archive:
            for index, row in enumerate(records):
                if row["k"] != "f":
                    continue
                src = source / row["p"]
                if require_regular(src).st_size != row["size"]:
                    raise Reject("source changed while sealing")
                with src.open("rb") as stream, archive.open(
                    f"f/{index:06d}", "w", force_zip64=True
                ) as sink:
                    row["sha256"] = digest_stream(
                        stream, sink, row["size"], MAX_FILE
                    )
            validate_records(records, ident)
            manifest = json.dumps(
                {"identity": ident, "records": records},
                sort_keys=True, separators=(",", ":"),
            ).encode()
            if len(manifest) > MAX_MANIFEST:
                raise Reject("manifest exceeds cap")
            archive.writestr("manifest.json", manifest)
        if temporary.stat().st_size > MAX_RAW:
            raise BudgetExceeded(f"inner payload {temporary.stat().st_size} exceeds provisional transfer cap {MAX_RAW}")
        if os.path.lexists(payload):
            raise Reject("refuse to overwrite producer payload")
        # Same-filesystem hard-link is no-replace; temporary dir is then removed.
        os.link(temporary, payload)


def restore_payload(payload, staging, ident):
    with zipfile.ZipFile(payload) as archive:
        items = unique_members(archive)
        if "manifest.json" not in items:
            raise Reject("missing manifest")
        records, expected = load_manifest(archive, items["manifest.json"], ident)
        if set(items) != expected:
            raise Reject("unapproved payload member")
        # All data paths validated before any creation. Links are last.
        for row in sorted(records, key=lambda value: value["p"].count("/")):
            if row["k"] == "d":
                (staging / row["p"]).mkdir(mode=0o700)
        for index, row in enumerate(records):
            if row["k"] != "f":
                continue
            info = items[f"f/{index:06d}"]
            zip_entry(info, maximum=MAX_FILE)
            if info.file_size != row["size"]:
                raise Reject("payload file size mismatch")
            output = staging / row["p"]
            with archive.open(info) as stream, output.open("xb") as sink:
                actual = digest_stream(stream, sink, row["size"], MAX_FILE)
            if actual != row["sha256"]:
                raise Reject("payload file digest mismatch")
            output.chmod(0o700 if row["exec"] else 0o600)
        for row in records:
            if row["k"] == "l":
                (staging / row["p"]).symlink_to(row["target"])
        # Preserve original file/dir timestamps, including package database
        # ordering. Directories last, since creation mutates parent mtime.
        for row in sorted(records, key=lambda value: value["p"].count("/"), reverse=True):
            timestamp = row["mtime_ns"]
            os.utime(
                staging / row["p"], ns=(timestamp, timestamp),
                follow_symlinks=False,
            )
        check_links_and_binaries(staging, records, ident)


def atomic_rename(source, destination, *, exchange):
    """Pin both parent directories and use only an atomic rename primitive."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux"):
        syscall = getattr(libc, "renameat2", None)
        flags = 2 if exchange else 1  # RENAME_EXCHANGE / RENAME_NOREPLACE
    elif sys.platform == "darwin":
        syscall = getattr(libc, "renameatx_np", None)
        flags = 2 if exchange else 4  # RENAME_SWAP / RENAME_EXCL
    else:
        syscall = None
    if syscall is None:
        raise Reject("required atomic rename unavailable")
    syscall.argtypes = [
        ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
        ctypes.c_char_p, ctypes.c_uint,
    ]
    syscall.restype = ctypes.c_int
    source_fd = os.open(source.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        dest_fd = os.open(destination.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            result = syscall(
                source_fd, os.fsencode(source.name), dest_fd,
                os.fsencode(destination.name), flags,
            )
            if result != 0:
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error), str(destination))
        finally:
            os.close(dest_fd)
    finally:
        os.close(source_fd)


def install_no_replace(source, destination):
    atomic_rename(source, destination, exchange=False)


def exchange_paths(left, right):
    """Atomically swap two existing path entries without following links."""
    atomic_rename(left, right, exchange=True)


def restore_outer(raw_zip, destination, ident, proof, *, publish=True):
    """Authenticate bytes from externally confirmed main provenance, then stage.

    Caller must independently verify proof's origin against the GitHub run and
    artifact metadata before this call. This function binds SHA+size but does
    not claim to authenticate the proof itself.
    """
    if set(proof) != {"size", "digest"}:
        raise Reject("invalid raw archive proof")
    size = proof["size"]
    digest = proof["digest"]
    if (
        not isinstance(digest, str)
        or not digest.startswith("sha256:")
        or not SHA256.fullmatch(digest.removeprefix("sha256:"))
        or type(size) is not int
        or not 0 < size <= MAX_RAW
    ):
        raise Reject("invalid raw size/digest")
    if (os.path.lexists(destination)
            or destination.parent.resolve(strict=True) != destination.parent.absolute()):
        raise Reject("target exists or parent is linked")
    if require_regular(raw_zip).st_size != size:
        raise Reject("raw byte count mismatch")
    # Snapshot authenticated bytes into private workspace; never verify one
    # pathname and extract a reopened mutable pathname.
    with tempfile.TemporaryDirectory(
        dir=destination.parent, prefix=".ghc-verify-"
    ) as temp:
        tmp = Path(temp)
        archive_path = tmp / "raw"
        with raw_zip.open("rb") as src, archive_path.open("xb") as sink:
            actual = digest_stream(src, sink, size, MAX_RAW)
        if "sha256:" + actual != digest:
            raise Reject("raw archive digest mismatch before parsing")
        payload = tmp / "payload.zip"
        with zipfile.ZipFile(archive_path) as outer:
            entries = unique_members(outer)
            if set(entries) != {"compiler.zip"}:
                raise Reject("unexpected outer member")
            entry = entries["compiler.zip"]
            zip_entry(entry, maximum=MAX_RAW)
            with outer.open(entry) as src, payload.open("xb") as sink:
                digest_stream(src, sink, entry.file_size, MAX_RAW)
        staging = tmp / "compiler"
        staging.mkdir(mode=0o700)
        restore_payload(payload, staging, ident)
        if publish:
            install_no_replace(staging, destination)


def restore_compiler(raw_zip, ident, proof):
    """Production-shaped entry: no arbitrary target supplied by metadata."""
    canonical = identity(
        ident["ghc"], ident["arch"], ident["image"], ident["source_sha"]
    )
    if canonical != ident or not sys.platform.startswith("linux"):
        raise Reject("unqualified native compiler identity")
    restore_outer(raw_zip, Path(canonical["prefix"]), canonical, proof)
