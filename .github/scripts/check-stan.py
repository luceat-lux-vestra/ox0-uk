"""Run Stan and fail unless a complete source inventory has zero findings."""

import json
from pathlib import Path
import subprocess
import sys
import tomllib


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def source_inventory(roots):
    result = set()
    for root in map(Path, roots):
        paths = {
            path.as_posix()
            for path in root.rglob("*")
            if path.is_file() and path.suffix in {".hs", ".lhs", ".hsig"}
        }
        if not paths or result.intersection(paths):
            raise ValueError(f"missing or overlapping Stan source root {str(root)!r}")
        result.update(paths)
    if not result:
        raise ValueError("no Stan source roots")
    return result


def require_clean_report(payload, expected_paths, allowed_ignores):
    report = json.loads(payload, object_pairs_hook=unique_object)
    if not isinstance(report, dict):
        raise ValueError("invalid Stan report")
    entries = report.get("fileMap")
    count = report.get("modulesNum")
    rules = report.get("inspections")
    findings = report.get("observations")
    ignored = report.get("ignoredObservations")
    if (
        type(count) is not int
        or count != len(expected_paths)
        or not isinstance(entries, list)
        or not isinstance(rules, list)
        or "STAN-0213" not in rules
        or not isinstance(findings, list)
        or not isinstance(ignored, list)
    ):
        raise ValueError("incomplete Stan report")
    paths = set()
    for entry in entries:
        if (
            not isinstance(entry, list)
            or len(entry) != 2
            or not isinstance(entry[0], str)
            or entry[0] in paths
            or not isinstance(entry[1], dict)
            or entry[1].get("path") != entry[0]
            or not isinstance(entry[1].get("observations"), list)
        ):
            raise ValueError("invalid Stan file inventory entry")
        paths.add(entry[0])
    if paths != expected_paths:
        raise ValueError(
            f"Stan source coverage mismatch: missing={sorted(expected_paths - paths)!r}, "
            f"extra={sorted(paths - expected_paths)!r}"
        )
    for observation in ignored:
        if (
            not isinstance(observation, dict)
            or observation.get("file") not in paths
            or observation.get("id") not in allowed_ignores
        ):
            raise ValueError("Stan ignored an observation absent from the repository config")
    if findings:
        # Keep each diagnostic on one line, including paths supplied by the source tree.
        raise ValueError(f"Stan reported findings: {json.dumps(findings, ensure_ascii=True)}")
    if any(entry[1]["observations"] for entry in entries):
        raise ValueError("Stan's per-file findings disagree with its overall result")
    return len(ignored)


def main():
    if len(sys.argv) < 3:
        raise SystemExit("usage: check-stan.py STAN_BINARY SOURCE_ROOT ...")
    try:
        config_path = Path(".stan.toml")
        with config_path.open("rb") as config:
            allowed_ignores = {entry["id"] for entry in tomllib.load(config).get("ignore", [])}
        paths = source_inventory(sys.argv[2:])
        output = subprocess.run(
            [
                sys.argv[1],
                "--hiedir", "dist-newstyle",
                "--cabal-file-path", "ox0-curation.cabal",
                "--no-default", "--config-file", str(config_path),
                "--json-output",
            ],
            check=True,
            stdout=subprocess.PIPE,
            encoding="utf-8",
        )
        ignored_count = require_clean_report(output.stdout, paths, allowed_ignores)
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as error:
        print(f"ERROR: Stan verification failed: {error}", file=sys.stderr)
        return 1
    print(f"Stan passed: {len(paths)} scanned source files; {ignored_count} configured ignores.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
