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
PIN_FIXTURE="$TMP_DIR/pin-parser-control.yml"
cat > "$PIN_FIXTURE" <<'EOF'
name: Release tag parser control
on: push
jobs:
  control:
    runs-on: ubuntu-latest
    steps:
      - "uses": example/action@0123456789abcdef0123456789abcdef01234567 # v1.2.3
      - run: echo "uses here is only step script text"
EOF
parsed="$(ruby "$SCRIPT_DIR/read-action-pins.rb" "$PIN_FIXTURE")"
[[ "$parsed" == "$(printf '%s\t7\texample/action\tv1.2.3\t0123456789abcdef0123456789abcdef01234567' "$PIN_FIXTURE")" ]]
sed 's/ # v1.2.3$//' "$PIN_FIXTURE" > "$PIN_FIXTURE.missing"
if ruby "$SCRIPT_DIR/read-action-pins.rb" "$PIN_FIXTURE.missing" > "$PIN_FIXTURE.log" 2>&1; then
  echo "FAIL: a quoted external pin without a release annotation was accepted" >&2
  exit 1
fi
grep -Fq 'missing exact release tag annotation' "$PIN_FIXTURE.log"

sed 's/# v1.2.3$/# v1..2/' "$PIN_FIXTURE" > "$PIN_FIXTURE.invalid"
if ruby "$SCRIPT_DIR/read-action-pins.rb" "$PIN_FIXTURE.invalid" > "$PIN_FIXTURE.log" 2>&1; then
  echo "FAIL: an invalid upstream Git tag annotation was accepted" >&2
  exit 1
fi
grep -Fq 'invalid upstream Git tag annotation' "$PIN_FIXTURE.log"
sed 's/# v1.2.3$/# v1/' "$PIN_FIXTURE" > "$PIN_FIXTURE.alias"
if ruby "$SCRIPT_DIR/read-action-pins.rb" "$PIN_FIXTURE.alias" > "$PIN_FIXTURE.log" 2>&1; then
  echo "FAIL: a moving version alias was accepted as an exact release tag" >&2
  exit 1
fi
grep -Fq 'exact release tag, not a moving version alias' "$PIN_FIXTURE.log"

PINS_FILE="$TMP_DIR/action-pins.tsv"
ruby "$SCRIPT_DIR/read-action-pins.rb" "${WORKFLOWS[@]}" > "$PINS_FILE"
python3 - "$PINS_FILE" <<'PY'
from concurrent.futures import ThreadPoolExecutor
import re, subprocess, sys, time

with open(sys.argv[1], "r", encoding="utf-8") as pins_file:
    pins = [tuple(line.rstrip("\n").split("\t")) for line in pins_file]

def resolve_tag(pair):
    repo, tag = pair
    ref = f"refs/tags/{tag}"
    peeled = ref + "^{}"
    for attempt in range(3):
        try:
            got = subprocess.run(
                ["git", "-c", "credential.helper=", "ls-remote", "--exit-code",
                 f"https://github.com/{repo}.git", ref, peeled],
                capture_output=True, text=True, timeout=20, check=False,
            )
            if got.returncode == 2:
                return pair, (None, "upstream tag not found")
            if got.returncode == 0:
                values = {}
                for line in got.stdout.splitlines():
                    fields = line.split()
                    if len(fields) == 2 and fields[1] in {ref, peeled} and re.fullmatch(r"[0-9a-f]{40}", fields[0]):
                        values[fields[1]] = fields[0]
                return pair, (values.get(peeled, values.get(ref)), "no valid upstream tag response")
        except (subprocess.TimeoutExpired, OSError):
            pass
        if attempt < 2:
            time.sleep(attempt + 1)
    return pair, (None, "upstream git lookup failed after three attempts")

with ThreadPoolExecutor(max_workers=4) as pool:
    resolved = dict(pool.map(resolve_tag, sorted({(repo, tag) for _, _, repo, tag, _ in pins})))

failed = False
for wf, lineno, repo, tag, sha in pins:
    actual, reason = resolved[(repo, tag)]
    if sha.lower() != actual:
        print(f"FAIL: {wf}:{lineno}: {repo}@{tag} pinned {sha}; {f'upstream is {actual}' if actual else reason}", file=sys.stderr)
        failed = True
if failed:
    sys.exit(1)
print(f"PASS: {len(pins)} external pins match {len(resolved)} upstream releases.")
PY

# Contract: mandatory artifacts must be downloaded and checked before Pages
# publication; the successful publish must precede live verification and save.
ruby -rpsych - "$WORKFLOW_DIR/pages.yml" <<'RUBY'
workflow = Psych.safe_load_file(ARGV.fetch(0))
jobs = workflow.fetch("jobs")
curate = jobs.fetch("curate-and-stage")
abort "FAIL: Pages curation job does not cover 60-minute policy plus setup" if curate.fetch("timeout-minutes") < 65
steps = jobs.fetch("deploy").fetch("steps")
required_steps = [
  "Checkout policy for live verification",
  "Verify GitHub Pages serves the policy's canonical domain",
  "Download verified binary (producer attempt identity)",
  "Download staged reference (producer attempt identity)",
  "Download proposed Focus state (if fresh run)",
  "Download the exact Pages package to verify before publishing",
  "Require validated binary, staged files and proposal before publishing",
  "Require current main immediately before publishing",
  "Deploy to GitHub Pages",
  "Verify live 4-file public contract into a temporary state candidate",
  "Require current main and stage the verified state for persistence",
  "Save committed Focus state after live read-back confirmation"
]
positions = required_steps.map do |name|
  matches = steps.each_index.select { |index| steps[index]["name"] == name }
  abort "FAIL: expected one Pages step named #{name}" unless matches.size == 1
  matches.first
end
abort "FAIL: Pages deployment preflight order changed" unless positions == positions.sort

proposal_only = [
  "Download proposed Focus state (if fresh run)",
  "Require current main and stage the verified state for persistence",
  "Save committed Focus state after live read-back confirmation"
]
by_name = required_steps.zip(positions.map { |index| steps.fetch(index) }).to_h
by_name.each do |name, step|
  expected_if = proposal_only.include?(name) ? "needs.curate-and-stage.outputs.has_proposed_state == 'true'" : nil
  abort "FAIL: unexpected Pages step condition for #{name}" unless step["if"] == expected_if
  abort "FAIL: Pages step can ignore failure: #{name}" if step.key?("continue-on-error") && step["continue-on-error"] != false
end

preflight = by_name.fetch("Require validated binary, staged files and proposal before publishing")
commands = preflight.fetch("run").lines.map(&:strip)
strict_shell = commands.first == "set -euo pipefail"
package_check = 'python3 .github/scripts/check-pages-package.py "$RUNNER_TEMP/verify/pages/artifact.tar" "$staged_dir"'
abort "FAIL: Pages package check is missing from strict preflight" unless strict_shell && commands.include?(package_check)

revision_guard = by_name.fetch("Require current main immediately before publishing")
abort "FAIL: Pages revision guard does not verify artifacts" unless revision_guard["run"] == "bash .github/scripts/require-current-main.sh --verify-artifacts"

download = by_name.fetch("Download the exact Pages package to verify before publishing")
deploy = by_name.fetch("Deploy to GitHub Pages")
artifact = '${{ needs.curate-and-stage.outputs.pages_artifact }}'
abort "FAIL: Pages download and deploy must use the same staged artifact" unless
  download.fetch("with").fetch("name") == artifact &&
  deploy.fetch("with").fetch("artifact_name") == artifact &&
  deploy.fetch("uses").start_with?("actions/deploy-pages@")

no_op_steps = curate.fetch("steps")
guard = no_op_steps.index { |step| step["name"] == "Require current main before saving no-op state" }
save = no_op_steps.index { |step| step["name"] == "Save committed Focus state on exact-match no-op fresh run" }
abort "FAIL: Pages no-op state save lacks an adjacent current-main guard" unless guard && save == guard + 1
abort "FAIL: Pages no-op guard and cache save conditions differ" unless no_op_steps[guard]["if"] == no_op_steps[save]["if"]
# The save action can return success after a warning. Require a lookup
# without fallback keys on both paths, and reject an empty or false hit.
[[no_op_steps, save], [steps, positions.last]].each do |job, index|
  write = job.fetch(index)
  lookup = job.fetch(index + 1)
  check = job.fetch(index + 2)
  expected = write.fetch("with")
  abort "FAIL: Focus state save must use the current attempt" unless
    write.fetch("uses").start_with?("actions/cache/save@") &&
    expected.fetch("key") == 'ox0-focus-state-${{ github.run_id }}-${{ github.run_attempt }}'
  abort "FAIL: Focus state save requires an exact lookup" unless
    lookup.fetch("uses") == write.fetch("uses").sub("/save@", "/restore@") &&
    lookup.fetch("if") == write.fetch("if") &&
    lookup.fetch("with") == expected.merge("lookup-only" => true, "fail-on-cache-miss" => true) &&
    !expected.key?("restore-keys") && !write["continue-on-error"] && !lookup["continue-on-error"]
  abort "FAIL: Focus state save must reject a missing or inexact hit" unless
    check.fetch("if") == "#{write.fetch('if')} && steps.#{lookup.fetch('id')}.outputs.cache-hit != 'true'" &&
    check.fetch("run").lines.last.strip == "exit 1" && !check["continue-on-error"]
end
puts "PASS: Both Focus state save paths verify the exact attempt key"
puts "PASS: Pages freshness guards and preflight precede publication and durable state changes"
RUBY

STAGED="$TMP_DIR/staged-pages"
mkdir "$STAGED"
for file in index.html styles.css robots.txt sitemap.xml; do
  printf 'fixture: %s\n' "$file" > "$STAGED/$file"
done
CONTROL_TAR="$TMP_DIR/pages-control.tar"
COPYFILE_DISABLE=1 tar -C "$STAGED" -cf "$CONTROL_TAR" .
python3 "$SCRIPT_DIR/check-pages-package.py" "$CONTROL_TAR" "$STAGED"

require_package_rejection() {
  local archive="$1" diagnostic="$2"
  if python3 "$SCRIPT_DIR/check-pages-package.py" "$archive" "$STAGED" > "$TMP_DIR/pages-control.log" 2>&1; then
    echo "FAIL: Pages package control unexpectedly accepted: $diagnostic" >&2
    exit 1
  fi
  grep -Fq "$diagnostic" "$TMP_DIR/pages-control.log"
}
COPYFILE_DISABLE=1 tar -C "$STAGED" -cf "$TMP_DIR/pages-missing.tar" index.html styles.css robots.txt
require_package_rejection "$TMP_DIR/pages-missing.tar" 'Pages package is missing staged file(s)'

printf 'additional fixture\n' > "$STAGED/extra.txt"
COPYFILE_DISABLE=1 tar -C "$STAGED" -cf "$TMP_DIR/pages-extra.tar" .
rm -- "$STAGED/extra.txt"
require_package_rejection "$TMP_DIR/pages-extra.tar" 'Pages package contains an unexpected entry'

printf 'short\n' > "$STAGED/index.html"
require_package_rejection "$CONTROL_TAR" 'length differs for index.html'
printf 'fixture; index.html\n' > "$STAGED/index.html"
require_package_rejection "$CONTROL_TAR" 'bytes differ for index.html'

# Also verify nested static assets (e.g. assets/hero-architecture.jpg)
printf 'fixture: index.html\n' > "$STAGED/index.html"
mkdir "$STAGED/assets"
printf '\xff\xd8\xff\xe0asset-fixture\n' > "$STAGED/assets/hero-architecture.jpg"
ASSET_TAR="$TMP_DIR/pages-assets.tar"
COPYFILE_DISABLE=1 tar -C "$STAGED" -cf "$ASSET_TAR" .
python3 "$SCRIPT_DIR/check-pages-package.py" "$ASSET_TAR" "$STAGED"
require_package_rejection "$CONTROL_TAR" 'Pages package is missing staged file(s)'
TRAILING_SLASH_TAR="$TMP_DIR/pages-trailing-slash.tar"
python3 - "$STAGED" "$TRAILING_SLASH_TAR" <<'PY'
import sys, tarfile
from pathlib import Path
staged, out_tar = Path(sys.argv[1]), Path(sys.argv[2])
with tarfile.open(out_tar, "w") as tar:
    for rel in ["index.html", "styles.css", "robots.txt", "sitemap.xml", "assets/hero-architecture.jpg"]:
        src = staged / rel
        info = tar.gettarinfo(str(src), arcname=rel + ("/" if rel == "assets/hero-architecture.jpg" else ""))
        with src.open("rb") as fh:
            tar.addfile(info, fh)
PY
require_package_rejection "$TRAILING_SLASH_TAR" 'Pages package contains an unexpected entry'
DOT_COMPONENT_TAR="$TMP_DIR/pages-dot-component.tar"
python3 - "$STAGED" "$DOT_COMPONENT_TAR" <<'PY'
import sys, tarfile
from pathlib import Path
staged, out_tar = Path(sys.argv[1]), Path(sys.argv[2])
with tarfile.open(out_tar, "w") as tar:
    for rel in ["index.html", "styles.css", "robots.txt", "sitemap.xml", "assets/hero-architecture.jpg"]:
        src = staged / rel
        info = tar.gettarinfo(str(src), arcname=rel + ("/." if rel == "assets/hero-architecture.jpg" else ""))
        with src.open("rb") as fh:
            tar.addfile(info, fh)
PY
require_package_rejection "$DOT_COMPONENT_TAR" 'Pages package contains an unexpected entry'
printf '\xff\xd8\xff\xe0asset-tamperd\n' > "$STAGED/assets/hero-architecture.jpg"
require_package_rejection "$ASSET_TAR" 'bytes differ for assets/hero-architecture.jpg'
echo "PASS: Pages package rejects missing, extra, trailing-slash, dot-component, differently sized, and differently valued files (including assets/)"

# Drive the production revision guard with a local gh stub; no API writes,
# run reruns, or deploy commands are involved.
MOCK_BIN="$TMP_DIR/mock-bin"
mkdir "$MOCK_BIN"
cat > "$MOCK_BIN/gh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
test "$*" = "api --hostname github.com repos/fixture/ox0-uk/git/ref/heads/main --jq .object.sha"
test "${MOCK_GH_FAILURE:-0}" = 0
printf '%s\n' "$MOCK_GH_SHA"
EOF
chmod +x "$MOCK_BIN/gh"
EXPECTED_SHA=0123456789abcdef0123456789abcdef01234567
(
  export PATH="$MOCK_BIN:$PATH" GITHUB_REF=refs/heads/main GITHUB_REPOSITORY=fixture/ox0-uk GITHUB_SHA="$EXPECTED_SHA"
  export MOCK_GH_SHA="$EXPECTED_SHA" GITHUB_RUN_ATTEMPT=2 EXPECTED_REV="$EXPECTED_SHA:2"
  export PAGES_ARTIFACT=ox0-pages-2 STAGED_ARTIFACT=ox0-staged-2 PROPOSED_ARTIFACT=ox0-proposed-state-2
  bash "$SCRIPT_DIR/require-current-main.sh" --verify-artifacts
  if EXPECTED_REV="$EXPECTED_SHA:1" bash "$SCRIPT_DIR/require-current-main.sh" > "$TMP_DIR/partial-binary.log" 2>&1; then
    echo "FAIL: a previous attempt's binary passed the Pages guard" >&2
    exit 1
  fi
  grep -Fq 'Pages binary does not belong to this workflow attempt' "$TMP_DIR/partial-binary.log"
  if STAGED_ARTIFACT=ox0-staged-1 bash "$SCRIPT_DIR/require-current-main.sh" --verify-artifacts > "$TMP_DIR/partial-stage.log" 2>&1; then
    echo "FAIL: a previous attempt's staged artifact passed the Pages guard" >&2
    exit 1
  fi
  grep -Fq 'Pages stage does not belong to this workflow attempt' "$TMP_DIR/partial-stage.log"
  bash "$SCRIPT_DIR/require-current-main.sh"
  if MOCK_GH_SHA=abcdef0123456789abcdef0123456789abcdef01 bash "$SCRIPT_DIR/require-current-main.sh" > "$TMP_DIR/stale-main.log" 2>&1; then
    echo "FAIL: a stale main workflow passed the Pages revision check" >&2
    exit 1
  fi
  grep -Fq 'attempt no longer matches main' "$TMP_DIR/stale-main.log"
  if MOCK_GH_FAILURE=1 bash "$SCRIPT_DIR/require-current-main.sh" > "$TMP_DIR/main-lookup.log" 2>&1; then
    echo "FAIL: an unavailable main ref passed the Pages revision check" >&2
    exit 1
  fi
  grep -Fq 'Could not verify the current main revision' "$TMP_DIR/main-lookup.log"
  if GITHUB_REF=refs/heads/preview bash "$SCRIPT_DIR/require-current-main.sh" > "$TMP_DIR/not-main.log" 2>&1; then
    echo "FAIL: a non-main event passed the Pages revision check" >&2
    exit 1
  fi
  grep -Fq 'require a valid main-branch workflow revision' "$TMP_DIR/not-main.log"
)

# Check caching policy from the actual workflows, not the fixture.
ruby -rpsych - "$WORKFLOW_DIR/ci.yml" "$WORKFLOW_DIR/pages.yml" "$WORKFLOW_DIR/static-tools-cache-seed.yml" <<'RUBY'
ci, pages, seed = ARGV.map { |path| Psych.safe_load_file(path) }
step_named = ->(workflow, name) {
  workflow.fetch("jobs").fetch("prove-and-test").fetch("steps").find { |step| step["name"] == name }.fetch("with")
}
# Executable bundles must never be restored from PR-scoped cache archives.
static_jobs = [ci.fetch("jobs").fetch("prove-and-test"), seed.fetch("jobs").fetch("seed")]
static_steps = ->(job, id) { job.fetch("steps").find { |step| step["id"] == id } }
source_steps = static_jobs.map { |job| static_steps.call(job, "static-tools-source") }
analyzer_key = source_steps.first.dig("env", "BUNDLE_KEY")
inputs = %w[runner.os runner.arch steps.lts.outputs.ghc_version steps.lts.outputs.snapshot .github/workflows/ci.yml .github/workflows/static-tools-cache-seed.yml .github/scripts/static_tool_cache_contract.py .github/scripts/static_tool_artifact.py .github/scripts/static_tool_provenance.py .github/scripts/check-stan.py curation/cabal.project.freeze curation/cabal.project curation/ox0-curation.cabal curation/.hlint.yaml curation/.stan.toml curation/weeder.toml]
abort "FAIL: static analyzer artifact lost exact input identity" unless
  source_steps.all? { |step| step.dig("env", "BUNDLE_KEY") == analyzer_key } &&
    analyzer_key.start_with?("static-tools-v7-") && inputs.all? { |input| analyzer_key.include?(input) }
static_jobs.each do |job|
  raw = static_steps.call(job, "static-tools-download")
  verified = static_steps.call(job, "static-tools-bundle")
  abort "FAIL: static analyzer must download exact qualified IDs as raw bytes before verification" unless
    raw.fetch("uses").start_with?("actions/download-artifact@") &&
      raw.fetch("with") == {"github-token" => '${{ github.token }}', "run-id" => '${{ steps.static-tools-source.outputs.run_id }}',
        "artifact-ids" => '${{ steps.static-tools-source.outputs.artifact_id }}', "path" => '${{ runner.temp }}/ox0-static-tool-download',
        "skip-decompress" => true, "digest-mismatch" => "error"} &&
      raw["continue-on-error"] == true && raw.fetch("if") == "steps.static-tools-source.outputs.found == 'true'" &&
      verified.fetch("if") == "steps.static-tools-download.outcome == 'success'" &&
      verified.dig("env", "BUNDLE_KEY") == analyzer_key &&
      verified.fetch("run").include?('static_tool_artifact.py restore "$BUNDLE_KEY"')
  abort "FAIL: static analyzer executable cache restore/write is forbidden" if
    job.fetch("steps").any? { |step| step.fetch("uses", "").start_with?("actions/cache") &&
      (step.dig("with", "key").to_s.start_with?("static-tools-") || step.dig("with", "path").to_s.include?("ox0-static-tools")) }
end
seed_trigger = seed["on"] || seed[true]
seed_uploads = static_jobs.last.fetch("steps").select { |step| step.fetch("uses", "").start_with?("actions/upload-artifact@") }
publication = seed_uploads.first
abort "FAIL: only qualified bytes from a successful reviewed main seed may be published" unless
  seed_trigger.keys == ["push"] && seed_trigger.fetch("push").fetch("branches") == ["main"] &&
    seed.fetch("permissions") == {"contents" => "read", "actions" => "read"} &&
    static_jobs.first.fetch("permissions") == {"contents" => "read", "actions" => "read"} &&
    static_jobs.last.fetch("if") == "github.event_name == 'push' && github.ref == 'refs/heads/main'" &&
    seed_uploads.length == 1 && publication.fetch("if") == "success() && github.event_name == 'push' && github.ref == 'refs/heads/main' && steps.static-tools-source.outputs.publish_name != '' && ((steps.qualify.outputs.qualified == 'true' && steps.qualify.outputs.bundle_fits == 'true') || steps.static-tools-bundle.outputs.valid == 'true')" &&
    publication.fetch("with") == {"name" => '${{ steps.static-tools-source.outputs.publish_name }}', "path" => '${{ runner.temp }}/ox0-static-tools',
      "if-no-files-found" => "error", "overwrite" => false, "retention-days" => 30} && !publication["continue-on-error"] &&
    static_jobs.first.fetch("steps").none? { |step| step.fetch("uses", "").start_with?("actions/upload-artifact@") }
qualification = static_steps.call(static_jobs.last, "qualify").fetch("run")
consumer = static_jobs.first.fetch("steps").find { |step| step["name"] == "Run static analysis (HLint, Weeder, Stan)" }.fetch("run")
abort "FAIL: producer and cold consumer must report the complete installed bundle size" unless
  qualification.index("static_tool_artifact.py measure cache") && qualification.index("verify cache") &&
    qualification.index("static_tool_artifact.py measure cache") > qualification.index("verify cache") &&
    consumer.index("static_tool_artifact.py measure fresh") && consumer.index("seal fresh") &&
    consumer.index("static_tool_artifact.py measure fresh") > consumer.index("seal fresh")
[ci, pages].each do |workflow|
  store = step_named.call(workflow, "Restore Cabal store and Hackage index cache")
  prefix = store.fetch("restore-keys").lines.map(&:strip).find { |entry| entry.include?("ghc_major") }
  abort "FAIL: GHC series store cache prefix must match its patch separator" unless prefix&.end_with?("}}.")
end
puts "PASS: workflow static-tool artifact provenance and cache series prefixes"
RUBY

# Run the same resolver used by CI and Pages against local snapshot fixtures.
mkdir "$TMP_DIR/mock-stackage"
cat > "$TMP_DIR/mock-stackage/curl" <<'MOCK_CURL'
#!/usr/bin/env bash
set -euo pipefail
case "${@: -3:1}" in
  https://www.stackage.org/lts/cabal.config) fixture="$MOCK_STACKAGE/latest" ;;
  https://www.stackage.org/lts-24.73/cabal.config) fixture="$MOCK_STACKAGE/fallback" ;;
  *) exit 1 ;;
esac
cp "$fixture" "${@: -1}"
MOCK_CURL
chmod +x "$TMP_DIR/mock-stackage/curl"

stackage_fixture() {
  printf '%s\n' "-- Stackage snapshot from: https://www.stackage.org/snapshot/$1" \
    "with-compiler: ghc-$2" 'constraints: liquidhaskell ==0.9.10.1.2' > "$3"
}
(
  export MOCK_STACKAGE="$TMP_DIR/mock-stackage"
  export PATH="$MOCK_STACKAGE:$PATH"
  export GITHUB_OUTPUT="$MOCK_STACKAGE/outputs"
  stackage_fixture lts-25.0 9.12.5 "$MOCK_STACKAGE/latest"
  stackage_fixture lts-24.73 9.10.3 "$MOCK_STACKAGE/fallback"
  bash "$SCRIPT_DIR/resolve-stackage-lts.sh" --output "$MOCK_STACKAGE/selected"
  grep -Fxq 'snapshot=lts-25.0' "$GITHUB_OUTPUT"
  grep -Fxq 'used_fallback=0' "$GITHUB_OUTPUT"

  stackage_fixture lts-26.0 9.14.1 "$MOCK_STACKAGE/latest"
  : > "$GITHUB_OUTPUT"
  bash "$SCRIPT_DIR/resolve-stackage-lts.sh" --output "$MOCK_STACKAGE/selected"
  grep -Fxq 'snapshot=lts-24.73' "$GITHUB_OUTPUT"
  grep -Fxq 'ghc_version=9.10.3' "$GITHUB_OUTPUT"
  grep -Fxq 'used_fallback=1' "$GITHUB_OUTPUT"
  grep -Fq 'snapshot/lts-24.73' "$MOCK_STACKAGE/selected"

  # The local curl stub fails when the fixture is absent.
  rm -- "$MOCK_STACKAGE/latest"
  stackage_fixture lts-24.73 9.10.3 "$MOCK_STACKAGE/fallback"
  : > "$GITHUB_OUTPUT"
  bash "$SCRIPT_DIR/resolve-stackage-lts.sh" --output "$MOCK_STACKAGE/selected" > "$MOCK_STACKAGE/fetch-failure" 2>&1
  grep -Fq 'Failed to fetch https://www.stackage.org/lts/cabal.config' "$MOCK_STACKAGE/fetch-failure"
  grep -Fxq 'snapshot=lts-24.73' "$GITHUB_OUTPUT"
  grep -Fxq 'used_fallback=1' "$GITHUB_OUTPUT"

  stackage_fixture lts-26.0 9.14.1 "$MOCK_STACKAGE/latest"
  stackage_fixture lts-24.74 9.10.4 "$MOCK_STACKAGE/fallback"
  if bash "$SCRIPT_DIR/resolve-stackage-lts.sh" --output "$MOCK_STACKAGE/invalid" > "$MOCK_STACKAGE/error" 2>&1; then
    echo "FAIL: expected fallback identity mismatch to be rejected" >&2
    exit 1
  fi
  grep -Fq 'expected verified fallback lts-24.73/GHC 9.10.3; received lts-24.74/GHC 9.10.4' "$MOCK_STACKAGE/error"
  test ! -e "$MOCK_STACKAGE/invalid"

  stackage_fixture lts-24.73 9.10.4 "$MOCK_STACKAGE/fallback"
  if bash "$SCRIPT_DIR/resolve-stackage-lts.sh" --output "$MOCK_STACKAGE/invalid" > "$MOCK_STACKAGE/error" 2>&1; then
    echo "FAIL: expected fallback compiler mismatch to be rejected" >&2
    exit 1
  fi
  grep -Fq 'expected verified fallback lts-24.73/GHC 9.10.3; received lts-24.73/GHC 9.10.4' "$MOCK_STACKAGE/error"
  test ! -e "$MOCK_STACKAGE/invalid"
)
echo "PASS: Stackage resolver follows the verified series, checks fetch-error fallback and rejects a mismatched fallback"
