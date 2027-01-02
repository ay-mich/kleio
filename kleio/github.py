"""Read-only GitHub access. Only request data for public, owned projects."""

import os
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from .formatting import clean

TRANSIENT_STATUSES = frozenset({502, 503, 504})
MAX_RETRIES = 2


class GitHubError(RuntimeError):
    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        rate_limited: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.rate_limited = rate_limited


def _retry_delay(headers: Mapping[str, str]) -> str | None:
    value = headers.get("Retry-After")
    if not value:
        return None
    text = value.strip()
    try:
        seconds = max(0, round(float(text)))
        return f"Retry after {seconds}s"
    except (ValueError, OverflowError):
        pass
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return f"Retry after {parsed.astimezone(UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}"


def _rate_limit_hint(headers: Mapping[str, str]) -> str:
    parts = []
    reset = headers.get("X-RateLimit-Reset")
    if reset:
        try:
            ts = int(reset.strip())
            reset_utc = datetime.fromtimestamp(ts, tz=UTC).strftime(
                "%Y-%m-%d %H:%M:%S UTC"
            )
            parts.append(f"Resets at {reset_utc}")
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    delay = _retry_delay(headers)
    if delay:
        parts.append(delay)
    return ". ".join(parts) + "." if parts else ""


def gh_executable() -> str | None:
    """Resolve gh on an absolute PATH, avoiding Windows implicit cwd lookup."""
    name = "gh.exe" if os.name == "nt" else "gh"
    for directory in os.get_exec_path():
        base = Path(directory)
        if base.is_absolute() and base != Path.cwd():
            program = base / name
            if program.is_file() and os.access(program, os.X_OK):
                return str(program)
    return None


def _valid_token(token: str) -> bool:
    return bool(token) and token.isascii() and token.isprintable() and " " not in token


def auth_source() -> tuple[str, str, bool]:
    """Describe active GitHub credential resolution offline without exposing secrets."""
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = os.getenv(name)
        if value:
            if _valid_token(value):
                return name, "set (unset for --schedule)", False
            return name, "invalid credential format", True
    gh = gh_executable()
    if not gh:
        return "none", "gh CLI not found and GH_TOKEN/GITHUB_TOKEN unset", False
    try:
        probe = subprocess.run(
            [gh, "auth", "token", "--hostname", "github.com"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return "gh auth", "timed out checking saved login", True
    except (OSError, subprocess.SubprocessError):
        return "gh auth", "unavailable", False
    token = (probe.stdout or "").strip()
    if probe.returncode != 0 or not token:
        return "none", "not signed in (run gh auth login or set GH_TOKEN)", False
    if not _valid_token(token):
        return "gh auth", "invalid credential format", True
    return "gh auth", "ready", False


def connect() -> httpx.Client:
    token = os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN")
    if not token:
        gh = gh_executable()
        if not gh:
            raise RuntimeError("Install GitHub CLI or set GH_TOKEN.")
        try:
            token = subprocess.check_output(
                [gh, "auth", "token", "--hostname", "github.com"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=10,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("Sign in with gh auth login or set GH_TOKEN.") from None
    if not _valid_token(token):
        raise RuntimeError(
            "Invalid GitHub credential. Check gh auth status or your token."
        )
    return httpx.Client(
        follow_redirects=False,
        base_url="https://api.github.com",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "Kleio (https://github.com/ay-mich/kleio)",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=20,
    )


def get(client: httpx.Client, path: str, **params: Any) -> Any:
    headers = (
        {"Accept": "application/vnd.github.star+json"}
        if params.pop("dated", False)
        else {}
    )
    response = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            response = client.get(path, params=params, headers=headers)
        except httpx.HTTPError:
            raise GitHubError(
                "Could not reach GitHub. Check your connection and retry."
            ) from None
        if response.status_code in TRANSIENT_STATUSES and attempt < MAX_RETRIES:
            time.sleep(0.5 * (2**attempt))
            continue
        break
    assert response is not None
    if response.is_success:
        return [] if response.status_code == 204 else response.json()
    status = response.status_code
    remaining = (response.headers.get("X-RateLimit-Remaining") or "").strip()
    has_retry_after = bool((response.headers.get("Retry-After") or "").strip())
    rate_limited = status == 429 or (
        status == 403 and (remaining == "0" or has_retry_after)
    )
    if rate_limited:
        detail = _rate_limit_hint(response.headers) or "Try again later."
        raise GitHubError(
            f"GitHub {status} rate limit exceeded for {path}. {detail}",
            status_code=status,
            rate_limited=True,
        )
    hint = {
        401: "Check GitHub credentials.",
        403: "Check permissions and API rate limits.",
        404: "Check repository access and traffic permissions.",
    }
    raise GitHubError(
        f"GitHub {status} for {path}. {hint.get(status, 'Try again later.')}",
        status_code=status,
    )


def pages(client: httpx.Client, path: str, **params: Any) -> Iterator[dict[str, Any]]:
    page = 1
    while True:
        items = get(client, path, per_page=100, page=page, **params)
        yield from items
        if len(items) < 100:
            break
        page += 1


def collect(client: httpx.Client) -> tuple[str, list[dict[str, Any]]]:
    owner = get(client, "/user")["login"]
    projects = [
        r
        for r in pages(client, "/user/repos", visibility="public", affiliation="owner")
        if not r["private"]
        and r["owner"]["login"] == owner
        and r["name"].lower() != owner.lower()
    ]
    if not projects:
        raise RuntimeError("No public projects found for this account.")

    def project(repo: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        root = f"/repos/{repo['full_name']}"
        data: dict[str, Any] = {
            "id": repo["id"],
            "name": repo["name"],
            "stars": repo["stargazers_count"],
            "forks": repo["forks_count"],
            "fork": bool(repo.get("fork", False)),
            "archived": bool(repo.get("archived", False)),
        }
        denied = False
        for key in ("views", "clones", "popular/paths", "popular/referrers"):
            field = key.split("/")[-1]
            try:
                data[field] = get(client, f"{root}/traffic/{key}")
            except GitHubError as exc:
                if exc.rate_limited or exc.status_code not in (403, 404):
                    raise
                data[field] = None
                denied = True
        data["watchers"] = get(client, root)["subscribers_count"]
        return data, denied

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(project, projects))
    collected = [item for item, _ in results]
    denied = [clean(item["name"]) for item, is_denied in results if is_denied]
    if denied:
        print(
            f"kleio: traffic access unavailable for {', '.join(denied)}; showing partial data.",
            file=sys.stderr,
        )
    return owner, collected


def details(
    client: httpx.Client,
    owner: str,
    repo: str,
    kind: str,
    since: str | None = None,
) -> list[dict[str, Any]]:
    root = f"/repos/{owner}/{repo}"
    if kind == "releases":
        return [
            {
                "release": r["tag_name"],
                "downloads": sum(a["download_count"] for a in r["assets"]),
            }
            for r in pages(client, root + "/releases")
            if not r["draft"]
        ]
    if since:
        events = []
        for star in pages(client, root + "/stargazers", dated=True):
            if star.get("user") and star["starred_at"][:10] >= since:
                events.append(
                    {
                        "account": star["user"]["login"],
                        "activity": "star",
                        "date": star["starred_at"][:10],
                    }
                )
        for fork in pages(client, root + "/forks", sort="newest"):
            if fork["created_at"][:10] < since:
                break
            if fork.get("owner"):
                events.append(
                    {
                        "account": fork["owner"]["login"],
                        "activity": "fork",
                        "date": fork["created_at"][:10],
                    }
                )
        return sorted(events, key=lambda e: e["date"], reverse=True)
    roles: dict[str, dict[str, None]] = {}
    for endpoint, role in [
        ("stargazers", "star"),
        ("forks", "fork"),
        ("subscribers", "watch"),
        ("contributors", "contributor"),
    ]:
        for item in pages(client, root + "/" + endpoint):
            login = (item.get("owner", item) or {}).get("login")
            if login:
                roles.setdefault(login, {})[role] = None
    return [
        {"account": name, "activity": ", ".join(actions)}
        for name, actions in roles.items()
    ]
