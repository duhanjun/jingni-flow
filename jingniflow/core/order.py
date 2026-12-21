# -*- coding: utf-8 -*-
"""统一订单对象与状态映射。"""

import datetime

ORDER_STATUSES = (
    "PENDING",
    "PARTIAL",
    "FILLED",
    "CANCELED",
    "REJECTED",
    "EXPIRED",
    "UNKNOWN",
)

SIDE_BUY = "BUY"
SIDE_SELL = "SELL"

# 终态不可逆：不得从 FILLED/CANCELED/REJECTED/EXPIRED 回退到 PENDING/PARTIAL。
TERMINAL_STATUSES = frozenset(("FILLED", "CANCELED", "REJECTED", "EXPIRED"))

# 显式状态转移表（行=当前状态，列=允许的下一状态）。
ALLOWED_TRANSITIONS = {
    "PENDING": frozenset(
        ("PENDING", "PARTIAL", "FILLED", "CANCELED", "REJECTED", "EXPIRED", "UNKNOWN")
    ),
    "PARTIAL": frozenset(
        ("PARTIAL", "FILLED", "CANCELED", "REJECTED", "EXPIRED", "UNKNOWN")
    ),
    "FILLED": frozenset(("FILLED",)),
    "CANCELED": frozenset(("CANCELED",)),
    "REJECTED": frozenset(("REJECTED",)),
    "EXPIRED": frozenset(("EXPIRED",)),
    "UNKNOWN": frozenset(
        ("UNKNOWN", "PENDING", "PARTIAL", "FILLED", "CANCELED", "REJECTED", "EXPIRED")
    ),
}


def is_terminal(status):
    return status in TERMINAL_STATUSES


def can_transition(old_status, new_status):
    """判断状态转移是否合法；终态只保持自身，不接受回退。"""
    old = old_status if old_status in ORDER_STATUSES else "UNKNOWN"
    new = new_status if new_status in ORDER_STATUSES else "UNKNOWN"
    return new in ALLOWED_TRANSITIONS.get(old, ALLOWED_TRANSITIONS["UNKNOWN"])


def _seq_of(value):
    if value is None:
        return None
    try:
        return int(value)
    except Exception:
        return None


def apply_status_report(order, status, updated_at=None, seq=None):
    """按转移表与单调回报序号/时间合并一条回报。

    返回 ``(order, accepted)``；乱序/终态回退时返回原订单且 ``accepted=False``。
    """
    target = status if status in ORDER_STATUSES else "UNKNOWN"
    current = order.get("status") if isinstance(order, dict) else "UNKNOWN"
    if not can_transition(current, target):
        return order, False
    new_seq = _seq_of(seq)
    old_seq = _seq_of(order.get("report_seq")) if isinstance(order, dict) else None
    if old_seq is not None and new_seq is not None and new_seq < old_seq:
        return order, False
    if updated_at is not None:
        old_updated = order.get("updated_at") if isinstance(order, dict) else None
        if old_updated is not None and str(updated_at) < str(old_updated):
            return order, False
    result = dict(order) if isinstance(order, dict) else make_order("unknown")
    result["status"] = target
    if updated_at is not None:
        result["updated_at"] = updated_at
    if new_seq is not None:
        result["report_seq"] = new_seq
    return result, target != current


def merge_order_reports(orders):
    """按平台委托号去重并应用终态不可逆/单调状态合并（保留最新回报）。"""
    merged = {}
    sequence = []
    for order in orders or []:
        if not isinstance(order, dict):
            continue
        key = order.get("platform_order_id") or order.get("order_ref") or id(order)
        if key in merged:
            updated, accepted = apply_status_report(
                merged[key],
                order.get("status"),
                updated_at=order.get("updated_at"),
                seq=order.get("report_seq"),
            )
            merged[key] = updated
            if accepted and order.get("filled") is not None:
                try:
                    merged[key]["filled"] = max(
                        int(merged[key].get("filled") or 0), int(order.get("filled") or 0)
                    )
                except Exception:
                    pass
            continue
        merged[key] = dict(order)
        sequence.append(key)
    return [merged[key] for key in sequence]


class OrderRef(dict):
    """类型化订单引用：区分柜台确认的 ``platform_order_id`` 与 ``remark``。

    保持 dict 兼容（仅写入非 None 字段），因此旧代码 ``ref["id"]`` 与
    ``ref == {"platform": ..., "id": ...}`` 仍可用；新增 ``.is_confirmed``、
    ``.platform_order_id``、``.client_order_id`` 属性供撤单与对账判定。
    """

    def __init__(
        self,
        platform=None,
        platform_order_id=None,
        remark=None,
        client_order_id=None,
        explicit_id=None,
    ):
        payload = {}
        if platform is not None:
            payload["platform"] = platform
        if platform_order_id is not None:
            payload["id"] = str(platform_order_id)
        if remark is not None:
            payload["remark"] = str(remark)
        if client_order_id is not None:
            payload["client_order_id"] = str(client_order_id)
        dict.__init__(self, payload)
        self.platform = platform
        self.platform_order_id = (
            None if platform_order_id is None else str(platform_order_id)
        )
        self.remark = None if remark is None else str(remark)
        self.client_order_id = (
            None if client_order_id is None else str(client_order_id)
        )
        # 裸字符串/remark 转换来的 id 并非柜台确认号，禁止直接用于撤单。
        self.explicit_id = (
            bool(platform_order_id) if explicit_id is None else bool(explicit_id)
        )

    @property
    def is_confirmed(self):
        """是否持有显式确认的柜台委托号（可安全用于撤单）。"""
        return self.explicit_id and bool(self.platform_order_id)

    def copy(self):
        return OrderRef(
            self.platform,
            self.platform_order_id,
            self.remark,
            self.client_order_id,
            explicit_id=self.explicit_id,
        )

_GM_STATUS = {
    0: "PENDING",  # Unknown/尚未回报，按待处理展示
    1: "PENDING",  # New
    2: "PARTIAL",  # PartiallyFilled
    3: "FILLED",  # Filled
    5: "CANCELED",  # Canceled
    6: "PENDING",  # PendingCancel
    8: "REJECTED",  # Rejected
    9: "UNKNOWN",  # Suspended
    10: "PENDING",  # PendingNew
    12: "EXPIRED",  # Expired
    15: "PENDING",  # PendingTrigger
    16: "PENDING",  # Triggered
}

_QMT_STATUS = {
    48: "PENDING",
    49: "PENDING",
    50: "PENDING",
    51: "PENDING",
    52: "PARTIAL",
    53: "CANCELED",
    54: "CANCELED",
    55: "PARTIAL",
    56: "FILLED",
    57: "REJECTED",
}

_PTRADE_STATUS = {
    "0": "PENDING",  # 未报
    "1": "PENDING",  # 待报
    "2": "PENDING",  # 已报
    "3": "PENDING",  # 已报待撤
    "4": "PARTIAL",  # 部成待撤
    "5": "CANCELED",  # 部撤
    "6": "CANCELED",  # 已撤
    "7": "PARTIAL",  # 部成
    "8": "FILLED",  # 已成
    "9": "REJECTED",  # 废单
    "+": "PENDING",  # 已受理
    "-": "PENDING",  # 已确认
}

_GM_STATUS_NAMES = {
    "ORDERSTATUS_NEW": "PENDING",
    "ORDERSTATUS_PARTIALLYFILLED": "PARTIAL",
    "ORDERSTATUS_FILLED": "FILLED",
    "ORDERSTATUS_CANCELED": "CANCELED",
    "ORDERSTATUS_REJECTED": "REJECTED",
    "ORDERSTATUS_EXPIRED": "EXPIRED",
}


def normalize_side(value):
    """把平台方向值/文本统一为 BUY/SELL。"""
    if value is None:
        return None
    text = str(value).strip().upper()
    if text in ("BUY", "B", "买", "买入", "23", "1", "ORDER_SIDE_BUY", "ORDERSIDE_BUY"):
        return SIDE_BUY
    if text in ("SELL", "S", "卖", "卖出", "24", "2", "ORDER_SIDE_SELL", "ORDERSIDE_SELL"):
        return SIDE_SELL
    return None


def normalize_status(platform, value):
    """平台状态码转统一枚举；未知返回 UNKNOWN，不猜测。"""
    if value is None:
        return "UNKNOWN"
    if isinstance(value, str):
        text = value.strip().upper()
        if text in ORDER_STATUSES:
            return text
        if platform == "ptrade" and text in _PTRADE_STATUS:
            return _PTRADE_STATUS[text]
        if platform == "goldminer" and text in _GM_STATUS_NAMES:
            return _GM_STATUS_NAMES[text]
        if text.isdigit():
            value = int(text)
        else:
            # 掘金可能返回 OrderStatus_New 这类常量名。
            for candidate in ORDER_STATUSES:
                if text.endswith(candidate):
                    return candidate
            return "UNKNOWN"
    try:
        number = int(value)
    except Exception:
        return "UNKNOWN"
    if platform == "goldminer":
        return _GM_STATUS.get(number, "UNKNOWN")
    if platform == "qmt":
        return _QMT_STATUS.get(number, "UNKNOWN")
    if platform == "ptrade":
        return _PTRADE_STATUS.get(str(number), "UNKNOWN")
    return "UNKNOWN"


def order_ref(
    platform, platform_id=None, remark=None, client_order_id=None
):
    """构造统一订单引用（类型化 OrderRef，兼容旧 dict 比较）。"""
    return OrderRef(platform, platform_id, remark, client_order_id)


def coerce_order_ref(value):
    """接受 OrderRef/dict/字符串，返回类型化的 OrderRef。"""
    if value is None:
        return None
    if isinstance(value, OrderRef):
        return value
    if isinstance(value, dict):
        if "order_ref" in value:
            return coerce_order_ref(value["order_ref"])
        platform_order_id = value.get("id")
        if platform_order_id is None:
            platform_order_id = value.get("platform_order_id")
        return OrderRef(
            value.get("platform"),
            platform_order_id,
            value.get("remark"),
            value.get("client_order_id"),
        )
    # 裸字符串/数字保持旧契约 ["id"]，但标记 explicit_id=False：
    # 撤单时按 remark 处理，绝不直接把它当柜台委托号提交。
    text = str(value)
    return OrderRef(None, text, text, None, explicit_id=False)


def make_order(
    platform,
    platform_id=None,
    code=None,
    side=None,
    price=None,
    amount=None,
    filled=0,
    status=None,
    status_code=None,
    created_at=None,
    updated_at=None,
    remark=None,
    raw=None,
    client_order_id=None,
):
    """构造统一订单字典。"""
    return {
        "order_ref": order_ref(platform, platform_id, remark, client_order_id),
        "platform_order_id": None if platform_id is None else str(platform_id),
        "client_order_id": None if client_order_id is None else str(client_order_id),
        "code": code,
        "side": normalize_side(side),
        "price": _to_float(price),
        "amount": _to_int(amount),
        "filled": _to_int(filled),
        "status": normalize_status(platform, status),
        "status_code": status_code if status_code is not None else status,
        "created_at": created_at,
        "updated_at": updated_at,
        "remark": remark,
        "raw": raw,
    }


def make_client_order_id(platform, code, side, amount, price, seed=None):
    """生成客户端幂等键（下单 remark / 对账主键）。"""
    import datetime
    import hashlib

    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S%f")
    raw = "{0}|{1}|{2}|{3}|{4}|{5}|{6}".format(
        seed or stamp, platform, code, side, amount, price, stamp
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return "jnf-{0}".format(digest)


def _to_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except Exception:
        return None


def _to_int(value):
    if value is None:
        return None
    try:
        return int(float(value))
    except Exception:
        return None


def ref_matches(order, ref):
    """判断订单是否匹配某个 OrderRef/字符串。"""
    if ref is None:
        return True
    target = coerce_order_ref(ref)
    if isinstance(target, str):
        target = order_ref(None, target, None)
    if not isinstance(target, dict):
        return False
    order_id = str(order.get("platform_order_id") or "")
    order_remark = str(order.get("remark") or "")
    target_id = str(target.get("id") or "")
    target_remark = str(target.get("remark") or "")
    if target_id and target_id == order_id:
        return True
    if target_remark and target_remark == order_remark:
        return True
    return False


def now_text(value=None):
    value = value or datetime.datetime.now()
    return value.strftime("%Y-%m-%d %H:%M:%S")
