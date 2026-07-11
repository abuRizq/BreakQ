"""YAML configuration loader — the IO boundary for engine configuration.

The typed dataclasses + the pure deep-merge live in ``breakq.shared.config``;
this module is the only place that reads a YAML file off disk and merges it
over the defaults.
"""
from __future__ import annotations

import logging

import yaml

from breakq.shared.config import EngineConfig, _apply

log = logging.getLogger(__name__)

# Config sections retired with the old validation protocols (2026-07-10).
_RETIRED_SECTIONS = ("qsim", "mofp", "wfocv", "robustness")


def load_config(path: str | None = None) -> EngineConfig:
    cfg = EngineConfig()
    if not path:
        return cfg
    with open(path, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"config file {path} must contain a YAML mapping")

    retired = [key for key in _RETIRED_SECTIONS if key in data]
    if retired:
        log.warning(
            "config: %s carries retired section(s) %s — the legacy protocols "
            "were replaced by the Validation Stack v2; migrate to a "
            "`validation:` block (see `breakq validate --help`). The retired "
            "sections are ignored.", path, ", ".join(sorted(retired)))
        for key in retired:
            data.pop(key, None)

    strategies = data.pop("strategies", None)
    if isinstance(strategies, dict):
        for name, params in strategies.items():
            merged = dict(cfg.strategies.get(name, {"enabled": True}))
            merged.update(params or {})
            cfg.strategies[name] = merged
    weights = data.pop("score_weights", None)
    if isinstance(weights, dict):
        cfg.score_weights.update(weights)

    _apply(cfg, data, "config")
    return cfg
