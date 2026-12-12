# ox0.uk

Static source for the `ox0.uk` Personal Engineering Home.

## Purpose

`ox0.uk` curates and connects four independent public surfaces:

- Projects — selected public repositories
- Knowledge — <https://ek.ox0.uk/>
- Research — <https://r2a.ox0.uk/>
- Writing — <https://blog.ox0.uk/>

It does not duplicate those systems and must not expose operations/admin surfaces.

## Implementation

The public surface remains plain static HTML/CSS:

- no application framework;
- no runtime JavaScript;
- no CMS;
- no client-side API dependency;
- build-time Python standard-library public evidence collection and static rendering;
- responsive layout;
- GitHub Pages deployment via Actions.

## Canonical domain

Canonical URL: `https://ox0.uk/`.

GitHub Pages supports apex custom domains. With an Actions publishing source, a repository `CNAME` file is not required. DNS mutation is deliberately outside this implementation candidate.

## Local preview

```bash
preview_root="$(mktemp -d)" &&
python3 scripts/validate_site.py --stage "$preview_root/public" &&
python3 -m http.server 8080 --directory "$preview_root/public"
```

After stopping the local server, remove the temporary preview directory if no longer needed.

For a current dynamic preview, use the public-only collection command described in [curation](docs/curation.md), then serve the preview's public/ directory. Do not serve the repository or snapshot state as the production artifact.

## Validation and publication

Run `python3 -m unittest discover -s scripts -v` and `python3 scripts/validate_site.py` before review. Without `--stage`, the static validator validates the original static baseline in place; `--stage NEW_DIRECTORY` validates and stages the four public files. The curation preview command generates the dynamic artifact; its public directory is independently checked with the same four-file contract.

Only index.html, styles.css, robots.txt and sitemap.xml are published. Repository documentation, tests and workflow files are excluded by construction. PRs validate offline but never collect or publish; deployment is restricted to current main. The single Pages workflow refreshes daily at 03:27 UTC (12:27 KST), on main pushes and on manual dispatch. It compares actual public file hashes to skip identical deployments and verifies the live files after deployment. The validator checks the static contract, not live external link availability or rendered layout. Before launch, verify navigation and browser rendering at narrow mobile, tablet and desktop widths, including 1180/1181 px.

## Deployment boundary

GitHub Pages and the custom domain are already configured. This change does
not require DNS or Pages settings changes. The main-only workflow collects
fresh evidence, restores optional selection state, generates the artifact,
checks the current main revision before deployment, and verifies all four live
files. A degraded refresh fails visibly even if retaining a verified last
good page or publishing the safe shell succeeds. See [curation](docs/curation.md)
for state, failure, recovery and verification contracts. Do not merge or deploy
a diagnostic branch.

## Explicit exclusions

The public site must not advertise or link `npm.ox0.uk`, `stats.ox0.uk`, or `syncthing.ox0.uk`.
