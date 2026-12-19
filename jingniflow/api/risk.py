# -*- coding: utf-8 -*-
"""风控 API。"""

from ..adapters import get_adapter
from ..core.config import RISK_CONFIG_FIELDS, apply_risk_update
from ..core.contract import normalize_code
from ..core.risk import calc_max_buy, calc_max_sell, check_order, set_kill_switch
from ..core.runtime import get_default_mode, resolve_context
from ..core.state import append_audit, get_audit_entries, mask_account_id, read_audit_log


def jingni_set_risk(
    config, trade_mode=None, context_data=None, authorization=None
):
    """更新当前运行上下文的风控配置（字段白名单 + 单向收紧 + 带外授权 + 审计）。

    - 只允许修改 ``RISK_CONFIG_FIELDS`` 中的风控字段；
    - 限额只能调小、重复窗口只能调大、kill switch 只能开启；
    - ``dry_run=False`` / ``kill_switch=False`` 需提供与环境变量
      ``JINGNI_RISK_AUTH_TOKEN`` 一致的带外授权凭据；
    - 每次实际变更写结构化审计日志，可用 ``jingni_risk_audit_log()`` 查询。
    """
    from ..core.config import RuntimeConfig

    context = resolve_context(trade_mode or get_default_mode(), context_data)
    if isinstance(config, RuntimeConfig):
        updates = dict(
            (key, getattr(config, key)) for key in sorted(RISK_CONFIG_FIELDS)
        )
    elif isinstance(config, dict):
        updates = config
    else:
        raise TypeError("config must be dict or RuntimeConfig")
    return apply_risk_update(
        context.config,
        updates,
        authorization=authorization,
        account_id=context.account_id(),
        platform=context.platform,
    )


def jingni_risk_audit_log():
    """返回本进程的结构化风控配置变更审计记录。"""
    return get_audit_entries()


def jingni_read_risk_audit_log(path=None):
    """读取落盘的风控审计日志（JSON Lines）。"""
    return read_audit_log(path)


def jingni_check_order(
    code,
    side,
    amount,
    price=None,
    trade_mode=None,
    context_data=None,
):
    """下单前风控检查，返回 ``(ok, reason)``。"""
    context = resolve_context(trade_mode or get_default_mode(), context_data)
    adapter = get_adapter(context, context.raw)
    account = adapter.get_account()
    positions = adapter.get_positions()
    return check_order(
        context,
        normalize_code(code),
        side,
        amount,
        price,
        account=account,
        positions=positions,
    )


def jingni_calc_max_buy(
    code,
    price=None,
    trade_mode=None,
    context_data=None,
):
    """按可用资金计算最大可买股数（100 股整手）。"""
    context = resolve_context(trade_mode or get_default_mode(), context_data)
    adapter = get_adapter(context, context.raw)
    if price is None:
        frame = adapter.get_history(normalize_code(code), "1d", 1)
        series = adapter.column(frame, "close")
        if len(series) == 0:
            return 0
        price = float(series.iloc[-1])
    return calc_max_buy(adapter.get_account(), price)


def jingni_calc_max_sell(code, trade_mode=None, context_data=None):
    """按统一持仓计算最大可卖股数。"""
    context = resolve_context(trade_mode or get_default_mode(), context_data)
    adapter = get_adapter(context, context.raw)
    return calc_max_sell(adapter.get_positions(), normalize_code(code))


def jingni_kill_switch(trade_mode=None, context_data=None, cancel_orders=True):
    """启用 kill switch：撤掉未完成委托并禁止后续下单（带审计）。"""
    context = resolve_context(trade_mode or get_default_mode(), context_data)
    old = bool(context.config.kill_switch)
    set_kill_switch(context, True)
    if not old:
        append_audit(
            {
                "event": "risk_config_change",
                "account_id": mask_account_id(context.account_id()),
                "platform": context.platform,
                "field": "kill_switch",
                "old": old,
                "new": True,
                "authorized": True,
                "source": "jingni_kill_switch",
            }
        )
    adapter = get_adapter(context, context.raw)
    count = 0
    if cancel_orders:
        count = adapter.cancel_all()
    print("[JINGNI_RISK] kill switch enabled; cancelled={0}".format(count))
    return count


def jingni_log(level, msg):
    print("[{0}] {1}".format(str(level).upper(), msg))
