"""The validation execution kernel.

Owns every backtest the validation stack runs: an enrich-once feature cache
(indicators computed once per symbol at full length, windowed evaluations get
row-slice copies), a memoized evaluation dispatcher (identical requests across
suites execute once), a Windows-safe deterministic parallel map, seeded data
transforms (permutation / noise / drops / outage) applied worker-side, and the
purged+embargoed window builders.
"""
