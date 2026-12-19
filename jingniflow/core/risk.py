# -*- coding: utf-8 -*-
"""无平台依赖的订单风控（状态按脱敏账户标识 + 交易日持久化）。"""

import datetime

from .order import SIDE_BUY, SIDE_SELL, normalize_side
from .state import load_state, mask_account_id, save_state

# 稳定的风控拒绝 reason code（同时保留可读 reason 文本以兼容旧调用方）。
REASON_CODES = {
    "kill_switch is active": "RISK_KILL_SWITCH",
    "invalid side": "RISK_INVALID_SIDE",
    "amount must be an integer": "RISK_AMOUNT_NOT_INT",
    "amount must be positive": "RISK_AMOUNT_NOT_POSITIVE",
    "price must be positive": "RISK_PRICE_NOT_POSITIVE",
    "A-share buy amount must be a multiple of 100": "RISK_BUY_LOT_SIZE",
    "amount exceeds max_order_amount": "RISK_MAX_ORDER_AMOUNT",
    "value exceeds max_order_value": "RISK_MAX_ORDER_VALUE",
    "daily order limit reached": "RISK_DAILY_ORDER_LIMIT",
    "duplicate order within repeat window": "RISK_DUPLICATE_WINDOW",
    "amount exceeds available position": "RISK_INSUFFICIENT_POSITION",
    "insufficient cash": "RISK_INSUFFICIENT_CASH",
    "duplicate ipo/batch key": "RISK_DUPLICATE_KEY",
}


def reason_code_for(reason):
    return REASON_CODES.get(reason, "RISK_OK" if reason == "ok" else "RISK_REJECTED")


class OrderCheckResult(dict):
    """结构化风控结果：``ok`` / ``reason`` / ``reason_code``。"""

    def __init__(self, ok, reason, reason_code=None, details=None):
        payload = {
            "ok": bool(ok),
            "reason": reason,
            "reason_code": reason_code or reason_code_for(reason),
        }
        if details:
            payload["details"] = dict(details)
        dict.__init__(self, payload)
        self.ok = bool(ok)
        self.reason = reason
        self.reason_code = payload["reason_code"]


def _as_datetime(value):
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, str):
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.datetime.strptime(value, fmt)
            except ValueError:
                continue
    return None


def _normalize_last(raw):
    result = {}
    for key, value in (raw or {}).items():
        if not isinstance(key, (list, tuple)) or len(key) != 4:
            continue
        normalized_key = (str(key[0]), str(key[1]), int(key[2]), float(key[3]))
        parsed = _as_datetime(value)
        if parsed is not None:
            result[normalized_key] = parsed
    return result


def _empty_state():
    return {
        "last": {},
        "date": None,
        "count": 0,
        "kill_switch": False,
        "ipo_keys": [],
        "batch_keys": [],
    }


def _state_key(context):
    """按 (平台, 脱敏账户标识, 交易日) 构造持久化键。"""
    return "{0}|{1}|{2}".format(
        getattr(context, "platform", "unknown"),
        mask_account_id(context.account_id()),
        context.trade_date(),
    )


def _state(context):
    state = getattr(context, "_jingni_risk_state", None)
    if state is None:
        persisted = load_state(_state_key(context))
        state = _empty_state()
        if persisted:
            state["last"] = _normalize_last(persisted.get("last"))
            state["date"] = persisted.get("date")
            try:
                state["count"] = int(persisted.get("count") or 0)
            except Exception:
                state["count"] = 0
            state["kill_switch"] = bool(persisted.get("kill_switch"))
            state["ipo_keys"] = list(persisted.get("ipo_keys") or [])
            state["batch_keys"] = list(persisted.get("batch_keys") or [])
        context._jingni_risk_state = state
    return state


def _save_state(context, state):
    save_state(_state_key(context), state)
    return state


def reload_state(context):
    """丢弃内存态并从持久化层重新加载（用于模拟进程重启）。"""
    if hasattr(context, "_jingni_risk_state"):
        delattr(context, "_jingni_risk_state")
    return _state(context)


def _to_float(value):
    try:
        return float(value)
    except Exception:
        return None


def _available_from_positions(positions, code):
    available = 0
    for item in positions or []:
        if str(item.get("code") or "") != str(code):
            continue
        available = int(item.get("available") or 0)
        break
    return max(0, available)


def _roll_day(context, state):
    day = context.trade_date()
    if state.get("date") != day:
        state["date"] = day
        state["count"] = 0
        state["last"] = {}
        state["ipo_keys"] = []
        state["batch_keys"] = []
        _save_state(context, state)


def check_order_detailed(
    context,
    code,
    side,
    amount,
    price=None,
    account=None,
    positions=None,
    now=None,
    record=True,
    check_sell_available=True,
):
    """下单前统一风控；返回 ``OrderCheckResult``（含 ``reason_code``）。"""
    config = context.config
    state = _state(context)
    if config.kill_switch or state.get("kill_switch"):
        return OrderCheckResult(False, "kill_switch is active")
    side = normalize_side(side)
    if side not in (SIDE_BUY, SIDE_SELL):
        return OrderCheckResult(False, "invalid side")
    try:
        amount = int(amount)
    except Exception:
        return OrderCheckResult(False, "amount must be an integer")
    if amount <= 0:
        return OrderCheckResult(False, "amount must be positive")
    price_value = _to_float(price)
    if price is not None and (price_value is None or price_value <= 0):
        return OrderCheckResult(False, "price must be positive")
    if side == SIDE_BUY and amount % 100 != 0:
        return OrderCheckResult(False, "A-share buy amount must be a multiple of 100")
    if config.max_order_amount is not None and amount > int(config.max_order_amount):
        return OrderCheckResult(False, "amount exceeds max_order_amount")
    if (
        side == SIDE_BUY
        and price_value is not None
        and config.max_order_value is not None
        and amount * price_value > float(config.max_order_value)
    ):
        return OrderCheckResult(False, "value exceeds max_order_value")

    _roll_day(context, state)
    if config.max_daily_orders is not None and state["count"] >= int(
        config.max_daily_orders
    ):
        return OrderCheckResult(False, "daily order limit reached")
    if config.repeat_window_seconds:
        key = (str(code), side, amount, price_value)
        now_value = now or context.now()
        last = state["last"].get(key)
        if last is not None:
            elapsed = (now_value - last).total_seconds()
            if elapsed < float(config.repeat_window_seconds):
                return OrderCheckResult(False, "duplicate order within repeat window")

    if side == SIDE_SELL and check_sell_available:
        available = _available_from_positions(positions, code)
        if amount > available:
            return OrderCheckResult(False, "amount exceeds available position")
    elif side == SIDE_BUY and account is not None and price_value is not None:
        cash = _to_float(account.get("available", account.get("cash")))
        if cash is not None and amount * price_value > cash:
            return OrderCheckResult(False, "insufficient cash")

    if record:
        state["count"] += 1
        if config.repeat_window_seconds and price_value is not None:
            state["last"][(str(code), side, amount, price_value)] = now or context.now()
        _save_state(context, state)
    return OrderCheckResult(True, "ok")


def check_order(
    context,
    code,
    side,
    amount,
    price=None,
    account=None,
    positions=None,
    now=None,
    record=True,
    check_sell_available=True,
):
    """下单前统一风控；返回 ``(ok, reason)``。"""
    result = check_order_detailed(
        context,
        code,
        side,
        amount,
        price,
        account=account,
        positions=positions,
        now=now,
        record=record,
        check_sell_available=check_sell_available,
    )
    return result["ok"], result["reason"]


def check_ipo_order(context, key, amount=None, price=None, record=True, now=None):
    """申购/新债的统一风控 + 幂等键；返回 ``OrderCheckResult``。"""
    config = context.config
    state = _state(context)
    if config.kill_switch or state.get("kill_switch"):
        return OrderCheckResult(False, "kill_switch is active")
    _roll_day(context, state)
    if config.max_daily_orders is not None and state["count"] >= int(
        config.max_daily_orders
    ):
        return OrderCheckResult(False, "daily order limit reached")
    item_key = str(key)
    if item_key in state["ipo_keys"]:
        return OrderCheckResult(
            False, "duplicate ipo/batch key", details={"key": item_key}
        )
    if amount is not None:
        value = _to_float(amount)
        if value is not None and config.max_order_amount is not None and value > int(
            config.max_order_amount
        ):
            return OrderCheckResult(False, "amount exceeds max_order_amount")
        price_value = _to_float(price)
        if (
            value is not None
            and price_value is not None
            and config.max_order_value is not None
            and value * price_value > float(config.max_order_value)
        ):
            return OrderCheckResult(False, "value exceeds max_order_value")
    if record:
        state["count"] += 1
        state["ipo_keys"].append(item_key)
        _save_state(context, state)
    return OrderCheckResult(True, "ok")


def check_batch_item(context, key, record=True, count_order=True):
    """批量操作（平仓/全撤）的幂等续跑检查；返回 ``OrderCheckResult``。"""
    config = context.config
    state = _state(context)
    if config.kill_switch or state.get("kill_switch"):
        return OrderCheckResult(False, "kill_switch is active")
    _roll_day(context, state)
    if config.max_daily_orders is not None and state["count"] >= int(
        config.max_daily_orders
    ):
        return OrderCheckResult(False, "daily order limit reached")
    item_key = str(key)
    if item_key in state["batch_keys"]:
        return OrderCheckResult(
            False, "duplicate ipo/batch key", details={"key": item_key}
        )
    if record:
        if count_order:
            state["count"] += 1
        state["batch_keys"].append(item_key)
        _save_state(context, state)
    return OrderCheckResult(True, "ok")


def calc_max_buy(account, price, lot_size=100):
    """按可用资金计算最大可买数量（整手向下取整）。"""
    cash = _to_float(account.get("available", account.get("cash"))) if account else 0
    price_value = _to_float(price)
    if not cash or not price_value or price_value <= 0:
        return 0
    return int((cash / price_value) / lot_size) * lot_size


def calc_max_sell(positions, code):
    """按统一持仓计算最大可卖数量。"""
    return _available_from_positions(positions, code)


def set_kill_switch(context, enabled=True):
    state = _state(context)
    state["kill_switch"] = bool(enabled)
    context.config.kill_switch = bool(enabled)
    _save_state(context, state)
    return state["kill_switch"]
