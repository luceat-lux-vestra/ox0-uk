# ox0-uk Engineering Contract

This repository (`luceat-lux-vestra/ox0-uk`) currently carries its initial `README.md` baseline on `main`. Do not claim unmerged product features, builds, or CI workflows as active `main` capabilities without direct verification.

## Required agent execution authority

Read and apply [EG-AI-001 execution policy](docs/engineering/agent-execution-policy.md) and [agent recovery](docs/engineering/agent-recovery.md) before non-trivial work. They own the shared 3-layer authorization, bounded execution-unit, review-isolation, rolling-checkpoint, native CI observation, and replacement-first governance rules.

This file owns `ox0-uk` repository-specific (Layer 3) engineering and validation obligations. No repository-local Layer 2 operational contract is currently adopted; until one is explicitly added and linked here, Layer 1 ([EG-AI-001](docs/engineering/agent-execution-policy.md)) and Layer 3 govern execution alone with zero cross-repository runtime dependency.

## Repository state and validation discipline

- **Current checked-in surface on `main`:** `README.md` and these repository-local governance files (`docs/engineering/agent-execution-policy.md`, `docs/engineering/agent-recovery.md`).
- **Native CI and checks:** Record actual observed native checks truthfully (or explicit scoped `N/A` / `UNVERIFIED` when no workflow check is configured on `main` yet). Never fabricate check results or bypass live branch rules.
- **Independent ownership:** Reconcile live owning Issues, refs, and checks directly before action; unrelated open PRs or work items do not block a disjoint authorized unit.
- **Local vs. release truth:** Distinguish locally verified documentation/static checks from deployed runtime or product verification, and verify actual runtime instruction loading (`AGENTS.md`, `RULES.md`, IDE/agent configuration) before claiming acceptance.
