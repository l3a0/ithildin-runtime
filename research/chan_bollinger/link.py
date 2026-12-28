"""The test of the link between GLD and USO, and the half-life of the gap. Rule 7."""

from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np
from statsmodels.tsa.stattools import coint

LEVEL = 0.05
LAGS = 1


class Link(NamedTuple):
    statistic: float
    p_value: float
    critical: float
    sessions: int

    @property
    def shown(self) -> bool:
        return self.statistic < self.critical


def engle_granger(dependent: np.ndarray, independent: np.ndarray) -> Link:
    """Engle and Granger's test that the two share no stable long-run link."""
    found = coint(dependent, independent, trend="c", maxlag=LAGS, autolag=None)
    # The critical values come at 1, 5 and 10 percent, in that order.
    return Link(float(found[0]), float(found[1]), float(found[2][1]), len(dependent))


def fitted(y: np.ndarray, x: np.ndarray) -> tuple[float, float]:
    """The least-squares slope and constant of y on x."""
    moved = x - x.mean()
    slope = float((moved * y).sum() / (moved * moved).sum())
    return slope, float(y.mean() - slope * x.mean())


def gap(dependent: np.ndarray, independent: np.ndarray) -> np.ndarray:
    slope, constant = fitted(dependent, independent)
    return dependent - slope * independent - constant


def half_life(level: np.ndarray) -> float | None:
    """−ln 2 over the slope of each day's change on the level before it, or `None` at or above 0."""
    slope, _ = fitted(np.diff(level), level[:-1])
    return -math.log(2) / slope if slope < 0 else None
