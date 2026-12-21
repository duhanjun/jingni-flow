# -*- coding: utf-8 -*-
"""运行配置与风控边界。"""

import os

from .errors import RiskRejected, ValidationError
from .state import append_audit, mask_account_id

# 允许经 jingni_set_risk 运行时调整的字段白名单（其余字段只能在初始化时设定）。
RISK_CONFIG_FIELDS = frozenset(
    (
        "dry_run",
        "kill_switch",
        "max_order_amount",
        "max_order_value",
        "max_daily_orders",
        "repeat_window_seconds",
    )
)
# 需要带外授权才能放宽的字段。
OUT_OF_BAND_FIELDS = frozenset(("dry_run", "kill_switch"))
# 带外授权凭据环境变量：由部署/运维在进程外注入，不在策略代码里给默认值。
OUT_OF_BAND_ENV = "JINGNI_RISK_AUTH_TOKEN"

# 单向收紧：限额类只允许调小，重复窗口只允许调大。
_TIGHTEN_LOWER = frozenset(
    ("max_order_amount", "max_order_value", "max_daily_orders")
)
_TIGHTEN_UPPER = frozenset(("repeat_window_seconds",))


def out_of_band_authorized(token):
    """校验带外授权凭据；未配置环境变量时任何 token 都不生效。"""
    expected = os.environ.get(OUT_OF_BAND_ENV)
    return bool(token) and bool(expected) and str(token) == str(expected)


def _coerce_risk_value(key, value):
    if key in ("dry_run", "kill_switch"):
        return bool(value)
    if key in _TIGHTEN_LOWER:
        try:
            number = float(value)
        except Exception:
            raise ValidationError("risk config {0} must be numeric".format(key))
        if number < 0:
            raise ValidationError("risk config {0} must be non-negative".format(key))
        return int(number) if key != "max_order_value" else number
    if key in _TIGHTEN_UPPER:
        try:
            number = float(value)
        except Exception:
            raise ValidationError("risk config {0} must be numeric".format(key))
        if number < 0:
            raise ValidationError("risk config {0} must be non-negative".format(key))
        return number
    return value


def apply_risk_update(
    config, updates, authorization=None, account_id=None, platform=None
):
    """按白名单与单向收紧语义应用风控配置变更，并写结构化审计日志。

    返回变更清单 ``[{"field", "old", "new", "authorized"}]``；
    任何越权或放宽均抛 ``RiskRejected``，且不做部分写入。
    """
    if not isinstance(updates, dict):
        raise ValidationError("risk config must be a dict")
    unknown = sorted(set(str(key) for key in updates) - set(RISK_CONFIG_FIELDS))
    if unknown:
        raise ValidationError(
            "risk config fields not allowed: {0}".format(", ".join(unknown))
        )
    authorized = out_of_band_authorized(authorization)
    staged = []
    for key, raw_value in updates.items():
        old = getattr(config, key)
        new = _coerce_risk_value(key, raw_value)
        relaxing = False
        if key == "dry_run" and old is True and new is False:
            relaxing = True
        elif key == "kill_switch" and old is True and new is False:
            relaxing = True
        elif key in _TIGHTEN_LOWER and float(new) > float(old):
            relaxing = True
        elif key in _TIGHTEN_UPPER and float(new) < float(old):
            relaxing = True
        if relaxing and not authorized:
            code = (
                "RISK_AUTH_REQUIRED"
                if key in OUT_OF_BAND_FIELDS
                else "RISK_TIGHTEN_ONLY"
            )
            raise RiskRejected(
                "risk config relaxation of {0} requires out-of-band authorization".format(
                    key
                ),
                reason_code=code,
                details={
                    "field": key,
                    "old": old,
                    "requested": new,
                    "account_id": mask_account_id(account_id),
                },
            )
        if new != old:
            staged.append((key, old, new))
    changes = []
    for key, old, new in staged:
        setattr(config, key, new)
        entry = {
            "event": "risk_config_change",
            "account_id": mask_account_id(account_id),
            "platform": platform,
            "field": key,
            "old": old,
            "new": new,
            "authorized": authorized,
        }
        append_audit(entry)
        changes.append(
            {
                "field": key,
                "old": old,
                "new": new,
                "authorized": authorized,
                "account_id": entry["account_id"],
            }
        )
    return changes


class RuntimeConfig(object):
    """一次策略运行的配置；默认值按 D7 的安全口径。"""

    def __init__(
        self,
        account_id=None,
        account_type="stock",
        dry_run=True,
        max_order_amount=100000,
        max_order_value=1000000.0,
        max_daily_orders=100,
        repeat_window_seconds=3,
        log_level="INFO",
        legacy=False,
        kill_switch=False,
        platform_timeout_seconds=10.0,
        platform_max_retries=2,
        platform_retry_backoff_seconds=0.1,
        platform_failure_threshold=5,
        platform_circuit_reset_seconds=30.0,
    ):
        self.account_id = account_id
        self.account_type = account_type
        self.dry_run = bool(dry_run)
        self.max_order_amount = max_order_amount
        self.max_order_value = max_order_value
        self.max_daily_orders = max_daily_orders
        self.repeat_window_seconds = repeat_window_seconds
        self.log_level = log_level
        self.legacy = bool(legacy)
        self.kill_switch = bool(kill_switch)
        # 外部调用治理（超时/有限重试/熔断）。
        self.platform_timeout_seconds = float(platform_timeout_seconds)
        self.platform_max_retries = max(0, int(platform_max_retries))
        self.platform_retry_backoff_seconds = max(
            0.0, float(platform_retry_backoff_seconds)
        )
        self.platform_failure_threshold = max(1, int(platform_failure_threshold))
        self.platform_circuit_reset_seconds = max(
            0.0, float(platform_circuit_reset_seconds)
        )

    def update(self, **kwargs):
        for key, value in kwargs.items():
            if hasattr(self, key):
                setattr(self, key, value)
        return self

    def as_dict(self):
        return {
            "account_id": self.account_id,
            "account_type": self.account_type,
            "dry_run": self.dry_run,
            "max_order_amount": self.max_order_amount,
            "max_order_value": self.max_order_value,
            "max_daily_orders": self.max_daily_orders,
            "repeat_window_seconds": self.repeat_window_seconds,
            "log_level": self.log_level,
            "legacy": self.legacy,
            "kill_switch": self.kill_switch,
            "platform_timeout_seconds": self.platform_timeout_seconds,
            "platform_max_retries": self.platform_max_retries,
            "platform_retry_backoff_seconds": self.platform_retry_backoff_seconds,
            "platform_failure_threshold": self.platform_failure_threshold,
            "platform_circuit_reset_seconds": self.platform_circuit_reset_seconds,
        }
