# ox0.uk — Personal Engineering Home

`ox0.uk` is a zero-JavaScript, four-file static Personal Engineering Home (`index.html`, `styles.css`, `robots.txt`, `sitemap.xml`) built and curated by a **Pure Haskell + LiquidHaskell (PwTP)** pipeline.

## Architecture Overview

1. **Layer 1 — LiquidHaskell Proof Core (`curation/src-proof/Ox0/Proof/`)**
   Verified at compile time with Z3 SMT against the resolved, proof-compatible Stackage LTS toolchain (`--reflection --ple`):
   - `Ox0.Proof.Selection` — Bounded Top-N selection proving cardinality (`len v <= n`), subset soundness, strict descending order, and dual-key uniqueness.
   - `Ox0.Proof.Focus` — Fixed-point aggregate Focus score cap, integer half-life decay, basis-point switch margin, and hysteresis challenge state machine.
   - `Ox0.Proof.Featured` — Adoption band bounds, minimum score threshold soundness, slot bounds, and strict descending sort order.
   - `Ox0.Proof.Impact` — Bounded outcomes & reports with proved repository and URL disjointness (`outcomes ∩ reports = ∅`) and `not_planned` exclusion.
   - `Ox0.Proof.Retention` — Pure fail-closed retention & publication decision core with explicit visibility-failure, expiration, and TOCTOU safety theorems.

2. **Layer 2 — Haskell Curation Shell (`curation/src/Ox0/`)**
   Project code has no direct C FFI bindings or native regex/XML parser dependencies; some packages use bundled native code.
   - Closed-key strict JSON policy parser (`config/curation.json`) with **zero hardcoded project catalogs**
   - Dynamic Engineering Portfolio Project #2 discovery via `EP_READ_TOKEN` (with public GitHub owner-repo fallback) and automatic `crates.io` / JetBrains Marketplace adoption discovery
   - FIPS 180-4 SHA-256 via the established crypton library, linear-time deterministic classifier, zero-DTD bounded XML/RSS/Atom/Sitemap parser, and bounded HTTPS-only transport
   - Single-pass static template renderer, 4-file contract validator, and SHA-256 staging

3. **Layer 3 — Zero-JS 4-File Public Site (`site/` + `templates/index.html`)**
   - Strictly `index.html`, `styles.css`, `robots.txt`, and `sitemap.xml`
   - `site/index.html` is a checked-in preview snapshot for local contract tests, not the publication input. Pages renders current evidence from `templates/index.html` into a separate stage and verifies the staged package before publishing. Snapshot figures and cards are not live metrics.
   - Zero `<script>`, zero `<iframe>`, zero inline event handlers, zero internal operations hosts
   - IndieWeb `h-card`, `rel="me"`, and Schema.org Microdata without runtime JavaScript

## Local Commands (Stackage LTS GHC + Z3)

```bash
# 1. Resolve Stackage LTS (initially tries latest; reports lts-24.73 fallback if incompatible)
bash .github/scripts/resolve-stackage-lts.sh

# 2. Verify LiquidHaskell proofs + negative proof check
cd curation
bash test/negative-proof.sh

# 3. Build and run full test suite
cabal build all
cabal test all --test-show-details=direct

# 4. Validate policy and 4-file static site contract
cabal run ox0-curation -- check-policy ../config/curation.json
cabal run ox0-curation -- validate-site ../config/curation.json ../site
```

### Read-only public catalog export

`ox0-curation catalog-manifest <policy.json>` writes one JSON object to stdout
after complete GitHub public owner listing and Engineering Portfolio discovery.
It requires the existing read-only `EP_READ_TOKEN` and fails without it; this
command never falls back to an unscoped catalog. The `ox0-public-catalog-v1`
envelope includes the policy digest and observation time. Each project exposes
only its public name, canonical GitHub repository URL, optional language, and
stable `github-repository:<decimal GitHub REST id>` text key. It does not export
EP labels, repository descriptions, or publication state, modify the site,
or connect to Notion. A separate authorized consumer must bind the artifact
to its trusted producing revision and scope.

An offline `catalog-plan <policy.json> <catalog.json> <managed-fixture.json>`
command can compare that manifest with a normalized synthetic fixture. The
fixture must set schema `ox0-notion-managed-v1`, mark its managed row
inventory complete, and declare exactly the four managed property types:
Name/title, Repository/url, Source ID/rich_text and Language/rich_text. Rows
use the same four field keys as the manifest. A duplicate, stale/mismatched
manifest or incomplete/wrong schema fails closed. The plan emits only
create/update/noop actions; no existing private values, page IDs, human-owned
fields, or deletion instructions. This is not a Notion client and never writes.

The isolated Hub retry runs only on the first attempt of a non-forced owner
push advancing `experiment/ox0-notion-read` from the original approved
revision, never on branch creation, PRs or re-runs. Before the push, verify the dedicated
`notion-catalog-read` GitHub environment to allow only that exact branch, require
approval by the repository owner, and disallow protection-rule bypass. Set
`OX0_PRIVATE_HUB_READ_ON=true` and `OX0_PRIVATE_HUB_APPROVED_SHA` to the reviewed
commit in the environment, and keep the actual Hub ID and read-only token as
environment secrets only. Do not reuse the GitHub Pages environment. Confirm
the expected SHA before approving the single run. Remove or disable the
pilot credentials after the check. The separate read command only
retrieves the configured private Hub data-source schema and queries its rows
via Notion's versioned read API. No page mutations, shares, permissions, or
publication are implemented. Logs and workflow summaries contain counts only;
the row data and in-run plan are not uploaded. A later owner-approved setup
must use a read-only connection scoped to the actual private Hub source, not
any other database. The reader skips unmanaged manual rows, so a dry-run
`create` can coexist with a manually listed copy of that public repository.
Before any separately approved write behavior, an opt-in collision check may
look up only that exact eligible repository URL and flag the conflict; it
must not adopt or modify the manual row.

## Documentation

- [Agent Bootstrap](AGENTS.md)
- [Public Engineering Surface & PwTP Architecture](docs/architecture.md)
- [Engineering, Dependency, and Verification Policy](docs/engineering/engineering-policy.md)
- [Portable Agent Execution Policy (EG-AI-001 v2)](docs/engineering/agent-execution-policy.md)
- [Agent Recovery & Exact Evidence](docs/engineering/agent-recovery.md)

### Home page curation

Current Focus shows recent public default-branch commit subjects and bounded activity evidence. It does not use cumulative adoption or repeat repository descriptions. Featured Projects uses public repository descriptions and ranks tools by documentation, stable releases, and adoption. A project can appear in both when it meets both independent criteria.
