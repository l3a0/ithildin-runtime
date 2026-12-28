"""What `research/chan_bollinger/later.py`'s command runs over before it runs over the window.

`Rehearsal` is a `World` of tests/support/held_out.py that holds the tracked strategy file and
a written test at the path the command names, and `run` is the command itself. Each caller
brings a lake whose prices are made up, or end by 2012-04-09. No price of the window is read.
"""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from research.chan_bollinger import later
from research.chan_bollinger.runs import Settings, model

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import STRATEGIES, BlobStore, Bucket, Halt, InstrumentId
from ithildinruntime.data.splits import SplitRecord
from ithildinruntime.runtime import held_out_load as step
from tests.support import held_out
from tests.support import made_lake as made
from tests.support import splits as recorded
from tests.support.spreads import bar, snapshot
from tests.test_data_source import Clock

GLD, USO = held_out.GLD, held_out.USO
STRATEGY_PATH = "src/ithildinruntime/strategies/chan_bollinger.toml"
BUCKET, PREFIX, BY = "a-made-up-bucket", "a-made-up-prefix", "made-up-person"

type Closes = Mapping[date, Decimal]


class Rehearsal(held_out.World):
    """The command's checkout, GitHub, lake and store, with one window over the whole span."""

    def __init__(
        self,
        root: Path,
        lake: Path,
        first: date,
        last: date,
        sha: dict[str, str],
        **given: Any,
    ) -> None:
        root.mkdir(parents=True, exist_ok=True)
        super().__init__(root, lake, FolderStore(root / "bucket"))
        self.span = (first, last, later.TEST)
        self.given = given
        self.write(STRATEGY_PATH, (STRATEGIES / "chan_bollinger.toml").read_text())
        self.write(later.TEST, "# The written test, as a rehearsal holds it\n")
        self.listing(held_out.window(first=first, last=last, sha=sha))

    def work(self, name: str = "work") -> Path:
        return self.root / name

    def run(
        self,
        *argv: str,
        work: str = "work",
        lake: Bucket | None = None,
        store: BlobStore | None = None,
        **changes: Any,
    ) -> tuple[int, str, str]:
        """The command, which gives its exit code and what it printed on each stream."""
        out, err = io.StringIO(), io.StringIO()
        code = later.main(
            [
                *("--bucket", BUCKET, "--prefix", PREFIX),
                *("--work", str(self.work(work)), "--by", BY, *argv),
            ],
            **{
                "span": self.span,
                "store": store or self.store,
                "lake": lake or self.bucket,
                "out": out,
                "err": err,
                "github": self.github,
                "checkout": self.checkout,
                "wall": Clock(datetime(2026, 12, 28, 12, 0, tzinfo=UTC)),
                **self.given,
                **changes,
            },
        )
        return code, out.getvalue(), err.getvalue()

    def again(self, saved: Path, store: BlobStore | None = None) -> tuple[int, str, str]:
        """The command's second form, over a saved file, with no lake in reach."""
        out, err = io.StringIO(), io.StringIO()
        code = later.main(
            ["--bucket", BUCKET, "--saved", str(saved)],
            store=store or self.store,
            out=out,
            err=err,
            splits=self.given.get("splits"),
            checkout=self.checkout,
        )
        return code, out.getvalue(), err.getvalue()

    def saved(self, number: int = 1, work: str = "work") -> Path:
        return self.work(work) / Path(step.load_key(number)).name


def figures_of(printed: str) -> dict[str, Any]:
    """The figures the command printed, which start at the one line that opens an object."""
    return json.JSONDecoder().raw_decode(printed[printed.index("\n{\n") + 1 :])[0]


def lake_of(root: Path, walks: Mapping[str, Closes], as_of: date) -> tuple[Path, dict[str, str]]:
    """A lake of these closes, and the SHA-256 of each leg's file."""
    series = [made.Made(t, made.ONE.format(t), as_of, closes) for t, closes in walks.items()]
    sha = {t: hashlib.sha256(made._csv(t, c)).hexdigest() for t, c in walks.items()}
    return made.build(root, series), sha


def undecided(gold: Closes, oil: Closes, start: int, sessions: int = 23) -> dict[date, Decimal]:
    """USO's closes, bent from the `start`-th session so that the model cannot tell its unit.

    The model reads back to the newest z-score that ends a long or opens one. So each bent
    close puts its session's z-score between the two, and after 22 of them, all a decision of
    60 bars can read, neither side of the long is settled. The closes after the stretch keep
    their own changes.
    """
    days, alpha, bent = list(gold), model(Settings()), dict(oil)

    def score(day: date, close: Decimal) -> Decimal:
        n = days.index(day)
        read = days[max(0, n - 59) : n + 1]
        prices = {**bent, day: close}
        fits = alpha._fits(  # noqa: SLF001
            snapshot([bar(GLD, d, gold[d]) for d in read], [bar(USO, d, prices[d]) for d in read])
        )
        return fits.band(len(read) - 1).score

    for k, day in enumerate(days[start : start + sessions]):
        wanted = Decimal("-0.3") if k % 2 else Decimal("-0.7")
        before = bent[days[start + k - 1]]
        low, high = before * Decimal("0.8"), before * Decimal("1.2")
        for _ in range(16):
            middle = (low + high) / 2
            low, high = (middle, high) if score(day, middle) < wanted else (low, middle)
        bent[day] = low.quantize(Decimal("0.01"))
    scale = bent[days[start + sessions - 1]] / oil[days[start + sessions - 1]]
    for day in days[start + sessions :]:
        bent[day] = (oil[day] * scale).quantize(Decimal("0.01"))
    return bent


def shocked(closes: Closes, day: date, times: str) -> dict[date, Decimal]:
    """The closes with every one from `day` on moved by one factor."""
    cent = Decimal("0.01")
    return {d: (c * Decimal(times)).quantize(cent) if d >= day else c for d, c in closes.items()}


def units(gold: Closes, oil: Closes, first: int = 59) -> str:
    """The unit the model holds at each decision: `+`, `-`, `.` for flat, `x` for no answer."""
    days, alpha, out = list(gold), model(Settings()), ""
    for n in range(first, len(days)):
        read: Sequence[date] = days[n - 59 : n + 1]
        held = snapshot(
            [bar(InstrumentId("GLD"), d, gold[d]) for d in read],
            [bar(InstrumentId("USO"), d, oil[d]) for d in read],
        )
        try:
            out += {0: ".", 1: "+", -1: "-"}[alpha.forecast(held).forecasts[0].direction]
        except Halt:
            out += "x"
    return out


# The made-up window every pull request runs. Its decisions meet, in order, a day past the loss
# stop, a split while a position is held and three sessions the model cannot answer, and the
# last position is closed before the span ends.
SHORT = made.days(date(2010, 3, 1), date(2010, 8, 31))[:121]
SHOCK, SPLIT, BENT = SHORT[62], SHORT[94], 70
AS_OF = date(2010, 12, 1)


def short_closes() -> dict[str, Closes]:
    gold, oil = made.walk(SHORT, 28, 110.0, 0.01), made.walk(SHORT, 1028, 288.0, 0.02)
    return {"GLD": gold, "USO": undecided(gold, shocked(oil, SHOCK, "1.4"), BENT)}


def short_record() -> SplitRecord:
    """A split of one new share for eight old, which the made-up file is adjusted for."""
    rows = (recorded.covered("GLD"), recorded.covered("USO"), recorded.split("USO", SPLIT, 1, 8))
    return SplitRecord(rows, recorded.SHA)


def short(root: Path, closes: Mapping[str, Closes] | None = None) -> Rehearsal:
    lake, sha = lake_of(root / "lake", closes or short_closes(), AS_OF)
    return Rehearsal(root, lake, SHORT[0], SHORT[-1], sha, kinds=made.KINDS, splits=short_record())
