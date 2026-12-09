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

v1 is intentionally plain static HTML/CSS:

- no application framework;
- no runtime JavaScript;
- no CMS;
- no API dependency;
- no build step;
- responsive layout;
- GitHub Pages deployment via Actions.

## Canonical domain

Canonical URL: `https://ox0.uk/`.

GitHub Pages supports apex custom domains. With an Actions publishing source, a repository `CNAME` file is not required. DNS mutation is deliberately outside this implementation candidate.

## Local preview

```bash
python3 -m http.server 8080
```

## Validation and publication

Run `python3 -m unittest discover -s scripts -v` and `python3 scripts/validate_site.py` before review. To inspect the exact deployment artifact, run `python3 scripts/validate_site.py --stage /tmp/ox0-public` using a new directory.

Only index.html, styles.css, robots.txt and sitemap.xml are published. Repository documentation, tests and workflow files are excluded by construction. PRs validate but never publish; deployment is restricted to main. The validator checks the static contract, not live external link availability or rendered layout. Before launch, verify navigation and browser rendering at narrow mobile, tablet and desktop widths, including 1180/1181 px.

## Deployment boundary

1. review this candidate on a feature branch;
2. open and validate a PR;
3. merge after exact-head review;
4. enable GitHub Pages with the Actions publishing source;
5. manually dispatch the `Pages` workflow on current `main` and require that run to succeed;
6. verify the deployed candidate at the default Pages URL before configuring the custom domain (check response status, rendered content and stylesheet; record the deployment SHA);
7. set the custom domain to `ox0.uk`;
8. verify custom-domain readiness before changing DNS; do not treat a default-URL redirect to the existing apex as proof of candidate content;
9. move apex DNS from the current target to GitHub Pages;
10. verify HTTPS/canonical behavior;
11. verify `npm.ox0.uk` remains independent.

## Explicit exclusions

The public site must not advertise or link `npm.ox0.uk`, `stats.ox0.uk`, or `syncthing.ox0.uk`.
