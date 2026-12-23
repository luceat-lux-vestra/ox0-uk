# Ox0 Hub: read-only draft inspection and future seed

## Future one-time initial seed (not enabled)

The earlier writer design is a future requirement, not an instruction to run.
A separately reviewed protected owner run would read the completed EP public
manifest, check current anonymous GitHub metadata, verify the unpublished target
is empty, insert, and read all inserted rows back. It must not publish the page,
adopt, change, archive, or delete existing rows. It must stop before any mutation
on ambiguous/incomplete inventory, unexpected source schema, or metadata mismatch.
An API error after a successful insert may leave a partially seeded **draft**:
do not retry, publish, or clean up automatically. Review the unpublished target.

Before a separately approved seed run, prepare an unshared, unpublished top-level landing page
with one new regular Project Catalog child database/data source. Do not copy the
working catalog, use linked views, add templates, or edit the target while the
run is active. The source schema must contain exactly Name (Title), Repository
(URL), Language (Text), Kind (Select: Original, Maintained fork). Categories and
editorial descriptions can remain landing-page content. No hidden Source ID.
Confirm the integration sees the entire clean target. Notion's API checks
public URL fields but cannot prove everyone else's access or replace a
signed-out and sharing-settings check. The inventory includes archived rows,
not Trash; use a new target, not a recently emptied database.

## Replace the approval-per-run experiment

The existing workflow path is now a **read-only** draft inspection. It uses
the existing connection and environment, verifies the root, database and data
source relationship, checks the exact four-column schema, and reports only
the authenticated row count. An empty result is not needed for diagnosis; a
nonempty result is not authorization to adopt rows. It does not collect EP
metadata, create pages or publish. No schedule has been enabled.

The deployer performs this handoff once, in this order:

1. Land the reviewed workflow on protected default `main` through the normal
   PR and required checks. Do not merge the historical experiment alone.
2. Cancel old waiting experiment runs instead of approving or rerunning them.
3. Change the existing `notion-catalog-read` deployment allowlist to the sole
   branch `main`. Verify the experiment branch is no longer allowed and that
   `main`'s PR and status-check rules are still active. Only then remove
   required reviewers from **this environment alone**, with admin bypass
   still disabled. Do not change other environments or repository protections.
4. Set this environment's `OX0_NOTION_DRAFT_CHECK_ON` to `true`, then dispatch
   the read-only check on current `main`. Reuse the existing stored
   `NOTION_HUB_READ_TOKEN` and `NOTION_PUBLIC_{LANDING,DATABASE,SOURCE}_ID`
   variables. No new credential or integration is needed.

A passing count is the prerequisite for safely repairing or replacing the
failed seed, not proof of a successful seed. If rows exist, inspect
provenance instead of adopting them or retrying the initial insert blindly.
The original one-shot writer is not invoked by this workflow. It granted
read and insert, **not update**. Keep all Notion changes confined to the
unpublished draft.

The recurring reconciliation is a separate activation gate. On routine
success it should run without another deployment approval, about every fifteen
days plus manual dispatch, with no cross-repository or page-publication
side-effects. A calendar cadence on the 1st and 16th is sufficient if
exact elapsed intervals are not required. Writes still require independently
verified return values and no automatic retry of an uncertain insert. Do not
schedule a mutation until owned-row identity and interrupted-write recovery
work against the exact draft; do not add Update access simply to perform this
read-only check. The existing `EP_READ_TOKEN` remains read-only and separate.

The owner reviews the final public-only catalog before initial publication,
reverifies current repository visibility, and checks signed-out mobile and
desktop. Actual publication is separate. This does not enable scheduled sync.
Never publish or retain a stale row representing a removed/private repository:
until a separately authorized durable receipt-backed ownership ledger and
removal policy exists, withdraw/suspend the public catalog on such drift rather
than automatically touching manual rows. No cross-system transactional snapshot
is possible; the draft target must have no other writers.
