# Ox0 Hub: one-time initial catalog seed

One protected owner run reads the completed EP public manifest, checks current
anonymous GitHub metadata, verifies the unpublished target is empty, inserts,
and reads all inserted rows back. It does not publish the page. It never adopts,
changes, archives, or deletes existing rows. It stops before any mutation on
ambiguous/incomplete inventory, unexpected source schema, or metadata mismatch.
An API error after a successful insert may leave a partially seeded **draft**:
do not retry, publish, or clean up automatically. Review the unpublished target.

Before the first run, prepare an unshared, unpublished top-level landing page
with one new regular Project Catalog child database/data source. Do not copy the
working catalog, use linked views, add templates, or edit the target while the
run is active. The source schema must contain exactly Name (Title), Repository
(URL), Language (Text), Kind (Select: Original, Maintained fork). Categories and
editorial descriptions can remain landing-page content. No hidden Source ID.
Confirm the integration sees the entire clean target. Notion's API checks
public URL fields but cannot prove everyone else's access or replace a
signed-out and sharing-settings check. The inventory includes archived rows,
not Trash; use a new target, not a recently emptied database.

Reuse the existing protected GitHub environment `notion-catalog-read` and
the existing `.github/workflows/notion-catalog-dry-run.yml` workflow path. Keep
the exact branch restriction, owner review, and no admin bypass. Before
changing the Notion connection, move `OX0_PRIVATE_HUB_APPROVED_SHA` to this
exact candidate so the historical read revision no longer qualifies. Keep
`OX0_PRIVATE_HUB_READ_ON` enabled; the exact approval check still applies.
Old events cannot replay as first attempts.

Reuse the existing Notion integration and its stored `NOTION_HUB_READ_TOKEN`
only when they still identify the same valid credential. Restrict its page
access to the new catalog's draft hierarchy (no earlier catalog grant), then
grant Read content + Insert content only. The workflow aliases this stored
secret internally for the write step; no secret is copied or newly registered.
Bind the verified identifiers to `NOTION_PUBLIC_LANDING_ID`,
`NOTION_PUBLIC_DATABASE_ID`, and `NOTION_PUBLIC_SOURCE_ID` in the same
protected environment. The GitHub project step continues to use the existing
read-only `EP_READ_TOKEN`.

Fast-forward the existing branch with the exact successor and approve its
first owner-triggered run in the existing protected environment. Keep the
same connection and workflow for future maintenance; this revision only seeds
an empty catalog. It does not activate recurring updates or need a second
reader workflow. No identifiers or credentials belong in Actions output.

The owner reviews the final public-only catalog before initial publication,
reverifies current repository visibility, and checks signed-out mobile and
desktop. Actual publication is separate. This does not enable scheduled sync.
Never publish or retain a stale row representing a removed/private repository:
until a separately authorized durable receipt-backed ownership ledger and
removal policy exists, withdraw/suspend the public catalog on such drift rather
than automatically touching manual rows. No cross-system transactional snapshot
is possible; the draft target must have no other writers.
