# -*- coding: utf-8 -*-
"""运行上下文、平台 API 解析与外部调用治理。

三家平台的 API 都不是可以稳定 import 的普通包：
- 掘金通过 ``gm.api`` 注入；
- QMT 在策略模块的全局命名空间中注入；
- PTrade 在策略模块的全局命名空间中注入。

因此这里用一个 ``platform_call`` 解析器：优先当前模块全局，
其次 ``__main__`` 全局，再次显式注册表（测试/嵌入场景），最后尝试
``gm.api``。单文件发行物被复制到策略尾部时，前两种方式即可工作。

在解析之后统一施加：错误分类、超时、仅限查询类的有限重试、熔断。
报单/撤单/申购类调用禁止自动重试，避免重复报单。
"""

import collections
import datetime
import time
import weakref

try:
    import queue
    import threading
except ImportError:
    queue = None
    threading = None

from .config import RuntimeConfig
from .contract import normalize_platform
from .errors import (
    JingniError,
    PlatformApiMissing,
    PlatformCallError,
    PlatformCallTimeout,
    PlatformCircuitOpen,
)
from .state import reset_runtime_state


DEFAULT_MODE = "软件名称"
_PLATFORM_APIS = {}
MAX_CONTEXT_CACHE = 64
_CONTEXT_CACHE = None
_GOVERNANCE = {"config": RuntimeConfig()}
_PLATFORM_CIRCUIT = {"failures": 0, "opened_at": None, "last_error": None}

# 报单/撤单/申购类：严禁自动重试。
_ORDER_APIS = frozenset(
    (
        "passorder",
        "order",
        "order_volume",
        "order_market",
        "order_cancel",
        "order_cancel_all",
        "cancel",
        "cancel_order",
        "cancel_order_ex",
        "ipo_buy",
        "ipo_stocks_order",
    )
)
# 只读查询类：允许有限重试（仅在瞬时错误时）。
_RETRYABLE_QUERY_APIS = frozenset(
    (
        "get_orders",
        "get_trade_detail_data",
        "get_last_order_id",
        "get_value_by_order_id",
        "get_execution_reports",
        "get_positions",
        "get_account",
        "get_market_data_ex",
        "get_full_tick",
        "get_instrument_detail",
        "get_trading_dates",
        "get_trading_dates_by_year",
        "get_trade_days",
        "get_next_n_trading_dates",
        "get_history",
        "get_price",
        "get_snapshot",
        "get_stock_info",
        "get_stock_status",
        "get_ipo_data",
        "ipo_get_instruments",
        "history_n",
        "current",
        "is_trade",
        "timetag_to_datetime",
    )
)
_TRANSIENT_TOKENS = (
    "timeout",
    "timed out",
    "busy",
    "temporar",
    "connection",
    "network",
    "throttl",
    "rate limit",
)


class _ContextCache(object):
    """有上界的上下文缓存：弱引用 + 显式句柄 + ``id()`` 复用校验。"""

    def __init__(self, max_entries=MAX_CONTEXT_CACHE):
        self.max_entries = max_entries
        self._entries = collections.OrderedDict()

    def get(self, platform, raw):
        if raw is None:
            return None
        key = (platform, id(raw))
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry["raw_ref"] is not None:
            if entry["raw_ref"]() is not raw:
                del self._entries[key]
                return None
        elif entry.get("raw") is not raw:
            del self._entries[key]
            return None
        context_ref = entry["context_ref"]
        context = context_ref() if context_ref is not None else None
        if context is None:
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return context

    def put(self, platform, raw, context):
        if raw is None:
            return
        key = (platform, id(raw))
        try:
            raw_ref = weakref.ref(raw)
            self._entries[key] = {
                "raw_ref": raw_ref,
                "context_ref": weakref.ref(context),
            }
        except TypeError:
            # 不可弱引用的 raw（str/int/tuple 等）：缓存本身持有 raw，
            # 使其 id 在条目存活期间不会被复用。
            self._entries[key] = {
                "raw_ref": None,
                "raw": raw,
                "context_ref": None,
                "context": context,
            }
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def clear(self):
        self._entries.clear()

    def size(self):
        return len(self._entries)


_CONTEXT_CACHE = _ContextCache(MAX_CONTEXT_CACHE)


def context_cache_size():
    return _CONTEXT_CACHE.size()


def clear_context_cache():
    _CONTEXT_CACHE.clear()


def python_version_text():
    """返回 Python 版本文本；PTrade 禁用系统模块，失败时降级为 unknown。"""
    try:
        return __import__("platform").python_version()
    except Exception:
        return "unknown"


def _main_namespace():
    """返回策略主模块命名空间；单文件模式下就是当前 globals。"""
    if "__name__" in globals() and globals().get("__name__") == "__main__":
        return globals()
    try:
        main = __import__("__main__")
    except Exception:
        return globals()
    return getattr(main, "__dict__", None) or globals()


def set_default_mode(mode):
    global DEFAULT_MODE
    DEFAULT_MODE = normalize_platform(mode) or mode
    return DEFAULT_MODE


def get_default_mode():
    """读取策略模块的 trade_mode；兼容旧全局变量。"""
    current = globals().get("trade_mode")
    if current and current != "软件名称":
        return normalize_platform(current)
    main = _main_namespace()
    value = main.get("trade_mode")
    if value and value != "软件名称":
        return normalize_platform(value)
    return normalize_platform(DEFAULT_MODE) or DEFAULT_MODE


def register_api(mapping):
    """注册平台函数表，主要用于测试或嵌入式运行。"""
    if mapping:
        _PLATFORM_APIS.update(mapping)
    return _PLATFORM_APIS


def clear_api_registry():
    _PLATFORM_APIS.clear()
    clear_context_cache()
    reset_circuit()
    reset_runtime_state()
    _GOVERNANCE["config"] = RuntimeConfig()


def get_platform_global(name, default=None):
    """从当前模块或 __main__ 读取平台注入的全局变量。"""
    if name in globals():
        return globals()[name]
    main = _main_namespace()
    if name in main:
        return main[name]
    return default


def get_platform_constant(name, default=None):
    """读取平台常量（如 OrderSide_Buy / ADJUST_PREV）。"""
    value = get_platform_global(name)
    if value is not None:
        return value
    if name in _PLATFORM_APIS:
        return _PLATFORM_APIS[name]
    try:
        import gm.api as gm_api

        return getattr(gm_api, name, default)
    except Exception:
        return default


def configure_platform_call(config):
    """设置 platform_call 读取的超时/重试/熔断配置。"""
    if config is not None:
        _GOVERNANCE["config"] = config
    return _GOVERNANCE["config"]


def classify_platform_call(name):
    """分类平台调用：``query`` 可有限重试，``order`` 禁止自动重试。"""
    text = str(name)
    if text in _ORDER_APIS:
        return "order"
    if text in _RETRYABLE_QUERY_APIS:
        return "query"
    if (text.startswith("get_") or text.startswith("is_")) and text not in _ORDER_APIS:
        return "query"
    return "unknown"


def classify_platform_error(exc):
    """把平台异常分类为 TRANSIENT / PERMANENT。"""
    if isinstance(exc, (PlatformCallTimeout, IOError, OSError)):
        return "TRANSIENT"
    if isinstance(exc, JingniError) and not isinstance(exc, PlatformCallError):
        return "PERMANENT"
    text = str(exc).lower()
    for token in _TRANSIENT_TOKENS:
        if token in text:
            return "TRANSIENT"
    return "PERMANENT"


def _sanitize_error_text(text):
    """脱敏异常文本：截断并遮蔽长数字串（可能是账户号）。"""
    import re

    cleaned = re.sub(r"\d{8,}", "***", str(text))
    return cleaned[:200]


def _wrap_platform_error(exc, name, classification):
    if isinstance(exc, PlatformCallError):
        return exc
    code = "PLATFORM_TIMEOUT" if classification == "TRANSIENT" else "PLATFORM_CALL_FAILED"
    message = "platform api {0} failed: {1}".format(
        name, _sanitize_error_text(exc)
    )
    if isinstance(exc, PlatformCallTimeout):
        return PlatformCallTimeout(message, api=name, details={"original": type(exc).__name__})
    return PlatformCallError(
        message, api=name, reason_code=code, details={"original": type(exc).__name__}
    )


def circuit_state():
    return dict(_PLATFORM_CIRCUIT)


def reset_circuit():
    _PLATFORM_CIRCUIT["failures"] = 0
    _PLATFORM_CIRCUIT["opened_at"] = None
    _PLATFORM_CIRCUIT["last_error"] = None


def _check_circuit(config):
    opened_at = _PLATFORM_CIRCUIT.get("opened_at")
    if opened_at is None:
        return
    reset_seconds = config.platform_circuit_reset_seconds
    if reset_seconds > 0 and time.time() - opened_at < reset_seconds:
        raise PlatformCircuitOpen(
            "platform circuit is open after {0} failures".format(
                config.platform_failure_threshold
            ),
            details={"reset_seconds": reset_seconds},
        )
    reset_circuit()


def _record_failure(error):
    _PLATFORM_CIRCUIT["failures"] = int(_PLATFORM_CIRCUIT["failures"]) + 1
    _PLATFORM_CIRCUIT["last_error"] = error.reason_code
    config = _GOVERNANCE["config"]
    if _PLATFORM_CIRCUIT["failures"] >= config.platform_failure_threshold:
        _PLATFORM_CIRCUIT["opened_at"] = time.time()


def _record_success():
    reset_circuit()


def _resolve_platform_fn(name):
    fn = globals().get(name)
    if fn is None:
        main = _main_namespace()
        fn = main.get(name)
    if fn is None:
        fn = _PLATFORM_APIS.get(name)
    if fn is None:
        try:
            import gm.api as gm_api

            fn = getattr(gm_api, name, None)
        except Exception:
            fn = None
    return fn


def _call_with_timeout(fn, args, kwargs, timeout, name):
    if timeout <= 0 or threading is None or queue is None:
        return fn(*args, **kwargs)
    box = queue.Queue(1)

    def runner():
        try:
            box.put((True, fn(*args, **kwargs)))
        except BaseException as exc:
            box.put((False, exc))

    worker = threading.Thread(target=runner)
    worker.daemon = True
    worker.start()
    try:
        ok, value = box.get(timeout=timeout)
    except queue.Empty:
        raise PlatformCallTimeout(
            "platform api {0} timed out after {1}s".format(name, timeout), api=name
        )
    if ok:
        return value
    raise value


def platform_call(name, *args, **kwargs):
    """按优先级解析并调用平台函数，统一施加超时/重试/熔断。"""
    fn = _resolve_platform_fn(name)
    if fn is None:
        raise PlatformApiMissing("platform api not found: {0}".format(name))
    config = _GOVERNANCE["config"]
    _check_circuit(config)
    kind = classify_platform_call(name)
    max_attempts = (config.platform_max_retries + 1) if kind == "query" else 1
    for attempt in range(max_attempts):
        try:
            value = _call_with_timeout(
                fn, args, kwargs, config.platform_timeout_seconds, name
            )
            _record_success()
            return value
        except (PlatformApiMissing, PlatformCircuitOpen):
            raise
        except Exception as exc:
            classification = classify_platform_error(exc)
            wrapped = _wrap_platform_error(exc, name, classification)
            _record_failure(wrapped)
            if (
                kind == "query"
                and classification == "TRANSIENT"
                and attempt < max_attempts - 1
            ):
                delay = min(
                    config.platform_retry_backoff_seconds * (2 ** attempt), 1.0
                )
                if delay > 0:
                    time.sleep(delay)
                continue
            raise wrapped


def _detect_mode(platform, raw):
    if raw is None:
        return "unknown"
    if platform == "goldminer":
        mode = getattr(raw, "mode", None)
        if mode == 1:
            return "live"
        if mode == 2:
            return "backtest"
        return "unknown"
    if platform == "qmt":
        return "backtest" if bool(getattr(raw, "do_back_test", False)) else "live"
    if platform == "ptrade":
        try:
            return "live" if bool(platform_call("is_trade")) else "backtest"
        except Exception:
            return "unknown"
    return "unknown"


class RuntimeContext(object):
    """平台无关的运行上下文。"""

    def __init__(self, platform, raw=None, config=None):
        self.platform = normalize_platform(platform) or platform
        self.raw = raw
        self.config = config or RuntimeConfig()
        configure_platform_call(self.config)
        self.mode = _detect_mode(self.platform, raw)

    @property
    def is_backtest(self):
        return self.mode == "backtest"

    @property
    def is_live(self):
        return self.mode == "live"

    def now(self):
        """返回策略时钟；QMT/PTrade 优先使用回测时钟。"""
        try:
            if self.platform == "goldminer" and self.raw is not None:
                value = getattr(self.raw, "now", None)
                if callable(value):
                    value = value()
                if value is not None:
                    return value
            if self.platform == "qmt" and self.raw is not None:
                barpos = getattr(self.raw, "barpos", None)
                if barpos is not None:
                    timetag = self.raw.get_bar_timetag(barpos)
                    value = platform_call(
                        "timetag_to_datetime", timetag, "%Y-%m-%d %H:%M:%S"
                    )
                    if isinstance(value, str):
                        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y%m%d%H%M%S"):
                            try:
                                return datetime.datetime.strptime(value, fmt)
                            except ValueError:
                                continue
                    return value
            if self.platform == "ptrade" and self.raw is not None:
                blotter = getattr(self.raw, "blotter", None)
                current_dt = getattr(blotter, "current_dt", None)
                if current_dt is not None:
                    return current_dt
        except Exception:
            pass
        return datetime.datetime.now()

    def trade_date(self, fmt="%Y%m%d"):
        return self.now().strftime(fmt)

    def account_id(self):
        if self.config.account_id:
            return self.config.account_id
        return get_platform_global("account")


def resolve_context(trade_mode, context_data, config=None):
    """把旧式 (trade_mode, context_data) 解析为 RuntimeContext。"""
    if isinstance(trade_mode, RuntimeContext):
        if config is not None:
            trade_mode.config = config
            configure_platform_call(config)
        return trade_mode
    platform = normalize_platform(trade_mode) or get_default_mode()
    raw = context_data
    context = _CONTEXT_CACHE.get(platform, raw)
    if context is None:
        context = RuntimeContext(platform, raw=raw, config=config)
        # 显式句柄：由 raw 持有 context，使缓存只需弱引用，不产生 id() 复用隐患。
        try:
            setattr(raw, "_jingni_context_handle", context)
        except Exception:
            pass
        _CONTEXT_CACHE.put(platform, raw, context)
    elif config is not None:
        context.config = config
        configure_platform_call(config)
    return context
