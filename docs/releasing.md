# Versioning, changelog, and local image tags

Single version source: `[project].version` in `pyproject.toml`. The same
string must appear in `central_brain.__version__` (and therefore
`central_brain.__version__`). `tests/test_version.py` enforces the match.

## Changelog process

Follow [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) in
`CHANGELOG.md`.

1. Land work under `## Unreleased` with `Added` / `Changed` / `Fixed` /
   `Removed` as needed.
2. When cutting a release, move the Unreleased notes under a new heading
   `## X.Y.Z - YYYY-MM-DD` (release date), bump `pyproject.toml` and
   `central_brain/__init__.py` together, and leave a fresh empty
   `## Unreleased` section at the top.
3. Git tags are optional and are not created by the image tagging
   script.

## Local image tags

From the repo root (does **not** push, does **not** retag `:local`):

```powershell
powershell -File scripts\tag-images.ps1
```

```bash
bash scripts/tag-images.sh
```

This builds:

- `centralbrain-app:<12-char-sha>` and `centralbrain-app:<version>`
- `centralbrain:<12-char-sha>` and `centralbrain:<version>`

The Compose stack uses `centralbrain-app:local`. Rebuild and retag
`:local` only when you deliberately deploy.

## Quality gate

```powershell
powershell -File scripts\check.ps1
```

```bash
make check
# or: bash scripts/check.sh
```

The gate runs ruff, mypy (pragmatic baseline), pytest against
`docker-compose.test.yml` (`127.0.0.1:55432`), docker builds of both
images as `:gate`, and an image scan (`docker scout` or `trivy` via
`docker run`). If no scanner is available, the gate reports that and
does not fail for the missing tool.

## CI drafts

- `.github/workflows/ci.yml` — GitHub Actions draft
- `.ci/generic-pipeline.yml` — host-agnostic draft

Image push is intentionally omitted from both drafts until you choose a
registry.
