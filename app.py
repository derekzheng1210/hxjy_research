import json
import gzip
import hmac
import io
import os
import re
import shutil
import tempfile
import threading
import time
from datetime import date, datetime
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
load_dotenv()

import requests
from flask import Flask, Response, jsonify, redirect, render_template, request, send_file, session, url_for
from juyuan_update import config as juyuan_config
from juyuan_update.tasks import get_status as get_update_status, start_update
from juyuan_update.unified_excel import (
    get_bond_picker_bonds,
    holding_ratio_fields,
    load_bond_picker_yields_cache,
    load_bond_static,
    load_counterparty_limits,
    load_portal_holdings,
)
from juyuan_update.oracle_bonds import load_oracle_reconciliation
from juyuan_update.rating_compliance import (
    evaluate_rating_compliance,
    load_rating_facts_cache,
    refresh_rating_compliance_cache,
)
from juyuan_update.neiping_portal_fetch import load_portal_data
import llm_config
from primary_market_pricing.app import pricing_bp
from bond_dashboard_proxy import bp as bond_dashboard_bp, ensure_server as ensure_bond_dashboard
from internal_knowledge_base import bp as internal_knowledge_base_bp
from ipm_tracker import bp as ipm_tracker_bp, init_app as init_ipm_tracker
from ipm_tracker.ingest import bp as ipm_ingest_bp
from ipm_tracker.routes import CACHE_FILE as IPM_TRACKER_CACHE
from interest_bond import (
    bond_switch_bp,
    init_bond_switch,
    init_issuance,
    init_spread,
    issuance_bp,
    spread_bp,
)
from interest_bond import settings as interest_bond_settings
from interest_bond.bond_switch import db as interest_bond_switch_db
from interest_bond.issuance import database as interest_issuance_db
from interest_bond.spread import db as interest_spread_db
from page_registry import (
    PAGE_FEATURES,
    PAGE_SECTIONS,
    load_feature_visibility,
    load_page_visibility,
    save_page_visibility,
    visible_sections,
)
import institution_flow_config
import institution_flow_data
from bond_detail import build_bond_detail, build_quote_history, search_bonds
from bond_detail import credit_research
from bond_detail import meso as credit_meso
from broker_market import (
    HISTORY_DIR,
    MARKET_DIR,
    calculate_ofr_movers,
    data_version as bond_picker_data_version,
    dm_accounts,
    ensure_directories as ensure_broker_directories,
    list_quote_history,
    load_deals,
    load_json,
    load_emotion_history,
    load_preferences as load_broker_preferences,
    load_snapshot as load_broker_snapshot,
    merge_bond_rows,
    record_market_emotion,
    public_status as broker_scheduler_status,
    save_preferences as save_broker_preferences,
    start_scheduler as start_broker_scheduler,
    trigger_update as trigger_broker_update,
)

# 运态数据路径统一由 paths.py 管理（PORTAL_DATA_ROOT 环境变量定位）
from paths import (
    BASE_DIR,
    DATA_DIR,
    BOND_DIR,
    STRATEGY_DIR,
    SPREAD_DIR,
    INDUSTRY_DIR,
    STD_DEV_DIR,
    CONFIG_DIR,
    UPLOADS_DIR,
    PRIMARY_PRICING_CACHE,
)

STRATEGY_HTML = STRATEGY_DIR / "信用债策略仪表盘.html"
SPREAD_JS = SPREAD_DIR / "spread_data.js"
INDUSTRY_HTML = INDUSTRY_DIR / "行业景气度跟踪.html"
STD_DEV_HTML = STD_DEV_DIR / "index.html"
STD_DEV_JS = STD_DEV_DIR / "data" / "spread_data.js"
INSTITUTION_FLOW_CACHE = institution_flow_config.RATE_CURVES_CACHE
MAPPING_FILE = CONFIG_DIR / "映射表.xlsx"

app = Flask(__name__)
# 会话密钥（渗透测试加固项）：环境变量优先；未设置时从 config/secret_key.txt
# 加载，文件不存在则生成强随机密钥并持久化。此前回退到代码内置默认值，
# 任何拿到源码的人都可离线伪造会话 Cookie。仅文件系统不可写时退回内置默认值。
_secret_key_file = CONFIG_DIR / "secret_key.txt"
if os.environ.get("SECRET_KEY"):
    app.secret_key = os.environ["SECRET_KEY"]
else:
    try:
        app.secret_key = _secret_key_file.read_text(encoding="utf-8").strip() if _secret_key_file.exists() else ""
        if not app.secret_key:
            raise ValueError("secret_key.txt 为空")
    except Exception:
        import secrets as _secrets
        app.secret_key = _secrets.token_urlsafe(48)
        try:
            _secret_key_file.parent.mkdir(parents=True, exist_ok=True)
            _secret_key_file.write_text(app.secret_key, encoding="utf-8")
        except OSError:
            pass
# 会话 Cookie 加固：SameSite=Lax 阻断跨站携带、HttpOnly 防 JS 读取（Flask 默认，
# 显式声明）。HTTPS 部署后可再补 SESSION_COOKIE_SECURE。
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True)

# 未显式配置敏感项时在启动日志中提醒，避免默认值被带到公网部署
for _warn_var, _warn_default in (
    ("SECRET_KEY", os.environ.get("SECRET_KEY")),
    ("SITE_PASSWORD", os.environ.get("SITE_PASSWORD")),
    ("ADMIN_PASSWORD", os.environ.get("ADMIN_PASSWORD")),
    ("INSTITUTION_FLOW_UPSTREAM", os.environ.get("INSTITUTION_FLOW_UPSTREAM")),
):
    if not _warn_var or _warn_default is None:
        print(f"[安全提醒] 环境变量 {_warn_var} 未设置，正在使用代码内置默认值；公网部署前请在 .env 或服务环境中显式配置。")

app.register_blueprint(pricing_bp, url_prefix="/primary-market-pricing")
app.register_blueprint(bond_dashboard_bp, url_prefix="/bond-dashboard")
app.register_blueprint(internal_knowledge_base_bp, url_prefix="/internal-knowledge-base")
app.register_blueprint(spread_bp)
app.register_blueprint(bond_switch_bp)
app.register_blueprint(issuance_bp)
app.register_blueprint(ipm_tracker_bp, url_prefix="/ipm-tracker")
app.register_blueprint(ipm_ingest_bp)

BONDS_CACHE = []
DATA_TIMESTAMP = "尚未加载"
INSTITUTION_FLOW_UPSTREAM = os.environ.get("INSTITUTION_FLOW_UPSTREAM", "http://43.137.12.140:8000/bondflow/api").rstrip("/")
INSTITUTION_FLOW_UPSTREAM_PAGE = os.environ.get("INSTITUTION_FLOW_UPSTREAM_PAGE", "http://43.137.12.140:8000/jgxw/").rstrip("/")
INSTITUTION_FLOW_TIMEOUT = 120
INSTITUTION_FLOW_OPTIONS_TTL = 300
INSTITUTION_FLOW_QUERY_TTL = int(os.environ.get("INSTITUTION_FLOW_QUERY_TTL", "30"))
INSTITUTION_FLOW_CACHE_MAX = int(os.environ.get("INSTITUTION_FLOW_CACHE_MAX", "128"))
_institution_flow_options = {"timestamp": 0.0, "payload": None}
_institution_flow_cache_lock = threading.Lock()
_institution_flow_cache = {}
_institution_flow_http = requests.Session()
_institution_flow_http.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) credit-tools-portal/1.0",
    "Referer": INSTITUTION_FLOW_UPSTREAM_PAGE,
})

COMPRESS_MIN_SIZE = int(os.environ.get("COMPRESS_MIN_SIZE", "1024"))
COMPRESS_LEVEL = max(1, min(9, int(os.environ.get("COMPRESS_LEVEL", "5"))))
_compress_cache_lock = threading.Lock()
_compress_cache = {}
_compressible_mimetypes = {
    "application/javascript",
    "application/json",
    "application/xml",
    "image/svg+xml",
    "text/css",
    "text/html",
    "text/javascript",
    "text/plain",
    "text/xml",
}


def site_password():
    return os.environ.get("SITE_PASSWORD", "Abcd123%")


def admin_password():
    """门户后台上传密码（渗透测试"密码复用"命中入口：默认 123456）。

    环境变量优先；未设置时从 config/admin_password.txt 加载，文件不存在则
    生成随机密码并持久化（去掉代码里的弱默认值）。忘记密码时删除该文件
    重启即可重新生成。
    """
    env_password = os.environ.get("ADMIN_PASSWORD")
    if env_password:
        return env_password
    password_file = CONFIG_DIR / "admin_password.txt"
    try:
        cached = admin_password._cached
    except AttributeError:
        cached = None
    if cached:
        return cached
    try:
        password = password_file.read_text(encoding="utf-8").strip() if password_file.exists() else ""
        if not password:
            raise ValueError("admin_password.txt 为空")
    except Exception:
        import secrets as _secrets
        password = _secrets.token_urlsafe(12)
        try:
            password_file.parent.mkdir(parents=True, exist_ok=True)
            password_file.write_text(password, encoding="utf-8")
            print(f"[安全加固] 门户后台上传密码未配置，已生成随机密码并保存到 {password_file}")
        except OSError:
            pass
    admin_password._cached = password
    return password


def safe_next_path(value, fallback=None):
    fallback = fallback or url_for("home")
    if not value:
        return fallback
    parsed = urlparse(value)
    return value if not parsed.scheme and not parsed.netloc and value.startswith("/") else fallback


def login_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not session.get("authenticated"):
            return redirect(url_for("login", next=request.path))
        return func(*args, **kwargs)
    return wrapper


def admin_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not session.get("admin_authenticated"):
            return redirect(url_for("admin_login", next=request.path))
        return func(*args, **kwargs)
    return wrapper


@app.before_request
def auto_portal_access():
    # 第一道门户访问密码已取消：所有访客直接进入界面，无需再输全站密码。
    # 后台上传(/admin)与知识库管理员等敏感操作仍保留各自的密码门禁；
    # 如需恢复原门禁，删除本钩子即可。
    if not session.get("authenticated"):
        session["authenticated"] = True


@app.before_request
def protect_blueprint_pages():
    protected_blueprints = {
        pricing_bp.name,
        bond_dashboard_bp.name,
        spread_bp.name,
        bond_switch_bp.name,
        issuance_bp.name,
        ipm_tracker_bp.name,
    }
    if request.blueprint in protected_blueprints and not session.get("authenticated"):
        return redirect(url_for("login", next=request.path))


@app.context_processor
def portal_page_visibility_context():
    visibility = load_page_visibility()
    return {"page_is_visible": lambda key: visibility.get(key, True)}



def format_date_only(value):
    if not value:
        return ""
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(text[:19], fmt).strftime("%Y - %m - %d")
        except ValueError:
            pass
    if len(text) >= 10:
        head = text[:10].replace("/", "-")
        parts = head.split("-")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            return f"{int(parts[0]):04d} - {int(parts[1]):02d} - {int(parts[2]):02d}"
    return text

def file_updated(path: Path):
    if not path.exists():
        return "文件不存在"
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y - %m - %d")


def file_size(path: Path):
    if not path.exists():
        return "-"
    size = path.stat().st_size
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def file_updated_time(path: Path):
    if not path.exists():
        return "文件不存在"
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y - %m - %d %H:%M")


def read_excel(_path: Path | None = None):
    static_bonds = get_bond_picker_bonds()
    if static_bonds:
        yield_cache = load_bond_picker_yields_cache()
        yields = yield_cache.get("yields") or {}
        bonds = []
        for bond in static_bonds:
            code = str(bond.get("code") or "").strip().upper()
            symbol = code.split(".", 1)[0]
            ytm = yields.get(code)
            if ytm is None:
                ytm = yields.get(symbol)
            if ytm is None:
                continue
            bonds.append([
                bond.get("code") or "",
                bond.get("name") or "",
                round(float(bond.get("term") or 0), 4),
                bond.get("implied_rating") or "",
                bond.get("issuer") or "",
                round(float(ytm), 4),
                bond.get("entity") or "",
                bond.get("ct") or "",
                bond.get("sub") or "",
                bond.get("tech") or "",
                bond.get("internal_rating") or "",
            ])
        data_date = yield_cache.get("trade_date") or load_bond_static().get("generated_at") or ""
        return bonds, data_date
    return [], load_bond_static().get("generated_at") or ""


def load_bond_data():
    global BONDS_CACHE, DATA_TIMESTAMP
    if not juyuan_config.BOND_STATIC_JSON.exists():
        BONDS_CACHE = []
        DATA_TIMESTAMP = "数据文件未找到"
        return False
    try:
        bonds, data_date = read_excel()
        BONDS_CACHE = merge_bond_rows(bonds)
        limits = load_counterparty_limits().get("limits") or {}
        rating_cache = load_rating_facts_cache()
        compliance = rating_cache.get("compliance") or {}
        rating_facts = rating_cache.get("facts") or {}
        # 缓存仅每日更新时覆盖；跨日未刷新时按事实现算兜底（不回写缓存）
        cache_current = str(rating_cache.get("as_of_date") or "") == date.today().strftime("%Y-%m-%d")
        today = date.today()
        # 单券持仓占比：信评门户持仓金额（亿元）向下取千万整数后 / 债券余额（亿元）
        holdings = load_portal_holdings()
        outstanding_by_code = {
            str(bond.get("code") or "").strip().upper(): bond.get("outstanding_amount")
            for bond in load_bond_static().get("bonds") or []
        }
        for row in BONDS_CACHE:
            value = limits.get(str(row[4] or "").strip())
            try:
                row.append(float(value) if value is not None else None)
            except (TypeError, ValueError):
                row.append(None)
            code = str(row[0] or "").strip().upper()
            bare = code.split(".", 1)[0]
            verdict = (compliance.get(code) or compliance.get(bare)) if cache_current else None
            if not verdict:
                fact = rating_facts.get(code) or rating_facts.get(bare) or {}
                result = evaluate_rating_compliance(today, fact)
                verdict = [result["status"], result["reason"]]
            row.append(verdict)
            info = holdings.get(code)
            try:
                amount = float(info.get("amount")) if info and info.get("amount") is not None else None
            except (TypeError, ValueError):
                amount = None
            outstanding = outstanding_by_code.get(code)
            try:
                outstanding = round(float(outstanding), 4) if outstanding is not None else None
            except (TypeError, ValueError):
                outstanding = None
            row.extend(holding_ratio_fields(amount, outstanding))
        DATA_TIMESTAMP = format_date_only(data_date) or file_updated(juyuan_config.BOND_STATIC_JSON)
        return True
    except Exception as exc:
        BONDS_CACHE = []
        DATA_TIMESTAMP = f"读取失败: {exc}"
        return False


# 择券数据按数据版本缓存：bond_picker_data_version() 是全部输入文件
# mtime+size 的哈希，版本不变时免掉每次请求的 deepcopy 全量债券池、
# 报价合并、逐行630合规判定与整页 json.dumps。缓存对象整体重绑
# （单条全局赋值原子），读侧拿到的一定是自洽的一份快照。
_picker_cache_lock = threading.Lock()
_picker_data_cache: dict = {"version": None, "bonds": None, "timestamp": ""}
_picker_payload_cache: dict = {
    "version": None, "bonds": None, "timestamp": "", "meta": None,
    "bonds_json": "[]", "meta_json": "{}", "api_json": "",
}


def _ensure_bond_data_locked(version: str) -> tuple[list, str, bool]:
    """确保全局 BONDS_CACHE/DATA_TIMESTAMP 与 version 对应（调用方持锁）。"""
    global _picker_data_cache
    cached = _picker_data_cache
    if cached["version"] == version and cached["bonds"] is not None:
        return cached["bonds"], cached["timestamp"], True
    ok = load_bond_data()
    if ok:
        _picker_data_cache = {
            "version": version, "bonds": BONDS_CACHE, "timestamp": DATA_TIMESTAMP,
        }
    # 读取失败不缓存，让后续请求继续重试轻量失败路径
    return BONDS_CACHE, DATA_TIMESTAMP, ok


def get_bond_picker_data() -> tuple[list, str]:
    version = bond_picker_data_version()
    cached = _picker_data_cache
    if cached["version"] == version and cached["bonds"] is not None:
        return cached["bonds"], cached["timestamp"]
    with _picker_cache_lock:
        bonds, timestamp, _ok = _ensure_bond_data_locked(version)
        return bonds, timestamp


def get_picker_payload() -> dict:
    """择券整页数据（行数据/meta/序列化JSON/接口响应体）按数据版本缓存。"""
    global _picker_payload_cache
    version = bond_picker_data_version()
    cached = _picker_payload_cache
    if cached["version"] == version and cached["meta"] is not None:
        return cached
    with _picker_cache_lock:
        cached = _picker_payload_cache
        if cached["version"] == version and cached["meta"] is not None:
            return cached
        bonds, timestamp, ok = _ensure_bond_data_locked(version)
        meta = bond_picker_market_meta(include_emotion=True)
        bonds_json = json.dumps(bonds, ensure_ascii=False)
        meta_json = json.dumps(meta, ensure_ascii=False)
        api_json = json.dumps(
            {"version": version, "bonds": bonds, "meta": meta}, ensure_ascii=False
        )
        payload = {
            "version": version, "bonds": bonds, "timestamp": timestamp, "meta": meta,
            "bonds_json": bonds_json, "meta_json": meta_json, "api_json": api_json,
        }
        if ok:
            _picker_payload_cache = payload
        return payload


def rating_compliance_status():
    cache = load_rating_facts_cache()
    counts = {"ok": 0, "fail": 0, "unknown": 0}
    for verdict in (cache.get("compliance") or {}).values():
        status = verdict[0] if isinstance(verdict, list) and verdict[0] in counts else "unknown"
        counts[status] += 1
    return {
        "missing": not bool(cache.get("facts")),
        "updated": file_updated_time(juyuan_config.RATING_FACTS_CACHE),
        "as_of": str(cache.get("as_of_date") or ""),
        "ok": f"{counts['ok']:,}",
        "fail": f"{counts['fail']:,}",
        "unknown": f"{counts['unknown']:,}",
    }


def portal_data_status():
    """信评门户同步的内评 / 对手限额 / 债项持仓缓存状态。"""
    payload = load_portal_data()
    if not payload:
        return {"missing": True, "updated": "-"}
    holdings = payload.get("holdings") or {}
    holding_count = sum(1 for b in holdings.values() if isinstance(b, dict) and b.get("is_holding"))
    return {
        "missing": False,
        "updated": payload.get("generated_at") or "-",
        "limits_date": payload.get("limits_date") or "-",
        "limit_issuers": len(payload.get("limits") or {}),
        "rating_issuers": len(payload.get("ratings") or {}),
        "holdings_date": payload.get("holdings_refresh_date") or "-",
        "holding_bonds": holding_count,
        "total_bonds": len(holdings),
    }


def status_info():
    bonds, _timestamp = get_bond_picker_data()
    static_payload = load_bond_static()
    reconciliation = load_oracle_reconciliation()
    broker_snapshot = load_broker_snapshot()
    return {
        "bond_picker": {
            # 首页口径与其他工具一致：数据文件的更新时间，而非中债估值所属交易日
            "updated": file_updated(juyuan_config.BOND_PICKER_YIELDS_CACHE),
            "total": f"{len(bonds):,}",
        },
        "bond_detail": {
            "updated": file_updated(juyuan_config.BOND_PICKER_YIELDS_CACHE),
        },
        "rating_compliance": rating_compliance_status(),
        "portal_data": portal_data_status(),
        "strategy_dashboard": {
            "updated": file_updated(STRATEGY_HTML),
            "size": file_size(STRATEGY_HTML),
        },
        "spread_monitor": {
            "updated": file_updated(SPREAD_JS),
            "size": file_size(SPREAD_JS),
        },
        "industry_prosperity": {
            "updated": file_updated(INDUSTRY_HTML),
            "size": file_size(INDUSTRY_HTML),
        },
        "ipm_tracker": {
            "updated": file_updated_time(Path(IPM_TRACKER_CACHE)),
            "size": file_size(Path(IPM_TRACKER_CACHE)),
        },
        "credit_std_dev": {
            "updated": file_updated(STD_DEV_HTML),
            "size": file_size(STD_DEV_HTML),
            "data_updated": file_updated(STD_DEV_JS),
            "data_size": file_size(STD_DEV_JS),
        },
        "primary_market_pricing": {
            "updated": file_updated_time(PRIMARY_PRICING_CACHE),
            "size": file_size(PRIMARY_PRICING_CACHE),
        },
        "institution_flow": {
            "updated": file_updated_time(INSTITUTION_FLOW_CACHE),
            "size": file_size(INSTITUTION_FLOW_CACHE),
        },
        "fund_index": {
            "updated": file_updated_time(juyuan_config.STRATEGY_FUND_PRICES_FROZEN),
            "size": file_size(juyuan_config.STRATEGY_FUND_PRICES_FROZEN),
        },
        "oracle_bonds": {
            "updated": static_payload.get("generated_at") or "-",
            "as_of": static_payload.get("as_of_date") or reconciliation.get("as_of_date") or "-",
            "total": static_payload.get("total_bonds", 0),
            "source": static_payload.get("source_file") or "-",
            "review_required": bool(reconciliation.get("review_required")),
            "comparison": reconciliation.get("comparison") or {},
        },
        "broker_market": broker_scheduler_status(),
        "broker_snapshot": {
            "updated": broker_snapshot.get("generated_at") or "-",
            "quotes": int(broker_snapshot.get("quote_count") or 0),
        },
        "rate_spread": {
            "updated": file_updated(interest_bond_settings.DATA_DIR / "spreads.db"),
            "size": file_size(interest_bond_settings.DATA_DIR / "spreads.db"),
        },
        "rate_bond_switch": {
            "updated": file_updated(interest_bond_settings.DATA_DIR / "bond_switch.db"),
            "size": file_size(interest_bond_settings.DATA_DIR / "bond_switch.db"),
        },
        "rate_issuance": {
            "updated": file_updated(interest_bond_settings.DATA_DIR / "tracker.db"),
            "size": file_size(interest_bond_settings.DATA_DIR / "tracker.db"),
        },
    }


def portal_nav(active_endpoint: str):
    sections = visible_sections()
    items = ['<style id="portal-nav-style">']
    items.append(
        ".portal-nav{--portal-nav-height:44px;position:sticky;top:0;z-index:10000;background:#fff;color:#1e293b;"
        "height:44px;display:flex;align-items:center;gap:4px;padding:0 18px;"
        "border-bottom:1px solid #dbe3ee;white-space:nowrap;font-family:-apple-system,BlinkMacSystemFont,"
        '"Segoe UI","Microsoft YaHei",sans-serif;box-sizing:border-box}'
        ".portal-nav *{box-sizing:border-box}"
        ".portal-nav .brand{font-weight:800;color:#1d4f91;font-size:14px;margin-right:12px;letter-spacing:.4px;text-decoration:none}"
        ".portal-nav a{color:#334155;text-decoration:none;font-size:12px;font-weight:600;"
        "padding:0 11px;height:30px;display:inline-flex;align-items:center;border-radius:5px;transition:all .15s}"
        ".portal-nav a:hover{color:#2563eb;background:#eff6ff}"
        ".portal-nav a.active{color:#2563eb;background:#eff6ff;font-weight:700}"
        ".portal-nav-groups{display:flex;align-items:center;gap:2px;min-width:0;flex:1}"
        ".portal-nav-knowledge{margin-right:8px!important;padding-right:16px!important;border-right:1px solid #cbd5e1;border-radius:5px 0 0 5px!important;color:#1d4f91!important}"
        ".portal-nav-group{position:relative;height:44px;display:flex;align-items:center}"
        ".portal-nav-group>button{height:30px;padding:0 11px;border:0;border-radius:5px;background:transparent;color:#334155;font-family:inherit;font-size:12px;font-weight:600;cursor:pointer}"
        ".portal-nav-group.active>button,.portal-nav-group:hover>button{color:#2563eb;background:#eff6ff}"
        ".portal-nav-menu{display:none;position:absolute;top:38px;left:0;min-width:230px;padding:7px;background:#fff;border:1px solid #dbe3ee;border-radius:8px;box-shadow:0 14px 35px rgba(15,23,42,.16)}"
        ".portal-nav-group:hover .portal-nav-menu,.portal-nav-group:focus-within .portal-nav-menu{display:grid}"
        ".portal-nav-menu a{height:auto;min-height:34px;padding:8px 10px;white-space:normal}"
        ".portal-nav-admin{margin-left:auto!important;color:#475569!important;border-left:1px solid #cbd5e1;border-radius:0 5px 5px 0!important;padding-left:16px!important}"
        "@media(max-width:900px){.portal-nav{overflow-x:auto}.portal-nav-groups{flex:none}.portal-nav-menu{position:fixed;top:42px;left:auto}.portal-nav-admin{margin-left:8px!important}}"
    )
    items.append("</style>")
    items.append('<!-- CREDIT_TOOLS_PORTAL_NAV -->')
    items.append('<div class="portal-nav" data-portal-nav="credit-tools">')
    items.append(f'<a class="brand" href="{url_for("home")}">内部研究工作台</a>')
    items.append('<div class="portal-nav-groups">')
    for section in sections:
        if section["key"] == "management":
            page = section["pages"][0]
            active_class = " active" if page["endpoint"] == active_endpoint else ""
            items.append(f'<a class="portal-nav-knowledge{active_class}" href="{url_for(page["endpoint"])}">内部知识库</a>')
            continue
        section_active = any(page["endpoint"] == active_endpoint for page in section["pages"])
        group_class = "portal-nav-group active" if section_active else "portal-nav-group"
        items.append(f'<div class="{group_class}"><button type="button">{section["title"]} ▾</button><div class="portal-nav-menu">')
        for page in section["pages"]:
            active_class = ' class="active"' if page["endpoint"] == active_endpoint else ""
            badge = '<small style="font-size:10px;font-weight:400;margin-left:6px;color:#927345">测试阶段</small>' if page.get("badge") else ''
            items.append(f'<a href="{url_for(page["endpoint"])}"{active_class}>{page["title"]}{badge}</a>')
        items.append('</div></div>')
    items.append('</div>')
    items.append(f'<a class="portal-nav-admin" href="{url_for("admin")}">后台上传</a>')
    items.append("</div>")
    return "".join(items)


def find_matching_div_end(html: str, start: int):
    depth = 0
    for match in re.finditer(r"</?div\b[^>]*>", html[start:], flags=re.I):
        token = match.group(0)
        if token.startswith("</"):
            depth -= 1
            if depth == 0:
                return start + match.end()
        else:
            depth += 1
    return -1


def remove_portal_nav_divs(html: str):
    pattern = re.compile(
        r"<div\b(?=[^>]*(?:data-portal-nav=|class=[\"'][^\"']*\bportal-nav\b))[^>]*>",
        flags=re.I,
    )
    result = html
    search_from = 0
    while True:
        match = pattern.search(result, search_from)
        if not match:
            return result
        end = find_matching_div_end(result, match.start())
        if end == -1:
            search_from = match.end()
            continue
        result = result[:match.start()] + result[end:]
        search_from = match.start()


def remove_portal_nav_css(html: str):
    cleaned = re.sub(r"<style\b[^>]*id=[\"']portal-nav-style[\"'][^>]*>.*?</style>\s*", "", html, flags=re.I | re.S)
    cleaned = re.sub(r"\s*\.portal-nav[^{}]*\{[^{}]*\}", "", cleaned, flags=re.I | re.S)
    return cleaned


def insert_portal_nav(html: str, nav: str):
    head_match = re.search(r"</head\s*>", html, flags=re.I)
    body_search_start = head_match.end() if head_match else 0
    body_match = re.search(r"<body\b[^>]*>", html[body_search_start:], flags=re.I)
    if body_match:
        insert_at = body_search_start + body_match.end()
        return html[:insert_at] + nav + html[insert_at:]
    if head_match:
        return html[:head_match.end()] + nav + html[head_match.end():]
    return nav + html


def inject_portal_nav(html: str, active_endpoint: str):
    cleaned = re.sub(r"<!-- CREDIT_TOOLS_PORTAL_NAV -->\s*", "", html, flags=re.I)
    cleaned = remove_portal_nav_divs(cleaned)
    cleaned = remove_portal_nav_css(cleaned)
    return insert_portal_nav(cleaned, portal_nav(active_endpoint))


def render_portal_template(template_name: str, active_endpoint: str, **context):
    html = render_template(template_name, **context)
    return Response(inject_portal_nav(html, active_endpoint), content_type="text/html; charset=utf-8")


from fair_value_observation.routes import register as register_fair_value_observation
register_fair_value_observation(app, login_required, admin_required, render_portal_template)

from broker_market.personal_holdings import register as register_personal_holdings
register_personal_holdings(app, login_required)


# 注入导航栏后的 HTML 缓存：仪表盘 HTML（如策略仪表盘 ~7MB）每次请求都全量读盘 +
# 全量正则注入极其昂贵，而文件仅在"一键更新"重写后才变化。按 mtime 缓存最终结果，
# 文件未变时直接复用，省去读盘与正则扫描。
_html_cache_lock = threading.Lock()
_html_cache = {}  # key -> {"mtime": float, "html": str}


def html_response(path: Path, active_endpoint: str, missing_message: str, replacements=None):
    if not path.exists():
        return Response(missing_message, status=404, content_type="text/plain; charset=utf-8")
    try:
        stat = path.stat()
        mtime = stat.st_mtime
        size = stat.st_size
    except OSError:
        mtime = None
        size = None

    cache_key = (
        str(path),
        active_endpoint,
        tuple(sorted(replacements.items())) if replacements else None,
        tuple(load_page_visibility().items()),
    )

    html = None
    with _html_cache_lock:
        ent = _html_cache.get(cache_key)
        if ent and ent["mtime"] == mtime:
            html = ent["html"]

    if html is None:
        html = path.read_text(encoding="utf-8", errors="replace")
        if replacements:
            for old, new in replacements.items():
                html = html.replace(old, new)
        html = inject_portal_nav(html, active_endpoint)
        with _html_cache_lock:
            _html_cache[cache_key] = {"mtime": mtime, "html": html}

    # HTML 每次先校验 ETag，命中时仅回 304；避免导航显隐或新增入口后仍显示旧菜单。
    etag = f'"{active_endpoint}-{int(mtime or 0)}-{size or 0}"'
    resp = Response(html, content_type="text/html; charset=utf-8")
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "private, no-cache"
    resp.make_conditional(request)
    return resp


@app.after_request
def compress_text_response(response):
    """Gzip sizeable text responses when the reverse proxy did not compress them."""
    if (
        request.method == "HEAD"
        or response.status_code < 200
        or response.status_code in {204, 205, 304}
        or response.headers.get("Content-Encoding")
        or "gzip" not in request.accept_encodings
        or request.accept_encodings["gzip"] <= 0
        or response.mimetype not in _compressible_mimetypes
    ):
        return response

    content_length = response.content_length
    if content_length is not None and content_length < COMPRESS_MIN_SIZE:
        return response

    cache_key = None
    etag = response.headers.get("ETag")
    if etag and content_length:
        cache_key = (etag, content_length, response.mimetype, COMPRESS_LEVEL)
        with _compress_cache_lock:
            compressed = _compress_cache.get(cache_key)
        if compressed is not None:
            response.direct_passthrough = False
            response.set_data(compressed)
            response.headers["Content-Encoding"] = "gzip"
            response.vary.add("Accept-Encoding")
            if etag and not etag.startswith("W/"):
                response.headers["ETag"] = f"W/{etag}"
            return response

    response.direct_passthrough = False
    payload = response.get_data()
    if len(payload) < COMPRESS_MIN_SIZE:
        return response
    compressed = gzip.compress(payload, compresslevel=COMPRESS_LEVEL)
    if len(compressed) >= len(payload):
        return response

    if cache_key is not None:
        with _compress_cache_lock:
            if len(_compress_cache) >= 32:
                _compress_cache.pop(next(iter(_compress_cache)))
            _compress_cache[cache_key] = compressed
    response.set_data(compressed)
    response.headers["Content-Encoding"] = "gzip"
    response.vary.add("Accept-Encoding")
    if etag and not etag.startswith("W/"):
        response.headers["ETag"] = f"W/{etag}"
    return response


@app.after_request
def inject_blueprint_portal_nav(response):
    active_by_blueprint = {
        pricing_bp.name: "primary_market_pricing.index",
        spread_bp.name: "spread.index",
        bond_switch_bp.name: "bond_switch.index",
        issuance_bp.name: "issuance.index",
        ipm_tracker_bp.name: "ipm_tracker.whale_dashboard",
    }
    active_endpoint = active_by_blueprint.get(request.blueprint)
    if not active_endpoint or not response.content_type.startswith("text/html"):
        return response
    # embed=1（一级发行看板内嵌的发行人分析 iframe）：不注入门户导航，避免双重导航
    if request.args.get("embed") == "1":
        return response
    response.set_data(inject_portal_nav(response.get_data(as_text=True), active_endpoint))
    return response

BACKUP_RETENTION_COUNT = 3


def file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def prune_upload_backups(backup_key: str, suffix: str) -> None:
    backups = sorted(
        UPLOADS_DIR.glob(f"{backup_key}_backup_*{suffix}"),
        key=lambda path: path.name,
        reverse=True,
    )
    for backup in backups[BACKUP_RETENTION_COUNT:]:
        backup.unlink(missing_ok=True)


def save_upload(file_storage, destination: Path, allowed_exts, backup_key: str) -> bool:
    """Replace an uploaded file atomically and retain recent distinct versions."""
    filename = file_storage.filename or ""
    ext = Path(filename).suffix.lower()
    if ext not in allowed_exts:
        raise ValueError(f"文件类型不正确，仅支持: {', '.join(sorted(allowed_exts))}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{backup_key}-", suffix=".upload", dir=destination.parent)
    os.close(fd)
    staged = Path(tmp_name)
    try:
        file_storage.save(staged)
        if destination.exists() and file_sha256(staged) == file_sha256(destination):
            return False
        backup_created = False
        if destination.exists():
            # 部分机器 datetime.now() 微秒粒度只有几毫秒，连续上传会产生同名备份
            # 互相覆盖；改用纳秒尾数避免碰撞，同时保持文件名按时间排序。
            # Windows下 time_ns() 时钟粒度约15ms，同一粒度内纳秒也可能相同：
            # 同名时追加递增尾数兜底（追加名排序在其基础名之后，不影响时间序）。
            timestamp = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{time.time_ns() % 1_000_000_000:09d}"
            backup_path = UPLOADS_DIR / f"{backup_key}_backup_{timestamp}{destination.suffix}"
            bump = 0
            while backup_path.exists():
                bump += 1
                backup_path = UPLOADS_DIR / f"{backup_key}_backup_{timestamp}_{bump}{destination.suffix}"
            shutil.copy2(destination, backup_path)
            backup_created = True
        os.replace(staged, destination)
        if backup_created:
            prune_upload_backups(backup_key, destination.suffix)
        return True
    finally:
        staged.unlink(missing_ok=True)


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("authenticated"):
        return redirect(url_for("home"))
    error = None
    if request.method == "POST":
        if request.form.get("password", "") == site_password():
            session["authenticated"] = True
            session["login_time"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            return redirect(safe_next_path(request.args.get("next")))
        error = "访问密码错误"
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/admin/login", methods=["GET", "POST"])
@login_required
def admin_login():
    next_path = safe_next_path(request.args.get("next"), url_for("admin"))
    if session.get("admin_authenticated"):
        return redirect(next_path)
    error = None
    if request.method == "POST":
        submitted = request.form.get("password", "")
        if hmac.compare_digest(submitted, admin_password()):
            session["admin_authenticated"] = True
            session["admin_login_time"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            return redirect(next_path)
        error = "后台密码错误"
    return render_template("admin_login.html", error=error)


@app.route("/admin/logout")
@login_required
def admin_logout():
    session.pop("admin_authenticated", None)
    session.pop("admin_login_time", None)
    return redirect(url_for("home"))


# 服务启动即清理上一进程遗留的运行中任务（线程已随进程死亡，避免前端复用冻结进度）
try:
    credit_research.fail_orphan_jobs()
except Exception as _exc:  # noqa: BLE001 - 清理失败不阻断服务启动
    print(f"[credit-research] 孤儿任务清理失败: {_exc}")


@app.route("/")
@login_required
def home():
    return render_portal_template(
        "home.html",
        "home",
        status=status_info(),
        sections=visible_sections(),
    )


@app.route("/bond-detail")
@login_required
def bond_detail():
    return render_portal_template(
        "bond_detail.html",
        "bond_detail",
        initial_code=str(request.args.get("code") or "").strip(),
        credit_research_visible=load_feature_visibility().get("credit_research", True),
    )


@app.route("/api/bond-detail/search")
@login_required
def api_bond_detail_search():
    query = str(request.args.get("q") or "").strip()
    if not query:
        return jsonify({"items": []})
    return jsonify({"items": search_bonds(query, request.args.get("limit", 20))})


@app.route("/api/bond-detail/<path:code>")
@login_required
def api_bond_detail(code):
    try:
        exclude_exchange_tech = str(request.args.get("exclude_exchange_tech", "1")).lower() not in {
            "0", "false", "no", "off",
        }
        horizon_months = int(request.args.get("horizon_months", 3))
        payload = build_bond_detail(
            code,
            exclude_exchange_tech=exclude_exchange_tech,
            horizon_months=horizon_months,
        )
    except KeyError as exc:
        return jsonify({"error": str(exc).strip("'")}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 422
    except Exception as exc:
        return jsonify({"error": f"债券诊断加载失败: {str(exc)[:240]}"}), 500
    response = jsonify(payload)
    response.set_etag(payload["version"])
    response.headers["Cache-Control"] = "private, no-cache"
    return response


@app.route("/api/bond-quote-history/<path:code>")
@login_required
def api_bond_quote_history(code):
    try:
        days_raw = str(request.args.get("days") or "").strip()
        start = str(request.args.get("start") or "").strip()
        end = str(request.args.get("end") or "").strip()
        payload = build_quote_history(
            code,
            days=int(days_raw) if days_raw else None,
            start=start or None,
            end=end or None,
        )
    except KeyError as exc:
        return jsonify({"error": str(exc).strip("'")}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 422
    except Exception as exc:
        return jsonify({"error": f"报价历史加载失败: {str(exc)[:240]}"}), 500
    response = jsonify(payload)
    response.set_etag(payload["version"])
    response.headers["Cache-Control"] = "private, no-cache"
    return response


@app.route("/api/bond-deal-history/<path:code>")
@login_required
def api_bond_deal_history(code):
    """单券经纪商成交：量化API首选（日度统计+盘中分钟时点），不可用时当日
    降级为经纪商抓取落盘的网页端备源汇总；区间与报价历史一致。"""
    from bond_detail import resolve_quote_history_selection
    from broker_market.dm_deals import DealsFetchError, DealsUnavailable, build_deal_history

    try:
        days_raw = str(request.args.get("days") or "").strip()
        start = str(request.args.get("start") or "").strip()
        end = str(request.args.get("end") or "").strip()
        selection = resolve_quote_history_selection(
            code,
            days=int(days_raw) if days_raw else None,
            start=start or None,
            end=end or None,
        )
        payload = build_deal_history(
            selection["code"],
            name=selection["name"],
            range_start=selection["range_start"],
            range_end=selection["range_end"],
            trading_days=len(selection["selected"]),
        )
    except KeyError as exc:
        return jsonify({"error": str(exc).strip("'")}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 422
    except DealsUnavailable as exc:
        return jsonify({"error": str(exc)}), 503
    except DealsFetchError as exc:
        return jsonify({"error": f"成交数据获取失败: {str(exc)[:240]}"}), 502
    except Exception as exc:
        return jsonify({"error": f"成交数据加载失败: {str(exc)[:240]}"}), 500
    response = jsonify(payload)
    response.set_etag(payload["version"])
    response.headers["Cache-Control"] = "private, no-cache"
    return response


def _credit_research_disabled() -> tuple | None:
    """后台隐藏“发行人信用研究”后，相关接口一律不可用（防止绕过前端直接调API）。"""
    if not load_feature_visibility().get("credit_research", True):
        return jsonify({"error": "发行人信用研究功能已在后台隐藏，如需使用请联系管理员开启"}), 404
    return None


@app.route("/api/bond-credit-research/<path:code>", methods=["GET"])
@login_required
def api_credit_research_get(code):
    """读取发行人信用研究：命中缓存返回报告，否则返回空态。"""
    disabled = _credit_research_disabled()
    if disabled:
        return disabled
    try:
        bond = credit_research.resolve_bond(code)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"读取债券信息失败: {str(exc)[:160]}"}), 500
    if not bond:
        return jsonify({"error": "未找到该债券"}), 404
    issuer = credit_research.issuer_key(bond)
    running = credit_research.get_latest_job(issuer)
    payload: dict[str, Any] = {
        "bond_code": bond.get("code"),
        "issuer_key": issuer,
        "agent_configured": credit_research.agent_configured(),
        "running": credit_research._job_view(running) if running else None,
    }
    try:
        meso_data = credit_meso.meso_supplement(str(bond.get("issuer") or ""))
        if meso_data:
            payload["meso"] = meso_data
    except Exception:  # noqa: BLE001 - 中观数据缺失不影响主流程
        pass
    cached = credit_research.get_cached_report(issuer)
    if cached:
        generated = str(cached.get("generated_at") or "")
        try:
            age_days = (datetime.now() - datetime.strptime(generated, "%Y-%m-%d %H:%M:%S")).days
        except ValueError:
            age_days = None
        payload["report"] = cached.get("report")
        payload["meta"] = {
            "generated_at": generated,
            "channel": cached.get("channel") or "",
            "model": cached.get("model") or "",
            "plugin_calls": cached.get("plugin_calls") or 0,
            "age_days": age_days,
            "stale": bool(age_days is not None and age_days >= credit_research.REPORT_TTL_DAYS),
            "validation": cached.get("validation") or {},
            "snapshot_gaps": cached.get("snapshot_gaps") or [],
            "override_updated_at": cached.get("override_updated_at") or "",
            "sections": cached.get("sections") or {},
        }
    return jsonify(payload)


@app.route("/api/bond-credit-research/<path:code>", methods=["POST"])
@login_required
def api_credit_research_start(code):
    """点击“生成发行人信用研究”：提交预设任务（后台执行，前端轮询进度）。"""
    disabled = _credit_research_disabled()
    if disabled:
        return disabled
    try:
        bond = credit_research.resolve_bond(code)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"读取债券信息失败: {str(exc)[:160]}"}), 500
    if not bond:
        return jsonify({"error": "未找到该债券"}), 404
    payload = request.get_json(silent=True) or {}
    force = bool(payload.get("force"))
    mode = str(payload.get("mode") or "full")
    if mode not in credit_research.SECTION_MODES:
        return jsonify({"error": "不支持的研究模式"}), 400
    if not credit_research.agent_configured() and not credit_research._local_llm_available():
        return jsonify({"error": "尚未配置 AI Agent 或大模型，无法生成信用研究"}), 503
    try:
        job = credit_research.start_research(bond, force=force, mode=mode)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"任务启动失败: {str(exc)[:160]}"}), 500
    return jsonify(job)


@app.route("/api/bond-credit-research/job/<job_id>", methods=["GET"])
@login_required
def api_credit_research_job(job_id):
    disabled = _credit_research_disabled()
    if disabled:
        return disabled
    job = credit_research.get_job_by_id(job_id)
    if not job:
        return jsonify({"error": "任务不存在或已清理"}), 404
    return jsonify(credit_research._job_view(job))


@app.route("/api/bond-credit-research/<path:code>/override", methods=["POST"])
@login_required
def api_credit_research_override(code):
    """人工覆盖主体分类（保留自动分类与审计记录）。"""
    disabled = _credit_research_disabled()
    if disabled:
        return disabled
    payload = request.get_json(silent=True) or {}
    new_type = str(payload.get("type") or "").strip()
    note = str(payload.get("note") or "").strip()
    if new_type not in credit_research.CLASSIFICATION_TYPES:
        return jsonify({"error": "不支持的主体分类"}), 400
    try:
        bond = credit_research.resolve_bond(code)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"读取债券信息失败: {str(exc)[:160]}"}), 500
    if not bond:
        return jsonify({"error": "未找到该债券"}), 404
    updated = credit_research.override_classification(bond, new_type, note)
    if not updated:
        return jsonify({"error": "暂无已生成的研究结果，无法覆盖分类"}), 404
    return jsonify({"report": updated.get("report"), "override_updated_at": updated.get("override_updated_at")})


@app.route("/bond-picker")
@login_required
def bond_picker():
    payload = get_picker_payload()
    return render_portal_template(
        "bond_picker.html",
        "bond_picker",
        bond_data=payload["bonds_json"],
        market_meta=payload["meta_json"],
        data_version=payload["version"],
        timestamp=payload["timestamp"],
        total=len(payload["bonds"]),
    )


@app.route("/secondary-bond-picker")
@login_required
def secondary_bond_picker():
    # Load the large quote payload through the ETag-aware API, off the UI thread.
    return render_portal_template("secondary_bond_picker.html", "secondary_bond_picker")


def _ensure_latest_emotion(snapshot):
    generated_at = str(snapshot.get("generated_at") or "")
    history = load_emotion_history()
    matching = next(
        (p for p in history.get("points") or [] if p.get("observed_at") == generated_at),
        None,
    )
    if not generated_at or (matching and "tier2_capital" in matching):
        return history
    try:
        scheduled_for = None
        if matching and matching.get("scheduled_for"):
            scheduled_for = datetime.strptime(matching["scheduled_for"], "%Y-%m-%d %H:%M:%S")
        record_market_emotion(snapshot, scheduled_for=scheduled_for)
    except Exception:
        return history
    return load_emotion_history()


def bond_picker_market_meta(include_emotion=True):
    snapshot = load_broker_snapshot()
    scheduler = broker_scheduler_status()
    broker_state = scheduler.get("broker", {})
    valuation_state = scheduler.get("bond_picker", {})
    payload = {
        "valuation_date": DATA_TIMESTAMP,
        "broker_snapshot_at": snapshot.get("generated_at") or "尚无经纪商快照",
        "broker_quote_count": int(snapshot.get("quote_count") or 0),
        "broker_state": broker_state.get("state") or "idle",
        "broker_stale": bool(broker_state.get("stale")),
        "broker_error": broker_state.get("last_error") or "",
        "broker_next_run": broker_state.get("next_run") or "",
        "broker_attempt": int(broker_state.get("attempt") or 0),
        "broker_scheduled_for": broker_state.get("scheduled_for") or "",
        "valuation_state": valuation_state.get("state") or "idle",
        "valuation_stale": bool(valuation_state.get("stale")),
        "valuation_error": valuation_state.get("last_error") or "",
        "valuation_attempt": int(valuation_state.get("attempt") or 0),
        "valuation_scheduled_for": valuation_state.get("scheduled_for") or "",
        "rating_compliance": rating_compliance_status(),
    }
    # 成交列数据：只下发当日文件，隔日/尚未首次抓取的文件不下发（页面显示为无成交）。
    deals_payload = load_deals()
    if deals_payload.get("trade_date") == datetime.now().strftime("%Y-%m-%d"):
        payload["deals"] = deals_payload.get("deals") or {}
        payload["deals_generated_at"] = deals_payload.get("generated_at") or ""
    else:
        payload["deals"] = {}
        payload["deals_generated_at"] = ""
    if include_emotion:
        history = _ensure_latest_emotion(snapshot)
        points = history.get("points") or []
        payload["emotion"] = points[-1] if points else {"value": None, "count": 0, "breakdown": {}}
        payload["emotion_history"] = points
        payload["emotion_history_version"] = history.get("version") or ""
    mover_settings = load_broker_preferences().get("ofr_mover_settings") or {}
    movers = calculate_ofr_movers(
        BONDS_CACHE, snapshot,
        comparison_mode=str(mover_settings.get("comparison_mode") or "previous_snapshot"),
        custom_baseline_at=str(mover_settings.get("custom_baseline_at") or ""),
    )
    payload["ofr_movers"] = movers["movers"]
    payload["ofr_mover_baseline_at"] = movers["baseline_at"]
    payload["ofr_mover_status"] = movers["status"]
    payload["ofr_mover_current_at"] = movers["current_at"]
    payload["ofr_mover_comparison_mode"] = movers["comparison_mode"]
    payload["ofr_mover_comparison_label"] = movers["comparison_label"]
    payload["ofr_mover_available_baselines"] = movers["available_baselines"]
    return payload


@app.route("/api/bond-picker/data")
@app.route("/api/secondary-bond-picker/data")
@login_required
def api_bond_picker_data():
    _ensure_latest_emotion(load_broker_snapshot())
    version = bond_picker_data_version()
    if request.if_none_match.contains_weak(version):
        response = Response(status=304)
        response.set_etag(version)
        return response
    payload = get_picker_payload()
    response = Response(payload["api_json"], mimetype="application/json")
    response.set_etag(version)
    response.headers["Cache-Control"] = "private, no-cache"
    return response


@app.get("/api/secondary-bond-picker/quotes/<day>")
@login_required
def api_picker_quote_day(day):
    from broker_market.storage import picker_quote_day

    try:
        payload = picker_quote_day(day)
    except ValueError:
        return jsonify(error="日期格式应为 YYYY-MM-DD"), 400
    response = Response(payload, mimetype="application/json")
    response.headers["Cache-Control"] = "private, no-cache"
    return response


@app.route("/api/bond-picker/preferences", methods=["GET", "PUT"])
@app.route("/api/secondary-bond-picker/preferences", methods=["GET", "PUT"])
@login_required
def api_bond_picker_preferences():
    if request.method == "GET":
        return jsonify(load_broker_preferences())
    try:
        return jsonify(save_broker_preferences(request.get_json(silent=False)))
    except (TypeError, ValueError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/strategy-dashboard")
@login_required
def strategy_dashboard():
    local_echarts = url_for("static", filename="vendor/echarts.min.js")
    return html_response(
        STRATEGY_HTML,
        "strategy_dashboard",
        "信用骑乘策略 HTML 文件不存在，请先执行后台一键更新。",
        replacements={
            "信用债策略仪表盘": "信用骑乘策略",
            "骑乘效应与配置策略仪表盘": "信用骑乘策略",
            "https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js": local_echarts,
            "https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js": local_echarts,
            "</head>": "<style id=\"portal-strategy-colors\">.header{background:#fff!important;border-bottom:1px solid #e2e8f0!important;box-shadow:0 2px 10px rgba(15,23,42,.06)!important}.header h1{background:none!important;color:#1e293b!important;-webkit-text-fill-color:#1e293b!important}</style></head>",
        },
    )


@app.route("/spread-monitor")
@login_required
def spread_monitor():
    return render_portal_template("spread_monitor.html", "spread_monitor")


@app.route("/data/spread_monitor/spread_data.js")
@login_required
def spread_data_js():
    if not SPREAD_JS.exists():
        return Response("var SPREAD_DATA = {data: [], total_bonds: 0, update_time: '数据文件未找到'};", mimetype="application/javascript; charset=utf-8")
    return send_file(SPREAD_JS, mimetype="application/javascript")


@app.route("/api/spread-monitor/range")
@login_required
def api_spread_monitor_range():
    """存量债利差监控·自定义区间查询：期初/期末自动回退到 ≤请求日 的最近缓存交易日。"""
    from spread_range import RangeError, compute_range

    try:
        result = compute_range((request.args.get("start") or "").strip(),
                               (request.args.get("end") or "").strip())
    except RangeError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result)


@app.route("/spread-monitor/range/xlsx")
@login_required
def spread_monitor_range_xlsx():
    """区间利差查询导出 xlsx（服务端读 spread_history_cache.json 计算，历史缓存不下发浏览器）。"""
    from spread_range import RangeError, build_range_workbook, compute_range

    try:
        result = compute_range((request.args.get("start") or "").strip(),
                               (request.args.get("end") or "").strip())
    except RangeError as exc:
        return jsonify({"error": str(exc)}), 400
    return send_file(
        build_range_workbook(result),
        as_attachment=True,
        download_name=f"利差区间_{result['start_used']}-{result['end_used']}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/api/export/table-xlsx", methods=["POST"])
@login_required
def api_export_table_xlsx():
    """通用表格导出：前端把当前界面筛选后的表头与行 POST 过来装配 xlsx（所见即所得）。"""
    from table_export import (
        MAX_HEADERS, MAX_ROWS, build_table_workbook, sanitize_filename, sanitize_sheet_name,
    )

    payload = request.get_json(silent=True) or {}
    headers = payload.get("headers")
    rows = payload.get("rows")
    if (not isinstance(headers, list) or not headers or len(headers) > MAX_HEADERS
            or not all(isinstance(h, str) and h.strip() for h in headers)):
        return jsonify({"error": "表头格式不正确"}), 400
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        return jsonify({"error": f"导出行数超上限（{MAX_ROWS}）"}), 400
    filename = sanitize_filename(payload.get("filename") or "导出表格")
    sheet = sanitize_sheet_name(payload.get("sheet") or "数据")
    return send_file(
        build_table_workbook(headers, rows, sheet),
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/broker-data")
@login_required
def broker_data():
    return render_portal_template("broker_data.html", "broker_data")


@app.route("/api/broker-data")
@login_required
def api_broker_data():
    from broker_market.analytics import build_dashboard
    try:
        payload = build_dashboard(start=request.args.get("start"), end=request.args.get("end"),
                                  scope=request.args.get("scope", "all"))
        response = jsonify(payload)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError:
        app.logger.exception("经纪商数据读取失败")
        return jsonify({"error": "经纪商本地数据暂不可读，请稍后重试"}), 503


@app.route("/api/broker-download/history")
@login_required
def api_broker_download_history():
    """历史快照可选时点（按日分组、最新在前），供下载页级联下拉。"""
    by_date: dict[str, list[str]] = {}
    for name in list_quote_history():
        stem = name[:-5] if name.endswith(".json") else name
        day = f"{stem[:4]}-{stem[4:6]}-{stem[6:8]}"
        by_date.setdefault(day, []).append(f"{stem[9:11]}:{stem[11:13]}:{stem[13:15]}")
    dates = sorted(by_date, reverse=True)
    return jsonify({
        "dates": dates,
        "by_date": {day: by_date[day] for day in dates},
    })


@app.route("/broker-data/download/xlsx")
@login_required
def broker_data_download_xlsx():
    """经纪商报价快照导出 Excel：缺省最新，?at=YYYYMMDD_HHMMSS 指定历史时点，?date=YYYYMMDD 取该日最后快照，
    ?start=YYYYMMDD&end=YYYYMMDD 区间内每日最后快照堆叠导出（跨度上限31天）。"""
    from broker_market.export_xlsx import build_quote_workbook, build_range_workbook, snapshot_key

    at = (request.args.get("at") or "").strip()
    day = (request.args.get("date") or "").strip()
    start = (request.args.get("start") or "").strip()
    end = (request.args.get("end") or "").strip()
    if at:
        stems = {name[:-5] for name in list_quote_history()}
        if not re.fullmatch(r"\d{8}_\d{6}", at) or at not in stems:
            return jsonify({"error": f"未找到历史快照 {at}"}), 404
        payload = load_json(HISTORY_DIR / f"{at}.json", {})
    elif day:
        if not re.fullmatch(r"\d{8}", day):
            return jsonify({"error": "date 参数格式应为 YYYYMMDD"}), 400
        matches = [name for name in list_quote_history() if name.startswith(day)]
        if not matches:
            return jsonify({"error": f"{day} 当日没有历史快照"}), 404
        payload = load_json(HISTORY_DIR / matches[-1], {})
    elif start or end:
        if not start or not end:
            return jsonify({"error": "区间下载需同时提供 start 与 end（YYYYMMDD）"}), 400
        if not re.fullmatch(r"\d{8}", start) or not re.fullmatch(r"\d{8}", end):
            return jsonify({"error": "start/end 参数格式应为 YYYYMMDD"}), 400
        try:
            span = (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days
        except ValueError:
            return jsonify({"error": "start/end 不是有效日期"}), 400
        if span < 0:
            return jsonify({"error": "start 不能晚于 end"}), 400
        if span > 30:
            return jsonify({"error": "区间跨度最长31天，请分段下载"}), 400
        names = [n for n in list_quote_history() if start <= n[:8] <= end]
        if not names:
            return jsonify({"error": f"{start}~{end} 区间内没有历史快照"}), 404
        last_of_day: dict[str, str] = {}
        for name in names:
            last_of_day[name[:8]] = name
        payloads = []
        for name in last_of_day.values():
            payload = load_json(HISTORY_DIR / name, {})
            if payload.get("quotes"):
                payloads.append(payload)
        if not payloads:
            return jsonify({"error": "所选区间快照均无报价数据"}), 404
        buf = io.BytesIO()
        build_range_workbook(payloads).save(buf)
        buf.seek(0)
        response = send_file(
            buf,
            as_attachment=True,
            download_name=f"经纪商报价区间_{start}_{end}.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
    else:
        payload = load_broker_snapshot()

    if not payload.get("quotes"):
        return jsonify({"error": "所选快照暂无报价数据"}), 404

    buf = io.BytesIO()
    build_quote_workbook(payload).save(buf)
    buf.seek(0)
    response = send_file(
        buf,
        as_attachment=True,
        download_name=f"经纪商报价_{snapshot_key(payload)}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/institution-flow")
@login_required
def institution_flow():
    return render_portal_template("institution_flow.html", "institution_flow")


def institution_flow_forward_args():
    return [
        (key, value)
        for key, values in request.args.lists()
        for value in values
    ]


@app.route("/institution-flow/bondflow/api/<path:subpath>")
@login_required
def institution_flow_proxy(subpath):
    import time

    is_options = subpath.rstrip("/") == "options" and not request.args
    if is_options:
        cached = _institution_flow_options
        if cached["payload"] is not None and time.time() - cached["timestamp"] < INSTITUTION_FLOW_OPTIONS_TTL:
            return jsonify(cached["payload"])
    cache_key = (subpath.rstrip("/"), tuple(sorted(institution_flow_forward_args())))
    if not is_options and INSTITUTION_FLOW_QUERY_TTL > 0:
        with _institution_flow_cache_lock:
            cached = _institution_flow_cache.get(cache_key)
        if cached and time.time() - cached["timestamp"] < INSTITUTION_FLOW_QUERY_TTL:
            return app.response_class(
                cached["content"], status=cached["status"], content_type=cached["content_type"],
            )
    try:
        response = _institution_flow_http.get(
            f"{INSTITUTION_FLOW_UPSTREAM}/{subpath}",
            params=institution_flow_forward_args(),
            timeout=INSTITUTION_FLOW_TIMEOUT,
        )
    except requests.RequestException as exc:
        return jsonify({"error": f"上游数据请求失败: {exc}"}), 502
    if is_options and response.ok:
        try:
            _institution_flow_options.update(timestamp=time.time(), payload=response.json())
        except ValueError:
            pass
    elif response.ok and INSTITUTION_FLOW_QUERY_TTL > 0:
        with _institution_flow_cache_lock:
            if len(_institution_flow_cache) >= INSTITUTION_FLOW_CACHE_MAX:
                _institution_flow_cache.pop(next(iter(_institution_flow_cache)))
            _institution_flow_cache[cache_key] = {
                "timestamp": time.time(),
                "content": response.content,
                "status": response.status_code,
                "content_type": response.headers.get("Content-Type", "application/json"),
            }
    return app.response_class(
        response.content,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", "application/json"),
    )


@app.route("/institution-flow/api/overlay/meta")
@login_required
def institution_flow_overlay_meta():
    try:
        return jsonify(institution_flow_data.get_meta())
    except Exception as exc:
        return jsonify({"error": f"叠加曲线元数据加载失败: {exc}"}), 500


@app.route("/institution-flow/api/overlay/yield")
@login_required
def institution_flow_overlay_yield():
    curve = request.args.get("curve", "")
    tenor = request.args.get("tenor", "")
    if not curve or not tenor:
        return jsonify({"error": "缺少参数 curve / tenor"}), 400
    try:
        return jsonify(institution_flow_data.get_yield_series(curve, tenor))
    except Exception as exc:
        return jsonify({"error": f"收益率数据加载失败: {exc}"}), 500


@app.route("/institution-flow/api/overlay/spread")
@login_required
def institution_flow_overlay_spread():
    category = request.args.get("category", "")
    tenor = request.args.get("tenor", "")
    if not category or not tenor:
        return jsonify({"error": "缺少参数 category / tenor"}), 400
    try:
        return jsonify(institution_flow_data.get_spread_series(category, tenor))
    except Exception as exc:
        return jsonify({"error": f"利差数据加载失败: {exc}"}), 500


@app.route("/institution-flow/healthz")
@login_required
def institution_flow_healthz():
    return jsonify({"ok": True, "upstream": INSTITUTION_FLOW_UPSTREAM})



@app.route("/industry-prosperity")
@login_required
def industry_prosperity():
    return html_response(INDUSTRY_HTML, "industry_prosperity", "行业景气度跟踪 HTML 文件不存在，请先到后台上传。")


@app.route("/credit-std-dev")
@login_required
def credit_std_dev():
    local_echarts = url_for("static", filename="vendor/echarts.min.js")
    today_focus_css = url_for("static", filename="credit_std_dev/today_focus.css")
    today_focus_js = url_for("static", filename="credit_std_dev/today_focus.js")
    return html_response(
        STD_DEV_HTML,
        "credit_std_dev",
        "信用债两倍标准差 HTML 文件不存在，请先到后台上传。",
        replacements={
            'src="data/spread_data.js"': f'src="{url_for("credit_std_dev_data_js")}"',
            "src='data/spread_data.js'": f"src='{url_for('credit_std_dev_data_js')}'",
            "https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js": local_echarts,
            "</head>": (
                f'<link rel="stylesheet" href="{today_focus_css}">\n'
                '<style id="portal-credit-std-colors">'
                ".header{background:#fff!important;color:#1e293b!important;"
                "border-bottom:1px solid #e2e8f0!important;"
                "box-shadow:0 2px 10px rgba(15,23,42,.06)!important}"
                ".header h1{color:#1e293b!important}"
                ".header{position:sticky!important;top:var(--portal-nav-height,44px)!important;z-index:80!important}"
                "</style>\n</head>"
            ),
            "</body>": f'<script src="{today_focus_js}"></script>\n</body>',
        },
    )


@app.route("/data/credit_std_dev/spread_data.js")
@login_required
def credit_std_dev_data_js():
    if not STD_DEV_JS.exists():
        return Response("var SPREAD_DATA = {categories: [], tenors_by_category: {}, data: {}, update_time: '数据文件未找到'};", mimetype="application/javascript; charset=utf-8")
    return send_file(STD_DEV_JS, mimetype="application/javascript")
@app.route("/admin", methods=["GET", "POST"])
@login_required
@admin_required
def admin():
    message = None
    error = None
    if request.method == "POST":
        target = request.form.get("target", "")
        if target == "page_visibility":
            save_page_visibility(
                request.form.getlist("visible_pages"),
                request.form.getlist("visible_features"),
            )
            message = "页面显隐设置已保存并即时生效。"
        else:
            file = request.files.get("file")
        if target != "page_visibility" and (not file or not file.filename):
            error = "请选择要上传的文件"
        elif target != "page_visibility":
            try:
                if target == "unified_excel":
                    error = "基金指数已改为每日自动从量化数据库同步，不再支持 Excel 上传"
                elif target == "bond_picker":
                    error = "债券清单由 Oracle 自动更新，不再支持 Excel 上传"
                elif target == "strategy_dashboard":
                    error = "信用骑乘策略 HTML 上传入口已停用，请使用基金指数 Excel 和一键更新"
                elif target == "spread_monitor_js":
                    error = "利差监控 JS 上传入口已停用，请使用一键更新"
                elif target == "spread_monitor_bond_list":
                    error = "存量债券清单由 Oracle 自动更新，不再支持 Excel 上传"
                elif target == "industry_prosperity":
                    save_upload(file, INDUSTRY_HTML, {".html", ".htm"}, "industry_prosperity")
                    message = "行业景气度跟踪 HTML 上传成功。"
                elif target == "credit_std_dev_js":
                    error = "两倍标准差数据由数据库一键更新自动维护，不再支持 JS 上传"
                else:
                    error = "未知上传目标"
            except Exception as exc:
                error = f"上传失败: {exc}"
    return render_portal_template(
        "admin.html",
        "admin",
        status=status_info(),
        update_status=get_update_status(),
        message=message,
        error=error,
        page_sections=PAGE_SECTIONS,
        page_visibility=load_page_visibility(),
        page_features=PAGE_FEATURES,
        feature_visibility=load_feature_visibility(),
    )


@app.route("/admin/start-db-update", methods=["POST"])
@login_required
@admin_required
def admin_start_db_update():
    modules = request.form.getlist("modules")
    ok, message = start_update(modules or None)
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return {"ok": ok, "message": message, "status": get_update_status()}
    return redirect(url_for("admin"))


@app.route("/admin/start-broker-update", methods=["POST"])
@login_required
@admin_required
def admin_start_broker_update():
    ok, message = trigger_broker_update("broker")
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return {"ok": ok, "message": message, "status": broker_scheduler_status()}
    return redirect(url_for("admin"))


@app.route("/admin/refresh-rating-cache", methods=["POST"])
@login_required
@admin_required
def admin_refresh_rating_cache():
    """单独重建合规630评级事实缓存（Oracle 在线时可用，无需跑完整一键更新）。"""
    try:
        payload = refresh_rating_compliance_cache()
        return {"ok": True, "message": f"630评级缓存已重建：{len(payload['facts']):,} 条（基准日 {payload['as_of_date']}）"}
    except Exception as exc:
        return {"ok": False, "message": f"630评级缓存重建失败：{exc}"}, 500


@app.route("/admin/api/llm", methods=["GET"])
@login_required
@admin_required
def admin_llm_overview():
    return {"providers": llm_config.provider_overview(), "priority": llm_config.get_settings()["priority"]}


@app.route("/admin/api/llm/test", methods=["POST"])
@login_required
@admin_required
def admin_llm_test():
    return {"results": llm_config.test_all_providers()}


@app.route("/admin/api/ai-agent", methods=["GET"])
@login_required
@admin_required
def admin_ai_agent_overview():
    return credit_research.agent_connection_overview()


@app.route("/admin/api/ai-agent/test", methods=["POST"])
@login_required
@admin_required
def admin_ai_agent_test():
    result = credit_research.test_agent_connection()
    return result, (200 if result["ok"] else 503)


@app.route("/admin/api/dm-quant", methods=["GET"])
@login_required
@admin_required
def admin_dm_quant_overview():
    """DM 量化API（债券详查成交数据）配置概览，密钥脱敏。"""
    from broker_market.dm_deals import deals_overview
    return deals_overview()


@app.route("/admin/api/dm-quant/test", methods=["POST"])
@login_required
@admin_required
def admin_dm_quant_test():
    """DM 量化API连通性检测：一次最小只读请求，不写缓存。"""
    from broker_market.dm_deals import test_deals_connectivity
    result = test_deals_connectivity()
    return result, (200 if result["ok"] else 503)


@app.route("/admin/api/oracle-pool-apply", methods=["GET"])
@login_required
@admin_required
def admin_oracle_pool_apply_status():
    """Oracle 债券池应用任务状态（管理页核对候选池差异后触发）。"""
    from juyuan_update.oracle_pool_apply import load_status
    return jsonify(load_status())


@app.route("/admin/api/oracle-pool-apply", methods=["POST"])
@login_required
@admin_required
def admin_oracle_pool_apply_start():
    """强制应用 Oracle 候选债券池并重建择券估值缓存（后台运行，约数分钟）。"""
    from juyuan_update.oracle_pool_apply import start_apply
    ok, message = start_apply()
    return jsonify({"ok": ok, "message": message}), (200 if ok else 409)


@app.route("/admin/api/dm-accounts", methods=["GET"])
@login_required
@admin_required
def admin_dm_accounts_overview():
    """DM 经纪商行情账号池：列表（密码脱敏）与可用性摘要。"""
    return dm_accounts.overview()


@app.route("/admin/api/dm-accounts", methods=["POST"])
@login_required
@admin_required
def admin_dm_accounts_add():
    payload = request.get_json(silent=True) or {}
    try:
        dm_accounts.add_account(
            payload.get("username"), payload.get("password"), payload.get("note") or "",
        )
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}, 400
    return {"ok": True, "message": "账号已添加", "data": dm_accounts.overview()}


@app.route("/admin/api/dm-accounts/update", methods=["POST"])
@login_required
@admin_required
def admin_dm_accounts_update():
    """更新账号：enabled / note / password / reset_failures。"""
    payload = request.get_json(silent=True) or {}
    username = str(payload.get("username") or "").strip()
    fields: dict[str, Any] = {}
    if "enabled" in payload:
        fields["enabled"] = bool(payload.get("enabled"))
    if "note" in payload:
        fields["note"] = payload.get("note")
    if "password" in payload:
        fields["password"] = payload.get("password")
    if payload.get("reset_failures"):
        fields["reset_failures"] = True
    try:
        dm_accounts.update_account(username, **fields)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}, 400
    return {"ok": True, "message": "账号已更新", "data": dm_accounts.overview()}


@app.route("/admin/api/dm-accounts/delete", methods=["POST"])
@login_required
@admin_required
def admin_dm_accounts_delete():
    payload = request.get_json(silent=True) or {}
    try:
        dm_accounts.delete_account(str(payload.get("username") or "").strip())
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}, 400
    return {"ok": True, "message": "账号已删除", "data": dm_accounts.overview()}


@app.route("/admin/api/dm-accounts/test", methods=["POST"])
@login_required
@admin_required
def admin_dm_accounts_test():
    """连通性测试：登录 + 读取权限资源（只读）。username 为空时测试全部启用账号。"""
    payload = request.get_json(silent=True) or {}
    username = str(payload.get("username") or "").strip() or None
    try:
        from broker_market.fetcher import test_connectivity
        results = test_connectivity(username)
    except ValueError as exc:
        return {"ok": False, "message": str(exc), "results": []}, 400
    except Exception as exc:  # dm_client_local 缺失等环境问题
        return {"ok": False, "message": f"{type(exc).__name__}: {exc}"[:200], "results": []}, 500
    ok_count = sum(1 for item in results if item.get("ok"))
    return {
        "ok": ok_count == len(results),
        "message": f"测试完成：{ok_count}/{len(results)} 个账号可用",
        "results": results,
        "data": dm_accounts.overview(),
    }


@app.route("/admin/api/llm/priority", methods=["POST"])
@login_required
@admin_required
def admin_llm_priority():
    data = request.get_json(silent=True) or {}
    priority = data.get("priority")
    if not isinstance(priority, list):
        return {"ok": False, "message": "请提供模型优先级列表"}, 400
    settings = llm_config.save_priority([str(p) for p in priority])
    return {"ok": True, "message": "大模型优先级已保存，即时生效", "priority": settings["priority"]}


@app.route("/api/status")
@login_required
@admin_required
def api_status():
    return status_info()


@app.route("/api/update-status")
@login_required
@admin_required
def api_update_status():
    return get_update_status()


for directory in [BOND_DIR, STRATEGY_DIR, SPREAD_DIR, INDUSTRY_DIR, STD_DEV_JS.parent, INSTITUTION_FLOW_CACHE.parent, PRIMARY_PRICING_CACHE.parent, CONFIG_DIR, UPLOADS_DIR, juyuan_config.PROJECT2_BOND_EXCEL.parent, juyuan_config.STRATEGY_FUND_PRICES_FROZEN.parent, juyuan_config.BOND_STATIC_JSON.parent, juyuan_config.BOND_PICKER_YIELDS_CACHE.parent, MARKET_DIR]:
    directory.mkdir(parents=True, exist_ok=True)

ensure_broker_directories()
interest_spread_db.initialize()
interest_bond_switch_db.initialize()
interest_issuance_db.initialize()
init_ipm_tracker()
load_bond_data()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5011"))
    host = os.environ.get("HOST", "127.0.0.1")
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    if os.environ.get("BROKER_SCHEDULER_ENABLED", "1") == "1":
        start_broker_scheduler()
    from fair_value_observation.scheduler import start as start_fair_value_observation
    start_fair_value_observation()
    if os.environ.get("BOND_MONITOR_SCHEDULERS_ENABLED", "1") == "1":
        init_spread()
        init_bond_switch()
        init_issuance()
    # 信用债一级发行看板（Node 服务）预热点位：失败不阻断门户启动，代理层会再兜底拉起
    if not ensure_bond_dashboard():
        print("[dev] 一级发行看板 Node 服务未能自动拉起，首次访问时将由代理重试", flush=True)
    app.run(host=host, port=port, debug=debug, use_reloader=False)
