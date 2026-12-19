# ox0.uk — Personal Engineering Home

`ox0.uk` is a zero-JavaScript, four-file static Personal Engineering Home (`index.html`, `styles.css`, `robots.txt`, `sitemap.xml`) built and curated by a **Pure Haskell + LiquidHaskell (PwTP)** pipeline.

## Architecture Overview

1. **Layer 1 — LiquidHaskell Proof Core (`curation/src-proof/Ox0/Proof/`)**
   Verified at compile time with Z3 SMT against the latest Stackage LTS toolchain (`--reflection --ple`):
   - `Ox0.Proof.Selection` — Bounded Top-N selection proving cardinality (`len v <= n`), subset soundness, strict descending order, and dual-key uniqueness.
   - `Ox0.Proof.Focus` — Fixed-point milli-point daily cap, integer half-life decay, basis-point switch margin, and hysteresis challenge state machine.
   - `Ox0.Proof.Featured` — Adoption band bounds, minimum score threshold soundness, slot bounds, and strict descending sort order.
   - `Ox0.Proof.Impact` — Bounded outcomes & reports with proved repository and URL disjointness (`outcomes ∩ reports = ∅`) and `not_planned` exclusion.
   - `Ox0.Proof.Retention` — Pure fail-closed retention & publication decision core with explicit visibility-failure, expiration, and TOCTOU safety theorems.

2. **Layer 2 — Zero-FFI Pure Haskell Shell (`curation/src/Ox0/`)**
   Zero C FFI bindings (`no libpcre2`, `no libexpat`, `no cryptohash-sha256`, `no .hsc`):
   - Closed-key strict JSON policy parser (`config/curation.json`) with **zero hardcoded project catalogs**
   - Dynamic Engineering Portfolio Project #2 discovery via `EP_READ_TOKEN` (with public GitHub owner-repo fallback) and automatic `crates.io` / JetBrains Marketplace adoption discovery
   - Pure-Haskell FIPS 180-4 SHA-256, linear-time deterministic classifier, zero-DTD bounded XML/RSS/Atom/Sitemap parser, and bounded HTTPS-only transport
   - Single-pass static template renderer, 4-file contract validator, and SHA-256 staging

3. **Layer 3 — Zero-JS 4-File Public Site (`site/` + `templates/index.html`)**
   - Strictly `index.html`, `styles.css`, `robots.txt`, and `sitemap.xml`
   - Zero `<script>`, zero `<iframe>`, zero inline event handlers, zero internal operations hosts
   - IndieWeb `h-card`, `rel="me"`, and Schema.org Microdata without runtime JavaScript

## Local Commands (Stackage LTS GHC + Z3)

```bash
# 1. Resolve Stackage latest LTS snapshot (optional; uses lts-24.73 fallback if needed)
bash .github/scripts/resolve-stackage-lts.sh

# 2. Verify LiquidHaskell proofs + negative proof check
cd curation
cabal build lib:proof-core --flags="+verify-proofs"
bash test/negative-proof.sh

# 3. Build and run full test suite
cabal build all
cabal test all --test-show-details=direct

# 4. Validate policy and 4-file static site contract
cabal run ox0-curation -- check-policy ../config/curation.json
cabal run ox0-curation -- validate-site ../config/curation.json ../site
```

## Documentation

- [Agent Bootstrap](AGENTS.md)
- [Public Engineering Surface & PwTP Architecture](docs/architecture.md)
- [Engineering, Dependency, and Verification Policy](docs/engineering/engineering-policy.md)
- [Portable Agent Execution Policy (EG-AI-001 v2)](docs/engineering/agent-execution-policy.md)
- [Agent Recovery & Exact Evidence](docs/engineering/agent-recovery.md)
