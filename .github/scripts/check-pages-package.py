"""Check the same-run Pages tar against the separately validated staged files."""
import sys
import tarfile
from pathlib import Path, PurePosixPath


def collect_staged_entries(staged: Path) -> tuple[dict[str, Path], set[str]]:
    expected_files: dict[str, Path] = {}
    expected_dirs: set[str] = set()
    for path in sorted(staged.rglob("*")):
        rel = path.relative_to(staged).as_posix()
        if path.is_symlink():
            raise ValueError("Staged directory contains a symbolic link")
        if path.is_dir():
            expected_dirs.add(rel)
        elif path.is_file():
            expected_files[rel] = path
        else:
            raise ValueError("Staged directory contains a non-regular entry")
    return expected_files, expected_dirs


def normalize_member_name(raw_name: str, *, is_dir: bool) -> str:
    if raw_name.startswith("/"):
        raise ValueError("Pages package contains an unexpected entry")
    if not is_dir and raw_name.endswith("/"):
        raise ValueError("Pages package contains an unexpected entry")
    name = raw_name.removeprefix("./")
    if is_dir:
        name = name.rstrip("/")
    if name in ("", "."):
        return name
    parts = PurePosixPath(name).parts
    if any(part in ("", ".", "..") for part in parts) or "\\" in name:
        raise ValueError("Pages package contains an unexpected entry")
    return "/".join(parts)


def check_package(archive: Path, staged: Path) -> None:
    expected_files, expected_dirs = collect_staged_entries(staged)
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    root_seen = False
    with tarfile.open(archive, mode="r:") as tar:
        for member in tar:
            if member.isdir():
                dir_name = normalize_member_name(member.name, is_dir=True)
                if dir_name in ("", ".") and not root_seen:
                    root_seen = True
                    continue
                if dir_name in expected_dirs and dir_name not in seen_dirs:
                    seen_dirs.add(dir_name)
                    continue
                raise ValueError("Pages package contains an unexpected entry")
            if not member.isfile():
                raise ValueError("Pages package contains an unexpected entry")
            name = normalize_member_name(member.name, is_dir=False)
            if name not in expected_files or name in seen_files:
                raise ValueError("Pages package contains an unexpected entry")
            reference = expected_files[name]
            if member.size != reference.stat().st_size:
                raise ValueError(f"Pages package length differs for {name}")
            extracted = tar.extractfile(member)
            if extracted is None:
                raise ValueError("Pages package contains an unexpected entry")
            with extracted as packed, reference.open("rb") as source:
                for block in iter(lambda: source.read(65536), b""):
                    if packed.read(len(block)) != block:
                        raise ValueError(f"Pages package bytes differ for {name}")
            seen_files.add(name)
    if seen_files != set(expected_files):
        raise ValueError("Pages package is missing staged file(s)")


if __name__ == "__main__":
    try:
        check_package(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, ValueError, tarfile.TarError) as err:
        sys.exit(f"FAIL: {err}")
    print("PASS: Pages package matches every staged public file")
