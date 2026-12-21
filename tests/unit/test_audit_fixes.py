# -*- coding: utf-8 -*-
"""2026-12-16 审计修复（T-01~T-09）回归测试。"""

import datetime
import gc
import io
import os
import shutil
import subprocess
import sys

import pytest

from jingniflow.adapters.qmt import QmtAdapter
from jingniflow.api.ipo import jingni_subscribe_new_bond, jingni_subscribe_new_stock
from jingniflow.api.risk import (
    jingni_read_risk_audit_log,
    jingni_risk_audit_log,
    jingni_set_risk,
)
from jingniflow.api.trade import (
    jingni_cancel_order,
    jingni_close_all,
    jingni_order_amount,
    jingni_reconcile_order,
)
from jingniflow.core.config import RuntimeConfig
from jingniflow.core.errors import (
    JingniError,
    PlatformCallError,
    PlatformCallTimeout,
    PlatformCircuitOpen,
    RiskRejected,
    ValidationError,
)
from jingniflow.core.order import (
    apply_status_report,
    is_terminal,
    make_order,
    merge_order_reports,
    order_ref,
)
from jingniflow.core.risk import (
    _state,
    check_ipo_order,
    check_order,
    check_order_detailed,
    reload_state,
    set_kill_switch,
)
from jingniflow.core.runtime import (
    MAX_CONTEXT_CACHE,
    RuntimeContext,
    circuit_state,
    classify_platform_call,
    clear_api_registry,
    configure_platform_call,
    context_cache_size,
    platform_call,
    register_api,
    reset_circuit,
    resolve_context,
    set_default_mode,
)
from jingniflow.core.state import mask_account_id

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class _Raw(object):
    """可弱引用的 raw 对象。"""

    def __init__(self, now=None, **kwargs):
        self.now = now or datetime.datetime(2024, 1, 2, 10, 0, 0)
        for key, value in kwargs.items():
            setattr(self, key, value)


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch):
    folder = os.path.join(ROOT, "dist", "audit-fix-test-state")
    state_dir = os.path.join(folder, "state")
    audit_log = os.path.join(folder, "audit.jsonl")
    if os.path.isdir(state_dir):
        shutil.rmtree(state_dir)
    if os.path.exists(audit_log):
        os.remove(audit_log)
    if not os.path.isdir(folder):
        os.makedirs(folder)
    monkeypatch.setenv("JINGNI_RISK_STATE_DIR", state_dir)
    monkeypatch.setenv("JINGNI_RISK_AUDIT_LOG", audit_log)
    monkeypatch.delenv("JINGNI_RISK_AUTH_TOKEN", raising=False)
    clear_api_registry()
    set_default_mode("软件名称")
    yield
    clear_api_registry()
    set_default_mode("软件名称")
    shutil.rmtree(folder, ignore_errors=True)


# ---------------- T-01 ----------------


def test_t01_set_risk_whitelist_tighten_auth_and_audit(monkeypatch):
    raw = _Raw()
    context = resolve_context("qmt", raw, RuntimeConfig(account_id="acct-12345678"))
    with pytest.raises(ValidationError):
        jingni_set_risk({"unknown_field": 1}, "qmt", raw)
    with pytest.raises(RiskRejected) as exc:
        jingni_set_risk({"dry_run": False}, "qmt", raw)
    assert exc.value.reason_code == "RISK_AUTH_REQUIRED"
    assert context.config.dry_run is True

    # 单向收紧：限额调小允许，调大拒绝
    changes = jingni_set_risk({"max_order_amount": 100}, "qmt", raw)
    assert context.config.max_order_amount == 100
    assert changes[0]["old"] == 100000 and changes[0]["new"] == 100
    with pytest.raises(RiskRejected) as exc2:
        jingni_set_risk({"max_order_amount": 200}, "qmt", raw)
    assert exc2.value.reason_code == "RISK_TIGHTEN_ONLY"

    # 带外授权凭据：环境变量 + 显式 authorization 才放行
    monkeypatch.setenv("JINGNI_RISK_AUTH_TOKEN", "break-glass-token")
    with pytest.raises(RiskRejected):
        jingni_set_risk({"dry_run": False}, "qmt", raw, authorization="wrong")
    jingni_set_risk({"dry_run": False}, "qmt", raw, authorization="break-glass-token")
    assert context.config.dry_run is False

    entries = jingni_risk_audit_log()
    assert len(entries) == 2
    fields = [entry["field"] for entry in entries]
    assert fields == ["max_order_amount", "dry_run"]
    masked = mask_account_id("acct-12345678")
    assert all(entry["account_id"] == masked for entry in entries)
    assert all("acct-12345678" not in str(entry) for entry in entries)
    assert jingni_read_risk_audit_log() == entries


# ---------------- T-02 ----------------


def _ipo_spy(calls):
    def spy(name, *args, **kwargs):
        calls.append(name)
        return None

    register_api({"__ipo_spy__": spy})
    # 用 platform_call 的四层解析中的 globals 之外层：直接替换注册函数表
    # 通过 register_api 注册每个可能被平台调用的名字
    apis = {
        "ipo_get_instruments": lambda *a, **kw: calls.append("ipo_get_instruments") or [],
        "get_ipo_data": lambda *a, **kw: calls.append("get_ipo_data") or {},
        "ipo_buy": lambda *a, **kw: calls.append("ipo_buy") or True,
        "passorder": lambda *a, **kw: calls.append("passorder") or "ord-1",
        "ipo_stocks_order": lambda *a, **kw: calls.append("ipo_stocks_order") or "ok",
    }
    register_api(apis)


@pytest.mark.parametrize("platform", ["goldminer", "qmt", "ptrade"])
def test_t02_ipo_kill_switch_zero_platform_calls(platform):
    calls = []
    _ipo_spy(calls)
    raw = _Raw()
    cfg = RuntimeConfig(kill_switch=True, dry_run=False)
    resolve_context(platform, raw, cfg)
    res_stock = jingni_subscribe_new_stock(raw, dry_run=False, trade_mode=platform)
    res_bond = jingni_subscribe_new_bond(raw, dry_run=False, trade_mode=platform)
    assert calls == []
    assert res_stock["_failure"]["reason_code"] == "RISK_KILL_SWITCH"
    assert res_bond["_failure"]["reason_code"] == "RISK_KILL_SWITCH"


@pytest.mark.parametrize("platform", ["goldminer", "qmt", "ptrade"])
def test_t02_ipo_unified_risk_and_idempotency(platform):
    calls = []
    _ipo_spy(calls)
    # 给每个分支提供至少一只标的
    register_api(
        {
            "ipo_get_instruments": lambda *a, **kw: calls.append("ipo_get_instruments")
            or [{"symbol": "SHSE.600000", "max_vol": 100, "price": 10}],
            "get_ipo_data": lambda kind: calls.append("get_ipo_data")
            or {"600000.SH": {"issuePrice": 10, "maxPurchaseNum": 100}},
        }
    )
    raw = _Raw()
    cfg = RuntimeConfig(dry_run=False, account_id="acct-ipo")
    resolve_context(platform, raw, cfg)
    first = jingni_subscribe_new_stock(raw, dry_run=False, trade_mode=platform)
    submit_calls = [c for c in calls if c in ("ipo_buy", "passorder", "ipo_stocks_order")]
    assert submit_calls, (platform, first)
    before = len(submit_calls)
    second = jingni_subscribe_new_stock(raw, dry_run=False, trade_mode=platform)
    after = [c for c in calls if c in ("ipo_buy", "passorder", "ipo_stocks_order")]
    assert len(after) == before  # 幂等键拦截重复申购
    rejected = [
        v for v in second.values() if isinstance(v, dict) and v.get("reason_code") == "RISK_DUPLICATE_KEY"
    ]
    assert rejected
    # 三端共用 check_ipo_order 的幂等键与 kill switch 风控
    context = resolve_context(platform, raw)
    assert _state(context)["ipo_keys"]
    assert check_ipo_order(context, "brand-new-key", record=False)["ok"] is True
    set_kill_switch(context, True)
    check = check_ipo_order(context, "brand-new-key", record=False)
    assert check["ok"] is False and check["reason_code"] == "RISK_KILL_SWITCH"


# ---------------- T-03 ----------------


def test_t03_risk_state_survives_restart_account_isolation_and_cache_bound():
    raw = _Raw()
    cfg = RuntimeConfig(
        account_id="acct-A", dry_run=False, max_daily_orders=1, repeat_window_seconds=10
    )
    ctx1 = RuntimeContext("goldminer", raw, cfg)
    assert check_order(ctx1, "600000.SH", "BUY", 100, 10)[0] is True

    # 模拟进程重启：新 RuntimeContext 从持久化层恢复当日笔数/重复窗口
    ctx2 = RuntimeContext("goldminer", raw, RuntimeConfig(account_id="acct-A", dry_run=False, max_daily_orders=1, repeat_window_seconds=10))
    assert check_order(ctx2, "600000.SH", "BUY", 100, 10) == (
        False,
        "daily order limit reached",
    )
    ctx3 = RuntimeContext("goldminer", raw, RuntimeConfig(account_id="acct-A", dry_run=False, repeat_window_seconds=10))
    assert check_order(
        ctx3, "600000.SH", "BUY", 100, 10, now=raw.now + datetime.timedelta(seconds=1)
    ) == (False, "duplicate order within repeat window")

    # 不同账户上下文隔离
    ctx_b = RuntimeContext("goldminer", _Raw(), RuntimeConfig(account_id="acct-B", dry_run=False, max_daily_orders=1))
    assert check_order(ctx_b, "600000.SH", "BUY", 100, 10)[0] is True

    # kill switch 重启不丢失
    set_kill_switch(ctx1, True)
    ctx4 = RuntimeContext("goldminer", raw, RuntimeConfig(account_id="acct-A", dry_run=False))
    assert check_order(ctx4, "600000.SH", "BUY", 100, 10) == (
        False,
        "kill_switch is active",
    )
    assert reload_state(ctx4).get("kill_switch") is True


def test_t03_id_reuse_and_context_cache_upper_bound():
    raw1 = _Raw()
    ctx1 = resolve_context("qmt", raw1, RuntimeConfig(account_id="A"))
    first_id = id(raw1)
    del raw1, ctx1
    gc.collect()
    raw2 = _Raw()
    ctx2 = resolve_context("qmt", raw2, RuntimeConfig(account_id="B"))
    # 即使 id 复用，缓存也不会把旧上下文串给新对象
    assert id(raw2) == first_id or ctx2.config.account_id == "B"
    assert ctx2.config.account_id == "B"
    assert _state(ctx2) is not None

    for index in range(MAX_CONTEXT_CACHE + 30):
        resolve_context("qmt", _Raw(), RuntimeConfig(account_id=str(index)))
    assert context_cache_size() <= MAX_CONTEXT_CACHE


# ---------------- T-04 ----------------


def test_t04_lazy_pandas_import_and_declared_dependency():
    code = (
        "import sys\n"
        "class Blocker:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'pandas' or name.startswith('pandas.'):\n"
        "            raise ImportError('pandas blocked for minimal install smoke')\n"
        "sys.meta_path.insert(0, Blocker())\n"
        "import jingniflow\n"
        "assert jingniflow.jingni_version()\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    subprocess.check_call([sys.executable, "-B", "-c", code], cwd=ROOT, env=env)

    with io.open(os.path.join(ROOT, "pyproject.toml"), "r", encoding="utf-8") as handle:
        pyproject = handle.read()
    assert '"pandas>=0.23"' in pyproject
    with io.open(os.path.join(ROOT, ".github/workflows/ci.yml"), "r", encoding="utf-8") as handle:
        ci = handle.read()
    assert "minimal-install-smoke" in ci
    assert "pip install pandas numpy" not in ci


# ---------------- T-05 ----------------


def test_t05_platform_call_timeout_retry_circuit_and_no_order_retry():
    cfg = RuntimeConfig(
        platform_timeout_seconds=0.05,
        platform_max_retries=2,
        platform_retry_backoff_seconds=0.0,
        platform_failure_threshold=3,
        platform_circuit_reset_seconds=60.0,
    )
    configure_platform_call(cfg)
    assert classify_platform_call("get_orders") == "query"
    assert classify_platform_call("passorder") == "order"
    assert classify_platform_call("ipo_buy") == "order"

    query_attempts = []

    def flaky_query():
        query_attempts.append(1)
        raise IOError("connection reset")

    register_api({"get_orders": flaky_query})
    with pytest.raises(PlatformCallError):
        platform_call("get_orders")
    assert len(query_attempts) == 3  # 1 次初始 + 2 次有限重试

    order_attempts = []

    def flaky_order():
        order_attempts.append(1)
        raise IOError("broker busy")

    # 查询类连续失败已触发熔断，先复位以单独验证报单类不重试
    reset_circuit()
    register_api({"passorder": flaky_order})
    with pytest.raises(PlatformCallError):
        platform_call("passorder")
    assert len(order_attempts) == 1  # 报单类不自动重试

    def slow_query():
        import time

        time.sleep(0.3)
        return []

    register_api({"get_positions": slow_query})
    # 超时计入失败次数，达到阈值后熔断打开
    while circuit_state()["failures"] < cfg.platform_failure_threshold:
        with pytest.raises(PlatformCallTimeout):
            platform_call("get_positions")
    assert circuit_state()["failures"] >= cfg.platform_failure_threshold
    with pytest.raises(PlatformCircuitOpen):
        platform_call("get_orders")
    reset_circuit()


def test_t05_platform_error_not_silent_and_reconcile_by_client_order_id():
    def detail(account, account_type, kind):
        if kind == "account":
            return [
                type(
                    "Row",
                    (),
                    {
                        "m_dBalance": 100000,
                        "m_dAvailable": 100000,
                        "m_dInstrumentValue": 0,
                        "m_dFrozen": 0,
                        "m_dFloatProfit": 0,
                    },
                )()
            ]
        if kind == "order" and client_id_holder[0]:
            return [
                type(
                    "Row",
                    (),
                    {
                        "m_strOrderSysID": "qmt-777",
                        "m_strInstrumentID": "600000",
                        "m_strExchangeID": "SH",
                        "m_nDirection": 23,
                        "m_dLimitPrice": 10,
                        "m_nVolumeTotalOriginal": 100,
                        "m_nVolumeTraded": 0,
                        "m_nOrderStatus": 50,
                        "m_strRemark": client_id_holder[0],
                    },
                )()
            ]
        return []

    client_id_holder = [None]
    register_api(
        {
            "get_trade_detail_data": detail,
            "passorder": lambda *a, **kw: (_ for _ in ()).throw(IOError("broker down")),
        }
    )
    raw = _Raw()
    ctx = RuntimeContext("qmt", raw, RuntimeConfig(dry_run=False, account_id="acct-1"))
    with pytest.raises(PlatformCallError):
        jingni_order_amount(ctx, raw, "600000.SH", 100, 10)
    ledger = __import__("jingniflow.core.state", fromlist=["load_client_orders"]).load_client_orders()
    assert len(ledger) == 1
    client_id = list(ledger.keys())[0]
    assert ledger[client_id]["status"] == "UNCONFIRMED"

    # 柜台随后回报该笔委托，可用 client_order_id 对账确认
    client_id_holder[0] = client_id
    report = jingni_reconcile_order(ctx, raw, client_id)
    assert report["ok"] is True and report["reconciled"] is True
    assert report["order"]["platform_order_id"] == "qmt-777"


# ---------------- T-06 ----------------


def test_t06_typed_order_ref_cancel_confirmation_and_confusion():
    calls = []

    def detail(account, account_type, kind):
        if kind == "order":
            return [
                type(
                    "Row",
                    (),
                    {
                        "m_strOrderSysID": "qmt-actual-1",
                        "m_strInstrumentID": "600000",
                        "m_strExchangeID": "SH",
                        "m_nDirection": 23,
                        "m_dLimitPrice": 10,
                        "m_nVolumeTotalOriginal": 100,
                        "m_nVolumeTraded": 0,
                        "m_nOrderStatus": 50,
                        "m_strRemark": "my-remark",
                    },
                )()
            ]
        return []

    register_api(
        {
            "passorder": lambda *a: None,
            "get_trade_detail_data": detail,
            "cancel": lambda order_id, *a: calls.append(order_id) or True,
        }
    )
    raw = _Raw()
    ctx = RuntimeContext("qmt", raw, RuntimeConfig(dry_run=False, account_id="acct-qmt"))
    adapter = QmtAdapter(ctx)

    # 传已确认委托号：直接撤该号
    assert adapter.cancel(order_ref("qmt", platform_id="qmt-99", remark="my-remark")) is True
    assert calls[-1] == "qmt-99"
    # 传 remark（即使其文本恰好等于某个委托号）：走备注确认，不直传
    assert adapter.cancel(order_ref("qmt", remark="my-remark")) is True
    assert calls[-1] == "qmt-actual-1"
    # 无确认委托号：明确返回结构化失败，不猜测
    failed = jingni_cancel_order(ctx, raw, order_ref("qmt", remark="unknown-remark"))
    assert failed["ok"] is False
    assert failed["reason_code"] == "CANCEL_ORDER_ID_UNCONFIRMED"
    assert len(calls) == 2

    with io.open(os.path.join(ROOT, "jingniflow", "adapters", "qmt.py"), "r", encoding="utf-8") as handle:
        assert "validation-" not in handle.read()


# ---------------- T-07 ----------------


def test_t07_structured_risk_result_side_buy_cash_and_no_sleep(monkeypatch):
    class _GmAccount(object):
        cash = {"available": 1000000, "balance": 1000000, "nav": 1000000}

        def positions(self):
            return []

    raw = _Raw()
    raw.account = lambda: _GmAccount()
    cfg = RuntimeConfig(kill_switch=True, dry_run=False)
    ctx = RuntimeContext("goldminer", raw, cfg)
    result = check_order_detailed(ctx, "600000.SH", "BUY", 100, 10)
    assert result["ok"] is False and result["reason_code"] == "RISK_KILL_SWITCH"
    rejected = jingni_order_amount(ctx, raw, "600000.SH", 100, 10)
    assert rejected["ok"] is False and rejected["reason_code"] == "RISK_KILL_SWITCH"

    # check_sell_available=False 的卖出/逆回购分支不再误用现金检查
    cfg.kill_switch = False
    _state(ctx)["kill_switch"] = False
    ok, reason = check_order(
        ctx,
        "204001.SH",
        "SELL",
        10,
        100,
        account={"available": 0, "cash": 0},
        positions=[],
        check_sell_available=False,
    )
    assert (ok, reason) == (True, "ok")

    # PTrade dry_run 申购不调用 time.sleep；异常不以 result["error"]=str(exc) 回传
    import time

    def forbidden_sleep(*args, **kwargs):
        raise AssertionError("time.sleep must not be called in dry_run IPO")

    monkeypatch.setattr(time, "sleep", forbidden_sleep)
    register_api(
        {
            "ipo_stocks_order": lambda **kw: (_ for _ in ()).throw(
                RuntimeError("secret-account-12345678")
            )
        }
    )
    p_raw = _Raw()
    assert jingni_subscribe_new_stock(p_raw, trade_mode="ptrade")[str(0)] == "dry_run"
    assert jingni_subscribe_new_bond(p_raw, trade_mode="ptrade")["4"] == "dry_run"
    failure = jingni_subscribe_new_bond(p_raw, dry_run=False, trade_mode="ptrade")
    assert "error" not in failure
    assert failure["_failure"]["reason_code"] == "PLATFORM_CALL_FAILED"
    assert "12345678" not in str(failure)  # 异常文本经脱敏，不泄漏账户号


# ---------------- T-08 ----------------


def test_t08_state_machine_batch_resume_and_ast_verify():
    order = make_order("qmt", platform_id="o1", status="PENDING", updated_at="2024-01-02 10:00:00")
    order["report_seq"] = 1
    filled, accepted = apply_status_report(order, "FILLED", updated_at="2024-01-02 10:00:01", seq=2)
    assert accepted is True and is_terminal(filled["status"])
    rollback, accepted = apply_status_report(filled, "PENDING", updated_at="2024-01-02 10:00:02", seq=3)
    assert accepted is False and rollback["status"] == "FILLED"
    stale, accepted = apply_status_report(order, "PARTIAL", updated_at="2024-01-02 09:59:00", seq=0)
    assert accepted is False
    merged = merge_order_reports(
        [make_order("qmt", platform_id="o2", status="FILLED"), make_order("qmt", platform_id="o2", status="PENDING")]
    )
    assert len(merged) == 1 and merged[0]["status"] == "FILLED"

    # 批量中断后续跑：已记录的 code 不再重复下单
    calls = []

    def fake_order(code, side, amount, price=None, order_type="limit", remark=None):
        calls.append(code)
        if len(calls) == 1:
            raise IOError("temporary broker error")
        return make_order("goldminer", platform_id="g-" + str(len(calls)), code=code, status="PENDING")

    class FakeAdapter(object):
        def get_account(self):
            return {"available": 1000000, "cash": 1000000}

        def get_positions(self):
            return [
                {"code": "600000.SH", "available": 100},
                {"code": "000001.SZ", "available": 100},
            ]

        def get_history(self, code, *a, **kw):
            return None

        def column(self, frame, field):
            class _Series(list):
                @property
                def iloc(self):
                    return self

            return _Series([10.0])

        def order(self, code, side, amount, price=None, order_type="limit", remark=None):
            return fake_order(code, side, amount, price, order_type, remark)

    import jingniflow.api.trade as trade_mod

    old_get_adapter = trade_mod.get_adapter
    trade_mod.get_adapter = lambda *a, **kw: FakeAdapter()
    try:
        raw = _Raw()
        ctx = RuntimeContext("goldminer", raw, RuntimeConfig(dry_run=False, repeat_window_seconds=0))
        with pytest.raises(JingniError):
            jingni_close_all(ctx, raw)
        # 首次失败后台账已登记第一只，续跑只提交剩余那只
        assert jingni_close_all(ctx, raw) == 1
        assert calls == ["600000.SH", "000001.SZ"]
        assert jingni_close_all(ctx, raw) == 0
    finally:
        trade_mod.get_adapter = old_get_adapter

    with io.open(os.path.join(ROOT, "tools", "verify_release.py"), "r", encoding="utf-8") as handle:
        source = handle.read()
    assert "exec(compile(" not in source
    assert "def extract_trade_mode" in source
    import tools.verify_release as verifier

    assert verifier.extract_trade_mode('trade_mode = "qmt"\ntrade_mode = globals().get("trade_mode")\n', "x.py") == "qmt"


# ---------------- T-09 ----------------


def test_t09_python_version_matrix_consistency():
    with io.open(os.path.join(ROOT, "pyproject.toml"), "r", encoding="utf-8") as handle:
        pyproject = handle.read()
    with io.open(os.path.join(ROOT, ".github/workflows/ci.yml"), "r", encoding="utf-8") as handle:
        ci = handle.read()
    with io.open(os.path.join(ROOT, "README.md"), "r", encoding="utf-8") as handle:
        readme = handle.read()
    assert 'requires-python = ">=3.6"' in pyproject
    assert "python_version >= '3.8'" in pyproject
    assert "python-version: \"3.13\"" in ci
    assert "python:3.6.15-slim" in ci
    assert "3.5.1" in readme and "≥3.8" in readme and "3.13" in readme
