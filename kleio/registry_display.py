"""Package views shared by download providers."""

from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

from rich.console import Console
from rich.text import Text

from .formatting import clean, num, spark, table

TITLES = {"pypi": "PyPI", "npm": "npm"}
NOTES = {
    "pypi": "Known mirrors excluded · downloads can include automation.",
    "npm": "npm registry downloads · counts can include automation.",
}
METRICS = {
    "downloads": "downloads",
    "platform": "operating system",
    "python": "Python version",
}


def fields(report: dict[str, Any]) -> list[str]:
    columns = ["package", "status", "latest", "reported_days"]
    if report["metric"] != "downloads":
        columns.append(report["metric"])
    elif report["days"] == 30 and any("week" in p for p in report["packages"]):
        columns += ["day", "week"]
    return columns + ["downloads"]


def records(report: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for package in report["packages"]:
        if report["metric"] == "downloads":
            yield package
        else:
            for label, n in (package["breakdown"] or {"": None}).items():
                yield {**package, report["metric"]: label, "downloads": n}


def chart(item: dict[str, Any], report: dict[str, Any], width: int) -> Text:
    daily = item["daily"]
    if not daily:
        return Text("—", "dim")
    first = date.fromisoformat(report["start"] or min(daily))
    end = date.fromisoformat(report["through"])
    values: list[int | None] = []
    for i in range((end - first).days + 1):
        n = daily.get((first + timedelta(days=i)).isoformat())
        values.append(sum(n.values()) if isinstance(n, dict) else n)
    return Text(spark(values, width), "cyan")


def render_registry(
    c: Console, report: dict[str, Any], dedicated: bool, trends: bool
) -> None:
    packages = report["packages"]
    metric = report["metric"]
    name = TITLES.get(report["provider"], report["provider"])
    c.print()
    c.print(
        Text.assemble(
            ("  " + clean(name) + " · " + METRICS[metric], "bold cyan"),
            (f"    through {clean(str(report['through']))} UTC", "dim"),
        )
    )
    for warning in report["warnings"]:
        c.print(Text("  " + clean(warning), "yellow"))
    if not packages:
        c.print(
            "  No linked packages. Check the project metadata or registries.toml.",
            style="dim",
        )
        return
    if metric == "downloads":
        default = "week" in packages[0]
        cols = (["day", "week"] if default and c.width >= 52 else []) + ["downloads"]
        headers = {
            "day": "1d",
            "week": "7d",
            "downloads": f"{report['days']}d" if report["days"] else "Total",
        }
        known = [p for p in packages if p["downloads"] is not None]
        plot = c.width >= 67 and not trends
        show_repo = c.width >= 76 and any(p["name"] != p["package"] for p in packages)
        rows: list[list[Any]] = []
        for p in packages:
            numbers: list[str | Text] = [num(p[k]) for k in cols]
            if not p["daily"] and p["status"] != "ok":
                numbers[-1] = Text(
                    p["status"], "yellow" if p["status"] != "pending" else "dim"
                )
            rows.append(
                [p["package"]]
                + ([p["name"]] if show_repo else [])
                + numbers
                + ([chart(p, report, 16)] if plot else [])
            )
        if len(packages) > 1 and known:
            rows.append(
                [
                    Text("Reported", "bold cyan"),
                    *([""] if show_repo else []),
                    *[
                        num(sum(vals))
                        if (vals := [p[k] for p in known if p[k] is not None])
                        else "—"
                        for k in cols
                    ],
                ]
                + ([""] if plot else [])
            )
        table(
            c,
            ["Package"]
            + (["Project"] if show_repo else [])
            + [headers[k] for k in cols]
            + (["Daily trend"] if plot else []),
            rows,
        )
        if dedicated and len(known) > 1 and c.width >= 50:
            total = sum(p["downloads"] for p in known)
            if total:
                c.print("  Download share", style="bold")
                for p in known:
                    share = p["downloads"] / total
                    c.print(
                        Text.assemble(
                            (f"  {clean(p['package'])[:17]:17}", ""),
                            (f"{share:6.1%}  ", "dim"),
                            ("━" * round(share * min(46, c.width - 31)), "cyan"),
                        )
                    )
    else:
        for p in packages:
            c.print(
                Text.assemble(
                    ("  " + clean(p["package"]), "bold"),
                    (
                        "  " + (num(p["downloads"]) if p["daily"] else p["status"]),
                        "dim",
                    ),
                )
            )
            for label, count in p["breakdown"].items():
                share = count / p["downloads"] if p["downloads"] else 0
                c.print(
                    Text.assemble(
                        (f"  {clean(label)[:15]:15} {count:>8,}  {share:5.1%} ", ""),
                        ("━" * round(share * max(0, min(40, c.width - 35))), "cyan"),
                    )
                )
    if trends:
        c.print("  Daily downloads", style="bold")
        for p in packages:
            if p["daily"]:
                pkg = clean(p["package"])
                c.print(
                    Text.assemble(
                        ("  " + pkg + "  ", "bold"),
                        chart(p, report, max(1, c.width - len(pkg) - 7)),
                    )
                )
                delta = p.get("comparison")
                if delta:
                    change = delta["after"] - delta["before"]
                    n = delta["days"]
                    c.print(
                        Text.assemble(
                            (
                                f"    First {n}d {delta['before']:,}  ·  last {n}d {delta['after']:,}  ",
                                "dim",
                            ),
                            (
                                f"{change:+,}",
                                "green"
                                if change > 0
                                else "red"
                                if change < 0
                                else "dim",
                            ),
                        )
                    )
    for p in packages:
        pkg = clean(p["package"])
        if p["status"] in ("limited", "unavailable") or (
            p["daily"] and p["status"] != "ok"
        ):
            c.print(
                Text(
                    f"  {pkg} · {p['status']} · last data {p['latest'] or '—'}",
                    "yellow",
                )
            )
        if p["daily"] and (
            dedicated or (report["days"] and p["reported_days"] < report["days"])
        ):
            c.print(
                Text(
                    f"  {pkg} · {p['reported_days']} days reported · latest {p['latest']}",
                    "dim",
                )
            )
        if p["status"] == "ok" and not p["daily"]:
            c.print(
                Text(
                    f"  {pkg} · no reports in range · latest {p['latest']}",
                    "dim",
                )
            )
    c.print(
        "  " + NOTES.get(report["provider"], "Downloads can include automation."),
        style="dim",
    )
    c.print()
