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

For admitted repositories, the collector anonymously confirms ID, public
visibility, fork/archive state and default branch before and after the
collection. An unconfirmed public identity is a visibility failure, not a
successful empty feed. No private Projects API or private research repository
is queried. Only use a site-scoped read-only Actions token or a public-read
credential; never a broad private-repository token. Public visibility checks
are anonymous even if an activity token is supplied.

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

Featured uses editorial eligibility and reviewed English descriptions, anonymous
repository identity and visibility before/after collection, nonempty README
presence, stable published releases, and bounded star bands. Stars are a public
adoption signal, not actual usage or measured product quality; unknown stars
remain null. The initial rubric is intentionally conservative; a verified
release is worth more than an individual adoption band, Focus overlap breaks
ties only. Package registry/download metrics and objective proof of technical
depth are not implemented. Arkst is not admitted to Featured in this initial
editorial configuration; the policy permits reviewed later changes.

Latest consumes only public same-origin RSS and canonical HTML pages. HTTPS
host and path restrictions, no redirects, size/time caps, DTD/entity rejection,
English title screening and English page metadata are mandatory. Title script
screening is a heuristic rather than language identification. EK's inspected
Quartz configuration declares ko-KR and enables RSS; Quartz feed dates can
represent configured created/modified dates rather than true first publication.
Therefore EK/R2A require explicit page publication-date metadata and English
page language; do not fabricate translation or publication timestamps. Ghost
publisher RSS pubDate is allowed for verified Blog pages. Blog's public
Article manifest locale/slug map is collected at a pinned public revision,
intersected with actual published RSS URLs, and only explicit en variants are
eligible. A manifest alone never confers publication authority; legacy posts
without managed English locale evidence are omitted. This leaves open the
possibility that Knowledge and Research have no eligible English publications:
the dry-run reports exclusions rather than silently substituting Korean
articles. If English-only target content proves impractical, separately decide
whether English titles with an explicit Korean-content label are acceptable.

Notable searches owner-authored public external issues and PRs (complete
API-reported pagination or failure). Public repo identity/visibility, fork and
archive flags are checked; actual authorship and canonical thread URLs must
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
