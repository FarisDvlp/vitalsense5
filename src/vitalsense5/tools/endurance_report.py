"""Self-contained offline HTML report generator and CLI for VitalSense5 endurance runs.

Usage:
    python -m vitalsense5.tools.endurance_report [session_dir]
"""

from __future__ import annotations

import argparse
import csv
import html
import json
from pathlib import Path
from typing import Any

from vitalsense5.backend.endurance_logger import resolve_default_endurance_dir


def _to_float(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (ValueError, TypeError):
        return None


def _svg_line_chart(
    title: str,
    series: list[tuple[str, str, list[tuple[float, float]]]],
    *,
    x_label: str = "Elapsed (hours)",
    y_unit: str = "",
    width: int = 860,
    height: int = 220,
) -> str:
    """Render a clean inline SVG multi-series line chart (zero external assets/JS)."""
    pad_l, pad_r, pad_t, pad_b = 60, 22, 34, 38
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    all_pts = [pt for _, _, pts in series for pt in pts]
    if not all_pts:
        return (
            f'<div class="chart-card"><h3>{html.escape(title)}</h3>'
            f'<p class="muted">No telemetry samples recorded.</p></div>'
        )

    xs = [p[0] for p in all_pts]
    ys = [p[1] for p in all_pts]
    x_min, x_max = min(xs), max(xs)
    y_min, y_max = min(ys), max(ys)
    if x_max <= x_min:
        x_max = x_min + 1e-3
    if y_max <= y_min:
        margin = max(1.0, abs(y_min) * 0.1)
        y_min -= margin
        y_max += margin
    else:
        pad_y = (y_max - y_min) * 0.08
        y_min -= pad_y
        y_max += pad_y

    def _sx(x: float) -> float:
        return pad_l + ((x - x_min) / (x_max - x_min)) * plot_w

    def _sy(y: float) -> float:
        return pad_t + (1.0 - ((y - y_min) / (y_max - y_min))) * plot_h

    grid_lines: list[str] = []
    for i in range(5):
        frac = i / 4.0
        yv = y_min + frac * (y_max - y_min)
        yp = _sy(yv)
        grid_lines.append(
            f'<line x1="{pad_l}" y1="{yp:.1f}" x2="{width - pad_r}" y2="{yp:.1f}" '
            f'stroke="#243044" stroke-width="1"/>'
            f'<text x="{pad_l - 8}" y="{yp + 4:.1f}" text-anchor="end" '
            f'fill="#94a3b8" font-size="11">{yv:.1f}</text>'
        )

    for i in range(5):
        frac = i / 4.0
        xv = x_min + frac * (x_max - x_min)
        xp = _sx(xv)
        grid_lines.append(
            f'<line x1="{xp:.1f}" y1="{pad_t}" x2="{xp:.1f}" y2="{height - pad_b}" '
            f'stroke="#1c2536" stroke-width="1"/>'
            f'<text x="{xp:.1f}" y="{height - pad_b + 16}" text-anchor="middle" '
            f'fill="#94a3b8" font-size="11">{xv:.2f}</text>'
        )

    paths: list[str] = []
    legend_items: list[str] = []
    for label, color, pts in series:
        if not pts:
            continue
        # Downsample very dense series to keep HTML lightweight
        step = max(1, len(pts) // 600)
        sampled = pts[::step]
        if sampled[-1] != pts[-1]:
            sampled.append(pts[-1])
        d_cmds = " ".join(
            f"{'M' if idx == 0 else 'L'}{_sx(x):.1f},{_sy(y):.1f}"
            for idx, (x, y) in enumerate(sampled)
        )
        paths.append(
            f'<path d="{d_cmds}" fill="none" stroke="{color}" stroke-width="2" '
            f'stroke-linejoin="round" stroke-linecap="round"/>'
        )
        legend_items.append(
            f'<span class="leg"><i style="background:{color}"></i>{html.escape(label)}</span>'
        )

    unit_txt = f" ({html.escape(y_unit)})" if y_unit else ""
    return (
        f'<div class="chart-card">'
        f'<div class="chart-head"><h3>{html.escape(title)}{unit_txt}</h3>'
        f'<div class="legend">{"".join(legend_items)}</div></div>'
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
        f'role="img" aria-label="{html.escape(title)}">'
        f'<rect x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" fill="#0f172a" rx="4"/>'
        f'{"".join(grid_lines)}'
        f'{"".join(paths)}'
        f'<text x="{pad_l + plot_w / 2:.1f}" y="{height - 6}" text-anchor="middle" '
        f'fill="#64748b" font-size="11">{html.escape(x_label)}</text>'
        f'</svg></div>'
    )


def _read_samples(session_dir: Path) -> list[dict[str, str]]:
    csv_path = session_dir / "samples.csv"
    if not csv_path.is_file():
        return []
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _read_events(session_dir: Path) -> list[dict[str, Any]]:
    ev_path = session_dir / "events.jsonl"
    if not ev_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in ev_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                events.append(obj)
        except Exception:
            continue
    return events


def _series_from_rows(
    rows: list[dict[str, str]], col: str, *, use_discharge_x: bool = True
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for r in rows:
        x_raw = _to_float(r.get("discharge_elapsed_s") if use_discharge_x else r.get("elapsed_s"))
        if x_raw is None:
            x_raw = _to_float(r.get("elapsed_s"))
        y_raw = _to_float(r.get(col))
        if x_raw is not None and y_raw is not None:
            pts.append((x_raw / 3600.0, y_raw))
    return pts


def _fmt(val: Any, suffix: str = "", digits: int = 2) -> str:
    if val is None or val == "":
        return "--"
    if isinstance(val, (int, float)):
        return f"{val:.{digits}f}{suffix}" if isinstance(val, float) else f"{val}{suffix}"
    return f"{val}{suffix}"


def generate_html_report(session_dir: Path | str) -> Path:
    """Generate a self-contained offline HTML report with inline SVG charts."""
    target = Path(session_dir)
    summary_path = target / "summary.json"
    summary: dict[str, Any] = {}
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    rows = _read_samples(target)
    events = _read_events(target)

    verdict = str(summary.get("verdict", "UNKNOWN")).upper()
    verdict_color = {
        "PASS": "#22c55e",
        "WARN": "#f59e0b",
        "FAIL": "#ef4444",
    }.get(verdict, "#64748b")

    power = summary.get("power", {})
    uart = summary.get("uart", {})
    sensor = summary.get("sensor", {})
    host = summary.get("host", {})
    cfg = summary.get("config", {})
    findings = summary.get("findings", []) or []

    # Check if we have any discharge elapsed > 0; otherwise plot wall elapsed time
    has_discharge_x = any((_to_float(r.get("discharge_elapsed_s")) or 0.0) > 0.0 for r in rows)
    x_label = "Discharge Elapsed (hours)" if has_discharge_x else "Session Elapsed (hours)"

    chart_batt = _svg_line_chart(
        "Battery Voltage & State of Charge",
        [
            ("Voltage (V)", "#38bdf8", _series_from_rows(rows, "batt_v_avg", use_discharge_x=has_discharge_x)),
            ("SoC (%)", "#22c55e", _series_from_rows(rows, "soc_pct", use_discharge_x=has_discharge_x)),
        ],
        x_label=x_label,
    )
    chart_power = _svg_line_chart(
        "Current Draw & Power",
        [
            ("Current Avg (mA)", "#f97316", _series_from_rows(rows, "curr_ma_avg", use_discharge_x=has_discharge_x)),
            ("Current Max (mA)", "#fb7185", _series_from_rows(rows, "curr_ma_max", use_discharge_x=has_discharge_x)),
            ("Power Avg (W)", "#a855f7", _series_from_rows(rows, "power_w_avg", use_discharge_x=has_discharge_x)),
        ],
        x_label=x_label,
    )
    chart_uart = _svg_line_chart(
        "UART Sample Rate & Cumulative Drops",
        [
            ("Effective Hz", "#14b8a6", _series_from_rows(rows, "effective_hz", use_discharge_x=has_discharge_x)),
            ("UART Drops Total", "#ef4444", _series_from_rows(rows, "uart_drops_total", use_discharge_x=has_discharge_x)),
            ("Ping RTT (ms)", "#eab308", _series_from_rows(rows, "ping_rtt_ms", use_discharge_x=has_discharge_x)),
        ],
        x_label=x_label,
    )
    chart_sensor = _svg_line_chart(
        "Sensor Optical Baseline & Fault Counters",
        [
            ("IR Mean (ADC)", "#60a5fa", _series_from_rows(rows, "ir_mean", use_discharge_x=has_discharge_x)),
            ("Red Mean (ADC)", "#f43f5e", _series_from_rows(rows, "red_mean", use_discharge_x=has_discharge_x)),
            ("I2C0/I2C1 Err", "#f59e0b", _series_from_rows(rows, "i2c1_errors_total", use_discharge_x=has_discharge_x)),
        ],
        x_label=x_label,
    )
    chart_host = _svg_line_chart(
        "Raspberry Pi 5 Thermal, CPU, RAM & UI FPS",
        [
            ("CPU Temp (C)", "#f97316", _series_from_rows(rows, "cpu_temp_c", use_discharge_x=has_discharge_x)),
            ("CPU (%)", "#38bdf8", _series_from_rows(rows, "cpu_pct", use_discharge_x=has_discharge_x)),
            ("RAM (%)", "#a78bfa", _series_from_rows(rows, "ram_pct", use_discharge_x=has_discharge_x)),
            ("UI FPS", "#4ade80", _series_from_rows(rows, "ui_fps", use_discharge_x=has_discharge_x)),
        ],
        x_label=x_label,
    )

    kpis = [
        ("Discharge Runtime", _fmt(power.get("discharge_hours"), " h", 3), f"{power.get('start_soc_pct', '--')}% -> {power.get('end_soc_pct', '--')}%"),
        ("Current Draw", _fmt(power.get("current_ma_avg"), " mA", 1), f"Peak {_fmt(power.get('current_ma_max'), ' mA', 1)}"),
        ("Power Draw", _fmt(power.get("power_w_avg"), " W", 3), f"Peak {_fmt(power.get('power_w_max'), ' W', 3)}"),
        ("Energy Consumed", _fmt(power.get("total_wh"), " Wh", 3), f"{_fmt(power.get('total_mah'), ' mAh', 1)}"),
        ("Voltage Range", f"{_fmt(power.get('voltage_min_v'), 'V', 2)} - {_fmt(power.get('voltage_max_v'), 'V', 2)}", f"Avg {_fmt(power.get('voltage_avg_v'), 'V', 2)}"),
        ("UART Packet Loss", _fmt(uart.get("packet_loss_pct"), "%", 4), f"{uart.get('packet_drops_total', 0)} drops / {uart.get('sample_rx_total', 0)} rx"),
        ("Sample Rate", _fmt(uart.get("avg_sample_rate_hz"), " Hz", 2), f"Max gap {_fmt(uart.get('max_packet_gap_ms'), ' ms', 1)}"),
        ("UART Ping RTT", _fmt(uart.get("ping_rtt_avg_ms"), " ms", 1), f"OK {uart.get('ping_ok', 0)}/{uart.get('ping_total', 0)}"),
        ("Sensor Uptime", _fmt(sensor.get("active_uptime_pct"), "%", 2), f"Switches: {sensor.get('sensor_switches', 0)}"),
        ("I2C / Brownout", f"{sensor.get('i2c0_errors', 0)}/{sensor.get('i2c1_errors', 0)}", f"Rec {sensor.get('i2c0_recoveries', 0)}/{sensor.get('i2c1_recoveries', 0)} | Brn {sensor.get('brownout_resets', 0)} | Ovf {sensor.get('fifo_overflows', 0)}"),
        ("ESP32 Reliability", f"{uart.get('esp32_reboots', 0)} reboots", f"Heap {sensor.get('last_free_heap_bytes', 0)} B | Reconn {uart.get('uart_reconnects', 0)}"),
        ("RPi 5 Thermals", _fmt(host.get("cpu_temp_max_c"), " C", 1), f"Avg CPU {_fmt(host.get('cpu_pct_avg'), '%', 1)} | UV:{int(bool(host.get('undervoltage_ever')))}"),
    ]
    kpi_html = "".join(
        f'<div class="kpi"><div class="kpi-label">{html.escape(k)}</div>'
        f'<div class="kpi-val">{html.escape(v)}</div>'
        f'<div class="kpi-sub">{html.escape(s)}</div></div>'
        for k, v, s in kpis
    )

    findings_html = "".join(f"<li>{html.escape(str(f))}</li>" for f in findings)
    ev_rows_html = "".join(
        f"<tr><td>{html.escape(str(ev.get('utc_time', '')))}</td>"
        f"<td>{_fmt(ev.get('discharge_elapsed_s'), 's', 1)}</td>"
        f"<td><code>{html.escape(str(ev.get('event', '')))}</code></td>"
        f"<td><code>{html.escape(json.dumps(ev.get('details', {}), separators=(',', ':')))}</code></td></tr>"
        for ev in events
    )
    if not ev_rows_html:
        ev_rows_html = '<tr><td colspan="4" class="muted">No events recorded.</td></tr>'

    cfg_rows_html = "".join(
        f"<tr><th>{html.escape(str(k))}</th><td><code>{html.escape(str(v))}</code></td></tr>"
        for k, v in sorted(cfg.items())
    )
    if not cfg_rows_html:
        cfg_rows_html = '<tr><td colspan="2" class="muted">No configuration metadata.</td></tr>'

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>VitalSense5 Endurance Report — {html.escape(str(summary.get('session_id', target.name)))}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, monospace; background: #0b1120; color: #e2e8f0; margin: 0; padding: 24px; }}
  .wrap {{ max-width: 1120px; margin: 0 auto; }}
  header {{ display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #1e293b; padding-bottom: 16px; margin-bottom: 20px; }}
  h1 {{ margin: 0; font-size: 22px; }}
  .meta {{ color: #94a3b8; font-size: 13px; margin-top: 4px; }}
  .badge {{ padding: 8px 18px; border-radius: 999px; font-weight: 700; font-size: 15px; color: #0b1120; background: {verdict_color}; }}
  .findings {{ background: #111827; border: 1px solid #1f2937; border-radius: 10px; padding: 12px 18px; margin-bottom: 20px; }}
  .findings ul {{ margin: 6px 0 0 18px; padding: 0; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px; margin-bottom: 24px; }}
  .kpi {{ background: #111827; border: 1px solid #1f2937; border-radius: 10px; padding: 14px; }}
  .kpi-label {{ color: #94a3b8; font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; }}
  .kpi-val {{ font-size: 22px; font-weight: 700; margin: 4px 0; color: #f8fafc; }}
  .kpi-sub {{ color: #64748b; font-size: 12px; }}
  .chart-card {{ background: #111827; border: 1px solid #1f2937; border-radius: 10px; padding: 14px; margin-bottom: 16px; }}
  .chart-head {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }}
  .chart-head h3 {{ margin: 0; font-size: 15px; color: #f1f5f9; }}
  .legend {{ display: flex; gap: 12px; flex-wrap: wrap; font-size: 12px; color: #cbd5e1; }}
  .leg i {{ display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 5px; vertical-align: middle; }}
  table {{ width: 100%; border-collapse: collapse; background: #111827; border: 1px solid #1f2937; border-radius: 10px; overflow: hidden; margin-bottom: 20px; font-size: 12px; }}
  th, td {{ padding: 8px 10px; border-bottom: 1px solid #1f2937; text-align: left; vertical-align: top; }}
  th {{ background: #0f172a; color: #94a3b8; }}
  code {{ color: #cbd5e1; }}
  .muted {{ color: #64748b; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>VitalSense5 Battery Endurance &amp; Integrity Report</h1>
      <div class="meta">
        Session: <code>{html.escape(str(summary.get('session_id', target.name)))}</code> &middot;
        Stop Reason: <code>{html.escape(str(summary.get('stop_reason', '--')))}</code> &middot;
        Started: {html.escape(str(summary.get('started_utc', '--')))} &middot;
        Finished: {html.escape(str(summary.get('finished_utc', '--')))} &middot;
        Intervals: {len(rows)}
      </div>
    </div>
    <div class="badge">{html.escape(verdict)}</div>
  </header>

  <section class="findings">
    <strong>Findings</strong>
    <ul>{findings_html}</ul>
  </section>

  <section class="kpi-grid">{kpi_html}</section>

  {chart_batt}
  {chart_power}
  {chart_uart}
  {chart_sensor}
  {chart_host}

  <h2>Event Timeline ({len(events)})</h2>
  <table>
    <thead><tr><th>UTC Time</th><th>Discharge s</th><th>Event</th><th>Details</th></tr></thead>
    <tbody>{ev_rows_html}</tbody>
  </table>

  <h2>Configuration Metadata</h2>
  <table>
    <tbody>{cfg_rows_html}</tbody>
  </table>
</div>
</body>
</html>
"""
    report_path = target / "report.html"
    report_path.write_text(doc, encoding="utf-8")
    return report_path


def _resolve_session_dir(arg: str | None) -> Path:
    if arg:
        p = Path(arg)
        if not p.is_dir():
            raise FileNotFoundError(f"Endurance session directory not found: {p}")
        return p
    root = resolve_default_endurance_dir()
    if not root.is_dir():
        raise FileNotFoundError(f"No endurance sessions found under {root}")
    candidates = sorted(
        (d for d in root.iterdir() if d.is_dir() and (d / "summary.json").is_file()),
        key=lambda p: p.name,
        reverse=True,
    )
    if not candidates:
        raise FileNotFoundError(f"No endurance sessions with summary.json found under {root}")
    return candidates[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vitalsense5.tools.endurance_report",
        description="Regenerate offline HTML report and print summary for an endurance run.",
    )
    parser.add_argument(
        "session_dir",
        nargs="?",
        default=None,
        help="Path to session directory (defaults to latest under logs/endurance/)",
    )
    args = parser.parse_args(argv)
    session_dir = _resolve_session_dir(args.session_dir)
    report_path = generate_html_report(session_dir)
    summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
    power = summary.get("power", {})
    uart = summary.get("uart", {})
    sensor = summary.get("sensor", {})
    print(f"Session      : {summary.get('session_id', session_dir.name)}")
    print(f"Verdict      : {summary.get('verdict', '--')} ({summary.get('stop_reason', '--')})")
    print(
        f"Runtime      : {_fmt(power.get('discharge_hours'), ' h', 3)} "
        f"({power.get('start_soc_pct', '--')}% -> {power.get('end_soc_pct', '--')}%)"
    )
    print(
        f"Power        : avg {_fmt(power.get('current_ma_avg'), ' mA', 1)}, "
        f"peak {_fmt(power.get('current_ma_max'), ' mA', 1)}, "
        f"avg {_fmt(power.get('power_w_avg'), ' W', 3)}, "
        f"total {_fmt(power.get('total_mah'), ' mAh', 1)} / {_fmt(power.get('total_wh'), ' Wh', 3)}"
    )
    print(
        f"UART         : loss {_fmt(uart.get('packet_loss_pct'), '%', 4)} "
        f"({uart.get('packet_drops_total', 0)} drops), "
        f"avg {_fmt(uart.get('avg_sample_rate_hz'), ' Hz', 2)}, "
        f"reboots {uart.get('esp32_reboots', 0)}, "
        f"ping {_fmt(uart.get('ping_rtt_avg_ms'), ' ms', 1)} "
        f"({uart.get('ping_ok', 0)}/{uart.get('ping_total', 0)})"
    )
    print(
        f"Sensor       : uptime {_fmt(sensor.get('active_uptime_pct'), '%', 2)}, "
        f"i2c0/1 err {sensor.get('i2c0_errors', 0)}/{sensor.get('i2c1_errors', 0)}, "
        f"rec {sensor.get('i2c0_recoveries', 0)}/{sensor.get('i2c1_recoveries', 0)}, "
        f"ovf {sensor.get('fifo_overflows', 0)}, brn {sensor.get('brownout_resets', 0)}"
    )
    print(f"HTML Report  : {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["generate_html_report", "main"]
