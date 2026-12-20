# Native Impact fixture

This branch exercises the existing Impact request experiment with an offline
Haskell worker/verifier. No model or private route is accessed, and the
workflow publishes no artifact. The earlier run remains a request, not a
classification result.

The fixture builds `ox0-impact-verify` from `curation` and calls
`experiment/impact-shadow/native/test-cli.sh` against that executable.
It checks cadence, exact input and evidence, independent caller-supplied run
identity, result age and integrity, and provider failure. The mock identity is
not a production authorization. Real retrieval must independently verify the
GitHub Actions run, published source, and idle protected model before use.
Main CI and Pages do not wait for inference.
