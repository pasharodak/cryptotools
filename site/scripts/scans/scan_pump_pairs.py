#!/usr/bin/env python3
"""Find USDT-perp pairs that pumped sharply over 6–24 hours.

A «кол» is the rise from a local low to a later high, measured from the last
touch of that base (within 1.5%) until the high. The climb must take about
6–24 hours. Charts cover the last 2 days.

Market candles are public. No API key is required or stored.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BYBIT_API = "https://api.bybit.com"
BINANCE_FAPI = "https://fapi.binance.com"
BAR_MINUTES = 15
CHART_HOURS = 48
CHART_BARS = CHART_HOURS * 60 // BAR_MINUTES  # 192
MIN_HOURS = 5.5
MAX_HOURS = 24.5
MIN_IMPULSE_H = 2.0
BASE_BAND = 0.015
HELD_RATIO = 0.65
DEFAULT_MIN_GAIN = 0.15
DEFAULT_MIN_TURNOVER = 2_000_000.0
MSK = timezone(timedelta(hours=3))
SKIP_BASES = {
    "USDC",
    "USDE",
    "DAI",
    "TUSD",
    "FDUSD",
    "USD1",
    "USDD",
    "RLUSD",
    "EUR",
    "BUSD",
}


# Ignore the OS SOCKS proxy: stdlib urllib cannot speak socks4, and Bybit
# public market data is reachable directly.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(url: str, timeout: float = 25.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "cryptotools-pump-scan/1", "Accept": "application/json"},
    )
    last: Exception | None = None
    for attempt in range(5):
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode())
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last = exc
            time.sleep(0.4 * (attempt + 1))
            continue
        if isinstance(data, dict) and int(data.get("retCode") or 0) not in (0,):
            last = RuntimeError(str(data.get("retMsg") or "bybit"))
            time.sleep(0.5 * (attempt + 1))
            continue
        return data
    raise RuntimeError(str(last or "request failed"))


def fetch_bybit_tickers(min_turnover: float) -> list[dict[str, Any]]:
    data = http_json(f"{BYBIT_API}/v5/market/tickers?category=linear")
    if int(data.get("retCode", -1)) != 0:
        raise RuntimeError(str(data.get("retMsg") or "bybit tickers"))
    out: list[dict[str, Any]] = []
    for row in (data.get("result") or {}).get("list") or []:
        sym = str(row.get("symbol") or "")
        if not sym.endswith("USDT") or "-" in sym:
            continue
        base = sym[: -len("USDT")]
        if base in SKIP_BASES:
            continue
        try:
            turnover = float(row.get("turnover24h") or 0)
            last = float(row.get("lastPrice") or 0)
            chg = float(row.get("price24hPcnt") or 0)
        except (TypeError, ValueError):
            continue
        if turnover < min_turnover or last <= 0:
            continue
        out.append({"symbol": sym, "turnover": turnover, "last": last, "chg24": chg})
    out.sort(key=lambda item: item["turnover"], reverse=True)
    return out


def fetch_binance_tickers(min_turnover: float) -> list[dict[str, Any]]:
    data = http_json(f"{BINANCE_FAPI}/fapi/v1/ticker/24hr")
    if isinstance(data, dict):
        raise RuntimeError(str(data.get("msg") or "binance tickers"))
    out: list[dict[str, Any]] = []
    for row in data:
        sym = str(row.get("symbol") or "")
        if not sym.endswith("USDT") or "_" in sym:
            continue
        base = sym[: -len("USDT")]
        if base in SKIP_BASES:
            continue
        try:
            turnover = float(row.get("quoteVolume") or 0)
            last = float(row.get("lastPrice") or 0)
            chg = float(row.get("priceChangePercent") or 0) / 100.0
        except (TypeError, ValueError):
            continue
        if turnover < min_turnover or last <= 0:
            continue
        out.append({"symbol": sym, "turnover": turnover, "last": last, "chg24": chg})
    out.sort(key=lambda item: item["turnover"], reverse=True)
    return out


def fetch_bybit_klines(symbol: str) -> list[list[float]]:
    qs = urllib.parse.urlencode(
        {
            "category": "linear",
            "symbol": symbol,
            "interval": str(BAR_MINUTES),
            "limit": str(CHART_BARS),
        }
    )
    data = http_json(f"{BYBIT_API}/v5/market/kline?{qs}")
    if int(data.get("retCode", -1)) != 0:
        raise RuntimeError(str(data.get("retMsg") or "bybit kline"))
    rows = (data.get("result") or {}).get("list") or []
    candles: list[list[float]] = []
    for row in reversed(rows):
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        turnover = float(row[6]) if len(row) > 6 else 0.0
        candles.append(
            [
                float(row[0]),
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
                turnover,
            ]
        )
    return candles


def fetch_binance_klines(symbol: str) -> list[list[float]]:
    qs = urllib.parse.urlencode(
        {"symbol": symbol, "interval": "15m", "limit": str(CHART_BARS)}
    )
    data = http_json(f"{BINANCE_FAPI}/fapi/v1/klines?{qs}")
    if isinstance(data, dict):
        raise RuntimeError(str(data.get("msg") or "binance kline"))
    candles: list[list[float]] = []
    for row in data:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            continue
        candles.append(
            [
                float(row[0]),
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
                float(row[7]),
            ]
        )
    return candles


def find_pump(candles: list[list[float]]) -> dict[str, Any] | None:
    """Largest 6–24h base-to-high rise inside the series.

    Candles are [ts, open, high, low, close, volume, turnover], oldest first.
    Duration is counted from the last touch of the trough body (within 1.5%),
    so a one-candle spike or a lone wick does not look like a day-long pump.
    The base is min(open, close), not the wick low.
    """
    n = len(candles)
    if n < 30:
        return None
    ts = [c[0] for c in candles]
    highs = [c[2] for c in candles]
    closes = [c[4] for c in candles]
    bodies = [min(c[1], c[4]) for c in candles]
    best_valid: dict[str, Any] | None = None
    best_any: dict[str, Any] | None = None
    for j in range(1, n):
        t_peak = ts[j]
        window: list[int] = []
        for i in range(j - 1, -1, -1):
            hours_back = (t_peak - ts[i]) / 3_600_000
            if hours_back <= 0:
                continue
            if hours_back > MAX_HOURS:
                break
            window.append(i)
        if not window:
            continue
        if (t_peak - ts[window[-1]]) / 3_600_000 < MIN_HOURS:
            continue
        i = min(window, key=lambda k: (bodies[k], -k))
        base = bodies[i]
        peak = highs[j]
        if base <= 0 or peak <= base:
            continue
        if max(highs[i : j + 1]) > peak * (1 + 1e-9):
            continue
        if min(bodies[i : j + 1]) < base * (1 - 1e-9):
            continue
        band = base * (1 + BASE_BAND)
        start = i
        for k in range(i, j):
            if bodies[k] <= band:
                start = k
        hours = (t_peak - ts[start]) / 3_600_000
        if hours < MIN_HOURS or hours > MAX_HOURS:
            continue
        gain = peak / base - 1
        max_close = max(closes[start : j + 1])
        held = max_close / base - 1
        if held <= 0:
            continue
        impulse, impulse_i = _impulse_span(ts, highs, start, j, base, peak)
        quote = 0.0
        for k in range(start, j + 1):
            quote += candles[k][6] or (candles[k][5] * closes[k])
        span = j - start
        prev_quote = 0.0
        prev_from = max(0, start - max(span, 1))
        for k in range(prev_from, start):
            prev_quote += candles[k][6] or (candles[k][5] * closes[k])
        vol_ratio = (quote / prev_quote) if prev_quote > 0 else 0.0
        candidate = {
            "gain": gain,
            "held": held,
            "held_ratio": held / gain if gain else 0.0,
            "hours": hours,
            "impulse": impulse,
            "impulse_i": impulse_i,
            "speed": gain / hours if hours else 0.0,
            "trough_i": i,
            "start_i": start,
            "peak_i": j,
            "base": base,
            "peak": peak,
            "quote": quote,
            "vol_ratio": vol_ratio,
        }
        rank = (gain, t_peak)
        if best_any is None or rank > (best_any["gain"], ts[best_any["peak_i"]]):
            best_any = candidate
        if impulse >= MIN_IMPULSE_H and (
            best_valid is None or rank > (best_valid["gain"], ts[best_valid["peak_i"]])
        ):
            best_valid = candidate
    return best_valid or best_any


def _impulse_span(
    ts: list[float],
    highs: list[float],
    start: int,
    peak_i: int,
    base: float,
    peak: float,
) -> tuple[float, int]:
    """Hours to travel from +20% to +80% of the trough-to-high range."""
    span = peak - base
    if span <= 0:
        return 0.0, start
    lo = base + 0.2 * span
    hi = base + 0.8 * span
    t20: float | None = None
    i20 = start
    t80: float | None = None
    for k in range(start, peak_i + 1):
        if t20 is None and highs[k] >= lo:
            t20 = ts[k]
            i20 = k
        if highs[k] >= hi:
            t80 = ts[k]
            break
    if t20 is None or t80 is None:
        return 0.0, start
    return max(0.0, (t80 - t20) / 3_600_000), i20


def _linear_series(start: float, end: float, bars: int, t0: int, step: int) -> list[list[float]]:
    rows: list[list[float]] = []
    for i in range(bars):
        px = start + (end - start) * (i / max(bars - 1, 1))
        rows.append([float(t0 + i * step), px, px * 1.001, px * 0.999, px, 10.0, 1000.0])
    return rows


def _flat(price: float, bars: int, t0: int, step: int, low: float | None = None) -> list[list[float]]:
    lo = price if low is None else low
    return [
        [float(t0 + i * step), price, price * 1.001, lo, price, 10.0, 1000.0]
        for i in range(bars)
    ]


def self_test() -> None:
    step = BAR_MINUTES * 60 * 1000
    t0 = 1_700_000_000_000
    rise = _flat(100, 80, t0, step) + _linear_series(100, 150, 41, t0 + 80 * step, step)
    hit = find_pump(rise)
    if hit is None or hit["gain"] < 0.45 or not (8 <= hit["hours"] <= 12) or hit["impulse"] < 4:
        raise AssertionError(f"steady 10h pump not found: {hit}")

    spike = _flat(100, 120, t0, step)
    spike += _linear_series(100, 180, 3, t0 + 120 * step, step)
    spike += _flat(100, 40, t0 + 123 * step, step)
    spiked = find_pump(spike)
    if spiked is not None and spiked["gain"] >= 0.15 and spiked["hours"] >= MIN_HOURS:
        raise AssertionError(f"short spike counted as a кол: {spiked}")

    wick = _flat(100, 1, t0, step, low=99.4)
    wick += _flat(100, 100, t0 + step, step)
    wick += _linear_series(100, 180, 3, t0 + 101 * step, step)
    wick += _flat(100, 20, t0 + 104 * step, step)
    wicked = find_pump(wick)
    if wicked is not None and wicked["gain"] >= 0.15 and wicked["impulse"] >= MIN_IMPULSE_H:
        raise AssertionError(f"wick-plus-spike counted as a кол: {wicked}")

    deep = _flat(100, 1, t0, step, low=90)
    deep += _flat(100, 90, t0 + step, step)
    deep += _linear_series(100, 170, 3, t0 + 91 * step, step)
    deep += _flat(140, 30, t0 + 94 * step, step)
    deep_hit = find_pump(deep)
    if deep_hit is not None and deep_hit["impulse"] >= MIN_IMPULSE_H and deep_hit["gain"] >= 0.15:
        raise AssertionError(f"distant wick plus spike counted as a кол: {deep_hit}")

    slow = _linear_series(100, 140, 81, t0, step)
    slow_hit = find_pump(slow)
    if slow_hit is None or slow_hit["gain"] < 0.30 or not (15 <= slow_hit["hours"] <= 24.5):
        raise AssertionError(f"20h grind not found: {slow_hit}")


def scan_symbol(exchange: str, meta: dict[str, Any]) -> dict[str, Any] | None:
    fetch = fetch_bybit_klines if exchange == "bybit" else fetch_binance_klines
    candles = fetch(meta["symbol"])
    if len(candles) > CHART_BARS:
        candles = candles[-CHART_BARS:]
    hit = find_pump(candles)
    if hit is None:
        return None
    last = candles[-1][4]
    base = float(hit["base"])
    peak = float(hit["peak"])
    retrace = (peak - last) / (peak - base) if peak > base else 0.0
    hit.update(
        {
            "symbol": meta["symbol"],
            "turnover": meta["turnover"],
            "chg24": meta["chg24"],
            "last": last,
            "retrace": retrace,
            "candles": candles,
        }
    )
    return hit


def fmt_px(value: float) -> str:
    if value >= 1000:
        return f"{value:,.2f}"
    if value >= 1:
        return f"{value:,.4f}".rstrip("0").rstrip(".")
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def fmt_turnover(value: float) -> str:
    if value >= 1_000_000_000:
        return f"${value / 1_000_000_000:.1f}B"
    if value >= 1_000_000:
        return f"${value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"${value / 1_000:.0f}K"
    return f"${value:.0f}"


def is_kol(hit: dict[str, Any], min_gain: float) -> bool:
    return (
        hit["gain"] >= min_gain
        and hit["held_ratio"] >= HELD_RATIO
        and hit["impulse"] >= MIN_IMPULSE_H
    )


HOLD_MAX_RETRACE = 0.08


def _public_hit(hit: dict[str, Any]) -> dict[str, Any]:
    candles = [
        [int(c[0]), c[1], c[2], c[3], c[4], c[6] or c[5]]
        for c in hit["candles"]
    ]
    return {
        "symbol": hit["symbol"],
        "gain": round(float(hit["gain"]), 4),
        "held": round(float(hit["held"]), 4),
        "hours": round(float(hit["hours"]), 2),
        "impulse": round(float(hit["impulse"]), 2),
        "impulse_i": int(hit["impulse_i"]),
        "speed": round(float(hit["speed"]), 4),
        "vol_ratio": round(float(hit["vol_ratio"]), 2),
        "retrace": round(float(hit["retrace"]), 4),
        "turnover": round(float(hit["turnover"])),
        "chg24": round(float(hit["chg24"]), 4),
        "last": float(hit["last"]),
        "base": float(hit["base"]),
        "peak": float(hit["peak"]),
        "start_i": int(hit["start_i"]),
        "peak_i": int(hit["peak_i"]),
        "candles": candles,
    }


def collect_koly(
    *,
    exchange: str = "bybit",
    min_gain: float = DEFAULT_MIN_GAIN,
    min_turnover: float = DEFAULT_MIN_TURNOVER,
    workers: int = 8,
    limit: int = 80,
) -> dict[str, Any]:
    """Qualified 6–24h pumps for the screeners tab. Caller caches the result."""
    started = datetime.now(timezone.utc)
    tickers = (
        fetch_bybit_tickers(min_turnover)
        if exchange == "bybit"
        else fetch_binance_tickers(min_turnover)
    )
    found: list[dict[str, Any]] = []
    errors = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(scan_symbol, exchange, meta) for meta in tickers]
        for fut in as_completed(futures):
            try:
                hit = fut.result()
            except Exception:
                errors += 1
                continue
            if hit is not None and is_kol(hit, min_gain):
                found.append(hit)
    found.sort(key=lambda item: item["gain"], reverse=True)
    shown = found[: max(1, limit)]
    return {
        "exchange": exchange,
        "scanned": len(tickers),
        "matched": len(found),
        "errors": errors,
        "generated_at": started.replace(microsecond=0).isoformat(),
        "max_retrace_hold": HOLD_MAX_RETRACE,
        "min_gain": min_gain,
        "hits": [_public_hit(hit) for hit in shown],
    }


def badge(hit: dict[str, Any], min_gain: float) -> str:
    if hit["impulse"] < MIN_IMPULSE_H:
        return "спайк"
    if hit["held_ratio"] < HELD_RATIO:
        return "фитиль"
    if hit["gain"] >= 0.35:
        return "сильный кол"
    if hit["gain"] >= min_gain:
        return "кол"
    return "ниже порога"


def render_html(
    hits: list[dict[str, Any]],
    *,
    exchange: str,
    scanned: int,
    errors: int,
    min_gain: float,
    min_turnover: float,
    generated: datetime,
) -> str:
    payload = []
    for hit in hits:
        payload.append(
            {
                "symbol": hit["symbol"],
                "gain": hit["gain"],
                "held": hit["held"],
                "held_ratio": hit["held_ratio"],
                "hours": hit["hours"],
                "impulse": hit["impulse"],
                "impulse_i": hit["impulse_i"],
                "speed": hit["speed"],
                "vol_ratio": hit["vol_ratio"],
                "retrace": hit["retrace"],
                "turnover": hit["turnover"],
                "chg24": hit["chg24"],
                "last": hit["last"],
                "base": hit["base"],
                "peak": hit["peak"],
                "trough_i": hit["trough_i"],
                "start_i": hit["start_i"],
                "peak_i": hit["peak_i"],
                "badge": badge(hit, min_gain),
                "candles": [
                    [c[0], c[1], c[2], c[3], c[4], c[6] or c[5]] for c in hit["candles"]
                ],
            }
        )
    data = json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c")
    when = generated.astimezone(MSK).strftime("%Y-%m-%d %H:%M MSK")
    venue = "Bybit linear" if exchange == "bybit" else "Binance USD-M"
    strong = sum(1 for hit in hits if is_kol(hit, min_gain))
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Колы · {venue}</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #0c1016;
    --card: #151b24;
    --line: #2a3544;
    --text: #e7edf5;
    --muted: #8ea0b5;
    --green: #3ddc97;
    --amber: #f0b429;
    --red: #ff6b7a;
    --blue: #7eb6ff;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; background: var(--bg); color: var(--text);
    font: 15px/1.45 "Segoe UI", system-ui, sans-serif;
  }}
  header {{
    padding: 28px 28px 8px; max-width: 1180px; margin: 0 auto;
  }}
  h1 {{ font-size: 28px; margin: 0 0 8px; font-weight: 650; }}
  .sub {{ color: var(--muted); max-width: 760px; }}
  .stats {{ display: flex; flex-wrap: wrap; gap: 10px; margin: 18px 0 8px; }}
  .stat {{
    background: var(--card); border: 1px solid var(--line); border-radius: 12px;
    padding: 10px 14px; min-width: 120px;
  }}
  .stat b {{ display: block; font-size: 18px; }}
  .stat span {{ color: var(--muted); font-size: 12px; }}
  main {{ max-width: 1180px; margin: 0 auto; padding: 8px 28px 48px; }}
  article {{
    background: var(--card); border: 1px solid var(--line); border-radius: 16px;
    padding: 16px 16px 10px; margin: 14px 0; min-width: 0;
  }}
  .head {{ display: flex; justify-content: space-between; gap: 12px; align-items: baseline; flex-wrap: wrap; }}
  .sym {{ font-size: 20px; font-weight: 680; letter-spacing: 0.02em; }}
  .gain {{ font-size: 22px; font-weight: 720; color: var(--green); }}
  .meta {{ color: var(--muted); display: flex; flex-wrap: wrap; gap: 8px 16px; margin: 6px 0 10px; }}
  .tag {{
    border-radius: 999px; padding: 2px 8px; font-size: 12px; border: 1px solid var(--line);
  }}
  .tag.strong {{ color: #042216; background: var(--green); border-color: var(--green); }}
  .tag.kol {{ color: var(--green); }}
  .tag.wick {{ color: var(--amber); }}
  .tag.weak {{ color: var(--muted); }}
  canvas {{ width: 100%; min-width: 0; height: 280px; display: block; }}
  .legend {{ color: var(--muted); font-size: 12px; margin-top: 4px; }}
</style>
</head>
<body>
<header>
  <h1>Колы за последние 2 дня</h1>
  <p class="sub">Резкий подъём от локальной базы до хая за 6–24 часа. Сам разгон (от +20% до +80% движения) должен занять хотя бы {MIN_IMPULSE_H:.0f} часа, чтобы одиночная свеча не считалась колом. Свечи 15 минут, {venue}. Порог — {min_gain * 100:.0f}% и удержание закрытием не меньше {HELD_RATIO * 100:.0f}% движения.</p>
  <div class="stats">
    <div class="stat"><b>{scanned}</b><span>пар с оборотом ≥ {fmt_turnover(min_turnover)}</span></div>
    <div class="stat"><b>{strong}</b><span>колов на странице</span></div>
    <div class="stat"><b>{errors}</b><span>ошибок загрузки</span></div>
    <div class="stat"><b>{when}</b><span>скан</span></div>
  </div>
</header>
<main id="list"></main>
<script id="pump-data" type="application/json">{data}</script>
<script>
const hits = JSON.parse(document.getElementById("pump-data").textContent);
const MSK = "Europe/Moscow";
function fmtTime(ts) {{
  return new Intl.DateTimeFormat("ru-RU", {{
    timeZone: MSK, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit"
  }}).format(new Date(ts));
}}
function fmtPct(x) {{
  const sign = x > 0 ? "+" : "";
  return sign + (x * 100).toLocaleString("ru-RU", {{ maximumFractionDigits: 1 }}) + "%";
}}
function fmtPx(v) {{
  if (v >= 1000) return v.toLocaleString("ru-RU", {{ maximumFractionDigits: 2 }});
  if (v >= 1) return v.toLocaleString("ru-RU", {{ maximumFractionDigits: 4 }});
  return v.toLocaleString("ru-RU", {{ maximumFractionDigits: 6 }});
}}
function fmtTurn(v) {{
  if (v >= 1e9) return "$" + (v / 1e9).toFixed(1) + "B";
  if (v >= 1e6) return "$" + (v / 1e6).toFixed(1) + "M";
  return "$" + Math.round(v / 1e3) + "K";
}}
function tagClass(badge) {{
  if (badge === "сильный кол") return "strong";
  if (badge === "кол") return "kol";
  if (badge === "фитиль") return "wick";
  return "weak";
}}
function draw(canvas, hit) {{
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 900;
  const h = 280;
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const candles = hit.candles;
  const pad = {{ l: 64, r: 16, t: 16, b: 26 }};
  const plotH = h - pad.t - pad.b;
  const volH = Math.round(plotH * 0.18);
  const priceH = plotH - volH - 8;
  let mn = Infinity, mx = -Infinity, vmax = 0;
  for (const c of candles) {{
    mn = Math.min(mn, c[3]); mx = Math.max(mx, c[2]); vmax = Math.max(vmax, c[5] || 0);
  }}
  const span = (mx - mn) || mx * 0.01;
  mn -= span * 0.08; mx += span * 0.08;
  const n = candles.length;
  const cw = (w - pad.l - pad.r) / n;
  const x = i => pad.l + (i + 0.5) * cw;
  const y = p => pad.t + (mx - p) / (mx - mn) * priceH;
  ctx.clearRect(0, 0, w, h);
  ctx.fillStyle = "#151b24";
  ctx.fillRect(0, 0, w, h);
  const shadeFrom = hit.impulse_i == null ? hit.start_i : hit.impulse_i;
  const x0 = x(shadeFrom) - cw * 0.5;
  const x1 = x(hit.peak_i) + cw * 0.5;
  ctx.fillStyle = "rgba(61, 220, 151, 0.10)";
  ctx.fillRect(x0, pad.t, Math.max(2, x1 - x0), priceH);
  ctx.strokeStyle = "#243140";
  ctx.lineWidth = 1;
  ctx.font = "11px Segoe UI, sans-serif";
  ctx.fillStyle = "#8ea0b5";
  ctx.textAlign = "right";
  for (let g = 0; g <= 4; g++) {{
    const p = mn + (mx - mn) * (g / 4);
    const yy = y(p);
    ctx.beginPath();
    ctx.moveTo(pad.l, yy);
    ctx.lineTo(w - pad.r, yy);
    ctx.stroke();
    ctx.fillText(fmtPx(p), pad.l - 6, yy + 4);
  }}
  const volTop = pad.t + priceH + 8;
  for (let i = 0; i < n; i++) {{
    const c = candles[i];
    const up = c[4] >= c[1];
    ctx.strokeStyle = up ? "#3ddc97" : "#ff6b7a";
    ctx.fillStyle = up ? "#3ddc97" : "#ff6b7a";
    const cx = x(i);
    ctx.beginPath();
    ctx.moveTo(cx, y(c[2]));
    ctx.lineTo(cx, y(c[3]));
    ctx.stroke();
    const top = y(Math.max(c[1], c[4]));
    const bot = y(Math.min(c[1], c[4]));
    const bh = Math.max(1, bot - top);
    ctx.fillRect(cx - Math.max(1, cw * 0.32), top, Math.max(1.5, cw * 0.64), bh);
    const vh = vmax ? (c[5] || 0) / vmax * volH : 0;
    ctx.globalAlpha = 0.45;
    ctx.fillRect(cx - Math.max(1, cw * 0.32), volTop + volH - vh, Math.max(1.5, cw * 0.64), vh);
    ctx.globalAlpha = 1;
  }}
  function mark(i, color) {{
    ctx.strokeStyle = color;
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(x(i), pad.t);
    ctx.lineTo(x(i), pad.t + priceH);
    ctx.stroke();
    ctx.setLineDash([]);
  }}
  mark(hit.start_i, "#7eb6ff");
  mark(hit.peak_i, "#f0b429");
  ctx.fillStyle = "#8ea0b5";
  ctx.textAlign = "left";
  ctx.fillText(fmtTime(candles[0][0]), pad.l, h - 8);
  ctx.textAlign = "right";
  ctx.fillText(fmtTime(candles[n - 1][0]), w - pad.r, h - 8);
}}
const root = document.getElementById("list");
for (const hit of hits) {{
  const el = document.createElement("article");
  let retraceTxt = "у хая";
  if (hit.retrace >= 1) retraceTxt = "ниже базы";
  else if (hit.retrace > 0.08) retraceTxt = "откат " + Math.round(hit.retrace * 100) + "%";
  const volTxt = hit.vol_ratio > 0 ? "объём x" + hit.vol_ratio.toFixed(1) : "объём н/д";
  el.innerHTML = `
    <div class="head">
      <div class="sym">${{hit.symbol}}</div>
      <div class="gain">${{fmtPct(hit.gain)}}</div>
    </div>
    <div class="meta">
      <span class="tag ${{tagClass(hit.badge)}}">${{hit.badge}}</span>
      <span>от базы ${{hit.hours.toLocaleString("ru-RU", {{ maximumFractionDigits: 1 }})}} ч</span>
      <span>разгон ${{hit.impulse.toLocaleString("ru-RU", {{ maximumFractionDigits: 1 }})}} ч</span>
      <span>${{fmtPct(hit.speed)}} / ч</span>
      <span>закрытием ${{fmtPct(hit.held)}}</span>
      <span>${{retraceTxt}}</span>
      <span>оборот ${{fmtTurn(hit.turnover)}}</span>
      <span>24ч ${{fmtPct(hit.chg24)}}</span>
      <span>${{volTxt}}</span>
    </div>
    <canvas></canvas>
    <div class="legend">Зелёная зона — сам разгон. Синяя линия — последнее касание базы ${{fmtPx(hit.base)}}, жёлтая — хай ${{fmtPx(hit.peak)}}. Снизу оборот свечи.</div>
  `;
  root.appendChild(el);
  draw(el.querySelector("canvas"), hit);
}}
window.addEventListener("resize", () => {{
  document.querySelectorAll("article").forEach((el, i) => draw(el.querySelector("canvas"), hits[i]));
}});
</script>
</body>
</html>
"""


def select_hits(
    ranked: list[dict[str, Any]], min_gain: float, top: int
) -> list[dict[str, Any]]:
    qualified = [hit for hit in ranked if is_kol(hit, min_gain)]
    shown = qualified[:top]
    if len(shown) >= min(12, top):
        return shown
    seen = {hit["symbol"] for hit in shown}
    for hit in ranked:
        if hit["symbol"] in seen:
            continue
        shown.append(hit)
        seen.add(hit["symbol"])
        if len(shown) >= min(12, top):
            break
    return shown


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan USDT perps for 6–24h pumps")
    parser.add_argument("--exchange", choices=("bybit", "binance"), default="bybit")
    parser.add_argument("--min-gain", type=float, default=DEFAULT_MIN_GAIN)
    parser.add_argument("--min-turnover", type=float, default=DEFAULT_MIN_TURNOVER)
    parser.add_argument("--top", type=int, default=30)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parents[3] / "simulation" / "results" / "pump_koly" / "index.html",
    )
    args = parser.parse_args(argv)
    self_test()
    if args.self_test:
        print("self-test ok")
        return 0

    tickers = (
        fetch_bybit_tickers(args.min_turnover)
        if args.exchange == "bybit"
        else fetch_binance_tickers(args.min_turnover)
    )
    print(f"tickers {len(tickers)} exchange={args.exchange} min_turnover={args.min_turnover:.0f}")
    hits: list[dict[str, Any]] = []
    errors = 0
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(scan_symbol, args.exchange, meta) for meta in tickers]
        for fut in as_completed(futures):
            done += 1
            try:
                hit = fut.result()
            except Exception as exc:  # noqa: BLE001
                errors += 1
                if errors <= 5:
                    print(f"err {exc}")
                continue
            if hit is not None:
                hits.append(hit)
            if done % 40 == 0 or done == len(tickers):
                print(f"progress {done}/{len(tickers)} hits={len(hits)} errors={errors}")
    hits.sort(key=lambda item: item["gain"], reverse=True)
    shown = select_hits(hits, args.min_gain, args.top)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    generated = datetime.now(timezone.utc)
    html = render_html(
        shown,
        exchange=args.exchange,
        scanned=len(tickers),
        errors=errors,
        min_gain=args.min_gain,
        min_turnover=args.min_turnover,
        generated=generated,
    )
    args.out.write_text(html, encoding="utf-8")
    summary = {
        "exchange": args.exchange,
        "scanned": len(tickers),
        "measured": len(hits),
        "shown": len(shown),
        "errors": errors,
        "html": str(args.out),
        "top": [
            {
                "symbol": hit["symbol"],
                "gain_pct": round(hit["gain"] * 100, 2),
                "hours": round(hit["hours"], 2),
                "held_pct": round(hit["held"] * 100, 2),
                "retrace": round(hit["retrace"], 3),
                "turnover": round(hit["turnover"]),
                "badge": badge(hit, args.min_gain),
            }
            for hit in shown[:15]
        ],
    }
    args.out.with_suffix(".json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
