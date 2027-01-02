"""Public npm discovery and daily download series."""

import json
import re
from datetime import date
from urllib.parse import urlsplit

import httpx


def normalize(name: str) -> str:
    if not isinstance(name, str):
        raise ValueError("Invalid npm package name")
    value = name.lower()
    if (
        len(value) > 214
        or ".." in value
        or not re.fullmatch(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*", value)
    ):
        raise ValueError("Invalid npm package name")
    return value


def encode(package: str) -> str:
    return normalize(package).replace("/", "%2F")


def matches(url: object, project: str) -> bool:
    if not isinstance(url, str):
        return False
    value = url.strip()
    target = project.lower()
    if value.lower().startswith("github:"):
        repo = value[7:].lower().strip("/").removesuffix(".git")
        return repo == target
    parsed = urlsplit(value)
    path = parsed.path.lower().strip("/").removesuffix(".git")
    return (
        parsed.scheme in ("https", "git+https")
        and parsed.netloc.lower() == "github.com"
        and path == target
    )


class Npm:
    key: str = "npm"
    dimensions: dict[str, str] = {"downloads": "last-year"}

    def normalize(self, name: str) -> str:
        return normalize(name)

    @staticmethod
    def discover(client: httpx.Client, project: str) -> list[str]:
        # Never execute code from the repository or trust a name match alone.
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", project):
            raise ValueError("Invalid repository")
        with client.stream(
            "GET", f"https://raw.githubusercontent.com/{project}/HEAD/package.json"
        ) as r:
            if r.status_code == 404:
                return []
            r.raise_for_status()
            content = bytearray()
            for chunk in r.iter_bytes():
                if len(content) + len(chunk) > 1024 * 1024:
                    raise ValueError("Manifest too large")
                content.extend(chunk)
        manifest = json.loads(content.decode("utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("Invalid package.json")
        if manifest.get("private") in (True, "true"):
            return []
        name = manifest.get("name")
        if not name:
            return []
        package = normalize(name)
        meta = client.get(f"https://registry.npmjs.org/{encode(package)}/latest")
        if meta.status_code == 404:
            return []
        meta.raise_for_status()
        info = meta.json()
        if not isinstance(info, dict) or normalize(info["name"]) != package:
            return []
        repo = info.get("repository")
        repo_url = repo.get("url") if isinstance(repo, dict) else repo
        if any(matches(url, project) for url in (repo_url, info.get("homepage"))):
            return [package]
        return []

    def fetch(
        self, client: httpx.Client, package: str, dimension: str
    ) -> dict[str, dict[str, int]]:
        target = normalize(package)
        period = self.dimensions[dimension]
        response = client.get(
            f"https://api.npmjs.org/downloads/range/{period}/{encode(target)}"
        )
        if response.status_code == 404:
            return {}
        response.raise_for_status()
        payload = response.json()
        if (
            not isinstance(payload, dict)
            or normalize(payload["package"]) != target
            or not isinstance(payload["downloads"], list)
        ):
            raise ValueError("Unexpected npm downloads response")
        series: dict[str, dict[str, int]] = {}
        for row in payload["downloads"]:
            if not isinstance(row, dict):
                raise ValueError("Unexpected npm downloads response")
            day = date.fromisoformat(row["day"]).isoformat()
            n = row["downloads"]
            if type(n) is not int or not 0 <= n < 2**63:
                raise ValueError("Invalid daily count")
            if day in series:
                raise ValueError("Duplicate daily record")
            series[day] = {"": n}
        return series
