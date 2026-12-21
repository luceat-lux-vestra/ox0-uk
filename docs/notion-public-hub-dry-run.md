# Public Hub stale-row dry run

`catalog-stale-summary <policy.json> <catalog.json> <expected-target> <expected-ledger-sha256> <inventory.json> <ledger.json>`
reads local JSON only and emits aggregate counts. It does not use credentials,
network requests, or Notion mutations. Do not route its stdout to a write step.

- Supply a fresh, nonempty public Hub manifest from a complete EP/GitHub listing.
- Supply an **unfiltered**, complete inventory for the explicitly expected data
  source. Its schema is `ox0-notion-public-claims-v1`: `target_id`, `complete`,
  `observed_at`, and `rows` containing `page_id` and `claimed_source_id`
  (a canonical GitHub repository source ID or null). Collect it after the
  manifest; both must be no more than five minutes old.
- Supply a trusted ledger for the same target. Its schema is
  `ox0-notion-ownership-ledger-v1`: `target_id` and `bindings` containing
  `page_id` and `source_id`. Obtain bindings through verified successful
  creates, never by adopting a page based on its editable Source ID. Its expected
  SHA-256 must come independently from an approved, protected record, not be
  computed from whichever ledger file is presented to the job. The hash checks
  integrity, not issuance, ownership, or authorization.
- A confirmed managed row absent from the manifest is counted as stale.
  A claim not backed by the ledger is counted as unverified. Null/manual
  claims are counted, not adopted or removed. A missing or mismatched ledger
  page fails the check rather than creating a report.

Exit code 0 means no stale or unverified managed-row claims were found; 2
means the counts are valid but stale or unverified claims block readiness.
Invalid or uncertain inputs exit 1 without a summary.

`no_stale_or_unverified` covers these managed-row checks only. It does not
judge manually authored content, prove the supplied files are authentic, confirm
Notion sharing, or authorize a release. A trusted complete inventory producer,
durable ownership ledger, and explicit stale-row handling are still prerequisites
for any scheduled public sync. A source that might be incomplete must keep
publication blocked, not be interpreted as an instruction to remove rows.


## Read-only claims contract

The proposed protected one-shot workflow uses the adapter for aggregate counts only.
It reads the data source schema and projects only the Source ID field through
an unfiltered query, walks at most five pages per scan, and repeats the entire
scan once. The Source ID property identity and page membership/claim map must
agree across reads. Duplicate pages or cursors, incomplete pagination,
schema or response ambiguity, and scans exceeding two minutes block the result.
Only canonical claims and page UUIDs go to the in-memory readiness check;
manual text, names, URLs, and API error bodies do not. Caller output must remain
aggregate-only. Matching scans are an observed stability check; the API does
not provide a transactional snapshot.

Before the protected read, bind the owner-approved exact revision to the verified
data source under the read-only integration and verify the connection can see
all relevant rows. The count measures eligible public repositories, scanned
rows and claims requiring ownership verification; it is not a URL collision
check, a readiness to publish, or a write approval. It requires no ownership
ledger. For the separate stale-row audit, keep the independently approved
immutable ledger digest and ledger in trusted storage. Neither read publishes
or removes rows.
