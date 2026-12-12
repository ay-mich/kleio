"""Generate the README media offline with the real Rich renderer and fictional data.

On macOS run `uv run --with pillow==13.0.0 python scripts/render_demo.py`.
The demo uses JetBrains Mono Nerd Font if installed, otherwise Menlo.
"""

import io
import os
import time
from datetime import date, timedelta
from pathlib import Path
from random import Random

from PIL import Image, ImageDraw, ImageFont
from rich.console import Console
from rich.text import Text

from kleio.display import render

OUT = Path(__file__).resolve().parents[1] / "docs/demo"
END = date(2026, 6, 30)
WIDTH = 96
TEAL, WHITE, MUTED = "#53e9d8", "#edf6ff", "#a1b7ce"
COLORS = {1: "#ff8b8b", 2: "#82e6a7", 6: TEAL}
CHAPTERS = [
    ("Repository overview", "kleio", None),
    ("Compare monthly trends", "kleio orbit --month --trends", "trends"),
    ("Track referral traffic", "kleio --referrers", "referrers"),
    ("Find popular pages", "kleio orbit --popular", "popular"),
    ("Explore package downloads", "kleio --pypi", "pypi"),
]


def project(name, weight, days):
    rng = Random(name)
    daily, history = {}, {}
    for n in range(30):
        day = (END - timedelta(days=29 - n)).isoformat()
        views = int(
            (rng.uniform(1, 16) + n / 3) * weight * (0.35 if n % 7 < 2 else 1.3)
        )
        clones = int(
            (rng.uniform(1, 14) + n / 5) * weight * (1.9 if n in (20, 28) else 1)
        )
        if n >= 30 - days:
            daily[day] = {"views": views, "clones": clones}
            history[day] = {
                "stars": round((3 + n * n / 31) * weight),
                "forks": round((1 + n * n / 150) * weight),
                "watchers": round((1 + n / 6) * weight),
            }
    views = sum(d["views"] for d in daily.values())
    clones = sum(d["clones"] for d in daily.values())
    return {
        "name": name,
        "daily": daily,
        "history": history,
        **history[END.isoformat()],
        "views": views,
        "clones": clones,
        "visitors": views // 4 if days == 14 else None,
        "cloners": clones // 3 if days == 14 else None,
        "views_days": days,
        "clones_days": days,
    }


def output(kind):
    days = 30 if kind == "trends" else 14
    projects = [
        project(name, weight, days)
        for name, weight in [
            ("orbit", 7),
            ("parallax", 4),
            ("solstice", 2),
            ("lumen", 1),
        ]
    ]
    data = {
        "owner": "northstar",
        "synced": "2026-06-30T18:20:00+00:00",
        "period": "30 days" if days == 30 else "GitHub · 14 days",
        "projects": projects[:1] if kind in ("trends", "popular") else projects,
    }
    if kind in ("referrers", "popular"):
        key = "path" if kind == "popular" else "referrer"
        rows = []
        if kind == "popular":
            for path, count in zip(
                [
                    "",
                    "/releases",
                    "/tree/main/docs",
                    "/issues",
                    "/blob/main/CHANGELOG.md",
                    "/discussions",
                    "/pulls",
                    "/wiki",
                    "/tree/main/src",
                    "/actions",
                ],
                [481, 211, 167, 114, 89, 72, 67, 44, 28, 21],
                strict=True,
            ):
                rows.append(
                    {
                        "name": "orbit",
                        key: "/northstar/orbit" + path,
                        "count": count,
                        "uniques": count // 3,
                    }
                )
        else:
            for p in projects:
                for source, divisor in [
                    ("github.com", 4),
                    ("Google", 7),
                    ("news.ycombinator.com", 11),
                ]:
                    rows.append(
                        {
                            "name": p["name"],
                            key: source,
                            "count": p["views"] // divisor,
                            "uniques": p["visitors"] // divisor,
                        }
                    )
        data.update(
            detail=rows, columns=[key, "count", "uniques"], scope="GitHub 14 days"
        )
    buf = io.StringIO()
    console = Console(
        file=buf,
        width=WIDTH,
        height=30,
        force_terminal=True,
        color_system="standard",
        highlight=False,
        no_color=False,
    )
    if kind == "pypi":
        packages = []
        for name, scale in [("orbit", 3), ("lumen", 1)]:
            daily = {
                f"2026-06-{i:02d}": scale * (20 + i + i * 7 % 13) for i in range(1, 31)
            }
            counts = list(daily.values())
            packages.append(
                dict(
                    name=name,
                    package=name,
                    day=counts[-1],
                    week=sum(counts[-7:]),
                    downloads=sum(counts),
                    reported_days=30,
                    status="ok",
                    latest=END.isoformat(),
                    daily=daily,
                )
            )
        data.update(
            registry="pypi",
            period="30 days",
            registries={
                "pypi": {
                    "metric": "downloads",
                    "provider": "pypi",
                    "days": 30,
                    "through": END.isoformat(),
                    "start": "2026-06-01",
                    "latest": END.isoformat(),
                    "warnings": [],
                    "packages": packages,
                }
            },
        )
    render(console, data, kind)
    return [
        list(console.render(Text.from_ansi(line)))
        for line in buf.getvalue().strip("\n").splitlines()
    ]


def font(size, bold=False):
    face = "Bold" if bold else "Regular"
    file = Path.home() / f"Library/Fonts/JetBrainsMonoNerdFont-{face}.ttf"
    if file.is_file():
        return ImageFont.truetype(str(file), size)
    return ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", size, index=int(bold))


def terminal(chapter, lines, size, typing=None, step=None):
    title, command, _ = chapter
    regular, bold = font(size), font(size, True)
    cell = regular.getlength("0")
    line = round(1.42 * size)
    pad = 2 * size
    w = round(WIDTH * cell) + 2 * pad
    h = 5 * line + (len(lines) if step is None else 21) * line
    img = Image.new("RGB", (w, h), "#090f1a")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle(
        (size // 2, size // 2, w - size // 2, h - size // 2),
        size,
        fill="#111d2c",
        outline="#30465b",
        width=2,
    )
    d.text((pad, line * 1.4), "Kleio", font=bold, fill=TEAL, anchor="lm")
    d.text(
        (pad + cell * 7, line * 1.4),
        "/  " + title,
        font=regular,
        fill=MUTED,
        anchor="lm",
    )
    if step is not None:
        for i in range(len(CHAPTERS)):
            x = w - pad - (len(CHAPTERS) - i) * 2 * size
            d.rounded_rectangle(
                (x, line * 1.4 - 2, x + size * 1.6, line * 1.4 + 2),
                2,
                fill=TEAL if i == step else "#354c60",
            )
    d.line((pad, line * 2.2, w - pad, line * 2.2), fill="#30465b")
    d.text(
        (pad, line * 3.2), "$ " + command[:typing], font=bold, fill=TEAL, anchor="lm"
    )
    if typing is not None:
        x = pad + (typing + 2) * cell
        d.rectangle(
            (x, line * 3.2 - size / 2, x + cell - 2, line * 3.2 + size / 2), fill=TEAL
        )
        return img
    for i, segments in enumerate(lines):
        x, y = pad, (4.7 + i) * line
        for seg in segments:
            if seg.text == "\n":
                continue
            style = seg.style
            color = (
                COLORS.get(style.color.number, WHITE)
                if style and style.color
                else WHITE
            )
            if style and style.dim:
                color = MUTED
            d.text(
                (x, y),
                seg.text,
                font=bold if style and style.bold else regular,
                fill=color,
                anchor="lm",
            )
            x += cell * len(seg.text)
    return img


def main():
    os.environ["TZ"] = "UTC"
    time.tzset()
    OUT.mkdir(exist_ok=True, parents=True)
    frames, durations = [], []
    for index, chapter in enumerate(CHAPTERS):
        lines = output(chapter[2])
        if not index:
            terminal(chapter, lines, 24).save(OUT / "dashboard.png", optimize=True)
        for n in range(0, len(chapter[1]), 2):
            frames.append(terminal(chapter, lines, 17, n, index))
            durations.append(90)
        frames.append(terminal(chapter, lines, 17, len(chapter[1]), index))
        durations.append(350)
        frames.append(terminal(chapter, lines, 17, step=index))
        durations.append(4200)
    # A static preview should show actual output, even when animation is disabled.
    start = durations.index(4200)
    frames = frames[start:] + frames[:start]
    durations = durations[start:] + durations[:start]
    frames[0].save(
        OUT / "terminal-demo.gif",
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
        optimize=True,
    )


if __name__ == "__main__":
    main()
