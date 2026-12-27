# ox0-uk agent bootstrap

## Shared policy reference

The stable common-policy identifier is EG-AI-001, including the shared
execution, recovery, CI and applicable operational contracts. For
owner-authorized agent work governed by that policy, the approved private
maintainer runtime resolves the current shared authority through its approved
mapping, verifies and loads the applicable policy before consequential work,
and pins the exact verified snapshot and provenance for that work unit. An
interrupted work unit may resume from its verified pinned snapshot; a new
authorized work unit resolves and verifies the current authority afresh. If
required loading or provenance cannot be verified, stop governed work rather
than infer policy. This stable reference is not a copy of the common policy;
no private locator or per-revision pin is published in this repository.

Public contributors prepare contributions under [README.md](README.md) and the
local target contracts below; review-only tools assess those same contracts.
Neither receives private-policy access or authority over maintainer
checkpoints, managed branch mutations, final merge or publication decisions.
This reference does not add any private-policy dependency to the public site,
curation build, proof system, GitHub Actions or Pages runtime.

## Repository-local authorities

- [Engineering & dependency policy](docs/engineering/engineering-policy.md)
- [Public Engineering Surface & PwTP architecture](docs/architecture.md)
- [Curation policy schema](config/curation.json)

These domain contracts own the `ox0.uk` 4-file Zero-JS-except-GA public
surface, LiquidHaskell (PwTP) proof invariants, EP #2 dynamic project discovery,
and fail-closed retention gates. Preserve the independent source, proof,
negative-control, native CI, security, publication and live read-back
obligations. Before adding CI shards or job fan-out for latency, measure the
critical path and duplicated setup, compare unsharded or reuse-based
alternatives, and justify the net benefit with equivalent proof scope.

Existing code and policy are audit inputs, not vetoes on an authorized change.
Replace obsolete paths directly without weakening security, correctness,
privacy, or publication obligations. Do not hardcode repository lists or live
metrics, do not expose private repositories or internal operations hosts, and
never claim verification that was not actually executed.

All public repository artifacts, including commits, issues, pull requests,
logs and checkpoints, must be public-safe. Do not include credentials, tokens,
private prompts or transcripts, hidden reasoning, personal secrets,
confidential data or sensitive private-repository provenance. Preserve public
evidence using verified public-safe summaries. Only owner-authorized
maintainers may preserve restricted evidence in existing authorized private
records; never publish it here.
