# ox0-uk agent bootstrap

Read the repository-local authorities before work:

- [Portable execution and engineering integrity](docs/engineering/agent-execution-policy.md)
- [Recovery and exact evidence](docs/engineering/agent-recovery.md)
- [Engineering & dependency policy](docs/engineering/engineering-policy.md)
- [Public Engineering Surface & PwTP architecture](docs/architecture.md)
- [Curation policy schema](config/curation.json)

`EG-AI-001` owns the shared execution lifecycle (4-unit bounded work model,
authoritative reconciliation, review-bot budgeting, and CI observation rules);
`agent-recovery.md` owns durable checkpoint state. Domain contracts in
`docs/architecture.md`, `docs/engineering/engineering-policy.md`, and
`config/curation.json` own the `ox0.uk` 4-file Zero-JS public surface,
LiquidHaskell (PwTP) proof invariants, EP #2 dynamic project discovery, and
fail-closed retention gates.

Existing code and policy are audit inputs, not vetoes on an authorized change.
Replace obsolete paths directly without weakening security, correctness,
privacy, or publication obligations. Do not hardcode repository lists or live
metrics, do not expose private repositories or internal operations hosts, and
never claim verification that was not actually executed.

These repository-local policies are self-contained. Central governance
provenance is recorded for traceability only; there is no runtime dependency on
any private repository.
