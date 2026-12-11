# Contributing to Kleio

Use Python 3.11 or newer and [uv](https://docs.astral.sh/uv/). From the repository root, run the same checks as CI.

```sh
uv sync --locked
uv run kleio --help
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv audit --locked
uv build --no-sources
```

Tests use temporary databases, synthetic responses and simulated scheduling. Keep tests independent of GitHub credentials, external services and installed jobs. Add a regression test for each fix. Update the README and changelog for user-facing changes.

For a manual run, set `KLEIO_HOME` to a separate private directory outside the checkout. The default directory is shared with your installed command. Avoid changing an existing schedule while testing.

The [demo renderer](scripts/render_demo.py) uses Kleio's display code and fictional data. Its module docstring explains how to regenerate both assets on macOS. Keep real traffic, account names and local paths out of screenshots and fixtures.

For sensitive issues, follow the [security policy](SECURITY.md).

## Publishing a release

After the tagged revision passes CI, build with `uv build --no-sources` from a clean checkout. Run `uvx twine check --strict dist/*`. In the distribution directory, run `shasum -a 256 *.whl *.tar.gz > SHA256SUMS`. Attach both archives and the checksum file to the GitHub release.

The maintainer can then run `gh workflow run publish.yml --ref v0.1.0` with the release tag. The tag-only `pypi-release` environment uses PyPI Trusted Publishing. The workflow checks the release files against the manifest and publishes them without rebuilding or storing a PyPI API token.
