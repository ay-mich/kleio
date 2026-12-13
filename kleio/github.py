"""Read-only GitHub access. Only request data for public, owned projects."""

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx


def gh_executable():
    """Resolve gh on an absolute PATH, avoiding Windows implicit cwd lookup."""
    name = "gh.exe" if os.name == "nt" else "gh"
    for directory in os.get_exec_path():
        base = Path(directory)
        if base.is_absolute() and base != Path.cwd():
            program = base / name
            if program.is_file() and os.access(program, os.X_OK):
                return str(program)
    return None


def connect():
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
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise RuntimeError(
            "Invalid GitHub credential. Check gh auth status or your token."
        )
    return httpx.Client(
        follow_redirects=False,
        base_url="https://api.github.com",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
        timeout=20,
    )


def get(client, path, **params):
    headers = (
        {"Accept": "application/vnd.github.star+json"}
        if params.pop("dated", False)
        else {}
    )
    try:
        response = client.get(path, params=params, headers=headers)
    except httpx.HTTPError:
        raise RuntimeError(
            "Could not reach GitHub. Check your connection and retry."
        ) from None
    if not response.is_success:
        hint = {
            401: "Check GitHub credentials.",
            403: "Check permissions and API rate limits.",
            404: "Check repository access and traffic permissions.",
        }
        raise RuntimeError(
            f"GitHub {response.status_code} for {path}. {hint.get(response.status_code, 'Try again later.')}"
        )
    return [] if response.status_code == 204 else response.json()


def pages(client, path, **params):
    page = 1
    while True:
        items = get(client, path, per_page=100, page=page, **params)
        yield from items
        if len(items) < 100:
            break
        page += 1


def collect(client):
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

    def project(repo):
        root = f"/repos/{repo['full_name']}"
        data = {
            "id": repo["id"],
            "name": repo["name"],
            "stars": repo["stargazers_count"],
            "forks": repo["forks_count"],
        }
        for key in ("views", "clones", "popular/paths", "popular/referrers"):
            data[key.split("/")[-1]] = get(client, f"{root}/traffic/{key}")
        data["watchers"] = get(client, root)["subscribers_count"]
        return data

    with ThreadPoolExecutor(4) as pool:
        return owner, list(pool.map(project, projects))


def details(client, owner, repo, kind, since=None):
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
    roles = {}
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
