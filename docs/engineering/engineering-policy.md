# Engineering, Dependency, and Verification Policy

This document codifies repository-local engineering operations for `ox0-uk`,
aligned with `EG-DEP-001 v1.0.4`, `EG #52`, `EG #55`, `EG #59`, and `EG #7`.

## 1. Dependency & Toolchain Lifecycle (`EG-DEP-001`)

Every managed dependency or toolchain in `ox0-uk` is explicitly classified:

| Component | Classification | Mechanism & Cadence | Notes |
| :--- | :--- | :--- | :--- |
| GitHub Actions (`uses:`) | `DEPENDABOT` | Native `.github/dependabot.yml` (`github-actions`, weekly, grouped minor/patch, `cooldown: 7d`) | Every Action pinned to an immutable 40-character commit SHA and exact upstream release tag. CI resolves each tag (including annotated tags) and rejects mismatches. Dependabot opens update PRs; release tags are never runtime references. Security updates bypass cooldown automatically. |
| CI Runner OS | `CHANNEL` | `ubuntu-latest` | Standard GitHub-hosted Linux runner. |
| GHC + LiquidHaskell + Haskell Packages | `CHANNEL` | Stackage latest LTS resolved via `.github/scripts/resolve-stackage-lts.sh` | Automatically tracks the latest Stackage LTS snapshot when it includes `liquidhaskell` and uses the verified GHC series (currently 9.12) in `ci.yml` when its path gate enables the Haskell build, and on every `pages.yml` run. Primary cache keys use the exact resolved GHC version, snapshot, and relevant inputs. Cabal cache restore prefixes may reuse existing store/index bytes across versions; Cabal still resolves and builds the actual compiler/lock plan. The static-tool artifact matches the exact compiler, runner architecture, snapshot, and workflow/analyzer config with no fallback. If latest is unavailable or incompatible, the resolver switches to the last verified LTS snapshot (`lts-24.73`, GHC `9.10.3`); the fallback is explicitly reported and every proof and test remains required. LTS 25.0/GHC 9.12.5 passed the fresh proof, negative, native, and static gates after the Impact/Selection predicate and byte-array compatibility changes. A new GHC series requires a green baseline, negative controls, and native/static checks before admission. |
| Cabal (`cabal-install`) | `CHANNEL` | `haskell-actions/setup` (`cabal-version: latest`) | Resolves the latest stable `cabal-install` release independently of the selected GHC; CI verifies the resolved pair. |
| `actionlint` | `PINNED` | `.github/scripts/check-actions-security.sh` (`ACTIONLINT_VERSION` + SHA-256 digest) | Downloaded and SHA-256 verified on Linux `x86_64` CI runners (and version-checked locally); operators bump version and checksum explicitly via PR. |
| Z3 SMT Solver | `CHANNEL` | Ubuntu `apt-get install -y z3` on `ubuntu-latest` | Used exclusively at proof/build time by LiquidHaskell. |

No Renovate configuration or bespoke auto-update bots are permitted.

## 2. CI / CD Separation & Security (`EG #52`)

- **PR validation (`.github/workflows/ci.yml`)**:
  - Never deploys to GitHub Pages.
  - Runs fast workflow security linting (`actionlint` with negative control +
    `zizmor`) in a dedicated job, in parallel with `prove-and-test`
    (Stackage LTS resolution, LiquidHaskell proofs, `negative-proof.sh`,
    `cabal test`, `check-policy`, and `validate-site`).
  - Uses `cancel-in-progress: true`, `persist-credentials: false`, explicit
    least-privilege `permissions`, in-job path gating for non-code/non-site
    PRs, separate caches for GHCup and Cabal store/index, and a separate
    immutable static-analysis tool artifact. CI builds project outputs
    locally on each fresh runner.
  - The proof harness builds the pristine and deliberately broken proof core
    in separate fresh build directories. The global dependency store stays
    cached; local proof objects are never reused as proof evidence. The job
    summary records the resolved snapshot, tool versions, and input hashes.
    Compiler-bound static analysis executables use an exact compiler,
    resolved freeze, workflow and analyzer configuration artifact identity.
    The protected-main seed is the sole producer; it qualifies real HLint,
    Weeder and Stan (including test-component HIE files) before publishing.
    PR-scoped cache archives are not a trust source for these executables.
    Consumers select an exact immutable artifact from a successful same-repo
    main-push seed run, download its raw bytes by exact artifact and run IDs,
    and independently check GitHub metadata, SHA-256, exact member names and
    local manifest/ELF identities before extracting to the execution slot.
    The job token uses only `contents: read` and `actions: read`; public
    metadata discovery is anonymous. No PAT or repository setting is needed.
    Discovery examines at most four recent successful seed runs; misses,
    rate limits, expired artifacts, inconsistent metadata or invalid bytes
    fall back to fresh installation with every native check intact.
    The main seed runs on relevant changes only. It may re-publish a verified
    immutable bundle on a warm hit without re-running compiler setup or
    analyzers; this keeps a recent source available without repeating the
    cold build. Cold CI and the main producer report the measured total
    uncompressed installed executable/manifest bytes against the shared
    144 MiB bound, derived from the hosted 130.12 MiB measurement in CI
    run 53153810876 with at least 10% headroom. Bundles above this limit still
    run the complete native checks and are not published. The consumer independently
    checks the unchanged 128 MiB raw archive size and digest before unpacking;
    a raw archive above its bound remains a safe cold miss even if installed
    bytes fit. Cold runs may report a temporary local deflated ZIP estimate;
    this is not the actual provider archive and no PR artifact is uploaded.
    Artifacts expire after 30 days; the
    next relevant main seed rebuilds after expiry, corruption or a new upstream
    LTS. No periodic
    cold build is scheduled for idle repositories. Other toolchain tuples
    remain fresh-only until qualified. Reassess seed cost from actual native
    warm/miss observations. The artifact is not product proof, and the
    existing dependency caches and Pages publication path are unchanged.
- **Main & Scheduled Publication (`.github/workflows/pages.yml`)**:
  - Triggered on `main` push, scheduled refresh, `repository_dispatch`
    (`blog-publication`, `knowledge-publication`, `research-publication`), and
    `workflow_dispatch`.
  - Runs `prove-and-test` → `curate-and-stage` (with required `EP_READ_TOKEN`
    and fail-closed retention gate) → `deploy` (`github-pages` environment) →
    `verify-live` (exact byte read-back across the four core files plus every staged static asset against `https://ox0.uk/`). Before publishing, the deployment job checks that the repository's Pages custom domain matches the canonical host in policy. Configure the custom domain in GitHub Pages settings, not in a root `CNAME` file.
  - Reuses cached GHCup toolchain, Cabal store/Hackage index, and
    `curation/dist-newstyle` artifacts keyed by Stackage LTS and `curation/`
    hashes for the ordinary build. Runs separate fresh baseline and negative
    proofs; includes the exact freeze file and checksummed build input record
    in the producer-bound binary artifact.
- No custom merge-gate workflows, polling loops, or exact-HEAD replay
  certificate scripts.

## 3. Scoped Semantic Conformance (`EG #55`)

Verification covers six independent dimensions:

1. **Functional**: LiquidHaskell Layer 1 proofs (`Ox0.Proof.*`) + `cabal test`.
2. **Negative Control**: `curation/test/negative-proof.sh` (verifies
   LiquidHaskell rejects broken invariants) and `actionlint` negative control.
3. **Content**: Dynamic EP #2 discovery, `crates.io` / JetBrains Marketplace
   adoption, bilingual blog filtering, and upstream impact verification.
4. **Security**: Zero-JS-except-GA / single pinned GA `<script>` pair, zero other `<script>` / zero-forbidden-ops-host checks
   (including percent-encoding, HTML entity, and split-tag obfuscation),
   no direct project FFI, zero-XXE XML parser, and `zizmor`/`actionlint`.
5. **Visual & Accessibility**:
   - *Automated (`validatePublicSite`)*: `prefers-reduced-motion` media query in
     `styles.css`, one leading HTML5 doctype (no other declarations or directives),
     `<html lang="...">`, single `<h1>`/`<main>`, unique IDs,
     valid internal fragment targets, and required canonical/navigation links.
   - *Design & manual review*: clean editorial light theme, WCAG AA contrast,
     and semantic `h-card` / `rel="me"` / Schema.org Microdata.
6. **Publication & Regression**: Strict 4-core-file + verified `assets/` staging
   manifest, retention safety on upstream outage, Cold Bootstrap support, and
   exact live byte read-back across core files and referenced static assets.

## 4. Scoped Settings Verification (`EG #59`) & Portfolio Boundary (`EG #7`)

- Live GitHub repository settings (Pages, Rulesets, Secret Scanning,
  Dependabot Security Updates, Topics) are verified only during initial
  repository setup, security/Pages boundary changes, drift remediation, or
  incidents—never repeated on routine PRs or via recurring audit workflows.
- `ox0-uk` does **not** run a portfolio-synchronization workflow. Central
  Engineering Governance owns Engineering Portfolio Project #2 synchronization;
  `ox0-uk` is a strictly read-only consumer of Project #2 via `EP_READ_TOKEN`.

## 5. Pages publication and incident runbook

- **First deployment:** Configure the Pages custom domain and HTTPS in GitHub,
  and set the repository's read-only EP token. After merging the reviewed
  revision, inspect the Pages workflow run and its curation summary. Verify the
  production home and all four files through the post-deployment read-back. A
  passing PR workflow and a configured domain alone do not publish the site.
- **Current revision only:** Don't rerun a Pages attempt for an older revision.
  For a temporary deployment failure on an older run, start a new workflow
  from current main. Pages checks the live branch tip just before publication
  and again before saving verified Focus state. Only artifacts produced in the
  current run attempt may publish or advance state; partial job reruns that
  reuse old producer outputs fail, even at the same commit SHA. A complete
  rerun at current main creates new artifacts, or dispatch a fresh workflow.
  The final check blocks state persistence if it observes a newer revision.
  If main advances between that check and the cache save, the older run can
  still persist its state. The next current-main run must reconcile the
  saved state with the live site.
- **Rollback:** Use a separately reviewed revert commit on main, then deploy
  that new main revision through the same validation gates. An old workflow
  rerun is not an authorized rollback.
- **Deadline and stale content:** The curation job gives the maximum allowed
  60-minute policy up to five additional minutes for workflow setup, artifacts
  and reporting. A Degraded summary means public files were not replaced; the
  last successful site can still be visible beyond the 48-hour retention window.
  Repeated Degraded results warrant checking upstream health and Pages logs, not
  interpreting them as a refresh. A known loss of public repository visibility
  takes the SafeShell path rather than silently extending retention.
