"""Entry 1 of `docs/research-log.md`: what a first sample of `chan_bollinger` could show, for #916.

- `runs` trades the strategy over the in-sample closes, and trades each variant of rule 4.
- `luck` holds the null and the simulation that supplies an edge, rules 2 and 3.
- `sample` works out bars, power, limits, falls and streaks from them, rules 1, 3, 5 and 6.
- `link` tests GLD against USO and fits the half-life, rule 7.
- `reading` works out the break reading and its range, rule 8.
- `gaps` works out the two gaps to the close, rule 9.
- `discovery` compares the controls on false discoveries, rule 10.
- `report` puts every figure together and prints the log's tables.

`python -m research.chan_bollinger` works every figure out again and writes `figures.json`.
"""
