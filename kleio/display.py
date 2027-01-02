import csv
import io
import json
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any

from rich.console import Console
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from .formatting import clean as clean
from .formatting import csv_value, num, spark, table
from .registry_display import fields as registry_fields
from .registry_display import records, render_registry

ACCENT = "cyan"
LABELS = {
    "name": "Project",
    "views": "Views",
    "visitors": "Visitors",
    "clones": "Clones",
    "cloners": "Cloners",
    "stars": "Stars",
    "forks": "Forks",
    "watchers": "Watching",
}
NUMERIC_FIELDS = frozenset(
    {
        "views",
        "visitors",
        "clones",
        "cloners",
        "stars",
        "forks",
        "watchers",
        "views_days",
        "clones_days",
        "downloads",
        "count",
        "uniques",
        "reported_days",
        "day",
        "week",
    }
)


def _md_cell(value: object) -> str:
    return clean(num(value)).replace("\\", "\\\\").replace("|", "\\|")


def _md_label(field: str) -> str:
    if field in LABELS:
        return LABELS[field]
    if field == "day":
        return "1d"
    if field == "week":
        return "7d"
    if field.endswith("_downloads"):
        provider = field.removesuffix("_downloads")
        title = {"pypi": "PyPI", "npm": "npm"}.get(provider, provider.title())
        return f"{title} downloads"
    return field.replace("_", " ").title()


def _enrich_registries(data: dict[str, Any]) -> dict[str, Any]:
    enriched: list[dict[str, Any]] = []
    for project in data["projects"]:
        row = project.copy()
        for provider, report in data["registries"].items():
            matches = [
                p for p in report["packages"] if project["name"] in p["repositories"]
            ]
            totals = [p["downloads"] for p in matches if p["downloads"] is not None]
            row.update(
                {
                    provider + "_packages": ", ".join(p["package"] for p in matches),
                    provider + "_downloads": sum(totals) if totals else None,
                    provider + "_start": report["start"] if matches else None,
                    provider + "_through": report["through"] if matches else None,
                    provider + "_status": ", ".join(p["status"] for p in matches),
                }
            )
        enriched.append(row)
    return {**data, "projects": enriched}


def export(data: dict[str, Any], fmt: str) -> str:
    selected = data.get("registry")
    if selected:
        report = data["registries"][selected]
        if fmt == "json":
            return json.dumps(
                {"owner": data["owner"], "period": data["period"], **report},
                indent=2,
                ensure_ascii=False,
            )
        data = {
            **data,
            "columns": [
                "provider",
                "start",
                "through",
                "checked",
                *registry_fields(report),
            ],
            "detail": list(records(report)),
            **report,
        }
        data["synced"] = max(
            (p["checked"] for p in report["packages"] if p["checked"]), default=None
        )
    if fmt == "json":
        return json.dumps(data, indent=2, ensure_ascii=False)
    detailed = "detail" in data
    has_registries = not detailed and bool(data.get("registries"))
    if has_registries:
        data = _enrich_registries(data)
    rows = data.get("detail", data["projects"])
    if fmt in ("md", "markdown"):
        fields = ["name"] + (data["columns"] if detailed else list(LABELS)[1:])
        if has_registries:
            fields.extend(provider + "_downloads" for provider in data["registries"])
        lines = [
            "| " + " | ".join(_md_cell(_md_label(k)) for k in fields) + " |",
            "| "
            + " | ".join(
                "---:" if (k in NUMERIC_FIELDS or k.endswith("_downloads")) else "---"
                for k in fields
            )
            + " |",
        ]
        for row in rows:
            record = {**data, **row}
            lines.append(
                "| " + " | ".join(_md_cell(record.get(k)) for k in fields) + " |"
            )
        return "\n".join(lines)
    stream = io.StringIO()
    fields = ["owner", "period", "synced", "name"] + (
        data["columns"]
        if detailed
        else list(LABELS)[1:] + ["views_days", "clones_days"]
    )
    if has_registries:
        for provider in data["registries"]:
            fields.extend(
                [
                    provider + "_packages",
                    provider + "_downloads",
                    provider + "_start",
                    provider + "_through",
                    provider + "_status",
                ]
            )
    writer = csv.DictWriter(
        stream, fieldnames=fields, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    for row in rows:
        record = {**data, **row}
        writer.writerow({k: csv_value(v) for k, v in record.items() if k in fields})
    return stream.getvalue().rstrip()


def sequence(projects: Sequence[dict[str, Any]], metric: str) -> list[int | None]:
    key = "daily" if metric in ("views", "clones") else "history"
    days = {day for r in projects for day in r[key]}
    if not days:
        return []
    start = date.fromisoformat(min(days))
    end = date.fromisoformat(max(days))
    values: list[int | None] = []
    for i in range((end - start).days + 1):
        day = (start + timedelta(days=i)).isoformat()
        parts: list[int | None] = [r[key].get(day, {}).get(metric) for r in projects]
        values.append(
            None
            if any(p is None for p in parts)
            else sum(p for p in parts if p is not None)
        )
    return values


def summary(c: Console, projects: Sequence[dict[str, Any]]) -> None:
    grid = Table.grid(expand=True, padding=(0, 2))
    metrics = ["views", "clones", "stars", "forks"]
    for _ in metrics:
        grid.add_column(ratio=1)
    grid.add_row(*(Text(k.upper(), style="dim") for k in metrics))
    numbers: list[Text] = []
    charts: list[Text] = []
    for k in metrics:
        vals = [r[k] for r in projects if r[k] is not None]
        value = num(sum(vals) if vals else None)
        if vals and len(vals) != len(projects):
            value += "*"
        numbers.append(Text(value, style="bold"))
        points = sequence(projects, k)
        charts.append(
            Text(
                spark(points, min(20, max(1, c.width // 4 - 5)))
                if len(points) > 1
                else "",
                "cyan",
            )
        )
    grid.add_row(*numbers)
    if c.width >= 52 and any(ch.plain for ch in charts):
        grid.add_row(*charts)
    c.print(grid)
    if any("*" in v.plain for v in numbers):
        c.print("  * Some projects have no reported data.", style="dim")


def render(c: Console, data: dict[str, Any], kind: str | None) -> None:
    projects = data["projects"]
    width = c.width
    c.print()
    c.print(
        Text.assemble(
            ("  kleio", "bold cyan"),
            ("  /  ", "dim"),
            (clean(data["owner"]), "bold"),
            (
                "    "
                + clean(data["period"])
                + (" UTC" if width > 48 and data["period"] != "Current" else ""),
                "dim",
            ),
        )
    )
    c.print(Rule(style="dim"))
    if data.get("registry"):
        render_registry(c, data["registries"][data["registry"]], True, kind == "trends")
        return
    fields = list(LABELS)[1:]
    if kind == "clones":
        fields = ["clones", "cloners"]
    if kind == "visitors":
        fields = ["views", "visitors"]
    if kind == "stars":
        fields = ["stars", "forks", "watchers"]
    if "detail" not in data:
        summary(c, projects)
        if width < 70 and len(fields) > 3:
            fields = ["views", "clones", "stars"]
        if width < 42:
            fields = fields[:2]
        fields = [
            k
            for k in fields
            if any(r[k] is not None for r in projects)
            or k not in ("visitors", "cloners")
        ]
        plot = width >= 90 or (width >= 56 and len(fields) <= 3)
        metric = {"visitors": "views", "stars": "stars"}.get(kind or "", "clones")

        def line(r: dict[str, Any]) -> Text:
            return Text(spark(sequence([r], metric), 14), style=ACCENT)

        table(
            c,
            ["Project"]
            + [LABELS[k] for k in fields]
            + ([metric.title() + " trend"] if plot else []),
            [
                [r["name"]] + [r[k] for k in fields] + ([line(r)] if plot else [])
                for r in projects
            ],
        )
        if (
            kind == "trends"
            or len(projects) == 1
            or kind in ("stars", "visitors", "clones")
        ):
            for r in projects:
                c.print(Text("  " + clean(r["name"]), style="bold"))
                for k in ["views", "clones", "stars", "forks", "watchers"]:
                    if k not in fields and kind in ("stars", "visitors", "clones"):
                        continue
                    values = sequence([r], k)
                    delta = Text()
                    if len(values) >= 2 and all(v is not None for v in values):
                        series = [v for v in values if v is not None]
                        if k in ("views", "clones"):
                            half = len(series) // 2
                            before, after = sum(series[:half]), sum(series[-half:])
                            change = after - before
                            label = f"last {half}d vs first {half}d  {change:+,}"
                        else:
                            change = series[-1] - series[0]
                            label = f"{change:+,} since start"
                        if width >= 64:
                            delta = Text(
                                "   " + label,
                                "green"
                                if change > 0
                                else "red"
                                if change < 0
                                else "dim",
                            )
                    c.print(
                        Text.assemble(
                            (f"  {LABELS[k]:10}", "dim"),
                            (
                                spark(
                                    values, max(1, width - (56 if width >= 64 else 25))
                                ),
                                ACCENT,
                            ),
                            ("  " + num(r[k]), "bold"),
                            delta,
                        )
                    )
                c.print()
        elif width >= 48:
            total = sum(r["clones"] or 0 for r in projects)
            if total:
                c.print("  Clone share", style="bold")
                for r in projects:
                    if r["clones"] is None:
                        continue
                    share = r["clones"] / total
                    name = clean(r["name"])
                    if len(name) > 16:
                        name = name[:15] + "…"
                    c.print(
                        Text.assemble(
                            (f"  {name:16} ", ""),
                            (f"{share:5.1%}  ", "dim"),
                            ("━" * round(share * min(50, width - 30)), ACCENT),
                        )
                    )
        last = {max(r["daily"], default=None) for r in projects}
        if len(last) == 1 and None not in last:
            c.print(
                Text(f"  Latest traffic · {clean(str(last.pop()))} UTC", style="dim")
            )
        if data["period"] != "GitHub · 14 days":
            coverage = {(r["views_days"], r["clones_days"]) for r in projects}
            if coverage == {(0, 0)}:
                c.print(
                    "  GitHub has no daily traffic for this period yet.", style="dim"
                )
            elif len(coverage) == 1:
                v, n = coverage.pop()
                c.print(f"  Days reported · views {v}  /  clones {n}", style="dim")
            else:
                for r in projects:
                    c.print(
                        Text(
                            f"  {clean(r['name'])} · days reported · views {r['views_days']} / clones {r['clones_days']}",
                            style="dim",
                        )
                    )
    for report in data.get("registries", {}).values():
        render_registry(c, report, False, kind == "trends")
    if "detail" in data:
        cols = ["name"] + data["columns"]
        c.print(
            Text(
                "  " + clean((kind or "").title()) + " · " + clean(data["scope"]),
                style="bold",
            )
        )
        if data["detail"]:
            table(
                c,
                [LABELS.get(k, k.title()) for k in cols],
                [[r[k] for k in cols] for r in data["detail"]],
            )
        else:
            c.print("  No results reported.", style="dim")
    if not kind and len(projects) == 1:
        for key in ("referrers", "paths"):
            c.print(
                "  "
                + ("Popular pages" if key == "paths" else "Referrers")
                + " · GitHub 14 days",
                style="bold",
            )
            records = data[key]
            if records:
                table(
                    c,
                    ["Source" if key == "referrers" else "Page", "Views", "Visitors"],
                    [
                        [i.get("path", i.get("referrer")), i["count"], i["uniques"]]
                        for i in records
                    ],
                )
            else:
                c.print("  No results reported.", style="dim")
    c.print(Rule(style="dim"))
    stamp = datetime.fromisoformat(data["synced"]).astimezone()
    c.print(
        f"  Synced {stamp:%d %b · %H:%M %Z}"
        if width < 52
        else f"  Synced {stamp:%d %b %Y · %H:%M %Z}  ·  {len(projects)} project{'s' if len(projects) != 1 else ''}",
        style="dim",
    )
    c.print()
