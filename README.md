# Kleio

[![CI](https://github.com/ay-mich/kleio/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ay-mich/kleio/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/kleio-cli.svg)](https://pypi.org/project/kleio-cli/)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab)
[![License MIT](https://img.shields.io/badge/license-MIT-168b83)](https://github.com/ay-mich/kleio/blob/v0.2.0/LICENSE)

**Kleio** *(Greek Κλειώ, or Clio: the Muse of history)* — named for keeping a lasting local record of your GitHub traffic and package downloads well past GitHub's 14-day window.

**See how your public GitHub projects are doing with one terminal command.** Run `kleio` to compare GitHub traffic alongside PyPI and npm package downloads across repositories, then enter a project name to see which pages people read and where they came from.

![Kleio compares views, visitors, clones, stars and forks across four fictional projects, with daily sparklines and clone share](https://raw.githubusercontent.com/ay-mich/kleio/v0.2.0/docs/demo/dashboard.png)

- **Spot a jump in traffic.** Compare daily views and clones alongside stars, forks and watchers.
- **Keep the history.** GitHub provides [14 days of traffic](https://docs.github.com/en/rest/metrics/traffic). Kleio saves daily counts in a local SQLite database so you can look back months later.
- **Take the data with you.** Export the dashboard as CSV or use JSON for daily breakdowns. No hosted dashboard or database server required.

[Install](#install) · [Commands](#commands) · [Packages](#package-downloads) · [Scheduling](#scheduling) · [Privacy](#privacy-and-storage)

## CLI walkthrough

Start with the whole account, check a project's monthly trends, trace referrals and popular pages, then explore PyPI downloads. The walkthrough and screenshot use fictional data.

![Kleio types and runs five commands showing a portfolio, monthly trends for orbit, referral traffic, popular pages and PyPI downloads](https://raw.githubusercontent.com/ay-mich/kleio/v0.2.0/docs/demo/terminal-demo.gif)

## Install

Use Python 3.11 or newer and a GitHub account with access to repository traffic. Install [kleio-cli from PyPI](https://pypi.org/project/kleio-cli/) with [uv](https://docs.astral.sh/uv/) and sign in with [GitHub CLI](https://cli.github.com/). Skip the login if you're already signed in.

```sh
uv tool install kleio-cli
gh auth login --hostname github.com
kleio
```

You can also use `pipx install kleio-cli` or `python -m pip install kleio-cli` inside a virtual environment. The command is `kleio`. The PyPI package named `kleio` is unrelated.

Kleio discovers public repositories owned by your personal account and skips the profile repository. The first run collects data. Subsequent runs use the local snapshot for six hours. Run `kleio --refresh` after switching accounts or to update immediately.

## Commands

Back up existing local history without contacting GitHub: `kleio --backup snapshot.db`.
Use `kleio --integrity-check` to run SQLite's quick check on the existing database.
The backup includes committed SQLite history, including WAL data. The destination
must not exist, and its parent must be an existing trusted non-symlink directory
on a filesystem supporting hard links. On POSIX, the new file is mode 0600.
Do not combine these commands with other operations. This is a database-only
snapshot; it does not include configuration or establish recovery from power loss.

Replace `orbit` with one of your repository names.

| Command | What you get |
| --- | --- |
| `kleio` | All projects, sorted by clone count |
| `kleio orbit` | Project trends, referring sites and popular pages |
| `kleio orbit lumen` | Compare two or more named projects side by side |
| `kleio orbit --month --trends` | Up to 30 days of daily activity |
| `kleio --days 14` | Last 14 UTC calendar days |
| `kleio --since 2026-04-01 --until 2026-04-15` | Recorded activity between two UTC dates (inclusive) |
| `kleio --week --clones` | Clone activity across projects |
| `kleio --visitors` | Views and unique visitors |
| `kleio --stars` | Stars, forks and watchers |
| `kleio --pypi` or `kleio --downloads` | Daily, weekly and monthly PyPI downloads |
| `kleio --npm` | Daily, weekly and monthly npm downloads |
| `kleio orbit --pypi --month --trends` | Compare the first and last halves of a package’s month |
| `kleio orbit --npm --month --trends` | Compare the first and last halves of an npm package’s month |
| `kleio --python-versions` | Downloads by Python minor version |
| `kleio --platforms` | Downloads by operating system |
| `kleio --people` | Current public accounts with each role listed once. Use a finite period for dated stars and forks. `--all-time` is unsupported. |
| `kleio --month --people` | Current stars and forks created in the last 30 days |
| `kleio --releases` | Downloads of attached release assets |
| `kleio --referrers` or `kleio --popular` | Top referring sites or pages for GitHub's 14-day window |
| `kleio --watch` | Refresh every five minutes until Ctrl-C |
| `kleio --offline` | Show saved local history without network requests |
| `kleio --sort stars --top 10` | Sort by `clones`, `views`, `visitors`, `cloners`, `stars`, `forks`, `watchers` or `name`, and cap to top N |
| `kleio --no-forks --no-archived` | Exclude forked or archived repositories |
| `kleio --doctor` | Check `KLEIO_HOME`, database integrity, auth source, and schedule health offline |
| `kleio --version` | Show the installed version |
| `kleio --help` | All options |

Use `--no-color` for plain text. For scripts and notes, use `--json`, `--csv`, or `--markdown` (also available as `--export json`, `--export csv`, and `--export md`). Pass `-o` / `--output <path>` to write exported output atomically with `0600` permissions (the format is inferred from `.json`, `.csv`, or `.md`/`.markdown` when omitted).

```sh
kleio orbit --month --json > orbit.json
kleio --csv > traffic.csv
kleio --markdown --output traffic.md
```

### Reading the numbers

- **Traffic is anonymous.** GitHub doesn't identify visitors or cloners. Automation can contribute to clone counts. The people and release views query GitHub live.
- **Dates use UTC.** Choose `--today`, `--week`, `--month`, `--year` or `--all-time` for 1, 7, 30, 365 or all recorded days, or slice a custom window with `--days N` or `--since`/`--until` (`YYYY-MM-DD`). GitHub can lag behind the sync time. A dash means unavailable. A dot in a sparkline means zero.
- **Unique counts depend on the window.** The default shows GitHub's 14-day unique counts. Custom multi-day reports omit them because adding daily counts would double-count repeat visitors.
- **History grows with each sync.** Stars, forks and watchers start with your first snapshot. Traffic comparisons use the first and last equal halves of the reported series, skipping the middle day for odd lengths. Each sparkline scales independently and uses peaks when grouping days.

## Package downloads

Run `kleio --pypi` or `kleio --npm` to populate package history immediately. The next GitHub refresh or scheduled sync also discovers packages across enabled registries. The main dashboard shows a download table for each registry with linked packages. Dedicated package views accept a repository name, a period, `--trends`, `--json` or `--csv`.

For PyPI, Kleio reads the public root `pyproject.toml` from GitHub and looks for a project name under `[project]` or `[tool.poetry]`, then checks for a matching GitHub repository link in the PyPI metadata before associating the two (for example, `kleio` publishes `kleio-cli`). For npm, Kleio reads the public root `package.json` from GitHub, skips manifests with `"private": true`, supports both unscoped and scoped (`@scope/name`) packages, and verifies a matching GitHub repository or homepage link in `registry.npmjs.org` metadata. No package code is executed.

For a monorepo, a missing project link or an opt-out, create `registries.toml` in your [data directory](#scheduling). Each explicit entry replaces discovery for that project under that provider section. Use an empty array to skip it.

```toml
[pypi]
"northstar/orbit" = ["orbit-cli", "orbit-sdk"]
"northstar/internal-tools" = []

[npm]
"northstar/orbit" = ["@northstar/orbit"]
"northstar/internal-tools" = []
```

Use only public package names you intend to query. Manual entries bypass the metadata check. A shared package counts once in a portfolio report. A per-repository CSV includes the package under each linked project, so use `kleio --pypi --csv` or `kleio --npm --csv` to total packages without duplication.

**Reporting dates.** [PyPI Stats](https://pypistats.org/api/) updates daily and supplies about 180 days of history; the npm downloads API (`api.npmjs.org`) supplies up to 365 days of daily history. Kleio keeps overlapping dates up to date and retains older counts in SQLite. The default 1, 7 and 30 day columns end on the latest reported UTC date for the selected packages. Reports with `--since` or `--until` show totals for the selected date range. Relative registry periods end on the latest reported date, except `--today`, which always means the current UTC day. GitHub uses its own reporting window. Missing days stay unknown. Trends compare equal halves of consecutive reported days only.

**Coverage.** PyPI counts exclude known mirrors, and both PyPI and npm counts can include automated downloads. Neither measures unique users. Pending means no stats yet. Unavailable or limited means the provider could not supply an update. Previously saved counts remain visible with their dates. Unknown platform or Python version means the PyPI download lacked that detail.

**Refreshes.** Kleio requests each stats endpoint at most once per UTC day per local database, even with `--refresh` and `--watch`. A rate limit stops further stats calls for that UTC day. No PyPI account, npm token, API key or BigQuery setup is required.

## Scheduling

Collection is opt-in. Set an interval from `1h` to `24h`, or use `hourly` or `daily`. Scheduling requires a saved GitHub CLI login. Unset `GH_TOKEN` and `GITHUB_TOKEN` before enabling it.

```sh
kleio --schedule 12h
kleio --schedule status
kleio --schedule off
```

| Platform | Scheduled collection | Default data directory |
| --- | --- | --- |
| macOS | User LaunchAgent | `~/.local/share/kleio` |
| Windows | Task Scheduler via Windows PowerShell | `%LOCALAPPDATA%\Kleio` |
| Linux | Run `kleio --sync` from your scheduler | `~/.local/share/kleio` |

Built-in jobs run as your signed-in user. The first run follows the interval. Use `kleio --sync` for an immediate silent collection. Each sync updates overlapping dates in place. Gaps beyond GitHub's window cannot be backfilled.

After switching from `kleio` to `kleio-cli` or moving a macOS installation, run `kleio --schedule status` or `kleio --doctor`. Reapply your interval (for example, `kleio --schedule 12h`) from the current installation with the same `KLEIO_HOME`. If collection itself exited with an error, inspect the local `sync.log` before retrying (scheduled syncs prefix error lines with UTC timestamps and cap `sync.log` at 512 KiB).

Disable scheduling before uninstalling or moving the installation. Turning it off preserves your history.

## Privacy and storage

Kleio makes read-only requests to GitHub. Public discovery and downloads use a separate unauthenticated client for raw.githubusercontent.com, pypi.org, pypistats.org, registry.npmjs.org and api.npmjs.org. Kleio stores package links, dates and counts locally. GitHub authentication applies only to the GitHub API. It uses `GH_TOKEN`, then `GITHUB_TOKEN`, then your saved GitHub CLI login. GitHub's [traffic endpoints](https://docs.github.com/en/rest/metrics/traffic) require **Administration read** permission for fine-grained tokens. Limit access to the repositories you want to monitor.

Kleio stores project metadata, traffic counts, top paths and referrers in `kleio.db`. Credentials stay out of the database and task definitions. People and release details are fetched on demand. The database and exports are ordinary local files. Keep them private.

To change the data directory, set `KLEIO_HOME` outside your checkout before running Kleio or configuring a schedule. Scheduled errors go to `sync.log` there with UTC timestamps and automatic 512 KiB trimming. Run `kleio --doctor` to inspect `KLEIO_HOME`, database health, active auth source (without printing tokens), and schedule status offline. If an automatic refresh fails, Kleio warns and shows the last saved snapshot. An explicit refresh reports the error.

[Contributing](https://github.com/ay-mich/kleio/blob/v0.2.0/CONTRIBUTING.md) · [Security](https://github.com/ay-mich/kleio/blob/v0.2.0/SECURITY.md) · [Changelog](https://github.com/ay-mich/kleio/blob/v0.2.0/CHANGELOG.md) · [MIT license](https://github.com/ay-mich/kleio/blob/v0.2.0/LICENSE)
