"""Check the same-run Pages tar against the separately validated staged files."""
import sys
import tarfile
from pathlib import Path


def check_package(archive: Path, staged: Path) -> None:
    expected = {path.name: path for path in staged.iterdir()}
    seen = set()
    root_seen = False
    with tarfile.open(archive, mode="r:") as tar:
        for member in tar:
            name = member.name.removeprefix("./")
            if name in ("", ".") and member.isdir() and not root_seen:
                root_seen = True
                continue
            if name not in expected or name in seen or not member.isfile():
                raise ValueError("Pages package contains an unexpected entry")
            reference = expected[name]
            if member.size != reference.stat().st_size:
                raise ValueError(f"Pages package length differs for {name}")
            with tar.extractfile(member) as packed, reference.open("rb") as source:
                for block in iter(lambda: source.read(65536), b""):
                    if packed.read(len(block)) != block:
                        raise ValueError(f"Pages package bytes differ for {name}")
            seen.add(name)
    if seen != set(expected):
        raise ValueError("Pages package is missing staged file(s)")


if __name__ == "__main__":
    try:
        check_package(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, ValueError, tarfile.TarError) as err:
        sys.exit(f"FAIL: {err}")
    print("PASS: Pages package matches every staged public file")
