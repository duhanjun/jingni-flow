# -*- coding: utf-8 -*-
"""风控状态持久化、配置变更审计与幂等台账。

按 ``(平台, 脱敏账户标识, 交易日)`` 落盘，进程"重启"后仍可恢复当日笔数、
重复下单窗口、kill switch 与批量/申购幂等台账。

- 落盘目录由环境变量 ``JINGNI_RISK_STATE_DIR`` 指定，默认 ``<cwd>/.jingniflow/risk-state``。
- 审计日志文件由环境变量 ``JINGNI_RISK_AUDIT_LOG`` 指定；未设置时只保留内存日志，
  不主动写文件（避免在受限平台产生意外副作用）。
- 账户标识一律经 SHA256 脱敏后再用于文件名、日志与台账，不落明文。
"""

import datetime
import hashlib
import io
import json
import os

MAX_AUDIT_ENTRIES = 500
_AUDIT_ENTRIES = []
_STATE_CACHE = {}
_OWNED_FILES = set()


def mask_account_id(account_id):
    """把账户标识脱敏为稳定、不可逆的短标识。"""
    if account_id is None or str(account_id).strip() == "":
        return "acct-unknown"
    digest = hashlib.sha256(str(account_id).encode("utf-8")).hexdigest()
    return "acct-" + digest[:10]


def state_dir():
    custom = os.environ.get("JINGNI_RISK_STATE_DIR")
    if custom:
        return custom
    return os.path.join(os.getcwd(), ".jingniflow", "risk-state")


def audit_log_path():
    return os.environ.get("JINGNI_RISK_AUDIT_LOG")


def state_file(key):
    safe = "".join(
        ch for ch in str(key) if ch.isalnum() or ch in ("-", "_", ".")
    )
    return os.path.join(state_dir(), "risk-" + safe + ".json")


def load_state(key):
    """读取持久化状态；不存在或损坏时返回 None。"""
    path = state_file(key)
    cached = _STATE_CACHE.get(path)
    if cached is not None:
        return dict(cached)
    if not os.path.exists(path):
        return None
    try:
        with io.open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            _STATE_CACHE[path] = dict(data)
            return dict(data)
    except Exception:
        pass
    return None


def save_state(key, data):
    """持久化状态（先写临时文件再原子替换）；返回规范化后的 dict。"""
    path = state_file(key)
    payload = dict(data)
    _STATE_CACHE[path] = payload
    _OWNED_FILES.add(path)
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        try:
            os.makedirs(directory)
        except Exception:
            return payload
    tmp = path + ".tmp"
    try:
        with io.open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(
                json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
            )
            handle.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
    return payload


def reset_runtime_state():
    """清空本进程缓存的状态与审计日志（供测试隔离使用）。"""
    global _AUDIT_ENTRIES
    _AUDIT_ENTRIES = []
    _STATE_CACHE.clear()
    for path in list(_OWNED_FILES):
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass
    _OWNED_FILES.clear()


def append_audit(entry):
    """写一条结构化审计记录（内存 + 可选文件）。"""
    record = dict(entry)
    record.setdefault(
        "ts",
        datetime.datetime.now(datetime.timezone.utc)
        .replace(tzinfo=None)
        .strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    record.setdefault("event", "risk_config_change")
    _AUDIT_ENTRIES.append(record)
    if len(_AUDIT_ENTRIES) > MAX_AUDIT_ENTRIES:
        del _AUDIT_ENTRIES[:-MAX_AUDIT_ENTRIES]
    path = audit_log_path()
    if path:
        directory = os.path.dirname(path)
        if directory and not os.path.isdir(directory):
            try:
                os.makedirs(directory)
            except Exception:
                return record
        try:
            with io.open(path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(
                    json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
                )
                handle.write("\n")
        except Exception:
            pass
    return record


def get_audit_entries():
    """返回当前进程的结构化审计记录副本。"""
    return [dict(item) for item in _AUDIT_ENTRIES]


def read_audit_log(path=None):
    """读取落盘的审计日志文件（JSON Lines）。"""
    target = path or audit_log_path()
    if not target or not os.path.exists(target):
        return []
    entries = []
    with io.open(target, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
    return entries


def batch_key(operation, identifier, account_id, trade_date):
    """构造批量操作的幂等键（含脱敏账户与交易日）。"""
    return "{0}|{1}|{2}|{3}".format(
        operation, mask_account_id(account_id), trade_date, identifier
    )


def load_batch_ledger():
    return load_state("batch-ledger") or {}


def save_batch_ledger(ledger):
    return save_state("batch-ledger", ledger)


def load_client_orders():
    return load_state("client-orders") or {}


def save_client_orders(orders):
    return save_state("client-orders", orders)
