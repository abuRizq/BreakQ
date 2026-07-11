"""Self-contained HTML tearsheet (inline SVG, no JS, no external assets).

Every distribution shown is the REAL sample from the run's machine data —
CPCV path Sharpes, permutation null returns, random-entry null expectancies,
parameter response curves — never a shape reconstructed from percentiles
(the old stack's tearsheet faked its histograms from five quantiles).
"""
from __future__ import annotations

import html
import math

from .model import ValidationReport

_VERDICT_COLOR = {
    "CERTIFIED": "#1a7f37", "APPROVED": "#2da44e", "PROVISIONAL": "#bf8700",
    "REJECTED": "#cf222e", "VETOED": "#a40e26", "INCONCLUSIVE": "#57606a",
}
_GATE_COLOR = {"PASS": "#2da44e", "WARN": "#bf8700", "FAIL": "#cf222e",
               "SKIP": "#8c959f"}
_ACCENT = "#0969da"
_MUTED = "#57606a"


def _fmt(x, nd=3):
    if x is None:
        return "—"
    try:
        xf = float(x)
    except (TypeError, ValueError):
        return html.escape(str(x))
    if not math.isfinite(xf):
        return "—"
    return f"{xf:.{nd}f}"


def _hist_svg(values, *, observed=None, width=420, height=150, bins=25,
              color=_ACCENT, obs_color="#cf222e", title="") -> str:
    vals = [float(v) for v in values
            if v is not None and math.isfinite(float(v))]
    if len(vals) < 3:
        return f"<p class='muted'>insufficient data for {html.escape(title)}</p>"
    lo, hi = min(vals), max(vals)
    if observed is not None and math.isfinite(observed):
        lo, hi = min(lo, observed), max(hi, observed)
    span = (hi - lo) or 1.0
    lo -= span * 0.05
    hi += span * 0.05
    span = hi - lo
    counts = [0] * bins
    for v in vals:
        counts[min(int((v - lo) / span * bins), bins - 1)] += 1
    peak = max(counts) or 1
    pad, base = 6, height - 18
    bw = (width - 2 * pad) / bins
    bars = []
    for i, c in enumerate(counts):
        h = (base - pad) * c / peak
        bars.append(f"<rect x='{pad + i * bw:.1f}' y='{base - h:.1f}' "
                    f"width='{max(bw - 1, 1):.1f}' height='{h:.1f}' "
                    f"fill='{color}' opacity='0.75'/>")
    marker = ""
    if observed is not None and math.isfinite(observed):
        x = pad + (observed - lo) / span * (width - 2 * pad)
        marker = (f"<line x1='{x:.1f}' y1='{pad}' x2='{x:.1f}' y2='{base}' "
                  f"stroke='{obs_color}' stroke-width='2'/>"
                  f"<text x='{min(x + 4, width - 70):.1f}' y='{pad + 10}' "
                  f"font-size='10' fill='{obs_color}'>observed</text>")
    axis = (f"<text x='{pad}' y='{height - 4}' font-size='10' "
            f"fill='{_MUTED}'>{lo:.3g}</text>"
            f"<text x='{width - pad}' y='{height - 4}' font-size='10' "
            f"fill='{_MUTED}' text-anchor='end'>{hi:.3g}</text>")
    return (f"<svg viewBox='0 0 {width} {height}' width='{width}' "
            f"height='{height}' role='img'>{''.join(bars)}{marker}{axis}</svg>")


def _curve_svg(points, *, width=420, height=140, color=_ACCENT,
               baseline=None) -> str:
    pts = [(float(x), float(y)) for x, y in points
           if y is not None and math.isfinite(float(y))]
    if len(pts) < 2:
        return "<p class='muted'>insufficient points</p>"
    pts.sort()
    xs, ys = zip(*pts)
    x0, x1 = min(xs), max(xs)
    all_y = list(ys) + ([baseline] if baseline is not None
                        and math.isfinite(baseline) else [])
    y0, y1 = min(all_y), max(all_y)
    xs_span = (x1 - x0) or 1.0
    ys_span = (y1 - y0) or 1.0
    pad, base = 8, height - 16
    def sx(x):
        return pad + (x - x0) / xs_span * (width - 2 * pad)
    def sy(y):
        return base - (y - y0) / ys_span * (base - pad)
    line = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in pts)
    dots = "".join(f"<circle cx='{sx(x):.1f}' cy='{sy(y):.1f}' r='2.5' "
                   f"fill='{color}'/>" for x, y in pts)
    ref = ""
    if baseline is not None and math.isfinite(baseline):
        ref = (f"<line x1='{pad}' y1='{sy(baseline):.1f}' x2='{width - pad}' "
               f"y2='{sy(baseline):.1f}' stroke='{_MUTED}' stroke-width='1' "
               f"stroke-dasharray='4 3'/>")
    axis = (f"<text x='{pad}' y='{height - 2}' font-size='10' "
            f"fill='{_MUTED}'>{x0:.4g}</text>"
            f"<text x='{width - pad}' y='{height - 2}' font-size='10' "
            f"fill='{_MUTED}' text-anchor='end'>{x1:.4g}</text>")
    return (f"<svg viewBox='0 0 {width} {height}' width='{width}' "
            f"height='{height}' role='img'>{ref}"
            f"<polyline points='{line}' fill='none' stroke='{color}' "
            f"stroke-width='2'/>{dots}{axis}</svg>")


def _suite_details(report: ValidationReport, name: str) -> dict:
    for s in report.suites:
        if s.suite == name:
            return s.details or {}
    return {}


def _suite_metrics(report: ValidationReport, name: str) -> dict:
    for s in report.suites:
        if s.suite == name:
            return s.metrics or {}
    return {}


def build_tearsheet_html(report: ValidationReport) -> str:
    v_color = _VERDICT_COLOR.get(report.final_verdict, _MUTED)
    parts: list[str] = []
    parts.append(f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Validation Tearsheet — {html.escape(report.final_verdict)}</title>
<style>
 body {{ font-family: -apple-system, "Segoe UI", Roboto, sans-serif; margin: 24px;
        color: #1f2328; max-width: 960px; }}
 h1, h2, h3 {{ font-weight: 600; }}
 .badge {{ display: inline-block; padding: 6px 14px; border-radius: 6px;
          color: #fff; background: {v_color}; font-size: 20px; }}
 .muted {{ color: {_MUTED}; }}
 table {{ border-collapse: collapse; margin: 12px 0; }}
 th, td {{ border: 1px solid #d0d7de; padding: 5px 10px; font-size: 13px;
          text-align: left; }}
 th {{ background: #f6f8fa; }}
 .chartgrid {{ display: flex; flex-wrap: wrap; gap: 24px; }}
 .chart {{ flex: 0 0 auto; }}
 .verdict {{ font-weight: 600; }}
</style></head><body>""")

    ctx = report.context
    parts.append(f"<h1>Validation Tearsheet</h1>"
                 f"<p><span class='badge'>{html.escape(report.final_verdict)}"
                 f"</span> &nbsp; composite score <b>{report.score:.1f}</b>/100 "
                 f"— level <code>{html.escape(report.level)}</code>, "
                 f"mode <code>{html.escape(report.mode)}</code></p>")
    parts.append(f"<p class='muted'>{html.escape(', '.join(ctx.get('symbols', [])))} "
                 f"@ {html.escape(str(ctx.get('timeframe', '')))} · "
                 f"strategies: {html.escape(', '.join(ctx.get('strategies', [])))} · "
                 f"{html.escape(str(report.created))} · "
                 f"{report.budget.get('backtests_run', 0)} backtests "
                 f"(n_jobs {report.budget.get('n_jobs', 1)}, "
                 f"{report.elapsed_s:.0f}s) · DSR n_trials "
                 f"{report.n_trials.get('effective')}</p>")
    for cap in report.final.caps_applied:
        parts.append(f"<p><b>Cap:</b> {html.escape(cap)}</p>")
    if report.kill_switches():
        parts.append(f"<p style='color:{_GATE_COLOR['FAIL']}'><b>KILL-SWITCHES:"
                     f"</b> {html.escape(', '.join(report.kill_switches()))}</p>")

    # Suite table
    parts.append("<h2>Suites</h2><table><tr><th>suite</th><th>verdict</th>"
                 "<th>score</th><th>headline</th></tr>")
    for s in report.suites:
        color = _GATE_COLOR.get(s.verdict, _MUTED)
        headline = s.reasons[0] if s.reasons else (
            "inconclusive" if s.inconclusive else "all gates pass")
        parts.append(f"<tr><td>{html.escape(s.suite)}</td>"
                     f"<td class='verdict' style='color:{color}'>"
                     f"{html.escape(s.verdict)}</td>"
                     f"<td>{s.score:.0f}</td>"
                     f"<td>{html.escape(headline)}</td></tr>")
    parts.append("</table>")

    # Gate table (non-PASS only, compact)
    flagged = report.failures() + report.warnings()
    if flagged:
        parts.append("<h2>Flagged gates</h2><table><tr><th>suite</th>"
                     "<th>gate</th><th>value</th><th>threshold</th>"
                     "<th>detail</th></tr>")
        for g in flagged:
            parts.append(f"<tr><td>{html.escape(g['suite'])}</td>"
                         f"<td>{html.escape(g['gate'])}</td>"
                         f"<td>{_fmt(g['value'])}</td>"
                         f"<td>{_fmt(g['threshold'])}</td>"
                         f"<td>{html.escape(g['message'])}</td></tr>")
        parts.append("</table>")

    # ── real distributions ───────────────────────────────────────────────────
    charts: list[str] = []
    over = _suite_details(report, "overfit")
    if over.get("path_sharpes"):
        charts.append("<div class='chart'><h3>CPCV path Sharpe distribution"
                      f"</h3>{_hist_svg(over['path_sharpes'], title='cpcv')}"
                      f"<p class='muted'>{len(over['path_sharpes'])} "
                      "recombined trajectories (annualized Sharpe)</p></div>")
    perm = over.get("permutation") or {}
    if perm.get("null_returns"):
        charts.append("<div class='chart'><h3>Permutation null (total return)"
                      f"</h3>{_hist_svg(perm['null_returns'], observed=perm.get('observed_return'), title='perm')}"
                      f"<p class='muted'>p = {_fmt(perm.get('p_value'), 4)} over "
                      f"{perm.get('n_effective')} permuted worlds</p></div>")
    nullre = over.get("random_entry") or {}
    if nullre.get("null_avg_rs"):
        charts.append("<div class='chart'><h3>Random-entry null (expectancy R)"
                      f"</h3>{_hist_svg(nullre['null_avg_rs'], observed=nullre.get('observed_avg_r'), title='null')}"
                      f"<p class='muted'>observed vs "
                      f"{nullre.get('n_effective')} count-matched random books"
                      "</p></div>")
    if charts:
        parts.append("<h2>Overfit evidence</h2><div class='chartgrid'>"
                     + "".join(charts) + "</div>")

    # Parameter response curves
    param = _suite_details(report, "parameter")
    curves = param.get("curves") or {}
    if curves:
        base_sharpe = report.baseline.get("sharpe")
        blocks = []
        for key, pts in list(curves.items())[:8]:
            blocks.append(f"<div class='chart'><h3>{html.escape(key)}</h3>"
                          f"{_curve_svg(pts, baseline=base_sharpe)}"
                          "<p class='muted'>Sharpe vs parameter value "
                          "(dashed = tuned baseline)</p></div>")
        parts.append("<h2>Parameter response</h2><div class='chartgrid'>"
                     + "".join(blocks) + "</div>")
    if param.get("joint_sharpes"):
        parts.append("<h2>Parameter plateau (Sobol joint samples)</h2>"
                     "<div class='chartgrid'><div class='chart'>"
                     + _hist_svg(param["joint_sharpes"],
                                 observed=report.baseline.get("sharpe"),
                                 title="plateau")
                     + "<p class='muted'>Sharpe across the tuned-parameter box"
                       "</p></div></div>")

    # Regimes
    regimes = (_suite_metrics(report, "temporal") or {}).get("regimes") or {}
    if regimes:
        parts.append("<h2>Regime breakdown</h2><table><tr><th>regime</th>"
                     "<th>share</th><th>Sharpe (ann)</th><th>bars</th></tr>")
        for label, stat in regimes.items():
            parts.append(f"<tr><td>{html.escape(label)}</td>"
                         f"<td>{_fmt(stat.get('share'), 2)}</td>"
                         f"<td>{_fmt(stat.get('sharpe_ann'), 2)}</td>"
                         f"<td>{stat.get('n_bars', '—')}</td></tr>")
        parts.append("</table>")

    # Data-stress retention
    data_details = _suite_details(report, "data")
    if data_details.get("ratios"):
        parts.append("<h2>Data-stress Sharpe retention</h2>"
                     "<div class='chartgrid'><div class='chart'>"
                     + _hist_svg(data_details["ratios"], observed=1.0,
                                 title="retention")
                     + "<p class='muted'>stressed / baseline Sharpe "
                       "(1.0 = unchanged)</p></div></div>")

    # Capacity curve
    exec_details = _suite_details(report, "execution")
    cap_curve = exec_details.get("capacity_curve") or []
    cap_pts = [(c["capital"], c["sharpe"]) for c in cap_curve
               if c.get("sharpe") is not None]
    if len(cap_pts) >= 2:
        parts.append("<h2>Capacity curve</h2><div class='chartgrid'>"
                     "<div class='chart'>"
                     + _curve_svg(cap_pts, baseline=report.baseline.get("sharpe"))
                     + "<p class='muted'>Sharpe vs simulated capital (TCA)</p>"
                       "</div></div>")

    parts.append("</body></html>")
    return "".join(parts)
