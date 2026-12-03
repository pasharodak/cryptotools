"""Scale-in (распределение рисков) and the panel balance cap.

The loss step is the same stake PnL the exit monitor already uses for SL:
leveraged, before fees. Each add is one more unit of the opening stake.
After the fill the average entry moves, so the next add waits until the
position is again that far under water. The balance cap counts money already
in open trades plus the adds those trades are still allowed to make.
"""
from __future__ import annotations

from typing import Any


MIN_SCALE_IN_LOSS = 0.005
MAX_SCALE_IN_LOSS = 0.50
MIN_SCALE_IN_REPEATS = 1
MAX_SCALE_IN_REPEATS = 20
MIN_BALANCE_CAP = 1.0
MAX_BALANCE_CAP = 1_000_000.0

DEFAULT_SCALE_IN: dict[str, Any] = {
    "enabled": False,
    "loss": 0.10,
    "repeats": 1,
}
DEFAULT_BALANCE_CAP: dict[str, Any] = {
    "enabled": False,
    "amount": 100.0,
}


def _as_bool(value: Any, *, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0"):
        return value.strip().lower() in ("true", "1")
    raise ValueError(f"{label} must be a boolean")


def normalize_scale_in(raw: Any) -> dict[str, Any]:
    src = dict(DEFAULT_SCALE_IN)
    if isinstance(raw, dict):
        src.update(raw)
    enabled = _as_bool(src.get("enabled", False), label="scale_in enabled")
    try:
        loss = float(src.get("loss"))
        repeats = float(src.get("repeats"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("scale_in loss and repeats must be numbers") from exc
    if not (MIN_SCALE_IN_LOSS <= loss <= MAX_SCALE_IN_LOSS):
        raise ValueError(
            f"scale_in loss must be between {MIN_SCALE_IN_LOSS * 100:g}% "
            f"and {MAX_SCALE_IN_LOSS * 100:g}%"
        )
    if (
        not (MIN_SCALE_IN_REPEATS <= repeats <= MAX_SCALE_IN_REPEATS)
        or not repeats.is_integer()
    ):
        raise ValueError(
            f"scale_in repeats must be an integer between {MIN_SCALE_IN_REPEATS} "
            f"and {MAX_SCALE_IN_REPEATS}"
        )
    return {"enabled": enabled, "loss": loss, "repeats": int(repeats)}


def normalize_balance_cap(raw: Any) -> dict[str, Any]:
    src = dict(DEFAULT_BALANCE_CAP)
    if isinstance(raw, dict):
        src.update(raw)
    enabled = _as_bool(src.get("enabled", False), label="balance cap enabled")
    try:
        amount = float(src.get("amount") or 0)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("balance cap amount must be a number") from exc
    if amount < 0 or amount > MAX_BALANCE_CAP:
        raise ValueError(
            f"balance cap must be between 0 and {MAX_BALANCE_CAP:g} USDT"
        )
    if enabled and amount < MIN_BALANCE_CAP:
        raise ValueError(f"balance cap must be at least {MIN_BALANCE_CAP:g} USDT")
    return {"enabled": enabled, "amount": amount}


def scale_in_due(ratio: float, loss: float, adds_done: int, repeats: int) -> bool:
    """True when this position should take one more tranche."""
    try:
        pnl = float(ratio)
        step = float(loss)
        done = int(adds_done)
        times = int(repeats)
    except (TypeError, ValueError):
        return False
    if times < 1 or done >= times or done < 0 or step <= 0:
        return False
    return pnl <= -step


def unit_stake(stake_amount: float, adds_done: int, stored_unit: float | None) -> float:
    """Size of one add. Prefer the stake saved at the first fill."""
    try:
        if stored_unit is not None and float(stored_unit) > 0:
            return float(stored_unit)
    except (TypeError, ValueError):
        pass
    try:
        stake = float(stake_amount or 0)
        slots = max(1, int(adds_done) + 1)
    except (TypeError, ValueError):
        return 0.0
    if stake <= 0:
        return 0.0
    return stake / slots


def trade_commitment(
    *,
    stake_amount: float,
    adds_done: int,
    stored_unit: float | None,
    repeats: int,
    enabled: bool,
) -> float:
    """Stake already in the trade, plus adds it may still make."""
    try:
        stake = max(0.0, float(stake_amount or 0))
    except (TypeError, ValueError):
        stake = 0.0
    if not enabled:
        return stake
    unit = unit_stake(stake, adds_done, stored_unit)
    try:
        remaining = max(0, int(repeats) - int(adds_done))
    except (TypeError, ValueError):
        remaining = 0
    return stake + unit * remaining


def entry_commitment(stake: float, *, enabled: bool, repeats: int) -> float:
    """What a new trade reserves: the open plus every planned add."""
    try:
        amount = max(0.0, float(stake or 0))
    except (TypeError, ValueError):
        amount = 0.0
    if not enabled:
        return amount
    try:
        times = max(0, int(repeats))
    except (TypeError, ValueError):
        times = 0
    return amount * (1 + times)


def entry_block_reason(
    *,
    open_commitment: float,
    new_commitment: float,
    cap_amount: float,
    reserve: bool,
) -> str | None:
    """None when the new trade fits. A cent of float noise does not block."""
    try:
        need = float(open_commitment) + float(new_commitment)
        cap = float(cap_amount)
    except (TypeError, ValueError):
        return "ограничение по балансу: некорректная сумма"
    if need <= cap + 0.009:
        return None
    if reserve:
        return (
            f"ограничение по балансу {need:.2f}/{cap:.2f} USDT "
            f"(нет резерва на докупки открытых сделок)"
        )
    return f"ограничение по балансу {need:.2f}/{cap:.2f} USDT"


def stake_profit_ratio(
    entry: float,
    mark: float,
    leverage: float,
    *,
    is_short: bool,
) -> float:
    """Stake PnL of ``mark`` against one entry price. Leverage matches the SL/TP panel."""
    try:
        base = float(entry)
        px = float(mark)
        lev = max(float(leverage or 1.0), 1.0)
    except (TypeError, ValueError):
        return 0.0
    if base <= 0 or px <= 0:
        return 0.0
    if is_short:
        return ((base - px) / base) * lev
    return ((px - base) / base) * lev


def take_profit_price(
    entry: float,
    tp_ratio: float,
    leverage: float,
    *,
    is_short: bool,
) -> float | None:
    """Take-profit price from the first fill. Later adds do not move it."""
    try:
        rate = float(entry)
        ratio = float(tp_ratio)
        lev = max(float(leverage or 1.0), 1.0)
    except (TypeError, ValueError):
        return None
    if rate <= 0 or ratio <= 0:
        return None
    move = ratio / lev
    if move <= 0:
        return None
    return rate * (1 - move) if is_short else rate * (1 + move)


def stop_price(
    open_rate: float,
    sl_ratio: float,
    leverage: float,
    *,
    is_short: bool,
) -> float | None:
    """Absolute stop for this average. Same stake-% as the panel SL, new price."""
    try:
        rate = float(open_rate)
        ratio = float(sl_ratio)
        lev = max(float(leverage or 1.0), 1.0)
    except (TypeError, ValueError):
        return None
    if rate <= 0 or ratio >= 0:
        return None
    move = abs(ratio) / lev
    if move <= 0 or move >= 1:
        return None
    return rate * (1 + move) if is_short else rate * (1 - move)


def mark_from_ratio(
    open_rate: float,
    ratio: float,
    leverage: float,
    *,
    is_short: bool,
) -> float:
    """Mark that would produce ``ratio`` against ``open_rate`` (stake PnL)."""
    try:
        rate = float(open_rate)
        pnl = float(ratio)
        lev = max(float(leverage or 1.0), 1.0)
    except (TypeError, ValueError):
        return 0.0
    if rate <= 0:
        return 0.0
    if is_short:
        return rate * (1 - pnl / lev)
    return rate * (1 + pnl / lev)


def blend_open_rate(
    old_amount: float,
    old_rate: float,
    add_qty: float,
    add_price: float,
    *,
    old_stake: float = 0.0,
    add_stake: float = 0.0,
) -> float:
    """Position average after an add. Qty weights win; stake is the fallback."""
    try:
        qty0 = float(old_amount or 0)
        qty1 = float(add_qty or 0)
        rate0 = float(old_rate or 0)
        rate1 = float(add_price or 0)
    except (TypeError, ValueError):
        return 0.0
    if qty0 > 0 and qty1 > 0 and rate0 > 0 and rate1 > 0:
        return (qty0 * rate0 + qty1 * rate1) / (qty0 + qty1)
    try:
        stake0 = float(old_stake or 0)
        stake1 = float(add_stake or 0)
    except (TypeError, ValueError):
        stake0 = stake1 = 0.0
    if stake0 > 0 and stake1 > 0 and rate0 > 0 and rate1 > 0:
        return (stake0 * rate0 + stake1 * rate1) / (stake0 + stake1)
    return rate1 or rate0


def load_panel_budget(user_id: str, *, test: bool) -> dict[str, Any]:
    """Scale-in and balance cap for the main or test panel of this login."""
    import control.user_prefs as up

    if test:
        data = up.load_test_settings(user_id)
        scale_raw = {
            "enabled": data.get("scale_in_enabled", DEFAULT_SCALE_IN["enabled"]),
            "loss": data.get("scale_in_loss", DEFAULT_SCALE_IN["loss"]),
            "repeats": data.get("scale_in_repeats", DEFAULT_SCALE_IN["repeats"]),
        }
        cap_raw = {
            "enabled": data.get("balance_cap_enabled", DEFAULT_BALANCE_CAP["enabled"]),
            "amount": data.get("balance_cap_amount", DEFAULT_BALANCE_CAP["amount"]),
        }
    else:
        blob = up.load_bot_limits_payload(user_id)
        if not isinstance(blob, dict):
            blob = {}
        scale_raw = blob.get("strategy_scale_in")
        cap_raw = blob.get("strategy_balance_cap")
    try:
        scale = normalize_scale_in(scale_raw)
    except ValueError:
        scale = dict(DEFAULT_SCALE_IN)
    try:
        cap = normalize_balance_cap(cap_raw)
    except ValueError:
        cap = dict(DEFAULT_BALANCE_CAP)
    return {"scale_in": scale, "balance_cap": cap}
