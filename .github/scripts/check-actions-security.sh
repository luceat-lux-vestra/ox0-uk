#!/usr/bin/env bash
# Workflow security verification (EG #52 + EG #59):
#   1. Ensures pinned actionlint v1.7.12 (SHA-256 verified) is available.
#   2. Lints all .github/workflows/*.yml files.
#   3. Executes a negative-control fixture to prove actionlint rejects invalid workflows.
#   4. Enforces immutable external Actions SHAs against the release tags recorded beside them.
set -euo pipefail

ACTIONLINT_VERSION="1.7.12"
ACTIONLINT_SHA256="8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8"
ACTIONLINT_TARBALL="actionlint_${ACTIONLINT_VERSION}_linux_amd64.tar.gz"
ACTIONLINT_URL="https://github.com/rhysd/actionlint/releases/download/v${ACTIONLINT_VERSION}/${ACTIONLINT_TARBALL}"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd -P)"
WORKFLOW_DIR="$REPO_ROOT/.github/workflows"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

if [[ "$(uname -s)" == "Linux" && "$(uname -m)" == "x86_64" ]]; then
  echo "Downloading pinned actionlint v${ACTIONLINT_VERSION}..."
  curl -fsSL --retry 3 --retry-delay 2 --max-time 60 "$ACTIONLINT_URL" -o "$TMP_DIR/$ACTIONLINT_TARBALL"
  printf '%s  %s\n' "$ACTIONLINT_SHA256" "$TMP_DIR/$ACTIONLINT_TARBALL" | sha256sum -c -
  tar -xzf "$TMP_DIR/$ACTIONLINT_TARBALL" -C "$TMP_DIR" actionlint
  ACTIONLINT_BIN="$TMP_DIR/actionlint"
  chmod +x "$ACTIONLINT_BIN"
elif command -v actionlint >/dev/null 2>&1; then
  ACTIONLINT_BIN="$(command -v actionlint)"
  INSTALLED_VER="$("$ACTIONLINT_BIN" -version | head -n 1 | tr -d '[:space:]')"
  if [[ "$INSTALLED_VER" != "$ACTIONLINT_VERSION" ]]; then
    echo "FAIL: Preinstalled actionlint version ($INSTALLED_VER) does not match pinned v${ACTIONLINT_VERSION}" >&2
    exit 1
  fi
else
  echo "FAIL: actionlint v${ACTIONLINT_VERSION} is required when not running on Linux x86_64." >&2
  exit 1
fi

echo "Using actionlint: $("$ACTIONLINT_BIN" -version | head -n 1)"

echo "Step 1/3: Linting .github/workflows/*.yml..."
shopt -s nullglob
WORKFLOWS=("$WORKFLOW_DIR"/*.yml "$WORKFLOW_DIR"/*.yaml)
if [[ "${#WORKFLOWS[@]}" -eq 0 ]]; then
  echo "ERROR: No workflow files found in $WORKFLOW_DIR" >&2
  exit 1
fi
"$ACTIONLINT_BIN" "${WORKFLOWS[@]}"
echo "PASS: All workflows passed actionlint."

echo "Step 2/3: Running actionlint negative-control fixture..."
NEG_WF="$TMP_DIR/negative-control.yml"
cat > "$NEG_WF" <<'EOF'
name: Negative Control
on: push
jobs:
  broken:
    runs-on: ubuntu-nonexistent-runner
    steps:
      - run: echo "should fail runner-label check"
EOF

NEG_STATUS=0
NEG_OUT="$("$ACTIONLINT_BIN" "$NEG_WF" 2>&1)" || NEG_STATUS=$?

if [[ "$NEG_STATUS" -eq 0 ]]; then
  echo "FAIL: actionlint accepted the broken negative-control workflow!" >&2
  exit 1
fi
if ! printf '%s\n' "$NEG_OUT" | grep -qi 'runner-label'; then
  echo "FAIL: actionlint failed for an unexpected reason on negative-control fixture:" >&2
  printf '%s\n' "$NEG_OUT" >&2
  exit 1
fi
echo "PASS: Negative control rejected as expected (runner-label)."

echo "Step 3/3: Verifying external Action pins against their upstream release tags..."
python3 - "${WORKFLOWS[@]}" <<'PY'
from concurrent.futures import ThreadPoolExecutor
import re, subprocess, sys

sha_re = re.compile(r"^([a-z0-9][a-z0-9-]*/[a-z0-9_.-]+)(?:/[a-z0-9_./-]+)?@([0-9a-f]{40})$", re.I)
version_re = re.compile(r"^#\s+(v[0-9]+(?:\.[0-9]+){2}(?:-[a-z0-9.-]+)?)\s*$", re.I)
docker_digest_re = re.compile(r"^docker://.+@sha256:[0-9a-f]{64}$")
uses_re = re.compile(r'(?:^|[\s{,])uses\s*:\s*([^,}\n]+)')

def strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if i == 0 or line[i - 1].isspace():
                return line[:i]
    return line

unpinned = False
pins = []
for wf in sys.argv[1:]:
    with open(wf, "r", encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            code = strip_yaml_comment(raw)
            for m in uses_re.finditer(code):
                ref = m.group(1).strip().strip("\"'")
                if ref.startswith("./"):
                    continue
                if docker_digest_re.match(ref):
                    continue
                match = sha_re.fullmatch(ref)
                if not match:
                    print(f"FAIL: Unpinned action reference in {wf}:{lineno}: {ref}", file=sys.stderr)
                    unpinned = True
                    continue
                tag = version_re.fullmatch(raw[len(code):].strip())
                if not tag:
                    print(f"FAIL: Missing exact release tag annotation at {wf}:{lineno}", file=sys.stderr)
                    unpinned = True
                    continue
                pins.append((wf, lineno, match[1], tag[1], match[2]))

if unpinned:
    sys.exit(1)

def resolve_tag(pair):
    repo, tag = pair
    ref = f"refs/tags/{tag}"
    peeled = ref + "^{}"
    try:
        got = subprocess.run(
            ["git", "-c", "credential.helper=", "ls-remote", "--exit-code",
             f"https://github.com/{repo}.git", ref, peeled],
            capture_output=True, text=True, timeout=20, check=True,
        )
        values = dict((line.split()[1], line.split()[0]) for line in got.stdout.splitlines())
        return pair, values.get(peeled, values.get(ref))
    except (subprocess.SubprocessError, OSError, IndexError):
        return pair, None

with ThreadPoolExecutor(max_workers=4) as pool:
    resolved = dict(pool.map(resolve_tag, sorted({(repo, tag) for _, _, repo, tag, _ in pins})))

failed = False
for wf, lineno, repo, tag, sha in pins:
    actual = resolved[(repo, tag)]
    if sha != actual:
        print(f"FAIL: {wf}:{lineno}: {repo}@{tag} expected {actual or 'an available upstream tag'}, pinned {sha}", file=sys.stderr)
        failed = True
if failed:
    sys.exit(1)
print(f"PASS: {len(pins)} external pins match {len(resolved)} upstream releases.")
PY
