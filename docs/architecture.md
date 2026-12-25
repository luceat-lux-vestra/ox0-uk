# ox0.uk — Public Engineering Surface & PwTP Architecture

## 1. Public Engineering Surface (`EG #25`)

`ox0.uk` is a **Personal Engineering Home** — not a raw link dump and not a
duplicate CMS. It curates and connects four dedicated engineering surfaces
while leaving data ownership in each source system:

| Surface | Canonical URL | Ownership & Role |
| :--- | :--- | :--- |
| **Personal Home** | `https://ox0.uk/` | Curated overview, active focus, featured projects, selected publications, upstream impact, and author profile (`ox0-uk`). |
| **Projects** | `https://github.com/luceat-lux-vestra` | Source repositories, releases, and package adoption (`crates.io`, JetBrains Marketplace). Enrolled via Engineering Portfolio Project #2. |
| **Knowledge** | `https://ek.ox0.uk/` | Structured engineering notes (`engineering-knowledge`, Quartz). |
| **Research** | `https://r2a.ox0.uk/` | Selectively published public research notes (Quartz); `ox0-uk` consumes only the public `r2a.ox0.uk` feed. |
| **Writing** | `https://blog.ox0.uk/` | Long-form articles (`ox0-blog` / Ghost). |

### Security & Privacy Boundaries

- Strictly **4 core static public files** (`index.html`, `styles.css`, `robots.txt`,
  `sitemap.xml`) plus **verified static raster assets** under `assets/`
  (`.jpg`, `.jpeg`, `.png`, `.webp`, `.avif`), each bounded in size, signature-verified,
  referenced 1-to-1 by `<img src="assets/...">`, hashed into the SHA-256 manifest,
  staged into Pages, and byte-verified live.
- **Zero runtime JavaScript except GA**: exactly one validator-pinned Google
  Analytics gtag pair in `<head>` for the policy measurement ID
  (`site.google_analytics_id`); every other `<script>`, plus `<iframe>`,
  `<object>`, `<embed>`, and inline `on*` handlers, is rejected fail-closed.
  GA sets cookies and sends visit data to Google; the page discloses this with
  links to the Google Privacy Policy and GA opt-out.
- **Zero private or internal exposure**: Private repositories are dropped in
  memory during discovery and never logged, persisted, or rendered. Internal
  homeserver/operations hosts (`forbidden_hosts`) are rejected across the four
  curated text files (`index.html`, `styles.css`, `robots.txt`, `sitemap.xml`)
  — including raw text, percent-encoding, HTML entities, CSS escapes, and
  tag-split text. Committed static binary assets under `assets/` are validated
  by allowlisted raster extension, byte cap, format header signature, 1-to-1
  HTML reference matching, and exact SHA-256/live byte integrity rather than
  binary metadata parsing.
- **IndieWeb & Structured Data without `<script>` beyond the GA pair**: Author identity uses pure
  HTML Microformats2 (`h-card`), `rel="me"`, and Schema.org Microdata
  (`itemscope`/`itemtype="https://schema.org/Person"`).

## 2. Three-Layer Pure Haskell + LiquidHaskell (PwTP) Design

### Layer 1 — LiquidHaskell Proof Core (`curation/src-proof/Ox0/Proof/`)

Compiled with `-fplugin=LiquidHaskell --reflection --ple` against Z3 SMT on the
resolved Stackage LTS toolchain. Depends strictly on `base` and `containers`:

1. **`Ox0.Proof.Selection`**: Bounded Top-N distinct selection proving
   cardinality (`len v <= n`), subset soundness, strict descending order, and
   dual-key uniqueness (`sourceKey`, `urlKey`).
2. **`Ox0.Proof.Focus`**: Fixed-point aggregate Focus score cap, integer half-life
   decay, basis-point switch margin, and hysteresis challenge state machine
   where illegal challenge states are unrepresentable. The required policy setting
   daily_cap_mp caps the aggregate project score for the lookback after decay.
   Decay follows the UTC day of each observed activity: the newest eligible
   commit anchors the one completed-work base, active commit days each
   contribute once, recent supporting activity contributes once, and a stable
   release uses its publication day. The repository's latest push does not
   refresh other evidence. The cap does not apply separately to each day.
   A full commit page can precede a newer author date, even after the score
   reaches its cap. Within the shared deadline, the collector reads up to
   five pages of 100 commits to select the newest safe subject it observes.
   An incomplete history yields a lower bound when a count is available.
3. **`Ox0.Proof.Featured`**: Bounded adoption bands, minimum score threshold
   soundness, eligibility gating, slot bounds, and strict descending sort order.
4. **`Ox0.Proof.Impact`**: Bounded outcomes and reports with proved repository
   and URL disjointness (`outcomes ∩ reports = ∅`) and `not_planned` exclusion.
5. **`Ox0.Proof.Retention`**: Pure fail-closed retention and publication
   decision core proving visibility-failure override, expiration guard, and
   TOCTOU revalidation safety.

### Layer 2 — Haskell Curation Shell (`curation/src/Ox0/`)

No direct project FFI bindings or native regex/XML parser dependencies.
Transitive dependencies can use bundled native code.

- `Ox0.Crypto.Sha256`: FIPS 180-4 SHA-256 backed by the established `crypton` package, which builds
  bundled native code. The adapter uses the public byte-array provider matching
  the resolved crypton release (`memory` for 1.0.x, `ram` for 1.1.x and 2.x) and preserves raw
  digest bytes and lowercase Base16 output.
- `Ox0.Codec.StrictJson`: Closed-key strict JSON parser (`config/curation.json`)
  with duplicate-key, nesting-depth, and raw-exponent overflow rejection plus
  exact arbitrary-precision integer bounds.
- `Ox0.Codec.StrictXml`: Zero-DTD / zero-ENTITY bounded XML, RSS, Atom, and
  Sitemap parser. After the byte, UTF-8 and declaration checks, HXT's pure
  grammar parsers check the original XML text. They perform no resource
  loading. Only `xml-conduit` builds the tree used for extraction and
  namespace checks, from the same input. Atom article paths and inherited
  bases map standard Unicode IRI characters to UTF-8 URI escapes before
  resolution; the publication source's HTTPS and exact-host checks remain.
- `Ox0.Net.Http`: Bounded HTTPS-only `http-client-tls` client supporting GET
  and JSON POST (GraphQL), `redirectCount = 0`, end-to-end async-safe timeouts,
  chunked byte cap, and case-insensitive header deduplication.
- `Ox0.Evidence.Collectors`:
  - **Dynamic EP #2 Discovery**: Queries GitHub Project #2 via GraphQL when
    `EP_READ_TOKEN` (Classic PAT, `read:project` + public read) is configured,
    dropping private repos immediately in memory. Falls back cleanly to public
    `/users/{owner}/repos?type=owner` pagination ONLY when `EP_READ_TOKEN` is
    unset (PR runs or local development), excluding archived, forked, backup
    (`*-bak`), and meta repositories.
  - **Automatic Package Adoption Discovery**: Queries `crates.io` (respecting
    the 1 req/s crawler policy under the shared collection deadline) for public
    Rust repositories and JetBrains Marketplace (`plugins.jetbrains.com`) from
    repository metadata (`homepage` numeric ID or `xmlId`).
  - **Shared End-to-End Budget & Bounded Parallelism**: Uses `async` + `QSem`
    for bounded concurrent GitHub/feed reads under a single shared collection
    deadline that reserves time for live revalidation and staging; budget
    exhaustion returns typed `CollectionBudgetExhausted` evidence and never
    publishes `ModeFresh`. The final clock sample follows evaluation of all
    selected cards, metrics and collection diagnostics, including Impact scores.
  - **Transient Outage Isolation & Direct Visibility Confirmation**: Network
    errors, HTTP 5xx, and 429 rate limits mark `sourcesDegraded = True` while
    keeping `visFailure = False`, so `decideRetention` protects a healthy live
    `ox0.uk` deployment instead of overwriting it. When live HTML is available,
    the collector directly checks linked repos absent from the public listing
    (`GET /repos/{owner}/{repo}`). HTTP 404 or HTTP 200 with `private = true`
    confirms visibility loss. Only without a live HTML baseline does a
    complete HTTP 200 owner listing establish loss when a previously
    selected, non-expired Focus repository is no longer listed as public.
    Confirmation cap/budget exhaustion marks visibility uncertain, blocking
    retention without asserting a repository turned private. Confirmed
    visibility loss short-circuits enrichment and routes to
    a dedicated static SafeShell with approved links only.
  - **Defensive Feed & Impact Filtering**: Applies a minimal consumer defense
    on downstream RSS feeds: it drops root (`/`) and `/tags/` listing
    paths after decoding percent-encoded ASCII unreserved characters for
    comparison only. It leaves other folder hubs (such as `/concepts/`)
    and article links unchanged and drops entries with empty titles.
    Upstream Quartz repositories own frontmatter
    `title`/`date` and `CreatedModifiedDate` metadata; `Ox0.Proof.Selection`
    enforces per-source `sourceKey` distinctness so each configured publication
    source retains its own slot while ordering uniformly by feed timestamp.
    Deduplicates `-en`/`-ko` pairs favoring English only for sources with
    `pair_locale_suffixes` enabled (currently Writing); other sources retain
    exact path spelling, including trailing slashes. Duplicate links retain
    the newest observed entry within the same language preference. HTTPS
    port 443 and the omitted port share an identity. Other ports remain
    distinct, and the selected link keeps its original spelling. Requires
    merged PRs or completed high-signal fixes for `KindOutcome`.
- `Ox0.Site.Render` & `Ox0.Site.Contract` & `Ox0.Site.Staging`: Single-pass
  slot substitution (`{{OVERVIEW_METRICS}}`, `{{FOCUS_ITEMS}}`,
  `{{FEATURED_ITEMS}}`, `{{PUBLICATION_ITEMS}}`, `{{IMPACT_ITEMS}}`), dedicated
  policy-only SafeShell rendering (`renderSafeShell`), strict 4-core-file +
  verified static raster asset contract validation (format signature, byte cap,
  and 1-to-1 HTML reference matching), and full-bundle SHA-256 staging manifest.

### Layer 3 — Ephemeral State & Bootstrap Semantics

- **Focus confirmation days** count distinct UTC observation dates for the
  same qualifying challenger and incumbent. A second run on the same date
  adds no confirmation. Skipped dates add no confirmations and do not reset
  a challenge while the saved state remains within `state_max_age_days` of
  the previous observation. A different pairing starts at one.
- **Two-Phase Focus Hysteresis State (`--state` / `--proposed-state`)**: Stored
  in GitHub Actions cache (`actions/cache/restore` + `actions/cache/save`).
  For a pending deployment, fresh runs write candidate state and its complete
  staged bundle manifest (the four required core files plus any verified
  `assets/*` entries) to `--proposed-state` without mutating the last committed
  `--state`. Pages verifies the packaged bytes against the validated stage and
  proposal before publishing. After publication, `verify-live` checks all four
  core files plus every staged static asset and rereads the index to detect a
  revision change during those reads before promoting state. This is not an
  atomic CDN snapshot. Exact fresh no-op runs and retention checks also reread
  the index after the companion files and referenced assets.
  A changed or unreachable closing index prevents an exact match and leaves
  committed Focus state intact.
  Failed uploads, deployments, or live read-backs leave committed state intact.
  A run checks that its revision still equals current main before publishing
  and before persisting state (including the no-op path); these are fresh ref
  observations, not a lock shared with GitHub's Pages service.
- **Retention is not expiry**: The configured 48-hour retention window limits
  when the application can attest a healthy unchanged live bundle as retained.
  A degraded run does not publish a replacement. The CDN may continue serving
  the last successfully deployed files after the window expires. A definite
  visibility loss still takes priority and curates the static SafeShell.
- **Cold Bootstrap**: Four definitive HTTP 404s establish that the public
  bundle is absent. If upstream evidence is unavailable, that permits the
  dedicated SafeShell. A lone index 404 with present or unreachable companion
  files is not confirmed absence and does not authorize a degraded deployment.
  A clean fresh run may deploy its validated bundle directly.
