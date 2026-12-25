# ox0.uk — Personal Engineering Home

`ox0.uk` is a zero-JavaScript-except-Google-Analytics static Personal Engineering Home (four required core files — `index.html`, `styles.css`, `robots.txt`, `sitemap.xml` — plus verified static raster assets under `assets/`) built and curated by a **Pure Haskell + LiquidHaskell (PwTP)** pipeline.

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
   - Single-pass static template renderer, 4-core-file + verified static asset contract validator, and full-bundle SHA-256 staging

3. **Layer 3 — Zero-JS-except-GA Static Public Site (`site/` + `templates/index.html`)**
   - Strictly four required core root files (`index.html`, `styles.css`, `robots.txt`, `sitemap.xml`) plus verified static raster assets under `assets/`
   - GitHub Pages serves the bundle at the site root. Its canonical URL must be a root HTTPS URL on the configured custom domain; an alternate path supported by the portable renderer is not a Pages deployment target.
   - `site/index.html` is a checked-in preview snapshot for local contract tests, not the publication input. Pages renders current evidence from `templates/index.html` into a separate stage and verifies the staged package before publishing. Snapshot figures and cards are not live metrics.
   - Exactly one policy-pinned GA `<script>` pair in `<head>`; zero other `<script>`, zero `<iframe>`, zero inline event handlers, zero internal operations hosts
   - IndieWeb `h-card`, `rel="me"`, and Schema.org Microdata without runtime JavaScript beyond GA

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

# 4. Validate policy and static site bundle contract
cabal run ox0-curation -- check-policy ../config/curation.json
cabal run ox0-curation -- validate-site ../config/curation.json ../site
```

## Licensing

The original implementation code in this repository is available under the
[MIT License](curation/LICENSE). This includes the curation package's original
code, the site's HTML template and CSS implementation, and its build and CI
scripts. When a file mixes implementation and content, the grant applies
only to the implementation.

This grant does not cover editorial writing, published or generated content,
images, logos, or third-party material or data. Separate terms and notices
continue to apply where present; this repository grants no additional rights
to material outside the code license.

## Documentation

- [Agent Bootstrap](AGENTS.md)
- [Public Engineering Surface & PwTP Architecture](docs/architecture.md)
- [Engineering, Dependency, and Verification Policy](docs/engineering/engineering-policy.md)
- [Portable Agent Execution Policy (EG-AI-001 v2)](docs/engineering/agent-execution-policy.md)
- [Agent Recovery & Exact Evidence](docs/engineering/agent-recovery.md)

### Home page curation

Current Focus shows recent public default-branch commit subjects and bounded activity evidence. It does not use cumulative adoption or repeat repository descriptions. Featured Projects uses public repository descriptions and ranks tools by documentation, stable releases, and adoption. A project can appear in both when it meets both independent criteria.
