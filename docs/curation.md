# Automatic engineering portfolio curation

This document records the implementation stages of #4. The production automation
candidate below supersedes the historical dry-run stages: the candidate Pages
workflow schedules refreshes and persists observation state. Automatic publishing
is not active on production until the reviewed candidate is merged and deployed.

## Module boundaries

The build-time implementation separates shared policy/data contracts (`curation_core.py`), bounded HTTP framing (`curation_http.py`), GitHub read-only transport and pagination (`github_source.py`), pure rankers and hysteresis (`curation_rank.py`), Focus evidence collection (`focus_curation.py`), public web source contract/transport (`public_source.py`), shared repository evidence (`repository_source.py`), independent Featured, Latest and Notable adapters (`portfolio_source.py`, `publication_source.py`, `contribution_source.py`), external Blog/Marketplace contracts (`blog_locale.py`, `marketplace.py`), advanced CLI/policy (`advanced_curation.py`), preview/snapshot rendering (`curation_preview.py`) and publication decisions (`curation_publish.py`). Rankers do not import collectors, HTTP clients, or publication code. Existing CLI entry points are unchanged. All network and visibility checks remain in collectors/transports.

## Current operational decisions

The 2026-12-11 UTC read-only diagnostic of candidate `de4a729`
([run 48839162811](https://github.com/luceat-lux-vestra/ox0-uk/actions/runs/48839162811))
completed strict collection and public artifact validation in 260.194 seconds,
with 562 logical HTTP requests / 562 attempts and no failures or retries.
Focus accounted for 429 requests and 197.923 seconds, including 252 PR detail
and 147 PR file-list requests. The remaining collectors and final eligibility
checks completed without error. All 13 cards and the four-file manifest were
produced. This is one live observation, not a worst-case bound or quota guarantee.

Retain daily full collection and the existing run-scoped release evidence.
Do not add persistent evidence caches, incremental collection, conditional
requests, or parallelism without a demonstrated budget or reliability problem.
In particular, final identity and visibility checks remain uncached. The
30-minute refresh job timeout is a guard, not a target latency.

Keep snapshot validation, rendering and staging together in the preview module
for now: they share the public artifact contract and atomic commit boundary.
Do not introduce more modules solely to reduce file length. Publication owns
the observation cache and the following explicit outcomes:

| Mode | Public output | Observation state | Deploy |
| --- | --- | --- | --- |
| fresh | Complete validated snapshot | Replace atomically | Only on live-byte mismatch |
| degraded | Complete available sections, explicit gaps | Preserve | Only on live-byte mismatch |
| retained | Previously deployed bytes revalidated | Preserve | Never |
| safe_shell | Static shell without dynamic cards | Preserve | Only on live-byte mismatch |

A local output or manifest preparation failure aborts rather than attempting
source-outage recovery. An ordinary total source failure may retain only a
revalidated prior observation; visibility failure bypasses retention. Every
non-fresh outcome remains a failed freshness gate even if safe output is
published. The publication decision derives deployment and freshness from
these modes; the observation file is not deployment authority.

Public web requests run in a short-lived standard-library subprocess with a
hard request timeout; expiry kills and reaps the worker, allowing the origin
isolation boundary to handle the failure. This is distinct from the socket
inactivity timeout. The worker returns only bounded response bytes. Live production hash checks
reuse that same worker with no-cache and identity-encoding headers, and
only the four fixed canonical artifact URLs. Each live file request has
the same hard deadline across connection setup and complete body reading;
expiry is a mismatch, allowing the existing verification retries. The
manifest comparison makes at most four such requests per attempt. The
post-deployment verification command additionally takes an explicit total
budget from the workflow (480 seconds within its 600-second job timeout).
All attempts, file reads and retry intervals share that monotonic deadline;
a late match or an interval that consumes the remaining budget fails verification. Sitemap
evidence is fetched once on demand only for a matching OG fallback; explicit
canonical evidence needs no sitemap. A future RSS timestamp is rejected
when used as the date authority, not when superseded by verified page metadata.
State and preview output paths must be disjoint; a directory state destination
is invalid before collection. The state directory and temporary observation file
are prepared before the output commit; the final state is replaced only after
the output passes verification. Local destination inspection and preparation
errors abort without source recovery. A late state replacement failure still
aborts rather than returning a publication decision.

Each publication origin has a configured monotonic time budget
(`advanced.publications.max_origin_seconds`, initially 120 seconds, chosen to
leave ample headroom for the 30-minute refresh job). Its feed, page and sitemap
workers use the smaller of the remaining budget and the per-request timeout.
The complete Blog locale catalogue read also runs within the remaining budget.
Expiry discards that origin's partial evidence; other origins remain eligible.
This is an origin budget, not a guarantee on the total GitHub collection or
the operating system's process-creation time. Public URL evidence uses ASCII
wire URLs (non-ASCII paths must already be percent-encoded); require complete
HTTP 200 responses without any Content-Range field (including an empty field).
Public URLs are limited to 8192 ASCII bytes before transport. The bounded
HTTP reader rejects ambiguous transfer coding and verifies chunk sizes,
CRLF delimiters and the final trailer terminator directly on the buffered
wire stream; unsupported framing fails closed. RSS must contain exactly one
direct channel, which may be empty. After successful atomic output or state
replacement, do not clean up the former temporary pathname. Language tags are bounded to the
accepted application subset (63 characters, 1–8-character subtags, complete
extension/private-use sequences and no repeated extension singleton).
RSS and sitemap parsing use a shared XML parser with a rejecting DOCTYPE
callback; comments and CDATA containing declaration-like literal text are
not DTDs and remain admissible. A missing
or invalid RSS date is not fatal when verified page publication metadata
supplies the date; fallback requires a usable RSS date. Incomplete foreign
or inert metadata contexts cannot establish absence of a canonical.
The metadata tokenizer is not an HTML5 tree builder: foreign-content
breakout tokens and possible metadata at foreign integration points make
the page ambiguous, even if the foreign root later closes. Integration
contexts are scoped to their matching close tokens, including self-closing
foreign elements; mismatched contexts fail closed. Ordinary
SVG/MathML without such transitions is still ignored as non-document
evidence. This conservative boundary also applies when an explicit
canonical was found; it is not a general-purpose HTML validator. Raw marked
sections (including CDATA-like syntax) and HTML script comment openers
are unsupported metadata contexts; they fail closed even if a canonical
would otherwise match. This may reject legitimate pages containing such markup.
Standalone preview snapshots are read and written within the configured
publication state byte cap; oversized previous input is rejected before
JSON decoding. Cached state reads use the same actual-byte bound. Standalone
Focus diagnostics can contain full ranking evidence, so their input and output
use the configured collection response byte cap. A prior challenge requires
a full prior selection, and its confirmation count cannot carry across an
incumbent vacancy.
Retention rechecks all configured publication origins even when Latest
was empty. Decoded display text and human-readable attributes use the
same Latin-letter subset as editorial titles, while structural attributes
retain the existing scalar/character policy.

The historical design/probe sections below document evolution, not additional
live services or active alternative implementations.

## Public source and eligibility

`config/curation.json` is the reviewable public-facing editorial policy.
Repository IDs and names are the verified GitHub identities, not hard-coded
activity counts. Only explicitly eligible product families can be selected.
The current catalogue admits product activity only. Supporting evidence is
excluded until a separately reviewed catalogue change; the generic support-family
model remains covered by synthetic fixtures. Arkst is currently ineligible for
Focus. New projects or eligibility changes require a reviewed catalogue change.

For admitted repositories, the collector confirms ID, public
visibility, fork/archive state and default branch before and after the
collection. An unconfirmed public identity is a visibility failure, not a
successful empty feed. No private Projects API or private research repository
is queried. Only use a site-scoped read-only Actions token or a public-read
credential; never a broad private-repository token. Public identity and visibility checks use the same narrowly scoped read-only transport as activity collection.

The collector searches owner-authored merged and recent open PRs per repository.
It consumes all search pages up to the documented 1,000-result limit; changing
totals, duplicate records, incomplete results and configured bounds fail closed.
The PR number and repository identity bind search results to PR details: REST
issue IDs and pull-request IDs are distinct. PR file lists must match the actual
changed-file count. Archived/forked repositories do not participate. Eligible
releases must be published, non-draft and non-prerelease. PRs are restricted to
the current default branch to avoid counting the same work again as it flows
between branches.

Source classification uses reviewable title and path predicates, not lines
changed. CI/dependency/governance churn is conservatively excluded, actual
source changes qualify as product work, and test/benchmark paths plus an
evidence-bearing title may qualify as proof activity. This is a heuristic for
activity classification, not proof of test success or architectural quality.
Unknown/ambiguous paths are not scored. Focus and Featured share one run-scoped, immutable normalized stable-release
observation per repository identity/name, only after a complete validated
release list. Failed reads are not cached; an incomplete Focus section discards
its observations before Featured. Standalone collectors and retention checks
create fresh observations. Repository eligibility checks always query the API,
including final selected-project gates. This avoids duplicate release-list
pagination without caching visibility or persisting release evidence. It is
still an observation, not a transactional view of concurrent GitHub changes.
No raw PR body, title, patch, token or
untrusted HTML is persisted by the CLI. Output contains only normalized public
identity, event type/date/URL, source coverage and selected family IDs.

References:
- https://docs.github.com/en/rest/search/search
- https://docs.github.com/en/rest/issues/issues
- https://docs.github.com/en/rest/pulls/pulls

## Focus scoring v1 (initial hypothesis)

For each eligible family, collect completed events in the rolling 30-day window.
At least one completed event and a completed event within the last 14 days are
required. Open PRs alone cannot qualify a family. The configured open limit
caps additional open work and duplicate PR identity is counted only once.
Linked issues and commits are not scored separately; standalone commits are
omitted until independently verifiable deduplication is implemented.

For UTC day d, let P(d) be the sum of admitted event weights (merged product PR
5, proof PR 3, stable release 8, open PR 1). The score is:

    sum_d(log(1 + min(daily_cap, P(d))) * decay(d))
      + active_day_weight * sum_completed_days(decay(d))

where decay(d) = 2^(-age_in_UTC_days / half_life_days). The current cap is 12,
half-life 10 days, and completed active-day bonus 0.3. Sort by unrounded score
descending and stable numeric family ID ascending. Up to two cards are selected.
A challenger must exceed the weakest incumbent by 15% for two distinct
successful UTC-date observations; a retry on the same date does not count twice.
If an incumbent ceases to qualify, fill the vacancy immediately. Failed
collections must not be used to advance selection state.

These initial values require real-data calibration; a high score is not a
measured skill level or quality claim. Search completeness is checked against
the API-reported total, not proof that the search index is up to date or a
transactional historical snapshot. An older --as-of timestamp filters currently
retrieved evidence; it does not reconstruct historic open-PR state. Search
index lag, classification false negatives, budget/rate-limit behavior and
repository renames remain explicit operational concerns.

## Run

From the repository root, run the existing offline test suite:

    python3 -m unittest discover -s scripts -v

Dry-run with a narrowly scoped public-read token supplied in the environment:

    python3 scripts/focus_curation.py > /tmp/ox0-focus.json

The CLI accepts --as-of ISO-8601 and --previous PATH (a prior successful
full dry-run JSON or selection object). stdout is structured JSON on success;
incomplete collections exit nonzero. Do not use a partially written stdout
file as a snapshot. The standalone Focus CLI does not retain or publish a live snapshot; the production workflow below manages observation state.

Before enabling automated publication, run a complete real-data dry-run,
inspect qualifying evidence and weights, compare sensitivity, implement the
other rankers, and complete snapshot freshness/visibility revalidation,
English-only rendering, fail-closed HTML validation, scheduled no-change
behavior, and recovery. Keep the existing four-file Pages allowlist and no
runtime JavaScript. The existing site remains authoritative until the complete
reviewed implementation is deployed.

## Advanced curation candidate

The advanced dry-run module adds independently configured selection policies.
Use a public-read token with no private-repository access and invoke:

    python3 scripts/advanced_curation.py --section featured
    python3 scripts/advanced_curation.py --section latest
    python3 scripts/advanced_curation.py --section notable

Featured uses editorial eligibility and reviewed English descriptions, public
repository identity and visibility before/after collection, nonempty README
presence, stable published releases, and bounded star bands. Featured admission
requires both documentation and verified stable distribution (GitHub release or
JetBrains Marketplace). A README alone, high star count alone, or an empty
slot is not sufficient. Unknown adoption remains admissible when distribution
is verified. Alternative capability evidence requires a separately reviewed
adapter and admission rule; it is not inferred from repository metadata. For the
catalogued JetBrains plugins, the public Plugin API verifies the configured
XML ID and immutable numeric ID, visible/unblocked metadata before and after
the stable update request, and approved, listed, non-hidden updates from the
default channel. The bounded latest-update response is checked for valid IDs,
versions and non-future timestamps. Plugin-level approve is not used as an
update approval flag. The previous Maven metadata route returned HTTP 404
for all three plugins; it is no longer used. The live contract probe verified
the JSON plugin/update endpoints with HTTP 200 on 2026-12-10; these public
endpoints remain external compatibility dependencies, not guaranteed APIs.
Both GitHub releases and verified Marketplace stable distribution earn the
same maturity points once. Marketplace cumulative downloads are not unique
users; stars and downloads use independent configured bands and only their
maximum contributes to adoption. Unknown is null, not zero. Band thresholds
are initial editorial heuristics, not equivalent measured adoption or quality.
Zed registry evidence and objective proof of technical depth are not implemented.
Focus overlap breaks ties only.
Arkst is not admitted to Featured in the initial editorial configuration.

Latest consumes only public same-origin RSS and canonical HTML pages. HTTPS
host/path restrictions, no redirects, size/time caps, DTD/entity rejection,
English title screening and recognized page language metadata are mandatory.
Title script screening is a heuristic, not language identification. EK/R2A
admit English-titled pages declaring en or ko; Korean pages carry the explicit
"Article in Korean" label, never imply an English body, and retain verified
canonical URLs when available. The exact public contract probe found no canonical
tag on 14 EK/R2A pages, but matching og:url, successful same-origin HTTP
response, and exact public sitemap membership on every page. For these two
sources only, a missing canonical permits a unique matching og:url plus exact
RSS/sitemap URL agreement. A present but conflicting/multiple canonical is
never overridden. Blog still requires explicit canonical metadata. Sitemap
parsing is bounded, same-origin, rejects unsafe XML and duplicate URLs.
This aligns with the English homepage's original treatment of
Korean articles. A Quartz feed timestamp can represent configured created or
modified dates rather than verified first publication: if explicit page
publication metadata is missing, use RSS timestamp only for ordering, set
published=null, date_source=feed_order_only and omit display publication date.
Do not label such a timestamp as a verified modification date either. The feed-only
publication-date authority is rejected for both Quartz origins. An explicit malformed,
empty or conflicting page publication date rejects that article, not the entire
origin, and cannot fall back to RSS. Unsupported HTML comment delimiters are
rejected conservatively rather than inferring canonical absence. Ghost
publisher RSS pubDate is allowed for verified English Blog pages. Blog's public
Article manifest locale/slug map is collected at a pinned public revision,
intersected with actual published RSS URLs, and only explicit en variants are
eligible. A manifest alone never confers publication authority. Legacy posts
without managed English locale evidence are omitted. All source endpoints
were fetched successfully in the first live diagnostic; the revised admission
policy and final results still require revalidation after the contract adapter change.

Notable searches owner-authored public external issues and PRs (complete
API-reported pagination or failure). An over-cap historical query is recursively
split using disjoint UTC creation-date ranges, including open-ended extremes.
Parent totals must agree with complete child totals; duplicate IDs and records
outside the partition fail closed. The configured 32 logical search-query budget
per issue/PR kind bounds partition work (each query retains its own page limit).
A single-day bucket exceeding capacity or index inconsistency disables Notable
rather than silently truncating the ranking. This is not an API index snapshot. Public repo identity/visibility, fork and
archive flags are checked before details and again before output; advanced
metadata uses the same site-scoped read-only or public-read credential as the
collector rather than a separate anonymous IP quota. Only explicitly public
metadata and public search candidates are eligible; no broad private credential
may be supplied. Focus now uses the same scoped authenticated metadata checks; the explicit public/private flags and pre/post immutable identity gates remain mandatory.
 actual authorship and canonical thread URLs must
match. Configured technical evidence signals are scored once, not by frequency;
this is a reproducibility/evidence heuristic rather than a verified impact
measurement. One recent verified outcome plus up to three evidence-rich
reports are selected, at most one per upstream repository. Verified outcome:
authored merged PR or closed/completed report with same-repo timeline
GitHub GraphQL current ClosedEvent whose closer directly identifies a
same-repository merged PR, with a valid merge commit, public visibility and
coherent dates. The REST issue identity and state must agree with GraphQL;
only the most recent close/reopen event is requested. A PR body, generic
mentions, commit-only closure or manually closed status alone are not
sufficient. Unconfirmed closure can still qualify as a technical report on
independent evidence. No Markdown syntax inference is used. Distinct labels prevent claiming another author's PR.
No raw issue body, patch, private content or unverified impact claim is emitted.
Comment/review-only contributions are not admitted by this initial policy.

Highlights is omitted until distinct milestone evidence and provenance can
justify it. These collectors and rankers were first implemented as dry-run components;
the later production automation candidate integrates them with snapshots and fallback. Feed endpoints, live metadata compatibility,
coverage, actual selections, availability/locale constraints, rate budget and
ranking calibration still require isolated runner diagnostics. An unavailable
source fails the affected collection; the later production policy can publish
complete fresh sections only, explicitly marking the others unavailable.
Existing Pages output and all canonical/admin boundaries remain unchanged.

GitHub HTTP failures now report a sanitized route, status, category and numeric
rate-limit resource/remaining/reset/retry-after evidence; never raw response
body or credentials. Primary rate limits respect the reset timestamp; secondary
throttling honors Retry-After (otherwise bounded 60-second backoff for 429).
Unknown 403 and 404 fail closed rather than being reclassified as private or
successfully empty. Per-request waits are capped at the configured 90-second
budget, and runner timeout remains the outer bound. Reference:
https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api
The earlier Notable anonymous metadata 403 cause is not proven; the subsequent Focus diagnostic explicitly reported primary_rate_limit, core remaining=0. The separate anonymous quota is removed for Focus as well. Subsequent failures remain actionable without weakening public eligibility checks.

## Source-contract probe follow-up

Live run 48504645233: Notable passed (99 public threads, 18 candidates); Focus failed with confirmed anonymous core quota exhaustion. Latest fetched all feeds but EK/R2A canonical checks rejected all 14 candidates. Marketplace metadata request failed with no HTTP status preserved. Before changing the latter two adapters again, inspect the exact public response metadata, including HTTP status, redirects, canonical/OG URL and sitemap intersection, and documented Plugin Details API. No inference of success from README links or mere reachability. Preserve the raw-feed/HTML trust boundary and distinguish missing metadata from contradictory metadata.

Live contract probe 48506359542, jobs 149013146636 and 149013147053: both
passed. Authenticated Focus collected 148 events, selected MarkFlow and
oxide-batch. Marketplace plugin IDs 31121/30447/31576 match configured XML
IDs; observed stable versions 26.09.02.055932, 26.04.02.052614, 1.1.0 and
cumulative downloads 1632, 162, 278 respectively (observation only). EK sitemap
26 entries and R2A sitemap 6 entries; all 10+4 RSS candidates were HTTP 200,
ko, canonical absent, one exact og:url and sitemap membership, publication
metadata absent. The revised adapters now consume the observed contracts;
actual integrated collector selection and CI remain separate acceptance gates.

## Integrated preview and snapshot contract

All four collectors have passed separate live diagnostics: Focus (148 events,
MarkFlow and oxide-batch), Notable (99 external threads, 18 candidates),
Featured and Latest in run 48511074611 (both successful). Featured diagnostic
without Focus tie context selected MarkFlow, zMyBatis, erdMaid, CrossInput.
Latest admitted 10/10 Knowledge, 4/4 Research, 4/7 Writing and selected the
backlog-depth-vs-age, detection-without-containment-is-not-a-safety-control,
and English allocator benchmark articles. The integrated path passes actual
Focus IDs into Featured; the results may differ at ties. No fabricated
English translation or publication dates.

`scripts/curation_preview.py` collects all four sections and builds a new
preview directory only after all collection, projection and rendering succeed:

    python3 scripts/curation_preview.py --output /tmp/ox0-preview
    python3 scripts/curation_preview.py --output /tmp/ox0-next --previous /tmp/ox0-preview/snapshot.json

The caller supplies a narrowly scoped read-only public-data token via
GITHUB_TOKEN. A single injected UTC observation time anchors collection and
ranking. The snapshot records schema, policy digest, observation timestamp,
Focus selection state, validated display fields and content SHA-256. The
digest identifies the selected display projection (not a signature or an
attestation of source truth). Raw source bodies, patches, tokens, scores and
unnecessary metadata are not emitted. Coverage is separate from display data.
The snapshot and coverage never enter the public directory.

A compatible previous snapshot at most seven days old can contribute only
Focus selection/hysteresis state. A changed policy/schema or older state
resets selection. Previous rows are never treated as fresh evidence, and
rendering rejects snapshots older than 24 hours. Fresh collection failure
does not write a partial preview, overwrite an existing preview, or advance
selection state. A fresh successful empty collection can render an honest
empty state. The clock, age bounds and policy digest are independently tested.
These are preview contracts, not a deployed retention or revocation mechanism.

The template preserves the existing navigation, hero, layouts, and About;
generated regions are Focus, Featured, Latest and Notable. Quartz slug-shaped
titles are mechanically converted to spaced sentence-case text without
inventing acronyms or translations. Korean articles are labeled, undated
Quartz articles have no display publication date. Verified upstream fixes
link the original report and separate upstream PR, not an authored-PR claim.
All dynamic text is escaped, links and selected data are validated against
allowlisted sources and exact repository/thread identities. The existing
static HTML parser contract is checked. The output contains exactly index.html,
styles.css, robots.txt, sitemap.xml under public/; no runtime JS.
At the historical preview stage, source-tree index.html, CSS and Pages workflow were unchanged; subsequent automation updates CSS and Pages as documented below.

The following were acceptance requirements for the subsequent automation stage: prove the integrated real-data preview,
review rendered content and responsive/accessibility behavior, and complete
a single main-only deployment authority and persisted selection state,
no-change and retry behavior, final public-visibility/revocation checks and
bounded stale-deployment handling. A failed collection must not republish
stale rows; existing live Pages content does not disappear automatically on
failure, so visibility revocation and operational recovery require explicit
workflow design. No existing production deployment is modified by the preview.

## Production automation candidate

The existing Pages workflow is the single deployment authority. Main pushes,
daily 03:27 UTC (12:27 KST) and manual dispatch refresh the curation;
pull requests run offline tests only. Main executions share a concurrency
group and do not cancel in-flight deployments. Before collecting and again
before deploying, the workflow checks the current main ref; a superseded
run cannot intentionally deploy. There is still an unavoidable race after
the final ref check; the next main run reconciles the output.

The optional Actions cache stores one bounded JSON file of normalized public
observation state and four file digests. Only trusted main runs restore/save
this state. It is not a database, durable deployment ledger or authority for
public content; eviction/invalid data resets selection, and the policy hash
guards compatibility. Each successful observation receives a unique cache key.
Even when deployment fails, successful observations may advance hysteresis;
a cached snapshot is never treated as successfully deployed. No repository
write token, generated commit, extra deployment workflow or client-side API.
No cache, raw issue bodies, tokens or diagnostics are included in Pages.
Cache actions v6: https://github.com/actions/cache.

Publication decisions:

- Fresh collection: validate the generated four files. Compare all four exact
  SHA-256 values with HTTPS responses at the canonical production origin
  (redirects rejected). Skip deployment only if every byte matches; otherwise
  deploy changed content, including static CSS changes. Cache fresh observation.
- Partial collection failure: each complete section can publish its own freshly
  verified cards; failed sections are explicitly unavailable (not successful empty
  rankings). Latest also isolates complete publication origins (Knowledge,
  Research, Writing): a failure discards all candidate rows from that origin,
  while other complete origins remain eligible. The snapshot records
  `partial_latest` in configured source order, binds it to the content digest,
  rejects cards from failed origins and renders an explicit source notice.
  An origin is complete only after collection and validation of its potential
  selected card. All-origin failure is a Latest section failure; visibility
  errors remain visible to the all-section retention gate. Strict preview and
  retention still require all origins. Any partial origin marks the refresh
  degraded, even if its cards would not have won a slot. Never copy old cards
  into this artifact or advance cached selection.
  Featured uses no Focus tie-breaker if Focus failed. Project sections share a
  visibility boundary: a confirmed project visibility failure suppresses both;
  every surviving selected project is rechecked after all collectors, including
  successful and strict preview runs. A failed final eligibility confirmation
  suppresses both project sections (strict preview fails). Strict preview still
  requires all four collectors. A degraded publication fails
  the workflow after byte verification, including no-change decisions.
- All-section collection failure: no state advance. A prior compatible observation at most
  48 hours old may be retained in place (never re-rendered for deployment)
  only if its manifest matches a deterministic reconstruction, the live
  bytes match and its Focus family repos, Featured distributions, Latest
  entries and selected upstream reports/fixes pass fresh public checks.
  Explicit visibility errors bypass retention. Missing or contradictory
  evidence, mismatched bytes, changed policy/template, cache loss or expired
  state produces a safe shell with all four dynamic regions unavailable.
  The fixed navigation, hero, topics and About remain. An identical already
  deployed safe shell needs no redeployment.
- Verify the actual public file digests after deployment or a no-change
  decision, with bounded retries; a failure is visible in Actions. Even
  successful retention or safe-shell publication marks refresh degraded and
  fails the workflow after byte verification. A future successful refresh
  replaces the safe shell automatically. If a deployment fails, the next
  execution compares the actual site, not cache history, to retry as needed.

This is a conservative scheduled revocation strategy, not an immediate
revocation guarantee. GitHub schedule delays, runner cancellation, network
outages or deployment failure can leave existing static Pages content online
beyond the intended bound; manual dispatch and operator intervention remain
necessary for urgent takedowns. Public history, third-party caches and old
diagnostic logs cannot be recalled by this workflow. Cache state contains
only previously public normalized fields; it must never contain secrets.
Cache restore/save service failures are non-blocking: a successful fresh artifact
can be published without remote observation persistence. Cache action warnings
remain visible; a later run can reset or recover its compatible observation state.
The actual Pages environment remains an external dependency.
The new workflow, full browser layout, retention path and no-change behavior
must be verified before final acceptance; unit fixtures alone do not prove
the production schedule or deployment permissions.

## Final review hardening

PR-file pagination uses a dedicated configured budget covering the 3,000-file limit. All retry delays share the same per-request budget. Bounded HTTP reads reject truncated fixed-length bodies; incomplete chunked responses reach the collection fallback or failed live verification. Writing requires its locale catalogue, ambiguous page evidence attributes are rejected, PR text cannot establish upstream fixes, and selected Featured repository eligibility is rechecked after collection. Retention requires both live-byte comparisons. These are independently exercised by offline regression tests; external source compatibility requires live revalidation.

### Input and section completion contract

External JSON from GitHub, Blog and Marketplace, and restored observation state
uses a shared decoder that rejects malformed and excessively nested JSON as a
collection error. The input format accepts UTF-8 (an optional UTF-8 BOM on
byte responses) and at most 64 nested object/array containers, counting the
root container as one. The source schemas are shallow; this fixed safety
limit leaves substantial schema-evolution headroom and is independent of the
Python runtime recursion limit. A linear string-aware scan enforces the bound
before parsing, including unused fields; the standard decoder still owns JSON
syntax validation. Decoder recursion failures remain normalized independently.
Non-UTF-8 wire encodings are deliberately not supported. Object reads and
search/list members are shape-checked before
field access. Expected external-data processing failures (value/type/key/
attribute/overflow/recursion errors and XML parse errors) are confined to the
section collecting and projecting that data; strict preview raises the original
failure. A section is complete only after its projected cards pass the same
semantic validation used for the combined snapshot, including the shared
operations-host prohibition on decoded URLs and display text. Invalid Focus
projection clears selection before Featured ranking. Final project identity
revalidation remains fail-closed; arbitrary internal assertions and resource
exhaustion are not treated as expected source failures. Degraded publication
still fails the workflow and does not advance observation state. Final combined
artifact validation remains mandatory. Publication source names
are safe configurable display labels; title normalization and icons follow
the validated source origin rather than the label. The retention path uses
the same selected-project eligibility check both before and after all other
source collectors. Fresh Focus collection records each member's eligibility
and default branch, including excluded support rows, and the final gate
requires the same observation for selected families. A support row that remains
ineligible can pass fresh collection. Retention has no persisted per-member
eligibility baseline, so conservatively requires all selected-family members
to remain eligible; a contradiction or unknown eligibility prevents retention.
The safe-shell fallback remains unchanged.

### Additional review hardening

A valid bounded Marketplace response with no eligible stable update supplies no Marketplace maturity evidence; GitHub release evidence remains independent. Malformed eligibility, identity and transport errors still fail closed. GitHub GraphQL current-closure event and direct merged-PR closer identity replace the bespoke Markdown closing-prose parser; both fresh collection and retention use that same rule. A missing or non-PR closer does not establish a verified fix, and merge dates must satisfy the same recency window as authored merged PRs. The fixed, variable-bound read-only GraphQL query uses the existing public-read token, bounded JSON decoder and shared HTTP retry budget. Partial/error responses fail the collection boundary; no unauthenticated or heuristic fallback. The closure event timestamp may follow the issue closure timestamp, as observed in live GitHub data; the latest close/reopen event must be a closed event and the REST/GraphQL issue state and closedAt must agree. Template and text-only element contents (including scripting-enabled noscript) are not document metadata; canonical rel tokens split only on HTML ASCII whitespace. UTC overflow, insufficient search budgets and identity mismatches fail through the appropriate collection/visibility gates; HTTP error responses close before retry. Both previous-state CLIs apply the shared bounded JSON decoder and exact integer schema checks. Eligible project editorial names and descriptions must already be normalized at policy load and card validation, including Focus-only products. Explicit output character ranges and Unicode scalar validity are shared by card and full-page validation; independent rendered text fields have explicit separators, while the final joined-text operations-host check remains mandatory. Standalone preview and safe-shell fallback validate staged public files before an atomic no-replace directory commit (Linux renameat2/RENAME_NOREPLACE, macOS renamex_np/RENAME_EXCL, Windows non-replacing rename). A missing primitive, unsupported filesystem or occupied destination fails closed; there is no unsafe POSIX rename fallback. Local template/render, staged artifact validation, staging and commit failures never trigger source-outage fallback or state advancement. Public publication URLs require literal lowercase HTTPS consistent with the navigation contract. Foreign SVG/MathML subtrees never supply document metadata. Decoded HTML attribute values share the public character restriction. Fresh state size is checked against the manifest before the staged output is committed. Static HTML character validation covers decoded display text as well as raw markup.
