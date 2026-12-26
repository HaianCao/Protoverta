# Validation and release

Versions are plain `x.y.z`. Protoverta is released first: both launcher installers download its wheel from the GitHub release and check its SHA-256, so the wheel must exist before a launcher that needs it is released. Published files and tags are never replaced; every change ships under a new version.

## Local acceptance

```powershell
python scripts/validate_ecosystem.py --codex-source ../free-codex-cli --claude-source ../free-claude-cli --output PATH_TO_EMPTY_TEMP_DIRECTORY
```

It needs the `test` and `typing` extras, `build` and `twine`. It runs types, lint and all three test suites from source, builds the wheels, installs them in a new environment and runs the suites and the SDK checks again against the installed packages. The checks with a browser and with the real CLIs are separate; see [testing](development/testing.md).

## CI

- **Core CI** runs tests, lint, types and SDK checks on Windows and Linux; a separate workflow builds this documentation with warnings as errors.
- **Launcher CI** installs the published Protoverta wheel the launcher is pinned to, and fails if it does not exist.
- **macOS** tests run only when the CI workflow of a repository is started by hand: `gh workflow run ci.yml`.
- **Ecosystem integration** is started by hand with the launcher commits to test. It builds all three projects and runs the installed-package, browser, CLI and installer checks. It has no provider keys.

## Publication order

1. Run all local gates on the three release branches and record their SHAs.
   Push the branches and run core CI plus the ecosystem workflow against the
   exact launcher SHAs.
2. Merge Protoverta's release branch into `main` and push a NEW tag `vX.Y.Z`
   that matches `pyproject.toml` (never move or reuse a tag). The release
   workflow re-runs CI, builds the wheel and sdist, writes `SHA256SUMS`,
   attests build provenance, creates the GitHub release and, when the
   repository variable `PYPI_PUBLISH` is `true`, publishes to PyPI through
   Trusted Publishing (environment `pypi`).
3. Download the published wheel, check it against `SHA256SUMS`, and set that
   hash in both launchers' `scripts/install.ps1` (`$protovertaSha256`) and
   `scripts/install.sh` (`PROTOVERTA_SHA256`)
   (replacing `PENDING-RELEASE`). The launchers' release workflow refuses to
   run without a real hash.
4. Push the launchers' release branches, open a pull request into `main`, wait
   for CI (it installs the published Protoverta wheel), merge, and push their
   tags `vX.Y.Z`; their release workflow publishes the same way.
5. Check the one-line install, update from the previous release and uninstall
   on Windows, and the setup page in a browser.

PyPI (Protoverta only; the launchers are installed with their one-line
installer and keep `PYPI_PUBLISH` unset): on pypi.org add a trusted publisher
for `protoverta` with owner `HaianCao`, repository `Protoverta`, workflow
`release.yml` and environment `pypi`; create the `pypi` environment in the
repository and set `PYPI_PUBLISH=true`. A tag push then publishes to PyPI.

To publish an existing release that predates the PyPI setup, run the Release
workflow manually with its tag (`gh workflow run release.yml -f tag=vX.Y.Z`).
It downloads that release's wheel and sdist, checks them against
`SHA256SUMS` and their build attestations, and uploads them unchanged.
