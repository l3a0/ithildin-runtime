"""A made-up model that is read as text and never run. See tests/test_decision_path_pin.py."""

from decimal import Decimal

from ithildinruntime.core import Basket, Forecast, ForecastSet


class Held:
    """One unit of one instrument, always."""

    def __init__(self, strategy):
        self._strategy = strategy.name
        self._legs = {strategy.instruments[0]: Decimal(1)}

    def forecast(self, snapshot):
        held = Forecast(self._strategy, Basket(self._legs), 1, 1, Decimal(1))
        return ForecastSet(forecasts=(held,), signals=())
