# -*- coding: utf-8 -*-
"""打新与逆回购 API。

申购/新债的实际提交统一经过 ``core.risk.check_ipo_order``（含 kill switch、
每日笔数与按 `(脱敏账户, 交易日, 代码)` 的幂等键）；``kill_switch=True`` 时
在任何平台调用之前直接拒绝，不产生任何平台调用。dry_run 不消耗额度、不阻塞 sleep。
"""

from ..core.contract import normalize_code
from ..core.errors import JingniError, ValidationError
from ..core.risk import _state, check_ipo_order
from ..core.runtime import get_default_mode, platform_call, resolve_context


def _gm_account(context):
    return context.config.account_id or ""


def _qmt_ipo_data(context, kind):
    raw = context.raw
    if raw is not None and hasattr(raw, "get_ipo_data"):
        return raw.get_ipo_data(kind)
    return platform_call("get_ipo_data", kind)


def _risk_failure(result):
    return {
        "ok": False,
        "reason": result["reason"],
        "reason_code": result["reason_code"],
    }


def _kill_switch_failure(context):
    state = _state(context)
    if context.config.kill_switch or state.get("kill_switch"):
        return {
            "_failure": {
                "ok": False,
                "reason": "kill_switch is active",
                "reason_code": "RISK_KILL_SWITCH",
            }
        }
    return None


def _platform_failure(exc):
    return {
        "_failure": {
            "ok": False,
            "reason_code": getattr(exc, "reason_code", "PLATFORM_CALL_FAILED"),
            "api": getattr(exc, "api", None),
        }
    }


def jingni_subscribe_new_stock(
    context_data, blacklist=None, dry_run=None, trade_mode=None
):
    """申购新股；返回 ``{code: status}``，风控拒绝项为结构化失败 dict。"""
    context = resolve_context(trade_mode or get_default_mode(), context_data)
    blocked = _kill_switch_failure(context)
    if blocked:
        return blocked
    effective_dry_run = context.config.dry_run if dry_run is None else bool(dry_run)
    result = {}
    try:
        if context.platform == "goldminer":
            data = platform_call(
                "ipo_get_instruments", 1010, account_id=_gm_account(context), df=False
            )
            for item in data or []:
                code = item.get("symbol")
                if not code or (blacklist and code in blacklist):
                    continue
                check = check_ipo_order(
                    context,
                    "stock|" + str(code),
                    amount=item.get("max_vol", 0),
                    price=item.get("price", 0),
                    record=not effective_dry_run,
                )
                if not check["ok"]:
                    result[code] = _risk_failure(check)
                    continue
                if effective_dry_run:
                    result[code] = "dry_run"
                    continue
                platform_call(
                    "ipo_buy",
                    code,
                    item.get("max_vol", 0),
                    item.get("price", 0),
                    account_id=_gm_account(context),
                )
                result[code] = "submitted"
        elif context.platform == "ptrade":
            markets = (0, 1, 2, 3)
            for market_type in markets:
                check = check_ipo_order(
                    context,
                    "stock|market|" + str(market_type),
                    record=not effective_dry_run,
                )
                if not check["ok"]:
                    result[str(market_type)] = _risk_failure(check)
                    continue
                if effective_dry_run:
                    result[str(market_type)] = "dry_run"
                    continue
                kwargs = {"market_type": market_type}
                if blacklist:
                    kwargs["black_stocks"] = blacklist
                result[str(market_type)] = platform_call("ipo_stocks_order", **kwargs)
        elif context.platform == "qmt":
            data = _qmt_ipo_data(context, "STOCK")
            for code, item in (data or {}).items():
                if blacklist and code in blacklist:
                    continue
                check = check_ipo_order(
                    context,
                    "stock|" + str(code),
                    amount=item.get("maxPurchaseNum", 0),
                    price=item.get("issuePrice", 0),
                    record=not effective_dry_run,
                )
                if not check["ok"]:
                    result[code] = _risk_failure(check)
                    continue
                if effective_dry_run:
                    result[code] = "dry_run"
                    continue
                account = context.account_id()
                if not account:
                    raise JingniError("QMT account is not configured")
                platform_call(
                    "passorder",
                    23,
                    1101,
                    str(account),
                    normalize_code(code, "qmt"),
                    11,
                    float(item.get("issuePrice", 0)),
                    int(item.get("maxPurchaseNum", 0)),
                    "",
                    2,
                    "",
                    context.raw,
                )
                result[code] = "submitted"
        else:
            raise ValidationError("unsupported platform: {0}".format(context.platform))
    except Exception as exc:
        print("[JINGNI_ORDER_ERROR] new stock failed: {0}".format(
            getattr(exc, "reason_code", "PLATFORM_CALL_FAILED")
        ))
        result.update(_platform_failure(exc))
    return result


def jingni_subscribe_new_bond(
    context_data, blacklist=None, dry_run=None, trade_mode=None
):
    """申购新债/可转债；返回 ``{code: status}``，风控拒绝项为结构化失败 dict。"""
    context = resolve_context(trade_mode or get_default_mode(), context_data)
    blocked = _kill_switch_failure(context)
    if blocked:
        return blocked
    effective_dry_run = context.config.dry_run if dry_run is None else bool(dry_run)
    result = {}
    try:
        if context.platform == "goldminer":
            data = platform_call(
                "ipo_get_instruments", 1030, account_id=_gm_account(context), df=False
            )
            for item in data or []:
                code = item.get("symbol")
                if not code or (blacklist and code in blacklist):
                    continue
                check = check_ipo_order(
                    context,
                    "bond|" + str(code),
                    amount=item.get("max_vol", 0),
                    price=item.get("price", 0),
                    record=not effective_dry_run,
                )
                if not check["ok"]:
                    result[code] = _risk_failure(check)
                    continue
                if effective_dry_run:
                    result[code] = "dry_run"
                    continue
                platform_call(
                    "ipo_buy",
                    code,
                    item.get("max_vol", 0),
                    item.get("price", 0),
                    account_id=_gm_account(context),
                )
                result[code] = "submitted"
        elif context.platform == "ptrade":
            check = check_ipo_order(
                context, "bond|market|4", record=not effective_dry_run
            )
            if not check["ok"]:
                result["4"] = _risk_failure(check)
            elif effective_dry_run:
                result["4"] = "dry_run"
            else:
                kwargs = {"market_type": 4}
                if blacklist:
                    kwargs["black_stocks"] = blacklist
                result["4"] = platform_call("ipo_stocks_order", **kwargs)
        elif context.platform == "qmt":
            data = _qmt_ipo_data(context, "BOND")
            for code, item in (data or {}).items():
                if blacklist and code in blacklist:
                    continue
                check = check_ipo_order(
                    context,
                    "bond|" + str(code),
                    amount=item.get("maxPurchaseNum", 0),
                    price=item.get("issuePrice", 0),
                    record=not effective_dry_run,
                )
                if not check["ok"]:
                    result[code] = _risk_failure(check)
                    continue
                if effective_dry_run:
                    result[code] = "dry_run"
                    continue
                account = context.account_id()
                if not account:
                    raise JingniError("QMT account is not configured")
                platform_call(
                    "passorder",
                    23,
                    1101,
                    str(account),
                    normalize_code(code, "qmt"),
                    11,
                    float(item.get("issuePrice", 0)),
                    int(item.get("maxPurchaseNum", 0)),
                    "",
                    2,
                    "",
                    context.raw,
                )
                result[code] = "submitted"
        else:
            raise ValidationError("unsupported platform: {0}".format(context.platform))
    except Exception as exc:
        print("[JINGNI_ORDER_ERROR] new bond failed: {0}".format(
            getattr(exc, "reason_code", "PLATFORM_CALL_FAILED")
        ))
        result.update(_platform_failure(exc))
    return result
