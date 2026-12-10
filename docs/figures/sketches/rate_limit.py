"""Sketches for docs/architecture/05-building-blocks.md, in "How the broker's rate limit is shared".

Three scenes, each an animated whiteboard GIF in docs/figures, drawn in the
style of the blog's sketch notes with :mod:`ithildincore.whiteboard`.

1. :func:`buckets`, "One process, two token buckets": what draws on each of a
   process's two buckets, that each refills all the time and holds at most the
   doc's cap of tokens, that a request takes a token, and that an empty bucket
   makes the request wait inside its call's deadline or never be sent. The
   refill, cap and token labels sit on the top bucket only, and the bottom
   bucket shares them.
2. :func:`sharing`, "How the account's 200 a minute are shared": drawn to scale,
   the account's limit, the reserve, the orders and the contract-suite run's
   shares of it, the line at 75% of it, and each instance's shares, rounded
   down.
3. :func:`alarm`, "When a process pages, and when a request waits": one
   bucket's requests against its share, the page at the doc's threshold, and
   a request that waits for its token inside its call's deadline.

Scenes 1 and 3 are schematic. Their shapes, their token counts and how far the
gauge's bar fills carry no figures. Every figure a scene does draw, and the
scale of scene 2, comes from :func:`figures`, which reads them from the doc's
own section, so the text and the sketch cannot quote two numbers.

Redraw every GIF from the repository root with::

    uv run python -m docs.figures.sketches.rate_limit

``tests/test_rate_limit_sketches.py`` pins what each scene draws.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from ithildincore.palette import ACCENT, INK, INKS, LOST, MUTED
from ithildincore.whiteboard import (
    Label,
    Scene,
    Stroke,
    arrow,
    line,
    paced_timeline,
    stroke,
    write_gif,
)

#: The folder the GIFs go in, and the doc whose section they draw.
FIGURES_DIR = Path(__file__).resolve().parents[1]
DOC = FIGURES_DIR.parent / "architecture" / "05-building-blocks.md"
SECTION = "##### How the broker's rate limit is shared"

_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9}


@dataclass(frozen=True)
class Figures:
    """The figures the doc's section states, which the sketches draw."""

    limit: int
    reserve: int
    orders: int
    suite: int
    instances: int
    reserve_each: int
    orders_each: int
    cap: int
    alarm_percent: int
    planned: int
    in_all: int


def _find(pattern: str, text: str, what: str) -> re.Match:
    found = re.search(pattern, text)
    if found is None:
        raise ValueError(f"the section no longer states {what}")
    return found


def figures(doc: Path = DOC) -> Figures:
    """Read the figures from the section of ``doc`` the sketches illustrate.

    Raises ``ValueError`` when the section no longer states one of them, or
    when its figures disagree with each other: a reserve that is not a quarter
    of the limit, a per-instance share that is not the total split evenly and
    rounded down, a sum of the shares and the tokens that is not theirs, or one
    past the 75% of the limit the doc plans against.
    """
    text = doc.read_text()
    start = text.index(SECTION)
    end = text.find("\n#### ", start)
    # An image's alt text quotes the sketches' own labels, so it is dropped:
    # a figure read from it would be the sketch quoting itself.
    section = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text[start : end if end != -1 else None])
    limit = int(
        _find(r"How the account's (\d+) requests a minute are shared", section, "the limit")[1]
    )
    instances = _WORDS[_find(r"share, for (\w+) instances", section, "the instances")[1]]
    reserve_row = _find(
        r"\| The reserve \| A quarter, (\d+) a minute \| (\d+) a minute, rounded down \|",
        section,
        "the reserve's row",
    )
    orders_row = _find(
        r"\| Orders and lookups \| (\d+) a minute \| (\d+) a minute, rounded down \|",
        section,
        "the orders row",
    )
    suite = int(
        _find(
            r"\| The contract-suite run \| (\d+) a minute, in one bucket \|", section, "the suite"
        )[1]
    )
    cap = int(_find(r"holds at most (\d+) tokens", section, "the cap")[1])
    word = next(w for w, n in _WORDS.items() if n == instances).capitalize()
    sums = _find(
        rf"\| {word} \| (\d+) and (\d+) \| (\d+) in each of 2 buckets \| (\d+) and (\d+) \| "
        r"(\d+) \| (\d+) \|",
        section,
        "the sum's row",
    )
    found = Figures(
        limit=limit,
        reserve=int(reserve_row[1]),
        orders=int(orders_row[1]),
        suite=suite,
        instances=instances,
        reserve_each=int(reserve_row[2]),
        orders_each=int(orders_row[2]),
        cap=cap,
        alarm_percent=int(_find(r"pass (\d+)% of that bucket's share", section, "the alarm")[1]),
        planned=int(sums[7]),
        in_all=int(sums[6]),
    )
    if found.reserve * 4 != found.limit:
        raise ValueError(f"a reserve of {found.reserve} is not a quarter of {found.limit}")
    if found.reserve // found.instances != found.reserve_each:
        raise ValueError(
            f"{found.reserve_each} is not {found.reserve} split {found.instances} ways"
        )
    if found.orders // found.instances != found.orders_each:
        raise ValueError(f"{found.orders_each} is not {found.orders} split {found.instances} ways")
    row = tuple(int(sums[n]) for n in range(1, 6))
    if row != (found.orders_each, found.reserve_each, cap, suite, cap):
        raise ValueError(f"the sum's row {row} is not the shares and tokens the doc states")
    each = found.orders_each + found.reserve_each + 2 * cap
    if found.in_all != found.instances * each + suite + cap:
        raise ValueError(f"{found.in_all} is not the sum of every share and token")
    if found.planned * 4 != found.limit * 3 or found.in_all > found.planned:
        raise ValueError(f"{found.in_all} is past 75% of the limit, {found.planned}")
    return found


# --- One process's two token buckets ------------------------------------------

#: Each bucket's lip and floor, left and right, in board units.
LIP = (4.2, 5.5)
FLOOR = (4.35, 5.35)
#: Each row's bucket floor and lip heights, and the height its outlet runs at.
ROWS = {
    "reserve": (2.62, 3.7, 2.92),
    "orders": (0.62, 1.7, 1.0),
}
#: Where an outlet arrow ends, and where the words after it start.
OUT_TO, WORDS_AT = 7.1, 7.32


def _bucket(floor: float, lip: float) -> tuple:
    return line(
        [(LIP[0], lip), (FLOOR[0], floor), (FLOOR[1], floor), (LIP[1], lip)],
        per_unit=8,
    )


def _tokens(floor: float, count: int) -> tuple:
    xs, ys = [], []
    for i in range(count):
        row, col = divmod(i, 5)
        xs.append(4.55 + 0.17 * col + 0.085 * row)
        ys.append(floor + 0.13 + 0.16 * row)
    return np.array(xs), np.array(ys)


def _row(
    tag: str, words_in: str, tokens: int, words_out: str, name: str, notes: bool, cap_words: str
) -> list[Stroke | Label]:
    """One bucket, what flows into and out of it, and, when ``notes``, the
    labels for its refill, its cap and its outlet, which the other bucket shares."""
    floor, lip, out_y = ROWS[tag]
    cap = lip - 0.2
    steps: list[Stroke | Label] = [
        stroke(f"{tag}-bucket", _bucket(floor, lip), frames=6),
        # The reserve's tokens take the reserve's berry and the orders' take ink, as in the
        # first sketch.
        stroke(
            f"{tag}-tokens",
            _tokens(floor, tokens),
            color=ACCENT if tag == "reserve" else INK,
            dots=8,
            frames=2,
        ),
        Label(name, sum(LIP) / 2, floor - 0.34, names=f"{tag}-bucket", ha="center", size=12),
        stroke(
            f"{tag}-refill",
            arrow(5.3, lip + 0.2, 5.3, lip + 0.03),
            color=MUTED,
            width=1.6,
            frames=3,
        ),
    ]
    if notes:
        steps.append(
            Label(
                "refills all the time",
                5.66,
                lip + 0.23,
                names=f"{tag}-refill",
                color=MUTED,
                size=11,
            )
        )
    steps.append(
        stroke(
            f"{tag}-cap",
            line([(LIP[0] + 0.05, cap), (LIP[1] - 0.05, cap)]),
            color=MUTED,
            dashed=True,
            width=1.6,
            frames=3,
        )
    )
    if notes:
        steps.append(Label(cap_words, 5.7, cap + 0.06, names=f"{tag}-cap", color=MUTED, size=11))
    steps += [
        stroke(f"{tag}-in", arrow(3.3, out_y + 0.25, 4.15, out_y + 0.25), frames=4),
        Label(words_in, 0.3, out_y + 0.25, names=f"{tag}-in", size=12),
        stroke(f"{tag}-out", arrow(5.5, out_y, OUT_TO, out_y), frames=4),
        Label(words_out, WORDS_AT, out_y, names=f"{tag}-out", size=12),
    ]
    if notes:
        steps.append(
            Label("takes a token", 5.62, out_y - 0.4, names=f"{tag}-out", color=MUTED, size=11)
        )
    return steps


def _empty() -> list[Stroke | Label]:
    x0, x1, y0, y1 = 7.32, 7.72, 1.95, 2.3
    outline = line([(x0, y1), (x0 + 0.06, y0), (x1 - 0.06, y0), (x1, y1)], per_unit=10)
    cross = line(
        [
            (x0 + 0.12, y1 - 0.06),
            (x1 - 0.12, y0 + 0.06),
            (x1 - 0.12, y1 - 0.06),
            (x0 + 0.12, y0 + 0.06),
        ],
        per_unit=10,
    )
    return [
        stroke("empty", outline, color=LOST, frames=3),
        stroke("empty-cross", cross, color=LOST, frames=3),
        Label(
            "empty: a submit\nor cancel waits\ninside its call's\ndeadline, or is\nnever sent",
            7.95,
            2.0,
            names="empty",
            color=LOST,
            size=11,
        ),
    ]


def buckets(found: Figures | None = None) -> Scene:
    """One process's two token buckets."""
    cap_words = f"holds at most {(found or figures()).cap} tokens"
    steps = _row(
        "reserve",
        "cancels, a takeover,\nthe kill switch, the\nstart, and their reads",
        3,
        "goes to the broker",
        "the reserve",
        notes=True,
        cap_words=cap_words,
    )
    steps += _row(
        "orders",
        "new orders, other\nreads, and a read\nthe reserve has no\ntoken for at once",
        4,
        "goes to the broker",
        "orders and lookups",
        notes=False,
        cap_words=cap_words,
    )
    steps += _empty()
    return Scene("One process, two token buckets", "rate_limit_buckets", tuple(steps))


# --- Sharing the account's limit, drawn to scale --------------------------------

#: Where the bar starts, and how wide the whole limit is drawn, in board units.
BAR_X, BAR_WIDTH = 0.5, 9.0
#: The account's bar, and each instance's row, as (bottom, top). The rows
#: are laid out for the three instances the doc's table counts.
TOP_BAR = (3.14, 3.78)
INSTANCE_ROWS = ((2.36, 3.0), (1.63, 2.27), (0.9, 1.54))


def _rect(
    gid: str, x0: float, x1: float, rows: tuple[float, float], color: str, dashed: bool = False
) -> Stroke:
    return stroke(
        gid,
        line(
            [(x0, rows[0]), (x1, rows[0]), (x1, rows[1]), (x0, rows[1]), (x0, rows[0])], per_unit=10
        ),
        color=color,
        dashed=dashed,
        frames=4,
    )


def sharing(found: Figures | None = None) -> Scene:
    """The account's limit, the reserve's, the orders' and the suite's shares of
    it, the line at 75% of it, and each instance's shares, drawn to scale."""
    f = found or figures()
    if f.instances != len(INSTANCE_ROWS):
        raise ValueError(f"the sketch lays out {len(INSTANCE_ROWS)} instances, not {f.instances}")

    def _x(requests: float) -> float:
        return BAR_X + requests * BAR_WIDTH / f.limit

    mid = sum(TOP_BAR) / 2
    used = f.reserve + f.orders
    steps: list[Stroke | Label] = [
        _rect("limit", _x(0), _x(f.limit), TOP_BAR, MUTED, dashed=True),
        _rect("reserve", _x(0), _x(f.reserve), TOP_BAR, ACCENT),
        Label(
            f"reserve: {f.reserve}",
            (_x(0) + _x(f.reserve)) / 2,
            mid,
            names="reserve",
            color=ACCENT,
            ha="center",
            size=12,
        ),
        _rect("orders", _x(f.reserve), _x(used), TOP_BAR, INK),
        Label(
            f"orders: {f.orders}",
            (_x(f.reserve) + _x(used)) / 2,
            mid,
            names="orders",
            ha="center",
            size=12,
        ),
        _rect("suite", _x(used), _x(used + f.suite), TOP_BAR, MUTED),
        Label(
            f"suite {f.suite}",
            _x(used + f.suite) + 0.17,
            mid,
            names="suite",
            color=MUTED,
            size=11,
        ),
        stroke(
            "planned",
            line(
                [(_x(f.planned), TOP_BAR[0] - 0.08), (_x(f.planned), TOP_BAR[1] + 0.08)],
                per_unit=10,
            ),
            color=LOST,
            dashed=True,
            frames=3,
        ),
        Label(
            f"75%: {f.planned}",
            _x(f.planned) + 0.3,
            mid,
            names="planned",
            color=LOST,
            size=12,
        ),
    ]
    for i, rows in enumerate(INSTANCE_ROWS):
        r0, o0 = i * f.reserve_each, f.reserve + i * f.orders_each
        row_mid = sum(rows) / 2
        steps += [
            _rect(f"i{i}-reserve", _x(r0), _x(r0 + f.reserve_each), rows, ACCENT),
            Label(
                str(f.reserve_each),
                (_x(r0) + _x(r0 + f.reserve_each)) / 2,
                row_mid,
                names=f"i{i}-reserve",
                color=ACCENT,
                ha="center",
                size=12,
            ),
            _rect(f"i{i}-orders", _x(o0), _x(o0 + f.orders_each), rows, INK),
            Label(
                str(f.orders_each),
                (_x(o0) + _x(o0 + f.orders_each)) / 2,
                row_mid,
                names=f"i{i}-orders",
                ha="center",
                size=12,
            ),
            Label(
                f"instance {i + 1}",
                _x(used + f.suite) + 0.3,
                row_mid,
                names=f"i{i}-orders",
                color=MUTED,
                size=12,
            ),
        ]
    steps += [
        Label(
            f"Each instance takes {f.reserve_each} of the reserve and {f.orders_each}"
            " of the orders, rounded down.",
            BAR_X,
            0.55,
            names="i2-orders",
            color=MUTED,
            size=11,
        ),
        Label(
            f"The shares and every bucket's {f.cap} tokens add to {f.in_all}, under {f.planned}.",
            BAR_X,
            0.24,
            names="i2-orders",
            color=MUTED,
            size=11,
        ),
    ]
    return Scene(
        f"How the account's {f.limit} a minute are shared", "rate_limit_shares", tuple(steps)
    )


# --- One process's alarm ---------------------------------------------------------

#: The gauge runs from no requests to one bucket's share, and the alarm sits
#: at this fraction of it. The level drawn past the alarm is illustrative.
GAUGE = (0.8, 8.3)
GAUGE_Y = 2.2
LEVEL = 0.83


def _at(fraction: float) -> float:
    return GAUGE[0] + fraction * (GAUGE[1] - GAUGE[0])


def alarm(found: Figures | None = None) -> Scene:
    """One bucket's requests against its share, the process's page and a request's wait."""
    percent = (found or figures()).alarm_percent
    alarm_x, level_x = _at(percent / 100), _at(LEVEL)
    steps: list[Stroke | Label] = [
        stroke("gauge", line([(GAUGE[0], GAUGE_Y), (GAUGE[1], GAUGE_Y)], per_unit=8), frames=5),
        stroke(
            "zero",
            line([(GAUGE[0], GAUGE_Y - 0.15), (GAUGE[0], GAUGE_Y + 0.15)], per_unit=10),
            frames=2,
        ),
        Label("none", GAUGE[0], GAUGE_Y - 0.47, names="zero", ha="center", size=12),
        stroke(
            "share",
            line([(GAUGE[1], GAUGE_Y - 0.3), (GAUGE[1], GAUGE_Y + 0.3)], per_unit=10),
            width=2.6,
            frames=2,
        ),
        Label("the bucket's share", GAUGE[1], GAUGE_Y - 0.64, names="share", ha="center", size=12),
        stroke(
            "level",
            line([(GAUGE[0], GAUGE_Y), (level_x, GAUGE_Y)], per_unit=8),
            color=ACCENT,
            width=9,
            frames=8,
        ),
        Label(
            "its requests on the bucket in a minute",
            GAUGE[0],
            GAUGE_Y + 0.52,
            names="level",
            color=ACCENT,
            size=12,
        ),
        stroke(
            "alarm",
            line([(alarm_x, GAUGE_Y - 0.55), (alarm_x, GAUGE_Y + 0.75)], per_unit=10),
            color=LOST,
            dashed=True,
            frames=3,
        ),
        Label(
            f"{percent}% of the bucket's share:\nthe process pages",
            alarm_x,
            GAUGE_Y + 1.3,
            names="alarm",
            color=LOST,
            ha="center",
            size=12,
        ),
        Label(
            "a request waits for its token inside\nits call's deadline, and one whose\n"
            "token comes too late is never sent",
            9.6,
            0.75,
            names="share",
            ha="right",
            size=12,
        ),
    ]
    return Scene("When a process pages, and when a request waits", "rate_limit_alarm", tuple(steps))


def scenes(found: Figures | None = None) -> tuple[Scene, ...]:
    """The three scenes, in the order the doc places them."""
    f = found or figures()
    return (sharing(f), buckets(f), alarm(f))


def gif_name(scene: Scene) -> str:
    """The file the doc embeds, such as ``rate-limit-shares.gif``."""
    return scene.slug.replace("_", "-") + ".gif"


def main() -> None:
    """Redraw every GIF, paced, on the colour-blind safe inks."""
    for scene in scenes():
        path = write_gif(scene, paced_timeline(scene), FIGURES_DIR / gif_name(scene), INKS)
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
