"""Public PyPI discovery and mirror-excluded PyPI Stats series."""

import re
import tomllib
from datetime import date
from urllib.parse import urlsplit

import httpx


def normalize(name: str) -> str:
    if not isinstance(name, str) or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,198}[A-Za-z0-9])?", name
    ):
        raise ValueError("Invalid distribution name")
    return re.sub(r"[-_.]+", "-", name).lower()


def matches(url: object, project: str) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    path = parsed.path.lower().strip("/").removesuffix(".git")
    return (
        parsed.scheme == "https"
        and parsed.netloc.lower() == "github.com"
        and path == project.lower()
    )


class PyPI:
    key: str = "pypi"
    dimensions: dict[str, str] = {
        "downloads": "overall",
        "python": "python_minor",
        "platform": "system",
    }

    def normalize(self, name: str) -> str:
        return normalize(name)

    @staticmethod
    def discover(client: httpx.Client, project: str) -> list[str]:
        # Never execute code from the repository or trust a name match alone.
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", project):
            raise ValueError("Invalid repository")
        with client.stream(
            "GET", f"https://raw.githubusercontent.com/{project}/HEAD/pyproject.toml"
        ) as r:
            if r.status_code == 404:
                return []
            r.raise_for_status()
            content = bytearray()
            for chunk in r.iter_bytes():
                if len(content) + len(chunk) > 1024 * 1024:
                    raise ValueError("Manifest too large")
                content.extend(chunk)
        manifest = tomllib.loads(content.decode("utf-8"))
        name = manifest.get("project", {}).get("name") or manifest.get("tool", {}).get(
            "poetry", {}
        ).get("name")
        if not name:
            return []
        package = normalize(name)
        meta = client.get(f"https://pypi.org/pypi/{package}/json")
        if meta.status_code == 404:
            return []
        meta.raise_for_status()
        info = meta.json()["info"]
        urls = info.get("project_urls") or {}
        if normalize(info["name"]) == package and any(
            matches(url, project) for url in [info.get("home_page"), *urls.values()]
        ):
            return [package]
        return []

    def fetch(
        self, client: httpx.Client, package: str, dimension: str
    ) -> dict[str, dict[str, int]]:
        endpoint = self.dimensions[dimension]
        params = {"mirrors": "false"} if dimension == "downloads" else {}
        response = client.get(
            f"https://pypistats.org/api/packages/{normalize(package)}/{endpoint}",
            params=params,
        )
        if response.status_code == 404:
            return {}
        response.raise_for_status()
        payload = response.json()
        if normalize(payload["package"]) != package or not isinstance(
            payload["data"], list
        ):
            raise ValueError("Unexpected PyPI Stats response")
        series: dict[str, dict[str, int]] = {}
        for row in payload["data"]:
            category = row["category"]
            if dimension == "downloads":
                if category == "with_mirrors":
                    continue
                if category != "without_mirrors":
                    raise ValueError("Unexpected mirror category")
                category = ""
            elif category is None or category == "null":
                category = "Unknown"
            day = date.fromisoformat(row["date"]).isoformat()
            n = row["downloads"]
            if (
                type(n) is not int
                or not 0 <= n < 2**63
                or not isinstance(category, str)
                or len(category) > 80
            ):
                raise ValueError("Invalid daily count")
            if category in series.setdefault(day, {}):
                raise ValueError("Duplicate daily record")
            series[day][category] = n
        return series
