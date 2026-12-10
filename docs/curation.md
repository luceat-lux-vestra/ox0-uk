# Automatic engineering portfolio curation

This is the first implementation unit of #4. The existing landing page and
Pages workflow are unchanged. The Focus collector/ranker is a read-only dry-run
tool; no automatic publishing, scheduled workflow, or snapshot retention is
active yet.

## Public source and eligibility

`config/curation.json` is the reviewable public-facing editorial policy.
Repository IDs and names are the verified GitHub identities, not hard-coded
activity counts. Only explicitly eligible product families can be selected.
The oxide-batch support repository contributes qualified proof to its parent,
not an independent card; arkst is currently ineligible for Focus. New projects
or changes in focus eligibility require a reviewed catalogue change.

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
Unknown/ambiguous paths are not scored. No raw PR body, title, patch, token or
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
file as a snapshot. This unit has no live snapshot retention or publication.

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
presence, stable published releases, and bounded star bands. For the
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
Do not label such a timestamp as a verified modification date either. Ghost
publisher RSS pubDate is allowed for verified English Blog pages. Blog's public
Article manifest locale/slug map is collected at a pinned public revision,
intersected with actual published RSS URLs, and only explicit en variants are
eligible. A manifest alone never confers publication authority. Legacy posts
without managed English locale evidence are omitted. All source endpoints
were fetched successfully in the first live diagnostic; the revised admission
policy and final results still require revalidation after the contract adapter change.

Notable searches owner-authored public external issues and PRs (complete
API-reported pagination or failure). Public repo identity/visibility, fork and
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
cross-reference, actual merged PR and explicit closing keyword in PR prose,
with coherent dates. Closed status, generic mentions and fenced code alone
are not sufficient. Distinct labels prevent claiming another author's PR.
No raw issue body, patch, private content or unverified impact claim is emitted.
Comment/review-only contributions are not admitted by this initial policy.

Highlights is omitted until distinct milestone evidence and provenance can
justify it. These are dry-run collectors and pure rankers, not a production
snapshot or fallback system. Feed endpoints, live metadata compatibility,
coverage, actual selections, availability/locale constraints, rate budget and
ranking calibration still require isolated runner diagnostics. An unavailable
source fails the affected collection; no partial snapshot may be deployed.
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
