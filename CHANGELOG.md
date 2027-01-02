# Changelog

## Unreleased

- Add Python 3.11+ type annotations across `kleio`, ship the `kleio/py.typed` PEP 561 marker in the package wheel, and run `mypy kleio` in CI.
- Support comparing multiple named repositories in one command (`kleio orbit lumen`), preserving single-project detail panels for one repository and naming missing projects on unknown inputs.
- Add Markdown table export (`--markdown` / `--export md`) with pipe and control-character escaping, plus atomic symlink-safe `0o600` file output via `-o` / `--output` with automatic format inference.
- Keep package download reports with explicit dates scoped to the selected range, without partial 1-day or 7-day totals.
- Prefix scheduled `sync.log` error lines with UTC ISO timestamps and cap `sync.log` size at 512 KiB, and add `kleio --doctor` for offline storage, database integrity, auth source, and schedule diagnostics.
- Support custom UTC date windows via `--days N`, `--since YYYY-MM-DD`, and `--until YYYY-MM-DD` across recorded traffic, star/fork history, package registries, and `--people`.
- Add `--sort`, `--top`, `--no-forks`, and `--no-archived` options to sort, cap, and filter repository reports, and persist `fork` and `archived` flags in GitHub collection snapshots.
- Add a frozen `v0.1.0` SQLite compatibility fixture and migration regression tests covering `history.load()`, `history.report()`, `history.save()`, and offline CLI read commands.
- Expose `kleio.__version__`, add eager `--version` / `-V` CLI flags, and accept case-insensitive `--export` values (`JSON`, `CSV`).
- Enable SQLite WAL mode with a 15s busy timeout, reject symlinked `KLEIO_HOME` directories and enforce `0o700` directory permissions on POSIX, add a 10s timeout to the `gh auth token` probe in `--schedule`, and ignore already-unloaded LaunchAgents during `bootout`.
- Add offline SQLite history backup and integrity-check commands with no-overwrite publication.

- Keep missing traffic separate from measured zeroes after permissions return and ignore invalid retry delays.
- Send `User-Agent` and `X-GitHub-Api-Version: 2022-11-28` on GitHub API requests, retry transient `502`/`503`/`504` responses, surface UTC rate-limit reset and retry hints on `403`/`429`, and allow partial portfolio collection when individual repositories deny traffic access (`403`/`404`).
- Keep `--watch` alive across transient refresh errors by warning and rendering the last saved snapshot, and add `--offline` to read saved history without network requests.
- Sanitize owner, repository names, and detail scopes across all terminal render paths and truncate long Clone share names with an ellipsis.
- Report missing or stale macOS scheduled collectors, failed launches and nonzero exit codes in `kleio --schedule status`.

- Preserve recorded zero-traffic days as `0` in `history` and `display` so trend deltas, portfolio sparklines, and period totals render across zero-traffic days while keeping unrecorded gaps `None`.
- Skip deleted accounts and duplicate roles in `--people`, stop fetching forks outside the selected period, and reject `--all-time --people` explicitly.

- Add npm package analytics (`--npm`) with verified `package.json` discovery, scoped package support, 365-day daily download backfill, trends, and JSON/CSV exports.

## 0.2.0 — 2026-12-12

- Compare PyPI downloads alongside GitHub traffic with daily history, trends, Python versions and operating systems.
- Discover packages from verified project links or map multiple distributions per repository in `registries.toml`.
- Collect package counts during scheduled syncs and export package reports as CSV or JSON.

## 0.1.0 — 2026-12-12

- Compare public GitHub projects in a terminal dashboard with sparklines, traffic history and project details.
- Inspect referrals, popular pages, public engagement and release downloads.
- Keep daily history in SQLite and export reports as JSON or CSV.
- Schedule collection on macOS and Windows or run a silent sync from another scheduler.
