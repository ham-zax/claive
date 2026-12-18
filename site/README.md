# Claive site

Static site (`index.html`) and bundled Web Components script (`src/app.js` -> `assets/app.js`).

## Development

Install dependencies (Bun is the package manager for `site/`):

```bash
cd site && bun install --frozen-lockfile
```

Lint authored JavaScript with Oxlint (configured in [`.oxlintrc.json`](.oxlintrc.json); enforces the `correctness` category as errors and excludes generated output under `assets/**`):

```bash
cd site && bun run lint
```

Rebuild the minified browser bundle (`assets/app.js`):

```bash
just site-build
```

`just lint` (and CI in `.github/workflows/test.yml`) runs `cd site && bun run lint` alongside the Python and shell checks.
