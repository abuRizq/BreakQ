"""MarketAnalyst — the desk's professional thinking-out-loud composer.

Turns the structured decision records of a scan cycle (``ScanDiagnostics``),
the fired signals, the sizing arithmetic and the loss-guard state into a
first-person analyst journal: what the engine looked at, what it concluded,
why it rejected what it rejected, and — for every action — the actual
equations with the actual numbers.

Design rules:

* **Pure composition** — no IO, no logging, no clock: data in, text out.  The
  only state is a fingerprint of the last narrated assessment, kept so an
  unchanged market (the live loop re-polls the same closed bar many times)
  is acknowledged in one line instead of re-narrated verbatim every cycle.
* **Numbers over adjectives** — every claim carries the observed value and
  the threshold it was judged against; every derived quantity shows its
  arithmetic (score composition, stop/target construction, position sizing,
  loss-line buffers).  The journal must let an auditor recompute the bot's
  every decision from the text alone.
* **Triage, not transcription** — the closest calls get full gate-by-gate
  reasoning; the clearly-out candidates get one compact line each.  A
  professional journal is selective about depth, never about coverage.
"""
from __future__ import annotations

import math
from statistics import median

from .diagnostics import (
    BELOW_MIN_SCORE, COOLDOWN, DISABLED, QUALIFIED, REJECTED, VETOED,
    ScanDiagnostics, SetupDiagnosis, finite,
)

_GLYPHS_ASCII = {"✓": "+", "✗": "x", "×": "x", "Σ": "sum", "→": "->",
                 "≥": ">=", "≤": "<=", "−": "-", "·": "*"}


def _num(x, nd: int = 2) -> str:
    """Thousands-separated adaptive number: prices keep meaningful precision,
    NaN/None render as 'n/a' instead of poisoning a sentence."""
    if x is None or not finite(x):
        return "n/a"
    x = float(x)
    if x != 0 and abs(x) < 0.01:
        return f"{x:,.6g}"
    return f"{x:,.{nd}f}"


def _px(x) -> str:
    """Price-style formatting (6 significant digits, thousands-separated)."""
    if x is None or not finite(x):
        return "n/a"
    return f"{float(x):,.6g}"


def _pct(x, nd: int = 2) -> str:
    if x is None or not finite(x):
        return "n/a"
    return f"{float(x) * 100:.{nd}f}%"


class MarketAnalyst:
    """Composes the live journal.  One instance per trading session."""

    def __init__(self, *, max_detailed: int = 2, ascii_only: bool = False):
        self.max_detailed = int(max_detailed)
        self.ascii_only = ascii_only
        self._last_fingerprint: tuple | None = None
        self._last_full_cycle: int | None = None

    # ── shared plumbing ───────────────────────────────────────────────────────
    def _t(self, text: str) -> str:
        if not self.ascii_only:
            return text
        for glyph, ascii_ in _GLYPHS_ASCII.items():
            text = text.replace(glyph, ascii_)
        return text

    # ── market posture (the "what's on my mind" opener) ──────────────────────
    @staticmethod
    def _posture(diag: ScanDiagnostics) -> str:
        snaps = {s: v for s, v in diag.snapshots.items() if v}
        if not snaps:
            return "market posture: no feature snapshots available this cycle."
        above = [s for s, v in snaps.items()
                 if finite(v.get("close")) and finite(v.get("ema_trend"))
                 and v["close"] > v["ema_trend"]]
        with_trend = [s for s, v in snaps.items()
                      if finite(v.get("close")) and finite(v.get("ema_trend"))]
        adxs = [v["adx"] for v in snaps.values() if finite(v.get("adx"))]
        vols = {s: v["vol_z"] for s, v in snaps.items() if finite(v.get("vol_z"))}
        parts = []
        if with_trend:
            n_above = len(above)
            n = len(with_trend)
            tilt = ("bullish tilt" if n_above > n / 2 else
                    "bearish tilt" if n_above < n / 2 else "no directional tilt")
            parts.append(f"{n_above}/{n} symbols above their EMA-200 ({tilt})")
        if adxs:
            m = median(adxs)
            regime = ("a trending tape" if m >= 25 else
                      "a transitional tape — trend energy building but unconfirmed"
                      if m >= 18 else "a quiet, range-bound tape")
            parts.append(f"median ADX {m:.1f}: {regime}")
        if vols:
            top_sym = max(vols, key=vols.get)
            top = vols[top_sym]
            parts.append(
                f"volume impulse peaked at z={top:.2f} ({top_sym})"
                if top >= 1.0 else
                f"volume is quiet across the board (best z={top:.2f}, {top_sym})")
        return "market posture: " + "; ".join(parts) + "."

    # ── per-setup rendering helpers ───────────────────────────────────────────
    @staticmethod
    def _detailed_case(rank: int, d: SetupDiagnosis) -> list[str]:
        """Full gate-by-gate reasoning for a near-miss."""
        fails = d.failed
        head = (f"  {rank}) {d.symbol} {d.direction} ({d.strategy}) — "
                f"{d.gates_passed}/{d.gates_total} gates green; rejected by "
                f"{len(fails)} gate{'s' if len(fails) != 1 else ''}:")
        lines = [head]
        for c in fails:
            lines.append(f"       ✗ {c.label}: {c.detail}")
        oks = [c for c in d.checks if c.passed]
        if oks:
            lines.append("       ✓ " + " | ".join(
                f"{c.label}: {c.detail}" for c in oks))
        return lines

    @staticmethod
    def _compact_line(sym: str, diags: list[SetupDiagnosis]) -> str:
        """One line summarizing every evaluated setup on a symbol."""
        multi_strat = len({d.strategy for d in diags}) > 1
        bits = []
        for d in sorted(diags, key=lambda x: (x.strategy, x.direction)):
            tag = (f"{d.strategy} {d.direction}" if multi_strat else d.direction)
            if d.outcome == DISABLED:
                bits.append(f"{tag} disabled by config")
            elif d.outcome == COOLDOWN:
                bits.append(f"{tag} in post-signal cooldown")
            elif d.outcome == VETOED:
                bits.append(f"{tag} vetoed ({d.veto_reason})")
            elif d.outcome == BELOW_MIN_SCORE:
                bits.append(f"{tag} scored {d.score:.0f} < "
                            f"{d.min_score:.0f} floor")
            elif d.outcome == REJECTED:
                names = [c.label for c in d.failed]
                shown = (", ".join(names[:3]) + (", …" if len(names) > 3 else "")
                         if names else "?")
                bits.append(f"{tag} lacks {shown}" if names
                            else f"{tag} rejected (no gate diagnostics)")
        return f"     {sym}: " + "; ".join(bits) if bits else f"     {sym}: —"

    # ── the per-cycle scan brief (the flagship entry) ─────────────────────────
    def scan_brief(self, cycle: int, diag: ScanDiagnostics, signals: list, *,
                   weights: dict, risk_cfg) -> str:
        """The cycle's full written assessment; collapses to a one-line
        acknowledgement when the evaluated bar AND every verdict are unchanged
        from the last narrated cycle."""
        fp = diag.fingerprint()
        if fp == self._last_fingerprint and not signals:
            ref = (f" (last full assessment: cycle {self._last_full_cycle})"
                   if self._last_full_cycle is not None else "")
            return self._t(
                f"cycle {cycle} | bar {diag.bar_ts} already assessed{ref}: "
                "verdict unchanged — no qualifying setups; standing by for the "
                "next closed bar.")
        self._last_fingerprint = fp
        self._last_full_cycle = cycle

        n_uni = len(diag.universe)
        n_eval = len(diag.evaluated_symbols)
        lines = [f"cycle {cycle} analysis | bar close {diag.bar_ts} "
                 f"({diag.timeframe}) | {n_eval}/{n_uni} symbols evaluated"]
        lines.append(self._posture(diag))

        qualified = diag.by_outcome(QUALIFIED)
        vetoed = diag.by_outcome(VETOED)
        weak = diag.by_outcome(BELOW_MIN_SCORE)
        cooled = diag.by_outcome(COOLDOWN)

        if signals:
            lines.append(f"verdict: {len(signals)} QUALIFYING "
                         f"SETUP{'S' if len(signals) != 1 else ''}.")
            for sig in sorted(signals, key=lambda s: -s.score):
                lines.extend(self._signal_case_lines(sig, weights, risk_cfg))
        else:
            counts = []
            if vetoed:
                counts.append(f"{len(vetoed)} vetoed by fundamentals")
            if weak:
                counts.append(f"{len(weak)} below the score floor")
            if cooled:
                counts.append(f"{len(cooled)} suppressed by cooldown")
            extra = f" ({'; '.join(counts)})" if counts else ""
            lines.append("verdict: NO QUALIFYING SETUPS — every candidate "
                         f"failed at least one gate{extra}. My reasoning, "
                         "closest calls first:")

        # Post-gate casualties deserve their own explanation — the setup was
        # real; a *different* discipline said no.
        for d in vetoed:
            lines.append(f"  {d.symbol} {d.direction} ({d.strategy}) fired but "
                         f"was VETOED by the fundamental gate: {d.veto_reason}.")
        for d in weak:
            lines.append(
                f"  {d.symbol} {d.direction} ({d.strategy}) fired but scored "
                f"{d.score:.1f} against a {d.min_score:.0f} floor — the setup "
                "is technically valid yet below the quality bar I am paid to "
                "hold; passing.")
        for d in cooled:
            lines.append(f"  {d.symbol} {d.direction} ({d.strategy}) fired but "
                         "an equivalent signal is inside its cooldown window — "
                         "chasing the same move twice adds risk, not edge.")

        # Near-misses: full reasoning for the closest, compact for the rest.
        misses = diag.near_misses()
        detailed = misses[: self.max_detailed]
        for rank, d in enumerate(detailed, start=1):
            lines.extend(self._detailed_case(rank, d))
        rest = misses[self.max_detailed:]
        others = rest + [d for d in diag.diagnoses
                         if d.outcome in (DISABLED,) and d not in rest]
        if others:
            by_sym: dict[str, list] = {}
            for d in others:
                by_sym.setdefault(d.symbol, []).append(d)
            lines.append(f"  remaining {len(by_sym)} symbol"
                         f"{'s' if len(by_sym) != 1 else ''}, compact:")
            for sym in sorted(by_sym):
                lines.append(self._compact_line(sym, by_sym[sym]))

        for sym, reason in sorted(diag.skipped.items()):
            lines.append(f"  skipped {sym}: {reason}")

        if signals:
            lines.append("decision: acting on the qualified setup"
                         f"{'s' if len(signals) != 1 else ''} above — sizing "
                         "and pre-trade risk checks follow.")
        elif qualified:
            # signals list empty but diagnostics show qualified: defensive.
            lines.append("decision: qualified setups recorded; execution "
                         "handled downstream.")
        else:
            lines.append("decision: stand aside; no capital deployed this bar. "
                         "A forced trade against the gates is negative "
                         "expectancy — the correct position is none.")
        return self._t("\n".join(lines))

    # ── the case for a fired signal: score equation + level construction ─────
    def _signal_case_lines(self, sig, weights: dict, risk_cfg) -> list[str]:
        lines = [f"  SIGNAL {sig.symbol} {sig.direction} ({sig.strategy}) — "
                 f"composite score {sig.score:.1f}/100, grade {sig.grade}. "
                 "The case for the trade:"]
        # Score arithmetic, mirroring scoring.composite(): weighted mean of the
        # [0,1] components, weights renormalized over those present.
        num = den = 0.0
        terms = []
        for key, value in sig.components.items():
            w = (weights or {}).get(key)
            if w is None or w <= 0 or value is None or not finite(value):
                continue
            v = min(1.0, max(0.0, float(value)))
            num += w * v
            den += w
            terms.append(f"{key} {v:.2f}×{w:.2f}")
        if den > 0:
            lines.append(
                "    score = 100 × Σ(wᵢ·cᵢ)/Σwᵢ = 100 × "
                f"{num:.4f}/{den:.2f} = {100.0 * num / den:.1f}   "
                f"[{'; '.join(terms)}]")
            floor = float(getattr(risk_cfg, "min_score", 0.0) or 0.0)
            lines.append(f"    quality floor: min_score {floor:.0f} → cleared "
                         f"by +{sig.score - floor:.1f}.")
        # Level construction, mirroring risk.make_levels().
        r_unit = abs(sig.entry - sig.stop)
        sgn = "−" if sig.direction == "long" else "+"
        lines.append(
            f"    levels: entry {_px(sig.entry)} (last close); ATR(14) "
            f"{_px(sig.atr)}; initial risk R = {risk_cfg.stop_atr_mult:g}×ATR "
            f"= {_px(r_unit)}; stop = entry {sgn} R = {_px(sig.stop)}")
        if sig.targets:
            tgt = " / ".join(
                f"+{float(m):g}R {_px(t)}"
                for m, t in zip(risk_cfg.target_r_multiples, sig.targets))
            lines.append(f"    targets: {tgt}")
        return lines

    def signal_case(self, sig, *, weights: dict, risk_cfg) -> str:
        return self._t("\n".join(self._signal_case_lines(sig, weights, risk_cfg)))

    # ── position-sizing walkthrough (the equations, with the binding step) ────
    def sizing_walkthrough(self, sig, *, equity: float, risk_cfg,
                           scale: float = 1.0, plan_qty: float,
                           notional: float, leverage: float = 1.0,
                           available_margin: float | None = None) -> str:
        """Reproduce ``risk.position_size`` + the planner's margin cap step by
        step, so the final quantity on the order ticket is fully auditable.
        The *final* numbers come from the actual plan; the walkthrough marks
        which constraint bound."""
        per_unit = abs(float(sig.entry) - float(sig.stop))
        r = float(risk_cfg.risk_per_trade)
        budget = equity * r
        raw_qty = budget / per_unit if per_unit > 0 else 0.0
        cap_qty = (equity * float(risk_cfg.max_position_pct) / float(sig.entry)
                   if sig.entry > 0 else 0.0)
        chosen = min(raw_qty, cap_qty) * scale
        margin_qty = None
        if available_margin is not None and available_margin > 0 and sig.entry > 0:
            margin_qty = 0.98 * available_margin * leverage / float(sig.entry)

        lines = [f"  sizing {sig.symbol} {sig.direction} — the arithmetic:"]
        lines.append(
            f"    risk budget = equity {_num(equity)} × risk_per_trade "
            f"{_pct(r)} = {_num(budget)}")
        lines.append(
            f"    per-unit risk = |entry {_px(sig.entry)} − stop "
            f"{_px(sig.stop)}| = {_px(per_unit)}")
        lines.append(
            f"    risk-based qty = {_num(budget)} / {_px(per_unit)} = "
            f"{raw_qty:,.6g}")
        cap_mark = "  ← cap binds" if cap_qty < raw_qty else ""
        lines.append(
            f"    exposure cap = {_pct(risk_cfg.max_position_pct)} of equity "
            f"/ entry ⇒ qty ≤ {cap_qty:,.6g}{cap_mark}")
        if scale != 1.0:
            lines.append(
                f"    loss-guard throttle × {scale:.2f} ⇒ qty {chosen:,.6g} "
                "(the responsive floor de-risking is active)")
        if margin_qty is not None and margin_qty < chosen:
            lines.append(
                f"    free-margin ceiling = 0.98 × {_num(available_margin)} × "
                f"{leverage:g} / entry ⇒ qty ≤ {margin_qty:,.6g}  ← margin binds")
        risked = plan_qty * per_unit
        lines.append(
            f"    final qty (venue lot-rounded) = {plan_qty:,.6g} ⇒ notional "
            f"{_num(notional)} ({_pct(notional / equity if equity > 0 else None)} "
            f"of equity); true risk if stopped = {plan_qty:,.6g} × "
            f"{_px(per_unit)} = {_num(risked)} ({_pct(risked / equity if equity > 0 else None)})")
        return self._t("\n".join(lines))

    # ── loss-guard posture + trips ────────────────────────────────────────────
    @staticmethod
    def _guard_lines(guard, equity: float) -> list[str]:
        cfg = guard.cfg
        if not (guard.brake_on or guard.throttle_on):
            return ["  loss lines: no mechanical guard configured "
                    "(risk.daily_brake disabled)."]
        st = guard.state_dict()
        day_open = st.get("day_open_equity") or equity
        lines = []
        if cfg.daily_halt_loss > 0:
            day_pnl = (equity - day_open) / day_open if day_open > 0 else 0.0
            buffer_ = cfg.daily_halt_loss + day_pnl
            lines.append(
                f"  daily line: equity {_num(equity)} vs day-open "
                f"{_num(day_open)} → day PnL {_pct(day_pnl)}; halt trips at "
                f"−{_pct(cfg.daily_halt_loss)} ⇒ buffer {_pct(buffer_)}"
                + (" | HALTED for the day" if guard.halted_today else ""))
        if cfg.static_floor_loss > 0:
            from_init = (equity - guard.base) / guard.base if guard.base > 0 else 0.0
            headroom = cfg.static_floor_loss + from_init
            lines.append(
                f"  static floor: {_pct(from_init)} from the initial "
                f"{_num(guard.base)}; permanent stop at "
                f"−{_pct(cfg.static_floor_loss)} ⇒ headroom {_pct(headroom)}"
                + (" | PERMANENTLY STOPPED" if guard.stopped else ""))
        scale = guard.risk_scale(equity)
        if guard.throttle_on or getattr(guard, "scaling_on", False):
            if scale > 1.001:
                band = f"(cushion scaling: dollar risk at {scale:.2f}× the base dial)"
            elif getattr(guard, "scaling_on", False) and equity > guard.base > 0 \
                    and scale < 0.999:
                band = "(dollar-frozen: the account has outgrown the base dial)"
            elif scale >= 0.999:
                band = "(full size — above the de-risking band)"
            else:
                band = (f"(de-risking: loss is inside the "
                        f"{_pct(cfg.throttle_start_loss)}→"
                        f"{_pct(cfg.throttle_floor_loss)} ramp)")
            lines.append(f"  risk scale: size multiplier {scale:.2f} {band}")
        return lines

    def guard_posture(self, guard, equity: float) -> str:
        return self._t("\n".join(self._guard_lines(guard, equity)))

    def guard_trip(self, guard, equity: float, reason: str) -> str:
        cfg = guard.cfg
        st = guard.state_dict()
        if reason == "daily_brake_halt":
            day_open = st.get("day_open_equity") or equity
            loss = (day_open - equity) / day_open if day_open > 0 else 0.0
            body = (f"equity {_num(equity)} is {_pct(loss)} below today's "
                    f"opening {_num(day_open)} (halt line "
                    f"{_pct(cfg.daily_halt_loss)}). Flattening the whole book "
                    "now; new entries stay halted until the next UTC day.")
        elif reason == "static_floor_stop":
            loss = (guard.base - equity) / guard.base if guard.base > 0 else 0.0
            body = (f"equity {_num(equity)} is {_pct(loss)} below the initial "
                    f"balance {_num(guard.base)} (floor "
                    f"{_pct(cfg.static_floor_loss)}). Flattening and stopping "
                    "PERMANENTLY — this line protects the account's survival "
                    "and does not re-arm.")
        else:
            body = f"equity {_num(equity)} tripped {reason}; flattening."
        return self._t(
            f"LOSS GUARD TRIPPED — {reason}: {body} This is the mechanical "
            "loss protection acting exactly as validated in the backtest.")

    # ── pre-trade risk-gate verdicts ──────────────────────────────────────────
    def gate_block(self, symbol: str, reason: str, detail: str = "") -> str:
        tail = f" — {detail}" if detail else ""
        return self._t(
            f"  pre-trade risk gate BLOCKED {symbol}: {reason}{tail}. The "
            "setup was valid; the account-level guardrail takes precedence "
            "over any single trade.")

    # ── cycle wrap-up heartbeat ───────────────────────────────────────────────
    def heartbeat(self, cycle: int, *, equity: float, free: float,
                  n_open: int, max_open: int, gross: float,
                  guard, entries_halted: bool = False,
                  gross_cap: float = 0.0, next_close=None) -> str:
        lev = gross / equity if equity > 0 else 0.0
        cap_txt = f", cap {gross_cap:.2f}×" if gross_cap and gross_cap > 0 else ""
        nxt = (f" | next signal scan {next_close:%H:%M:%S} UTC (bar close + grace)"
               if next_close is not None else "")
        lines = [
            f"cycle {cycle} wrap | equity {_num(equity)} (free {_num(free)}) "
            f"| positions {n_open}/{max_open} | gross exposure {_num(gross)} "
            f"({lev:.2f}× of equity{cap_txt})"
            + (" | ENTRIES HALTED" if entries_halted else "") + nxt]
        lines.extend(self._guard_lines(guard, equity))
        return self._t("\n".join(lines))


__all__ = ["MarketAnalyst"]
