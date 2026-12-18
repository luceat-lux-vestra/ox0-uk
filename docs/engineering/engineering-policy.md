# Engineering, Dependency, and Verification Policy

This document codifies repository-local engineering operations for `ox0-uk`,
aligned with `EG-DEP-001 v1.0.4`, `EG #52`, `EG #55`, `EG #59`, and `EG #7`.

## 1. Dependency & Toolchain Lifecycle (`EG-DEP-001`)

Every managed dependency or toolchain in `ox0-uk` is explicitly classified:

| Component | Classification | Mechanism & Cadence | Notes |
| :--- | :--- | :--- | :--- |
| GitHub Actions (`uses:`) | `DEPENDABOT` | Native `.github/dependabot.yml` (`github-actions`, weekly, grouped minor/patch, `cooldown: 7d`) | Every Action pinned to immutable 40-char commit SHA + version comment. Security updates bypass cooldown automatically. |
| CI Runner OS | `CHANNEL` | `ubuntu-latest` | Standard GitHub-hosted Linux runner. |
| GHC + LiquidHaskell + Haskell Packages | `CHANNEL` | Stackage latest LTS resolved via `.github/scripts/resolve-stackage-lts.sh` | Automatically tracks the latest Stackage LTS snapshot that includes `liquidhaskell` on every fresh build (`ci.yml`, `push` to `main`, `workflow_dispatch`, or binary cache miss/eviction). On scheduled and `repository_dispatch` Pages runs, a cache hit on the `curation/`-hashed `ox0-curation` binary skips LTS resolution and keeps the cached toolchain until `curation/` changes, the cache expires/misses, or a `push`/`workflow_dispatch` run forces fresh resolution. If a brand-new LTS major temporarily lacks `liquidhaskell`, fails safely back to the last verified LTS snapshot (`lts-24.72`, GHC `9.10.3`, `liquidhaskell-0.9.10.1.2`). |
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
    PRs, and multi-layer caching (GHCup toolchain, Cabal store + Hackage index
    saved even on failure, and local `dist-newstyle`) keyed on the resolved
    Stackage LTS snapshot ID and `.cabal` file hash.
  - Passes `--skip-baseline` to `negative-proof.sh` after the baseline
    `lib:proof-core` proof step succeeds and builds with `-j` across all runner
    vCPUs.
- **Main & Scheduled Publication (`.github/workflows/pages.yml`)**:
  - Triggered on `main` push, scheduled refresh, `repository_dispatch`
    (`blog-publication`, `knowledge-publication`, `research-publication`), and
    `workflow_dispatch`.
  - Runs `prove-and-test` → `curate-and-stage` (with optional `EP_READ_TOKEN`
    and fail-closed retention gate) → `deploy` (`github-pages` environment) →
    `verify-live` (exact 4-file byte read-back against `https://ox0.uk/`).
  - On `schedule` and `repository_dispatch`, reuses the verified `ox0-curation`
    binary cached by `curation/` content hash when present (falling back to
    full proofs/build on cache miss or on `push`/`workflow_dispatch`).
- No custom merge-gate workflows, polling loops, or exact-HEAD replay
  certificate scripts.

## 3. Scoped Semantic Conformance (`EG #55`)

Verification covers six independent dimensions:

1. **Functional**: LiquidHaskell Layer 1 proofs (`Ox0.Proof.*`) + `cabal test`.
2. **Negative Control**: `curation/test/negative-proof.sh` (verifies
   LiquidHaskell rejects broken invariants) and `actionlint` negative control.
3. **Content**: Dynamic EP #2 discovery, `crates.io` / JetBrains Marketplace
   adoption, bilingual blog filtering, and upstream impact verification.
4. **Security**: Zero-JS / zero-`<script>` / zero-forbidden-ops-host checks
   (including percent-encoding, HTML entity, and split-tag obfuscation),
   zero-C-FFI `.cabal`, zero-XXE XML parser, and `zizmor`/`actionlint`.
5. **Visual & Accessibility**: Clean editorial light theme, WCAG AA contrast,
   `prefers-reduced-motion`, single `<h1>`/`<main>`, unique IDs, `h-card` +
   `rel="me"` + Schema.org Microdata.
6. **Publication & Regression**: Strict 4-file staging manifest, retention
   safety on upstream outage, Cold Bootstrap support, and live byte read-back.

## 4. Scoped Settings Verification (`EG #59`) & Portfolio Boundary (`EG #7`)

- Live GitHub repository settings (Pages, Rulesets, Secret Scanning,
  Dependabot Security Updates, Topics) are verified only during initial
  repository setup, security/Pages boundary changes, drift remediation, or
  incidents—never repeated on routine PRs or via recurring audit workflows.
- `ox0-uk` does **not** run a portfolio-synchronization workflow. Central
  Engineering Governance owns Engineering Portfolio Project #2 synchronization;
  `ox0-uk` is a strictly read-only consumer of Project #2 via `EP_READ_TOKEN`.
