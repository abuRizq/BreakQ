# BreakQ → Strict Python Clean Architecture — Refactor Contract

**This file is the single source of truth for the in-place Clean Architecture
re-layering of the `breakq/` package. All subagents MUST follow it exactly.**

## Mandate & non-negotiables

- **In-place re-layering only.** Reorganize the existing `breakq/` package into
  named Clean Architecture layers and enforce the dependency rule. This is a
  *structural* refactor: **behavior must be byte-for-byte preserved.**
- **DO NOT add a web/DB/auth stack.** No FastAPI, no SQLAlchemy/Postgres, no
  JWT, no Mediator/CQRS scaffolding. The deps stay `numpy/pandas/requests/PyYAML/rich`.
- **Green gate:** `python -m pytest` must report **242 passed** after every
  agent's step. The baseline is 242 passed in ~41s. If your step drops below
  242 or errors, you are not done.
- **No-lookahead invariant is sacred.** `test_signals.py::test_no_lookahead_for_all_strategies`,
  `test_governor.py`, and `test_fundamentals.py` carry scramble/future-leak
  assertions. Never weaken or skip them.
- Match surrounding style. There is no linter/formatter configured.

## The dependency rule (inner ← outer; arrows point INWARD)

```
interface ─→ application ─→ domain ←─ shared
      └────→ infrastructure ─┘
```

- **shared** (innermost): imports stdlib + dataclasses ONLY.
- **domain**: imports `shared` + `pandas`/`numpy`/stdlib ONLY. **Forbidden in
  domain:** `requests`, `sqlite3`, `yaml`, `rich`, `argparse`, `os`-level file IO,
  and any `breakq.infrastructure`/`breakq.application`/`breakq.interface` import.
- **application**: imports `domain` + `shared` (+ pandas/numpy). MUST NOT import
  `infrastructure` or `interface`. (rich/file-IO inside analysis report modules is
  a tolerated presentation detail — see "Pragmatic boundaries".)
- **infrastructure**: imports `domain` + `shared`; implements the ports. May use
  requests/sqlite3/yaml/rich/file IO.
- **interface**: the composition root. May import every layer; wires concrete
  infrastructure adapters into application use-cases.

pandas/numpy are treated as **domain primitives** (the entire signal math is
vectorized pandas) — they are allowed in domain. The forbidden domain imports are
the IO/framework libs listed above.

## Target package layout (FINAL state)

```
breakq/
  __init__.py                  # __version__ (unchanged)
  __main__.py                  # -> from .interface.cli import main
  shared/
    __init__.py
    config.py                  # ALL @dataclass config + _apply()  (NO yaml import)
    timeframes.py              # bars_per_year, tf_seconds
  domain/
    __init__.py
    models.py                  # Signal, Position, Trade, ExitFill, dir_sign, LONG, SHORT
    identity.py                # generate_signal_id()  (moved out of ledger.snapshot)
    ports.py                   # Protocols/ABCs: DataProvider, DataError, SignalStorePort,
                               #   LedgerSink, Notifier, NewsProvider
    indicators/                # ta.py  (from breakq/indicators)
    signals/                   # base, breakout, features, scoring
    risk/                      # sizing, governor
    execution/                 # portfolio, simulator, tca   (pure simulation rules)
    telemetry/                 # schema.py, snapshot.py      (was breakq/ledger; PURE row builders)
  application/
    __init__.py
    backtest/                  # engine, metrics, analyzer, reports
    scanning/                  # scanner, paper              (was breakq/engine)
    qsim/                      # (unchanged internals)
    mofp/
    wfocv/
  infrastructure/
    __init__.py
    config_loader.py           # load_config(path)  (yaml IO; builds shared.config.EngineConfig)
    data/                      # base(re-exports), binance, yahoo, synthetic, cached
    store/                     # db.py  (SignalStore — implements SignalStorePort)
    ledger/                    # writer.py, reader.py  (file IO; implement LedgerSink)
    alerts/                    # notify.py  (console/jsonl/webhook sinks; implement Notifier)
    artifacts/                 # workspace, finalize, dashboard, summary
    fundamentals/              # WHOLE current fundamentals/ pkg: filter, sentiment, assets, events,
                               #   news providers, factory  (cohesive adapter behind FundamentalGate port)
  interface/
    __init__.py
    cli.py                     # commands + COMPOSITION ROOT (wires infra -> application)
```

## Module → layer mapping (current path → final path)

| Current | Final |
|---|---|
| `config.py` (dataclasses + `_apply`) | `shared/config.py` |
| `config.py::load_config` (yaml) | `infrastructure/config_loader.py` |
| `timeframes.py` | `shared/timeframes.py` |
| `models.py` | `domain/models.py` |
| `indicators/` | `domain/indicators/` |
| `signals/` | `domain/signals/` |
| `risk/` | `domain/risk/` |
| `execution/` | `domain/execution/` |
| `ledger/schema.py`, `ledger/snapshot.py` | `domain/telemetry/` |
| `ledger/snapshot.py::generate_signal_id` | `domain/identity.py` |
| `ledger/writer.py`, `ledger/reader.py` | `infrastructure/ledger/` |
| `data/base.py` (DataProvider, DataError) | `domain/ports.py` (re-exported by `infrastructure/data/base.py` for back-comp inside infra) |
| `data/binance|yahoo|synthetic|cached` | `infrastructure/data/` |
| `store/db.py` | `infrastructure/store/db.py` |
| `alerts/notify.py` | `infrastructure/alerts/notify.py` |
| `artifacts/` | `infrastructure/artifacts/` |
| `fundamentals/` (WHOLE package, cohesive) | `infrastructure/fundamentals/` |
| `backtest/` | `application/backtest/` |
| `engine/` (scanner, paper) | `application/scanning/` |
| `qsim/`, `mofp/`, `wfocv/` | `application/{qsim,mofp,wfocv}/` |
| `cli.py` | `interface/cli.py` |

## Dependency-rule violations to FIX (not just relocate)

1. **`signals/scoring.py` → `ledger.snapshot.generate_signal_id`** (domain→infra).
   Fix: move `generate_signal_id()` to `domain/identity.py`; `signals/scoring.py`
   and `domain/telemetry/snapshot.py` import it from there.
2. **config carries `import yaml`** (a shared-kernel module doing IO). Fix:
   `shared/config.py` keeps only the dataclasses + the pure `_apply()` merge;
   `load_config(path)` (the only IO) moves to `infrastructure/config_loader.py`.
3. **`application` (backtest/scanner) imports the concrete `FundamentalFilter`.**
   Fix: define a `FundamentalGate` Protocol in `domain/ports.py`; application
   type-hints the injected gate as `FundamentalGate` and stops importing the
   concrete filter. The concrete `FundamentalFilter` (whole subsystem) lives in
   `infrastructure/fundamentals/`; the composition root constructs + injects it
   (it already supports `news=`/`calendar=` injection and `.disabled()`).

## Ports (`domain/ports.py`)

Relocate the existing `DataProvider`/`DataError` here unchanged (keep `DataProvider`
as the duck-typed base class it already is — DO NOT convert to `typing.Protocol`,
to avoid any isinstance/subclass behavior change). For abstractions that have no
explicit base today, add `typing.Protocol` classes used **only as type hints**
(zero runtime impact), derived from actual call-site usage:

- `DataProvider`, `DataError` — relocated as-is.
- `Notifier` — `.notify(sig: Signal) -> None`.
- `SignalStorePort` — derive from `store/db.py::SignalStore` public methods used by
  `scanning/` (cooldown/dedup + paper state).
- `LedgerSink` — derive from `LedgerWriter`/`NullLedgerWriter` usage (e.g. `.write(row)`, `.close()`).
- `FundamentalGate` — `.evaluate(symbol, direction, ts) -> <decision>`, plus the
  `.calendar` and `.enabled` attributes used by callers (e.g. `cmd_news`). The
  return value is duck-typed (its concrete `FilterDecision` type stays in infra);
  do NOT import the concrete type into domain/application.

Concrete infra classes do not need to subclass these Protocols (structural typing);
just keep their method signatures compatible.

## Fundamentals note (DECIDED — do not split)

The `fundamentals/` subsystem (filter, sentiment, assets, events, news providers,
factory) stays **cohesive in `infrastructure/fundamentals/`**. Rationale: the gate
is intrinsically an external-data adapter (news APIs + calendar files); its pure
decision logic is inseparable in practice from its sources, and splitting it risks
the `test_fundamentals.py` future-leak assertion for zero dependency-direction gain.
Strictness is preserved by **direction**: `application` depends only on the
`FundamentalGate` Protocol (domain); the composition root injects the concrete
`FundamentalFilter`. `FilterDecision` and `NullNewsProvider` move to infra with the
package. `test_fundamentals.py` may keep importing the concrete filter (a test of an
infrastructure adapter) — just update its import path; keep it green.

## Pragmatic boundaries (deliberate, documented)

To preserve behavior and avoid high-risk churn for zero dependency-direction gain,
these cohesive modules stay intact in `application` even though they contain `rich`
rendering / file writes (presentation/IO details). The dependency DIRECTION stays
correct (only `interface` imports them downward): `backtest/reports.py`,
`qsim/report.py`, `mofp/report.py`, `wfocv/tearsheet.py`, and the `write_workspace`
helpers. Do NOT split these out.

## Execution strategy (keep green at every step)

Each agent OWNS relocating its layer's modules AND must update **every** import
site repo-wide (`breakq/**` + `tests/**`) so the tree stays importable, then run
`python -m pytest` to confirm **242 passed** before returning. Do comprehensive,
mechanical import rewrites (grep old path → replace with new). Do NOT leave
re-export shims in the final state (this is a clean relocation, not a compat layer)
— EXCEPT `infrastructure/data/base.py` may re-export `DataProvider`/`DataError`
from `domain.ports` for the sibling provider modules' convenience.

Phase order (one agent per phase; orchestrator runs pytest between phases):

1. **domain-agent** → `shared/` + `domain/` + `domain/ports.py`; fix violations #1, #2, and define the `FundamentalGate` port for #3. Phase-1 specifics that keep the tree green:
   - Do the FULL config split now (config is the most cross-cutting module): dataclasses + `_apply` → `shared/config.py` (no yaml); create `breakq/infrastructure/__init__.py` + `breakq/infrastructure/config_loader.py` holding `load_config` (yaml). Update every `from ..config import …` / `from .config import …` site (incl. `cli.py`, `tests/**`) to import dataclasses from `breakq.shared.config` and `load_config` from `breakq.infrastructure.config_loader`.
   - `domain/ports.py` gets `DataProvider`/`DataError` (relocated as-is). Turn the OLD `breakq/data/base.py` into a thin re-export (`from ..domain.ports import DataProvider, DataError`) so the still-in-place providers keep working until Phase 3.
   - Leave `breakq/ledger/writer.py`+`reader.py`, `breakq/data/<providers>`, `breakq/store/`, `breakq/alerts/`, `breakq/artifacts/`, `breakq/fundamentals/` physically where they are (Phase 3 moves them) — but you MUST move `ledger/schema.py`+`snapshot.py` to `domain/telemetry/` and update `ledger/writer.py`/`reader.py`/`__init__.py` imports accordingly.
   - `breakq/fundamentals/` stays put this phase; just confirm `application` will be able to depend on the `FundamentalGate` port (Phase 2 swaps the type hints).
2. **application-agent** → `application/` (backtest, scanning, qsim, mofp, wfocv); swap concrete `FundamentalFilter` type-hints to the `FundamentalGate` port so application no longer imports `breakq.fundamentals`.
3. **infrastructure-agent** → finish `infrastructure/` (data, store, ledger writer/reader, alerts, artifacts, fundamentals) implementing the ports; complete violation #3 wiring.
4. **orchestrator** → `interface/cli.py` composition root + `__main__.py` +
   `pyproject.toml [project.scripts]` + update `scripts/**` imports + final pytest.

## Out-of-tree consumers to update in Phase 4
- `pyproject.toml`: `breakq = "breakq.cli:main"` → `"breakq.interface.cli:main"`.
- `breakq/__main__.py`: `from .cli import main` → `from .interface.cli import main`.
- `scripts/**.py`: rewrite `from breakq.<old>` imports to new layer paths; import-check each.
- Check `.claude/skills/run-backtest-analyzer/driver.py` for `breakq` imports.
