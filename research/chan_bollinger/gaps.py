"""The smallest average gap to the close that a sample would find. Rule 9."""

from __future__ import annotations

import numpy as np
from scipy.optimize import brentq
from scipy.stats import nct, t

from research.chan_bollinger.sample import LAST_MINUTES

LEVEL = 0.05
POWER = 0.80


def spread(changes: np.ndarray) -> np.ndarray:
    """The assumed standard deviation of each leg's move over the last 20 minutes."""
    return changes.std(axis=0, ddof=1) * np.sqrt(LAST_MINUTES)


def power(shift: float, count: int, level: float = LEVEL) -> float:
    """A two-sided t-test's power for a gap of `shift` standard deviations over `count` days."""
    bar = t.isf(level / 2, count - 1)
    away = shift * np.sqrt(count)
    return float(nct.sf(bar, count - 1, away) + nct.cdf(-bar, count - 1, away))


def smallest(count: int, level: float = LEVEL, wanted: float = POWER) -> float:
    """The smallest gap found with the power wanted, in standard deviations."""
    # At six standard errors the power is one, and scipy's own figure is still finite.
    most = 6 / np.sqrt(count)
    return float(brentq(lambda shift: power(shift, count, level) - wanted, 1e-6, most))
