"""Formatting shared by GitHub and package reports."""

import re
from collections.abc import Sequence
from typing import Any

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text


def clean(value: str) -> str:
    """Keep untrusted labels on one line and remove terminal control characters."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", value)


def csv_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    value = clean(value)
    return "'" + value if value.lstrip().startswith(("=", "-", "+", "@")) else value


def num(n: object) -> str:
    return "—" if n is None else f"{n:,}" if isinstance(n, int) else str(n)


def spark(values: Sequence[int | float | None], width: int) -> str:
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


def table(
    console: Console, fields: Sequence[str], rows: Sequence[Sequence[Any]]
) -> None:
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
