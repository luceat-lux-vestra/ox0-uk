# Public hub: production integration review proposal

**State: HOLD for actual activation.** This proposed PR imports the validated
Notion-only core and an actual scoped read-client integration contract.
Existing protected dispatch, environments, permissions, secrets, publication,
write routes and scheduled workflows remain unchanged. Only the existing
credential-free PR fixture job is extended to exercise the package. This
change is not a first seed and is not permission to execute outside the
existing legitimate approved environment.

## Scope and public inventory

The public hub indexes the full current set of original/maintained public
projects in the approved portfolio, plus all publicly released Blog, EK,
R2A, Books and Research entries. Never copy articles, private drafts,
manuscripts, private EP columns, workspace siblings, personal contributor
details or arbitrary linked content. Keep Projects schema (Name, Repository,
Language, Kind) and Publications metadata (Title, Source, Kind, Published,
Revised, Language, Canonical URL, Topics) separate; no automatic schema
mutation. Current historical observed candidates were 13 projects and
44 publication URL variants (19 Blog, 21 EK, 4 R2A); a previous Blog
observation of 22 must be reconciled by fresh full inventory, not treated
as missing articles or hardcoded counts. RSS-only is insufficient.
Books and Research remain empty absent explicit reviewed release manifests
and legitimate canonical-host allowlists. Exact current Notion target IDs,
reviewed schema/options and public-sharing tree must be confirmed; do not
assume a Publications data source already exists.

## Code layout and existing protected client

In `.github/scripts/notion-public-hub/`:

- `source_assembly.py`, `public_evidence.py`, `publication_index.py`,
  `hub_projection.py`, `seed_plan.py`: public-only validated source projection
  and independent deterministic plan matching.
- `notion_response.py`: official pinned response normalization; property
  values by known ID/type, complete cursor paging, canonical URL and
  timestamp semantics, strict owner-target ancestry. Never follows API
  returned URLs.
- `notion_read_integration.py`: a genuine read integration library for the
  existing #5 REST callable signature (method, relative path, body). It
  neither obtains a token nor constructs a second transport. The existing
  `notion-public-draft-check.py` client already fixes the official HTTPS
  origin, version, no redirects, response cap, timeout and pacing; it is
  unchanged in this proposal. The existing single-catalog restricted
  wrapper cannot serve the expanded scope as-is; a separately reviewed
  normal protected workflow must authorize that exact two-catalog/owned-row
  read scope. Do not call the lower-level client outside that wrapper or
  equivalent approved scope enforcement. The read integration is not wired
  into that deployed job yet. It generates only exact root and two reviewed catalog
  paths, complete archive-all query (a read despite POST), and known-receipt
  page/property/child reads. The pinned 2026-12-01 query defaults to title
  only; explicitly request the exact reviewed schema property names on
  each query and independent page retrieve, using the documented repeated
  `filter_properties` query parameter. No access scope is widened. Both target inventories, options and ancestry
  are validated before dependent reads; no lookup or adoption by title/URL.
  Unknown or missing row, changed options/root, malformed response, expired
  evidence or 403/404 stops. Independent Page GET and property pagination
  must agree with query response. Bounded requests/deadline, no retry, and
  sanitized errors. No raw diagnostics or IDs in public logs.
- `durable_ledger.py` and `fake_seed_protocol.py`: v1 local immutable intent
  and receipts; validated in synthetic-only seed protocol. Unknown pending
  intent cannot be automatically assigned a page. Real writer excluded.
- `official_fixture_adapter.py` and `current_fixture_projection.py`: exact
  synthetic official-shape verification and current observation proof.
  `scheduled_reconcile.py`: pure proposal only, no remote operation,
  never auto-delete/archive/unpublish or adopt manual rows.

`inspect_scoped` is inert by default and has no CLI, credentials reader,
network constructor or writer. The only intended future caller is the
normal protected, current-main, owner-dispatched approved environment;
its explicit run and scope evidence is the reviewed boundary contract,
**not** a means to authenticate oneself or circumvent actual approval.
The function requires the existing client already issued only within
that legitimately approved context. It returns a private in-memory
API-visible observation; it never claims full ACL/sharing verification,
exclusive writer, unused Trash history, publication or write readiness.
Tests supply synthetic responses through the existing client signature,
not real credentials or calls. No reader is invoked on a PR.

For initial empty draft, scope binds exact reviewed root and approved
child content hashes in their verified paginated order, Project/Publications
database/source/property IDs, option ID/name/color digest, separately reviewed
Books/Research release-host authority and zero owned row IDs. Release-host
authority is empty by default, and no host is inferred from observed data. For later owned-row
readback, scope is derived from exact ledger receipts plus original plan;
pending intent blocks qualification; every recovery read requires the
active exact plan/ledger and verified state-head binding before and after
each request. Query and independent GET visibility/archive state must match
before dependent reads. The read layer does not adopt current manual pages. Before passing a real observation into the projection/planner,
future normal deployment must verify independent source reads and explicit
owner public-safety/privacy/exclusivity attestations, and separately bind
actual observation/review timestamps and canonical visibility scope. The
synthetic `BoundaryRead` flags are not a production authority source.

## Deployment and durable-state decision

Existing protected environment `notion-catalog-read` read-only run
51407236839 failed **before steps** under its branch deployment rule.
This proposed patch leaves its entire inspect job unchanged. A maintainer
must resolve the legitimate normal approval/environment eligibility using
the repository's ordinary governance. Do not execute the integration from
a different branch, local host, alternative credential or unapproved route.
If normal eligibility is not available, leave activation on HOLD.

| Option | Benefits | Costs and requirements |
|---|---|---|
| Owner-controlled persistent single-host SQLite **inside a normally authorized execution design** | Reuse tested v1 ledger transaction/locking model; low incremental software/storage cost; tiny catalog | Host uptime, dedicated private local storage, verified backups/restores, exclusive writer, crash qualification; does not provide distributed consistency. Requires an explicitly approved protected workflow deployment architecture. Not an alternate route around current environment rule. |
| Approved private persistent transactional store for normal hosted GitHub runner execution | Durable state independent of disposable runner; transactional run claim and exclusive ownership can be enforced centrally | Actual service/account/plan and cost must be assessed; extra operations, least-privilege network and authentication, migrations, backup/restore and transaction/fencing qualification. No public artifacts, repository or Actions cache as ownership ledger. |

Recommendation: retain the normal protected deployment path, and favor the
first option only if the maintainer confirms an approved persistent runner
architecture and owner wishes to maintain it. Otherwise, keep the hosted
execution model and choose the second option before implementing writes.
A persistent host or managed store must **not** be selected to bypass
a denied environment. For this low-frequency small catalog, do not add a
paid service before checking actual authorized existing resources; no
verified current service pricing or availability is asserted.

Owner/maintainer decision: select the normal approved persistent storage
and exclusive writer architecture, while keeping the current environment
approval requirement. Also confirm the exact intended draft landing and both
catalog identities/schema, root/public-safe sharing scope and whether there
is a normally approved deployment available. No activation occurs from
answering those questions alone.

## First seed and later reconciliation sequence

1. Review/merge the proposed code under the normal gate; this PR activates
   only offline fixture CI. Real deployment requires separate approval.
2. Confirm actual eligible protected environment and least-privilege
   integration capabilities. Qualify the exact target IDs/schema/options
   and independent complete public source acquisition (including fresh full
   EP/public inventory), then approved real read-only results. Embed this
   preflight in the first reviewed seed path instead of an unrelated
   extra user-facing diagnostic run. Public URL null is not private-sharing
   proof. Query archive-all excludes Trash and is connection scoped.
3. Complete the actual writer design after the storage/exclusivity choice:
   persist immutable intent before any create; bind exact pending intent,
   target, expected revision, scope, page identity and fresh preflight;
   independent full normalized readback before receipt. Real endpoints,
   supported property shapes, rate/freshness limits and actual authorized
   credentials must be qualified. Keep unknown/lost/503 outcomes PENDING
   (no blind retries, no title/URL adoption, no create-as-permission-test).
   Do not change provider or repository access rules through code.
4. Run one normally approved private draft seed with exact readback and
   complete receipt lineage. Separately verify root contents, contributors,
   subpage visibility and signed-out behavior. The owner then chooses the
   ordinary Notion publish action. No automatic publication by this code.
5. Only later add actual reconciliation successor ledger, durable unique run
   claim/completion, versioned updates bound to prior receipt and independent
   actual readback. Retain manual rows only with explicit verified
   ownership; eligibility loss is review, not delete/archive. Qualify
   exclusive storage, failure recovery and permission scope before enabling
   the proposed twice-monthly UTC day 1/16 schedule. Not a rolling 15x24h
   scheduler. No schedule or publication code in this proposal.

## Reference API and limitations

The existing reviewed API pin is 2026-12-01. Before actual production, check
provider documentation and qualify response shapes against the exact
authorized connection, with no extra privileges. Official references:
[Query data source](https://developers.notion.com/reference/query-a-data-source),
[Page object](https://developers.notion.com/reference/page),
[Retrieve page property](https://developers.notion.com/reference/retrieve-a-page-property),
[List block children](https://developers.notion.com/reference/get-block-children),
[Capabilities](https://developers.notion.com/reference/capabilities),
[Limits](https://developers.notion.com/reference/request-limits),
[Status codes](https://developers.notion.com/reference/status-codes),
[Sharing](https://www.notion.com/help/sharing-and-permissions),
[Publishing](https://www.notion.com/help/public-pages-and-web-publishing).
No documented generic create-idempotency or atomic compare-and-swap is
assumed. Actual rate budget, root page shape, option/metadata API variants
and runtime cannot be established by local fixtures.
