import csv
import io
import json
import re
from datetime import date, datetime, timedelta

from rich import box
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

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


def clean(value):
    """Keep untrusted labels on one line and remove terminal control characters."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", value)


def csv_value(value):
    if not isinstance(value, str):
        return value
    value = clean(value)
    return "'" + value if value.lstrip().startswith(("=", "-", "+", "@")) else value


def num(n):
    return "—" if n is None else f"{n:,}" if isinstance(n, int) else str(n)


def spark(values, width):
    if not values:
        return "—"
    size = max(1, (len(values) + width - 1) // width)
    buckets = [values[i : i + size] for i in range(0, len(values), size)]
    data = [max((n for n in b if n is not None), default=None) for b in buckets]
    peak = max([n or 0 for n in data] + [1])
    return "".join(
        " " if n is None else "·" if not n else "▁▂▃▄▅▆▇█"[round(7 * n / peak)]
        for n in data
    )


def table(console, fields, rows):
    t = Table(
        box=box.SIMPLE_HEAD,
        padding=(0, 1),
        collapse_padding=True,
        expand=True,
        header_style="dim",
        border_style="dim",
    )
    for i, f in enumerate(fields):
        t.add_column(
            f,
            justify="left" if not i else "right",
            style="bold" if not i else "",
            overflow="fold",
        )
    for row in rows:
        t.add_row(*(v if isinstance(v, Text) else Text(clean(num(v))) for v in row))
    console.print(t)


def export(data, fmt):
    if fmt == "json":
        return json.dumps(data, indent=2, ensure_ascii=False)
    stream = io.StringIO()
    detailed = "detail" in data
    fields = ["owner", "period", "synced", "name"] + (
        data["columns"]
        if detailed
        else list(LABELS)[1:] + ["views_days", "clones_days"]
    )
    writer = csv.DictWriter(
        stream, fieldnames=fields, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    for row in data.get("detail", data["projects"]):
        record = {**data, **row}
        writer.writerow({k: csv_value(v) for k, v in record.items() if k in fields})
    return stream.getvalue().rstrip()


def sequence(projects, metric):
    key = "daily" if metric in ("views", "clones") else "history"
    days = {day for r in projects for day in r[key]}
    if not days:
        return []
    start = date.fromisoformat(min(days))
    end = date.fromisoformat(max(days))
    values = []
    for i in range((end - start).days + 1):
        day = (start + timedelta(days=i)).isoformat()
        parts = [r[key].get(day, {}).get(metric) for r in projects]
        values.append(None if None in parts else sum(parts))
    return values


def summary(c, projects):
    grid = Table.grid(expand=True, padding=(0, 2))
    metrics = ["views", "clones", "stars", "forks"]
    for _ in metrics:
        grid.add_column(ratio=1)
    grid.add_row(*(Text(k.upper(), style="dim") for k in metrics))
    numbers = []
    charts = []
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


def render(c, data, kind):
    projects = data["projects"]
    width = c.width
    c.print()
    c.print(
        Text.assemble(
            ("  kleio", "bold cyan"),
            ("  /  ", "dim"),
            (data["owner"], "bold"),
            (
                "    "
                + data["period"]
                + (" UTC" if width > 48 and data["period"] != "Current" else ""),
                "dim",
            ),
        )
    )
    c.print(Rule(style="dim"))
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
        metric = {"visitors": "views", "stars": "stars"}.get(kind, "clones")

        def line(r):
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
                c.print(Text("  " + r["name"], style="bold"))
                for k in ["views", "clones", "stars", "forks", "watchers"]:
                    if k not in fields and kind in ("stars", "visitors", "clones"):
                        continue
                    values = sequence([r], k)
                    delta = Text()
                    if len(values) >= 2 and None not in values:
                        if k in ("views", "clones"):
                            half = len(values) // 2
                            before, after = sum(values[:half]), sum(values[-half:])
                            change = after - before
                            label = f"last {half}d vs first {half}d  {change:+,}"
                        else:
                            change = values[-1] - values[0]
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
                    c.print(
                        Text.assemble(
                            (f"  {r['name'][:16]:16} ", ""),
                            (f"{share:5.1%}  ", "dim"),
                            ("━" * round(share * min(50, width - 30)), ACCENT),
                        )
                    )
        last = {max(r["daily"], default=None) for r in projects}
        if len(last) == 1 and None not in last:
            c.print(f"  Latest traffic · {last.pop()} UTC", style="dim")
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
                            f"  {r['name']} · days reported · views {r['views_days']} / clones {r['clones_days']}",
                            style="dim",
                        )
                    )
    if "detail" in data:
        cols = ["name"] + data["columns"]
        c.print(Text("  " + kind.title() + " · " + data["scope"], style="bold"))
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
