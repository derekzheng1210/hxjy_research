from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import statistics
import threading
import time
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from broker_market.storage import (
    HISTORY_DIR,
    OUTLIER_THRESHOLD_BP,
    SNAPSHOT_PATH,
    bare_code,
    finite_number,
    list_quote_history,
    load_json as load_market_json,
    load_snapshot,
    normalize_code,
)
from juyuan_update import config
from juyuan_update.db import connect
from juyuan_update.generators import curve_for_bond, read_js_data
from juyuan_update.neiping_portal_fetch import load_portal_data
from juyuan_update.unified_excel import (
    load_bond_static,
    load_bond_picker_yields_cache,
    load_json,
    load_portal_holdings,
    normalize_rating,
    load_spread_history_cache,
)
HOLDING_DAYS_BY_MONTHS = {3: 91, 6: 182}

# 详情 payload 结构版本：字段增删时递增，确保浏览器 ETag 失效拿到新结构
DETAIL_SCHEMA_VERSION = "v3"

# 单券持仓占比预警线（%）：超过该值前端标红提示集中度
HOLDING_RATIO_ALERT_PCT = 20.0

# 主体曲线外推：目标期限落在样本区间外时，样本（不含目标债）不少于该数量才允许外推。
# 偏离边界不超过 EXTRAPOLATION_LINEAR_MAX_GAP 年时用最小二乘线性外推；更远时改用
# “最近样本相对同隐含评级曲线的平均利差 + 评级曲线在目标期限收益率”推算，可达距离
# 不超过 max(EXTRAPOLATION_SPREAD_MIN_REACH, 样本区间跨度×比例)
EXTRAPOLATION_MIN_SAMPLES = 4
EXTRAPOLATION_LINEAR_MAX_GAP = 1.0
EXTRAPOLATION_SPREAD_MIN_REACH = 2.0
EXTRAPOLATION_SPREAD_REACH_RATIO = 1.0

CURVE_TO_STD_CATEGORY = {
    "中短票AAA": "中短票AAA-国开",
    "中短票AA+": "中短票AA+-国开",
    "中短票AA": "中短票AA-国开",
    "大行二级资本债": "大行二级资本债-国开",
    "股份行二级资本债": "股份行二级资本债-国开",
}

_instrument_cache: dict[str, dict[str, Any]] = {}
_instrument_lock = threading.Lock()
_logger = logging.getLogger(__name__)

# 这些数据文件由每日更新和盘中报价任务原子替换。读模型只在文件版本变化时
# 重建，避免每个详情/搜索请求都深拷贝约 10MB 的债券池并重建索引。
_read_model_lock = threading.RLock()
_read_model: dict[str, Any] | None = None
_spread_model_lock = threading.RLock()
_spread_model: dict[str, Any] | None = None
_js_cache_lock = threading.RLock()
_js_cache: dict[Path, tuple[tuple[int, int] | None, dict[str, Any]]] = {}
_quote_cache_lock = threading.RLock()
_quote_cache: dict[Path, tuple[tuple[int, int] | None, dict[str, Any], dict[str, dict[str, Any]]]] = {}

# 本券报价历史（全部盘中时点）：单日提取结果与整段响应分开缓存。
# 提取缓存按 (交易日, 债券) 存 {文件名: (签名, 行)}，日内新快照落盘后只解析新增文件；
# 响应缓存键含区间与数据版本，仅用于免去毫秒级的重组装。
QUOTE_HISTORY_MAX_RANGE_DAYS = 30
QUOTE_HISTORY_DAY_CACHE_MAX_ENTRIES = 400
QUOTE_HISTORY_PAYLOAD_CACHE_MAX_ENTRIES = 48
_quote_history_day_lock = threading.RLock()
_quote_history_day_cache: dict[tuple[str, str], dict[str, tuple[tuple[int, int] | None, dict[str, Any] | None]]] = {}
_quote_history_payload_lock = threading.RLock()
_quote_history_payload_cache: dict[tuple[str, str, str], tuple[str, dict[str, Any]]] = {}

DETAIL_CACHE_TTL_SECONDS = max(1, int(os.environ.get("BOND_DETAIL_CACHE_TTL_SECONDS", "300")))
DETAIL_CACHE_MAX_ENTRIES = max(8, int(os.environ.get("BOND_DETAIL_CACHE_MAX_ENTRIES", "256")))
_detail_cache_lock = threading.RLock()
_detail_cache: dict[tuple[str, str, bool, int], tuple[float, dict[str, Any]]] = {}
_detail_inflight: dict[tuple[str, str, bool, int], threading.Lock] = {}
_detail_timings: list[float] = []

# 默认查询 Oracle，确保骑乘收益可取得票息与现金流；未接入 Oracle 的部署可通过
# 环境变量显式关闭并让该模块快速降级，页面其他确定性模块仍可正常返回。
ORACLE_INSTRUMENT_ENABLED = os.environ.get("BOND_DETAIL_ORACLE_ENABLED", "1").lower() in {
    "1", "true", "yes", "on",
}
ORACLE_INSTRUMENT_TIMEOUT_MS = max(100, int(os.environ.get("BOND_DETAIL_ORACLE_TIMEOUT_MS", "3000")))


def _path_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def _cached_js_data(path: Path) -> dict[str, Any]:
    signature = _path_signature(path)
    with _js_cache_lock:
        cached = _js_cache.get(path)
        if cached and cached[0] == signature:
            return cached[1]
    payload = read_js_data(path) or {}
    with _js_cache_lock:
        _js_cache[path] = (signature, payload)
    return payload


def _read_model_signature() -> tuple[tuple[int, int] | None, ...]:
    return (
        _path_signature(config.BOND_STATIC_JSON),
        _path_signature(config.PORTAL_DATA_JSON),
        _path_signature(config.BOND_PICKER_YIELDS_CACHE),
    )


def _build_read_model(signature: tuple[tuple[int, int] | None, ...]) -> dict[str, Any]:
    # 详情计算不会修改债券原始嵌套字段，只复制最外层 dict 并叠加门户字段。
    # 相比 get_spread_monitor_bonds 的 deepcopy，可避免每次数据版本更新复制整个 10MB+
    # 数据树，同时维持调用方看到的字段与原逻辑一致。
    portal = load_portal_data() or {}
    ratings = portal.get("ratings") or {}
    # 门户 holdings 的键是裸代码，须用 load_portal_holdings 归一成带后缀代码后再按
    # bond.code 匹配（此前直接用裸键查找，持仓标记恒为 False）
    holdings = load_portal_holdings()
    bonds: list[dict[str, Any]] = []
    for raw_bond in load_bond_static().get("bonds", []):
        bond = dict(raw_bond)
        issuer = str(bond.get("issuer") or "").strip()
        rating = ratings.get(issuer)
        if rating:
            bond["internal_rating"] = normalize_rating(rating)
        holding = holdings.get(bond.get("code"))
        if holding is not None:
            amount = float(holding.get("amount") or 0)
            bond["is_holding"] = amount != 0
            bond["holding_amount"] = round(amount, 6)
            bond["holding_date"] = holding.get("holding_date") or ""
        elif holdings:
            bond["is_holding"] = False
        bonds.append(bond)
    by_code: dict[str, dict[str, Any]] = {}
    by_issuer: dict[str, list[dict[str, Any]]] = {}
    search_rows: list[tuple[str, str, str, dict[str, Any]]] = []
    for bond in bonds:
        code = normalize_code(bond.get("code"))
        if not code:
            continue
        by_code[code] = bond
        by_code.setdefault(bare_code(code), bond)
        issuer = str(bond.get("issuer") or "").strip()
        if issuer:
            by_issuer.setdefault(issuer, []).append(bond)
        search_rows.append((
            code,
            str(bond.get("name") or "").lower(),
            issuer.lower(),
            bond,
        ))
    yield_payload = load_bond_picker_yields_cache()
    yields: dict[str, float] = {}
    for raw_code, raw_value in (yield_payload.get("yields") or {}).items():
        value = finite_number(raw_value)
        code = normalize_code(raw_code)
        if value is None or not code:
            continue
        yields[code] = value
        yields.setdefault(bare_code(code), value)
    return {
        "signature": signature,
        "bonds": bonds,
        "by_code": by_code,
        "by_issuer": by_issuer,
        "search_rows": search_rows,
        "yields": yields,
        "yield_payload": yield_payload,
    }


def _get_read_model() -> dict[str, Any]:
    signature = _read_model_signature()
    with _read_model_lock:
        global _read_model
        if _read_model is None or _read_model["signature"] != signature:
            _read_model = _build_read_model(signature)
        return _read_model


def _spread_model_signature() -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    return _path_signature(config.SPREAD_JS), _path_signature(config.SPREAD_HISTORY_CACHE)


def _build_spread_model(signature: tuple[tuple[int, int] | None, tuple[int, int] | None]) -> dict[str, Any]:
    payload = _cached_js_data(config.SPREAD_JS)
    row_index: dict[str, dict[str, Any]] = {}
    for row in payload.get("data") or []:
        code = normalize_code(row.get("code"))
        if code:
            row_index[code] = row
            row_index.setdefault(bare_code(code), row)
    dates = dict(payload.get("dates") or {})
    history_cache = load_spread_history_cache().get("dates") or {}
    current = str(dates.get("当前") or "").replace("-", "")[:8]
    one_year = _one_year_reference(history_cache, current) if current else ""
    if one_year:
        dates["一年前"] = one_year
    return {
        "signature": signature,
        "payload": payload,
        "row_index": row_index,
        "dates": dates,
        "history_cache": history_cache,
        "one_year": one_year,
    }


def _get_spread_model() -> dict[str, Any]:
    signature = _spread_model_signature()
    with _spread_model_lock:
        global _spread_model
        if _spread_model is None or _spread_model["signature"] != signature:
            _spread_model = _build_spread_model(signature)
        return _spread_model


def _number(value: Any, digits: int = 4) -> float | None:
    result = finite_number(value)
    return round(result, digits) if result is not None else None


def _date_text(value: Any) -> str:
    text = str(value or "").strip().replace("-", "")[:8]
    if len(text) != 8 or not text.isdigit() or text <= "19010101":
        return ""
    try:
        return datetime.strptime(text, "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _parse_date(value: Any) -> date | None:
    text = _date_text(value)
    try:
        return datetime.strptime(text, "%Y-%m-%d").date() if text else None
    except ValueError:
        return None


def _bond_indexes() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    model = _get_read_model()
    return model["bonds"], model["by_code"], model["by_issuer"]


def _yield_indexes() -> tuple[dict[str, float], dict[str, Any]]:
    model = _get_read_model()
    return model["yields"], model["yield_payload"]


def search_bonds(query: str, limit: int = 20) -> list[dict[str, Any]]:
    query = str(query or "").strip().lower()
    if not query:
        return []
    model = _get_read_model()
    yields = model["yields"]
    matches = []
    for code, name, issuer, bond in model["search_rows"]:
        if query not in code.lower() and query not in name and query not in issuer:
            continue
        prefix = 0 if code.lower().startswith(query) else 1
        name_prefix = 0 if name.startswith(query) else 1
        matches.append((prefix, name_prefix, code, bond, yields.get(code) or yields.get(bare_code(code))))
    matches.sort(key=lambda item: item[:3])
    try:
        safe_limit = max(1, min(int(limit or 20), 50))
    except (TypeError, ValueError):
        safe_limit = 20
    return [
        {
            "code": code,
            "name": bond.get("name") or "",
            "issuer": bond.get("issuer") or "",
            "term": _number(bond.get("term")),
            "implied_rating": bond.get("implied_rating") or "",
            "yield": _number(ytm),
        }
        for _, _, code, bond, ytm in matches[:safe_limit]
    ]


def interpolate_points(points: Iterable[tuple[float, float]], tenor: float, *, extrapolate: bool = False) -> float | None:
    clean = sorted(
        (float(t), float(v))
        for t, v in points
        if finite_number(t) is not None and finite_number(v) is not None
    )
    if not clean:
        return None
    tenor = float(tenor)
    exact = [value for term, value in clean if abs(term - tenor) < 1e-9]
    if exact:
        return statistics.median(exact)
    grouped: dict[float, list[float]] = {}
    for term, value in clean:
        grouped.setdefault(term, []).append(value)
    clean = [(term, statistics.median(values)) for term, values in sorted(grouped.items())]
    if tenor < clean[0][0]:
        return clean[0][1] if extrapolate else None
    if tenor > clean[-1][0]:
        return clean[-1][1] if extrapolate else None
    for (t1, y1), (t2, y2) in zip(clean, clean[1:]):
        if t1 <= tenor <= t2:
            return y1 + (y2 - y1) * (tenor - t1) / (t2 - t1)
    return None


def _curve_cache() -> tuple[str, dict[str, dict[str, float]], dict[str, Any]]:
    payload = load_json(config.STD_DEV_CURVES_CACHE, {})
    curves_by_date = payload.get("curves_by_date") or {}
    if not curves_by_date:
        return "", {}, payload
    curve_date = str(payload.get("oracle_latest") or max(curves_by_date))
    day = curves_by_date.get(curve_date) or curves_by_date.get(curve_date[:10])
    if not day:
        curve_date = max(curves_by_date)
        day = curves_by_date[curve_date]
    return curve_date, day, payload


def _curve_yield(day: dict[str, dict[str, float]], curve_name: str, tenor: float) -> float | None:
    points = [(float(term), value) for term, value in (day.get(curve_name) or {}).items()]
    return interpolate_points(points, tenor, extrapolate=False)


def _rating_curve_overlay(
    day: dict[str, dict[str, float]], curve_name: str, terms: Iterable[float]
) -> list[dict[str, float]]:
    raw = sorted(
        (float(term), float(value))
        for term, value in (day.get(curve_name) or {}).items()
        if finite_number(term) is not None and finite_number(value) is not None
    )
    clean_terms = [float(term) for term in terms if finite_number(term) is not None]
    if not raw or not clean_terms:
        return []
    low, high = min(clean_terms), max(clean_terms)
    if high - low < 0.5:
        center = (low + high) / 2
        low, high = max(raw[0][0], center - 0.5), min(raw[-1][0], center + 0.5)
    points = [(term, value) for term, value in raw if low <= term <= high]
    for boundary in (low, high):
        value = interpolate_points(raw, boundary, extrapolate=False)
        if value is not None:
            points.append((boundary, value))
    # 整年补点：评级曲线在每个整数年都有可悬停的数据点（曲线范围外的年份跳过）
    for year in range(1, math.floor(high) + 1):
        if year < low:
            continue
        value = interpolate_points(raw, float(year), extrapolate=False)
        if value is not None:
            points.append((float(year), value))
    deduped = {round(term, 6): value for term, value in points}
    return [
        {"term": round(term, 4), "yield": round(value, 4)}
        for term, value in sorted(deduped.items())
    ]


def _series_for_exact_tenor(std_data: dict[str, Any], category: str, tenor: float) -> list[tuple[str, float]]:
    by_date: dict[str, list[tuple[float, float]]] = {}
    prefix = category + "_"
    for key, series in (std_data.get("data") or {}).items():
        if not str(key).startswith(prefix):
            continue
        label = str(key)[len(prefix):]
        try:
            term = 0.08 if label == "1M" else float(label.rstrip("Y"))
        except ValueError:
            continue
        for dt, value in zip(series.get("dates") or [], series.get("values") or []):
            if finite_number(value) is not None:
                by_date.setdefault(str(dt)[:10], []).append((term, float(value)))
    result = []
    for dt in sorted(by_date):
        value = interpolate_points(by_date[dt], tenor, extrapolate=False)
        if value is not None:
            result.append((dt, value * 100.0))
    return result


def rating_band_metrics(std_data: dict[str, Any], category: str, tenor: float) -> dict[str, Any]:
    series = _series_for_exact_tenor(std_data, category, tenor)
    if not series:
        return {"available": False, "reason": "该期限暂无两倍标准差历史"}
    values = [value for _, value in series]
    current = values[-1]
    window = values[-30:]
    mean = statistics.fmean(window)
    sigma = statistics.pstdev(window) if len(window) > 1 else 0.0
    upper = mean + 2 * sigma
    lower = mean - 2 * sigma
    zscore = (current - mean) / sigma if sigma > 1e-12 else 0.0
    percentile = sum(value <= current for value in values) / len(values) * 100
    current_date = datetime.strptime(series[-1][0], "%Y-%m-%d").date()
    target = (current_date - timedelta(days=7)).isoformat()
    dates = [dt for dt, _ in series]
    idx = bisect_right(dates, target) - 1
    week_value = series[idx][1] if idx >= 0 else None
    if current > upper:
        status = "上轨以上"
    elif current < lower:
        status = "下轨以下"
    else:
        status = "轨道区间内"
    return {
        "available": True,
        "category": category,
        "tenor": round(float(tenor), 4),
        "date": series[-1][0],
        "credit_spread_bp": round(current, 2),
        "ma30_bp": round(mean, 2),
        "upper_2sigma_bp": round(upper, 2),
        "lower_2sigma_bp": round(lower, 2),
        "zscore": round(zscore, 2),
        "percentile": round(percentile, 1),
        "week_change_bp": round(current - week_value, 2) if week_value is not None else None,
        "status": status,
        "sample_days": len(series),
        "history": [{"date": dt, "value": round(value, 2)} for dt, value in series[-90:]],
    }


def _same_curve_group(target: dict[str, Any], candidate: dict[str, Any]) -> bool:
    if str(candidate.get("guarantor") or "").strip():
        return False
    return str(candidate.get("sub") or "否") == str(target.get("sub") or "否")


def _is_exchange_tech_bond(bond: dict[str, Any]) -> bool:
    code = normalize_code(bond.get("code"))
    name = str(bond.get("name") or "").upper()
    is_exchange = code.endswith((".SH", ".SZ"))
    is_tech = str(bond.get("tech") or "否") == "是" or "科创" in name or "K" in name
    return is_exchange and is_tech


def _mad(values: list[float]) -> float:
    if not values:
        return 0.0
    center = statistics.median(values)
    return statistics.median(abs(value - center) for value in values)


def _extrapolate_issuer_curve(
    samples: list[dict[str, Any]], target_term: float, rating_curve_yield=None,
) -> tuple[float | None, str]:
    """目标期限落在样本区间外时的外推，返回 (公平收益率, 外推说明)。

    偏离边界不超过 EXTRAPOLATION_LINEAR_MAX_GAP 年：边界最近 2-3 只样本
    最小二乘线性外推；偏离更远：最近 2-3 只样本相对同隐含评级曲线的平均
    利差，加到评级曲线在目标期限的收益率上（远端曲线形态由评级曲线承载，
    避免直线外推失真）。不满足条件时返回 (None, 不外推原因)。
    """
    if len(samples) < EXTRAPOLATION_MIN_SAMPLES:
        return None, f"单侧样本不足{EXTRAPOLATION_MIN_SAMPLES}只，不做外推"
    terms = [row["term"] for row in samples]
    lo, hi = min(terms), max(terms)
    if target_term > hi:
        gap = target_term - hi
        nearest = sorted(samples, key=lambda row: row["term"])[-3:]
        direction = "右侧"
    else:
        gap = lo - target_term
        nearest = sorted(samples, key=lambda row: row["term"])[:3]
        direction = "左侧"
    if len(nearest) < 2:
        return None, "可用样本不足，不做外推"
    count = len(nearest)
    reach = max(EXTRAPOLATION_SPREAD_MIN_REACH, (hi - lo) * EXTRAPOLATION_SPREAD_REACH_RATIO)
    if gap > reach:
        return None, "目标期限超出样本区间过远，不做外推"
    if gap > EXTRAPOLATION_LINEAR_MAX_GAP:
        # 偏离较远：按最近样本相对隐含评级曲线的平均利差推算
        if rating_curve_yield is None:
            return None, (
                f"目标期限{direction}偏离边界超过{EXTRAPOLATION_LINEAR_MAX_GAP:g}年，"
                "且隐含评级曲线不可用，无法按利差外推"
            )
        curve_at_target = rating_curve_yield(target_term)
        curve_at_samples = [rating_curve_yield(row["term"]) for row in nearest]
        if curve_at_target is None or any(value is None for value in curve_at_samples):
            return None, "隐含评级曲线在样本或目标期限处无收益率，无法按利差外推"
        spreads = [row["yield"] - value for row, value in zip(nearest, curve_at_samples)]
        fair = curve_at_target + sum(spreads) / len(spreads)
        if fair <= 0:
            return None, "外推收益率非正，结果不可信"
        return fair, (
            f"目标期限{direction}无样本且偏离边界{gap:.2f}年，按最近{count}只样本"
            "相对同隐含评级曲线的平均利差外推"
        )
    # 偏离较近：边界最近样本最小二乘线性外推
    mean_x = sum(row["term"] for row in nearest) / count
    mean_y = sum(row["yield"] for row in nearest) / count
    var_x = sum((row["term"] - mean_x) ** 2 for row in nearest)
    if var_x <= 1e-12:
        return None, "边界样本期限重复，无法估计斜率"
    slope = sum(
        (row["term"] - mean_x) * (row["yield"] - mean_y) for row in nearest
    ) / var_x
    fair = mean_y + slope * (target_term - mean_x)
    if fair is None or fair <= 0:
        return None, "外推收益率非正，结果不可信"
    return fair, f"目标期限{direction}无样本，按最近{count}只样本最小二乘线性外推"


def issuer_curve_analysis(
    target: dict[str, Any], issuer_bonds: list[dict[str, Any]], yields: dict[str, float],
    *, exclude_exchange_tech: bool = True, rating_curve_yield=None,
) -> dict[str, Any]:
    target_code = normalize_code(target.get("code"))
    target_term = finite_number(target.get("term"))
    target_yield = yields.get(target_code) or yields.get(bare_code(target_code))
    peers = []
    excluded_exchange_tech_count = 0
    for bond in issuer_bonds:
        if not _same_curve_group(target, bond):
            continue
        code = normalize_code(bond.get("code"))
        if code != target_code and exclude_exchange_tech and _is_exchange_tech_bond(bond):
            excluded_exchange_tech_count += 1
            continue
        term = finite_number(bond.get("term"))
        ytm = yields.get(code) or yields.get(bare_code(code))
        if not code or term is None or ytm is None:
            continue
        peers.append({
            "code": code,
            "name": bond.get("name") or "",
            "term": round(term, 4),
            "yield": round(ytm, 4),
            "is_target": code == target_code,
            "exchange_tech": _is_exchange_tech_bond(bond),
        })
    peers.sort(key=lambda row: (row["term"], row["code"]))
    others = [row for row in peers if not row["is_target"]]
    base = {
        "sample_count": len(peers),
        "peer_count": len(others),
        "peers": peers,
        "exclude_exchange_tech": bool(exclude_exchange_tech),
        "excluded_exchange_tech_count": excluded_exchange_tech_count,
        "method": "同主体同层级、无担保债券分段线性拟合（拟合时剔除本券）"
        + ("，剔除交易所科创债" if exclude_exchange_tech else "，保留交易所科创债"),
    }
    if target_term is None or target_yield is None:
        return {**base, "available": False, "confidence": "不足", "reason": "目标债缺少期限或中债估值"}
    if len(peers) < 3 or len(others) < 2:
        return {**base, "available": False, "confidence": "不足", "reason": "同类主体债样本不足3只"}
    left = [row for row in others if row["term"] < target_term]
    right = [row for row in others if row["term"] > target_term]
    same = [row for row in others if abs(row["term"] - target_term) < 1e-9]
    extrapolated = False
    extrapolation_note = ""
    if same:
        fair = statistics.median(row["yield"] for row in same)
    elif left and right:
        fair = interpolate_points([(row["term"], row["yield"]) for row in others], target_term)
    else:
        # 单侧样本：主体样本足够多且目标期限未偏离过远时线性外推，否则降级
        fair, extrapolation_note = _extrapolate_issuer_curve(
            others, target_term, rating_curve_yield=rating_curve_yield,
        )
        if fair is None:
            return {
                **base,
                "available": False,
                "confidence": "低",
                "reason": extrapolation_note or "目标期限单侧无样本，不做外推",
            }
        extrapolated = True
    residuals_bp = []
    for row in others:
        remaining = [item for item in others if item["code"] != row["code"]]
        has_left = any(item["term"] < row["term"] for item in remaining)
        has_right = any(item["term"] > row["term"] for item in remaining)
        if not (has_left and has_right):
            continue
        predicted = interpolate_points([(item["term"], item["yield"]) for item in remaining], row["term"])
        if predicted is not None:
            residuals_bp.append((row["yield"] - predicted) * 100)
    threshold = max(3.0, 1.5 * _mad(residuals_bp))
    residual = (target_yield - fair) * 100
    if residual >= threshold:
        convexity = "明显凸点"
    elif residual > 0:
        convexity = "轻微凸点"
    else:
        convexity = "无凸点"
    if extrapolated:
        # 外推结果的置信度上限为“中”：曲线本身可靠但目标期限在样本区间外
        confidence = "中" if len(peers) >= 5 else "低"
    else:
        confidence = "高" if len(peers) >= 5 and left and right else "中" if len(peers) >= 4 else "低"
    return {
        **base,
        "available": True,
        "confidence": confidence,
        "curve_yield": round(fair, 4),
        "residual_bp": round(residual, 2),
        "threshold_bp": round(threshold, 2),
        "convexity": convexity,
        "has_left_sample": bool(left or same),
        "has_right_sample": bool(right or same),
        "extrapolated": extrapolated,
        "extrapolation_note": extrapolation_note,
    }


def fetch_instrument_details(code: str, secode: str = "") -> dict[str, Any]:
    code = normalize_code(code)
    symbol = bare_code(code)
    with _instrument_lock:
        cached = _instrument_cache.get(symbol)
    if cached is not None:
        return dict(cached)
    if not ORACLE_INSTRUMENT_ENABLED:
        return {"error": "Oracle单券静态信息未启用，骑乘收益暂不可算"}
    result: dict[str, Any] = {}
    try:
        with connect() as conn:
            # call_timeout 覆盖本次 SQL 的网络往返；连接开关用于未接入 Oracle 的
            # 环境快速降级，避免同步请求长时间阻塞 Web 工作线程。
            conn.call_timeout = ORACLE_INSTRUMENT_TIMEOUT_MS
            cur = conn.cursor()
            sql = """
                SELECT b.COUPONRATE, b.STARTDATE, b.MATURITYDATE,
                       b.PAYMENTMODE, b.PAYMENTNUM, b.PERPAYDATE,
                       b.PAYMENTDATE, b.PUTDATE, b.REDEEMDATE,
                       b.CVTBDEXPIREMEMP
                FROM TQ_BD_BASICINFO b
                WHERE {where}
                  AND b.ISVALID = 1
                  AND ROWNUM = 1
            """
            # TQ_BD_BASICINFO 的 SYMBOL 无索引：缓冲区未命中时全表扫描达数十秒，
            # 必然超出 call_timeout，骑乘收益整模块降级。池内券带聚源 SECODE，
            # 优先走 SECODE 索引（毫秒级）；按 SECODE 查不到再回落 SYMBOL。
            row = None
            if secode:
                cur.execute(sql.format(where="b.SECODE = :key"), {"key": str(secode)})
                row = cur.fetchone()
            if row is None:
                cur.execute(sql.format(where="b.SYMBOL = :key"), {"key": symbol})
                row = cur.fetchone()
        if row:
            result = {
                "coupon_rate": _number(row[0]),
                "start_date": _date_text(row[1]),
                "maturity_date": _date_text(row[2]),
                "payment_mode": str(row[3] or ""),
                "payments_per_year": int(row[4] or 0),
                "payment_day_rules": str(row[5] or ""),
                "payment_date": _date_text(row[6]),
                "put_date": _date_text(row[7]),
                "redeem_date": _date_text(row[8]),
                "option_memo": str(row[9] or ""),
            }
    except Exception as exc:
        result = {"error": str(exc)[:160]}
    if result and not result.get("error"):
        with _instrument_lock:
            _instrument_cache[symbol] = dict(result)
    return result


def _payment_dates(details: dict[str, Any], valuation_date: date, effective_maturity: date) -> list[date]:
    dates: set[date] = set()
    rules = [part.strip() for part in str(details.get("payment_day_rules") or "").split(",") if part.strip()]
    for year in range(valuation_date.year - 1, effective_maturity.year + 1):
        for rule in rules:
            try:
                month, day = (int(value) for value in rule.split("-", 1))
                candidate = date(year, month, day)
            except (TypeError, ValueError):
                continue
            if valuation_date < candidate <= effective_maturity:
                dates.add(candidate)
    dates.add(effective_maturity)
    return sorted(dates)


def _cashflows(details: dict[str, Any], valuation_date: date, effective_maturity: date) -> list[tuple[date, float]]:
    coupon = finite_number(details.get("coupon_rate"))
    if coupon is None:
        return []
    frequency = int(details.get("payments_per_year") or 0)
    start_date = _parse_date(details.get("start_date")) or valuation_date
    if frequency <= 0 or str(details.get("payment_mode") or "") == "5":
        years = max((effective_maturity - start_date).days / 365.0, 0)
        return [(effective_maturity, 100.0 + coupon * years)]
    coupon_amount = coupon / frequency
    flows = []
    for payment_date in _payment_dates(details, valuation_date, effective_maturity):
        amount = coupon_amount
        if payment_date == effective_maturity:
            amount += 100.0
        flows.append((payment_date, amount))
    return flows


def _dirty_price(cashflows: list[tuple[date, float]], settlement: date, ytm: float, frequency: int) -> float:
    frequency = max(int(frequency or 1), 1)
    periodic = ytm / 100.0 / frequency
    if periodic <= -1:
        return math.nan
    price = 0.0
    for payment_date, amount in cashflows:
        if payment_date <= settlement:
            continue
        years = (payment_date - settlement).days / 365.0
        price += amount / ((1 + periodic) ** (frequency * years))
    return price


def _holding_return_case(
    cashflows: list[tuple[date, float]], valuation_date: date, horizon_date: date,
    current_yield: float, future_yield: float | None, frequency: int, horizon_days: int,
) -> dict[str, Any]:
    price0 = _dirty_price(cashflows, valuation_date, current_yield, frequency)
    received = sum(amount for payment_date, amount in cashflows if valuation_date < payment_date <= horizon_date)
    if all(payment_date <= horizon_date for payment_date, _ in cashflows):
        price1_same = price1 = 0.0
        end_yield = None
    else:
        end_yield = current_yield if future_yield is None else future_yield
        price1_same = _dirty_price(cashflows, horizon_date, current_yield, frequency)
        price1 = _dirty_price(cashflows, horizon_date, end_yield, frequency)
    if not math.isfinite(price0) or price0 <= 0:
        return {"available": False, "reason": "现金流定价失败"}
    carry = (received + price1_same - price0) / price0 * 100
    total = (received + price1 - price0) / price0 * 100
    return {
        "available": True,
        "current_yield": round(current_yield, 4),
        "horizon_yield": round(end_yield, 4) if end_yield is not None else None,
        "current_full_price": round(price0, 4),
        "horizon_full_price": round(price1, 4),
        "cash_received": round(received, 4),
        "carry_return_pct": round(carry, 4),
        "rolldown_return_pct": round(total - carry, 4),
        "total_return_pct": round(total, 4),
        "simple_annualized_pct": round(total * 365 / horizon_days, 4),
    }


def calculate_holding_returns(
    bond: dict[str, Any], details: dict[str, Any], valuation_date_text: str,
    actual_yield: float | None, curve_yield_now: float | None,
    curve_yield_horizon: float | None, *, horizon_months: int = 3,
) -> dict[str, Any]:
    horizon_months = int(horizon_months)
    if horizon_months not in HOLDING_DAYS_BY_MONTHS:
        raise ValueError("骑乘期限仅支持3个月或6个月")
    horizon_days = HOLDING_DAYS_BY_MONTHS[horizon_months]
    valuation_date = _parse_date(valuation_date_text)
    effective_maturity = _parse_date(bond.get("effective_maturity_date") or details.get("maturity_date"))
    if not valuation_date or not effective_maturity or actual_yield is None:
        return {"available": False, "reason": "缺少估值日期、到期/行权日或中债估值"}
    if curve_yield_now is None or curve_yield_horizon is None:
        return {"available": False, "reason": "评级曲线不覆盖该期限"}
    if effective_maturity <= valuation_date:
        return {"available": False, "reason": "债券已到期或行权"}
    cashflows = _cashflows(details, valuation_date, effective_maturity)
    if not cashflows:
        return {"available": False, "reason": "Oracle票息/现金流字段暂不可用"}
    horizon_date = valuation_date + timedelta(days=horizon_days)
    # 期限口径因行权日临近滚到到期后，持有区间内仍夹着回售/赎回日：测算按不回售、
    # 持有到期进行，单列区间内最近的行权日供前端提示（crosses_effective_maturity 只看有效到期日）
    exercises_in_horizon = sorted(
        (value, kind)
        for kind, value in (
            ("put", _parse_date(details.get("put_date"))),
            ("redeem", _parse_date(details.get("redeem_date"))),
        )
        if value and valuation_date < value <= horizon_date
    )
    frequency = max(int(details.get("payments_per_year") or 1), 1)
    residual = actual_yield - curve_yield_now
    actual_future = curve_yield_horizon + residual
    actual = _holding_return_case(
        cashflows, valuation_date, horizon_date, actual_yield, actual_future, frequency, horizon_days
    )
    benchmark = _holding_return_case(
        cashflows, valuation_date, horizon_date, curve_yield_now, curve_yield_horizon, frequency, horizon_days
    )
    excess = None
    if actual.get("available") and benchmark.get("available"):
        excess = round(actual["total_return_pct"] - benchmark["total_return_pct"], 4)
    return {
        "available": bool(actual.get("available") and benchmark.get("available")),
        "valuation_date": valuation_date.isoformat(),
        "horizon_date": horizon_date.isoformat(),
        "horizon_days": horizon_days,
        "horizon_months": horizon_months,
        "assumption": "评级曲线形态与个券相对评级曲线残差保持不变；按Oracle票息结构定价",
        "crosses_effective_maturity": effective_maturity <= horizon_date,
        "exercise_in_horizon": (
            {"kind": exercises_in_horizon[0][1], "date": exercises_in_horizon[0][0].isoformat()}
            if exercises_in_horizon else None
        ),
        "actual": actual,
        "rating_benchmark": benchmark,
        "excess_return_pct": excess,
    }


def _clean_quote(row: dict[str, Any] | None, valuation_yield: float | None, observed_at: str) -> dict[str, Any] | None:
    if not row:
        return None
    bid = finite_number(row.get("bid_yield"))
    ofr = finite_number(row.get("ofr_yield"))
    bid_outlier = bool(valuation_yield is not None and bid is not None and abs((bid - valuation_yield) * 100) >= OUTLIER_THRESHOLD_BP)
    ofr_outlier = bool(valuation_yield is not None and ofr is not None and abs((ofr - valuation_yield) * 100) >= OUTLIER_THRESHOLD_BP)
    clean_bid = None if bid_outlier else bid
    clean_ofr = None if ofr_outlier else ofr
    return {
        "observed_at": observed_at,
        "bid": _number(clean_bid),
        "ofr": _number(clean_ofr),
        "bid_volume": row.get("bid_volume_text") or row.get("bid_volume_value") or "",
        "ofr_volume": row.get("ofr_volume_text") or row.get("ofr_volume_value") or "",
        "bid_broker": row.get("bid_broker") or "",
        "ofr_broker": row.get("ofr_broker") or "",
        "bid_time": row.get("bid_time") or row.get("quote_time") or "",
        "ofr_time": row.get("ofr_time") or row.get("quote_time") or "",
        "bid_ofr_width_bp": round((clean_bid - clean_ofr) * 100, 2) if clean_bid is not None and clean_ofr is not None else None,
        "bid_vs_valuation_bp": round((clean_bid - valuation_yield) * 100, 2) if clean_bid is not None and valuation_yield is not None else None,
        "ofr_vs_valuation_bp": round((clean_ofr - valuation_yield) * 100, 2) if clean_ofr is not None and valuation_yield is not None else None,
        "bid_outlier": bid_outlier,
        "ofr_outlier": ofr_outlier,
        "two_sided": clean_bid is not None and clean_ofr is not None,
    }


def _quote_index(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result = {}
    for row in snapshot.get("quotes") or []:
        code = normalize_code(row.get("code"))
        if code:
            result[code] = row
            result.setdefault(bare_code(code), row)
    return result


def _cached_quote_snapshot(path: Path, *, current: bool = False) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """按文件版本缓存报价 JSON 及其 code 索引，避免重复解析多 MB 快照。"""
    signature = _path_signature(path)
    with _quote_cache_lock:
        cached = _quote_cache.get(path)
        if cached and cached[0] == signature:
            return cached[1], cached[2]
    payload = load_snapshot() if current else load_market_json(path, {})
    index = _quote_index(payload)
    with _quote_cache_lock:
        _quote_cache[path] = (signature, payload, index)
        # 报价历史按天滚动；限制进程内旧快照数量，避免长期运行占用无界内存。
        if len(_quote_cache) > 160:
            for stale in list(_quote_cache)[:len(_quote_cache) - 160]:
                _quote_cache.pop(stale, None)
    return payload, index


def _selected_quote_history_paths() -> list[Path]:
    """每个交易日只取最后一个快照，保留近五日走势而避免解析全部盘中全量文件。"""
    paths: list[Path] = []
    keep_days: set[str] = set()
    for name in reversed(list_quote_history()):
        day = name[:8]
        if day in keep_days:
            continue
        keep_days.add(day)
        paths.append(HISTORY_DIR / name)
        if len(keep_days) >= 5:
            break
    return paths


def _history_days_index() -> dict[str, list[Path]]:
    """历史快照按交易日分组（升序），日内按抓取时刻升序。"""
    index: dict[str, list[Path]] = {}
    for name in list_quote_history():
        day = name[:8]
        if len(day) == 8 and day.isdigit():
            index.setdefault(day, []).append(HISTORY_DIR / name)
    return index


def _history_name_to_at(name: str) -> str:
    """history 文件名 YYYYMMDD_HHMMSS.json 反解为快照时刻文本。

    写入时文件名由快照 generated_at 生成且同刻覆盖，二者一一对应。
    """
    try:
        return datetime.strptime(name[:15], "%Y%m%d_%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _json_object_end(data: bytes, start: int) -> int:
    """从 start（指向 '{' 字节）做括号配对，返回对象闭合位置。

    UTF-8 多字节序列不含 ASCII 字节值，字节层的大括号/引号配对与字符层等价。
    """
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(data)):
        char = data[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == 0x5C:  # backslash
                escaped = True
            elif char == 0x22:  # double quote
                in_string = False
        elif char == 0x22:
            in_string = True
        elif char == 0x7B:  # {
            depth += 1
        elif char == 0x7D:  # }
            depth -= 1
            if depth == 0:
                return index
    return -1


def _extract_quote_row(path: Path, code: str) -> dict[str, Any] | None:
    """从单个历史快照提取目标债券的报价行。

    快路径按字节读取并定位目标 code 所在的 JSON 对象（快照行以 code 为首
    字段、紧凑分隔符写入；needle 为 ASCII，字节层搜索安全），整文件 UTF-8
    解码才是主要成本，按字节操作可把单文件提取从数十毫秒降到几毫秒；
    定位或解析失败时回退整文件解析，结果与全量解析一致。
    """
    bare = bare_code(code)
    try:
        data = path.read_bytes()
    except OSError:
        return None
    for needle_code in dict.fromkeys((code, bare)):
        if not needle_code:
            continue
        needle = f'"code":"{needle_code}"'.encode("ascii")
        search_from = 0
        while True:
            position = data.find(needle, search_from)
            if position < 0:
                break
            search_from = position + 1
            obj_start = data.rfind(b"{", 0, position)
            if obj_start < 0:
                continue
            obj_end = _json_object_end(data, obj_start)
            if obj_end < 0:
                continue
            try:
                row = json.loads(data[obj_start:obj_end + 1])
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(row, dict):
                continue
            row_code = normalize_code(row.get("code"))
            if row_code and (row_code == code or bare_code(row_code) == bare):
                return row
    payload = load_market_json(path, {})
    for row in payload.get("quotes") or []:
        row_code = normalize_code(row.get("code"))
        if row_code and (row_code == code or bare_code(row_code) == bare):
            return row
    return None


def _day_quote_rows(day: str, paths: list[Path], code: str) -> list[tuple[Path, dict[str, Any] | None]]:
    """单日全部时点的本券报价行（按抓取时刻升序），按文件签名增量缓存。"""
    key = (day, code)
    with _quote_history_day_lock:
        cached = _quote_history_day_cache.get(key)
        rows = dict(cached) if cached else {}
    current: dict[str, tuple[tuple[int, int] | None, dict[str, Any] | None]] = {}
    for path in paths:
        signature = _path_signature(path)
        kept = rows.get(path.name)
        if kept and kept[0] == signature:
            current[path.name] = kept
            continue
        current[path.name] = (signature, _extract_quote_row(path, code))
    with _quote_history_day_lock:
        _quote_history_day_cache[key] = current
        if len(_quote_history_day_cache) > QUOTE_HISTORY_DAY_CACHE_MAX_ENTRIES:
            stale_count = len(_quote_history_day_cache) - QUOTE_HISTORY_DAY_CACHE_MAX_ENTRIES
            for stale in list(_quote_history_day_cache)[:stale_count]:
                _quote_history_day_cache.pop(stale, None)
    return [(path, current[path.name][1]) for path in paths]


def _daily_valuation(
    day: str, bare: str, history_cache: dict[str, Any], valuation_dates: list[str],
) -> tuple[float | None, str]:
    """交易日 day 使用上一交易日（估值日严格早于 day 的最近一日）的中债估值。

    与当天盘中市场参考口径一致（当日 session 对照前一晚已发布的估值）；
    该日缺券时继续向前回溯到最近有估值的日期。
    """
    index = bisect_left(valuation_dates, day) - 1
    while index >= 0:
        entry = (history_cache.get(valuation_dates[index]) or {}).get(bare) or {}
        value = finite_number(entry.get("yield"))
        if value is not None:
            return _number(value, 4), valuation_dates[index]
        index -= 1
    return None, ""


def _quote_history_day_param(value: Any, label: str) -> str:
    text = str(value or "").strip().replace("-", "")[:8]
    if len(text) != 8 or not text.isdigit():
        raise ValueError(f"{label}格式应为YYYYMMDD或YYYY-MM-DD")
    try:
        datetime.strptime(text, "%Y%m%d")
    except ValueError:
        raise ValueError(f"{label}不是有效日期") from None
    return text


def _format_history_day(day: str) -> str:
    return f"{day[:4]}-{day[4:6]}-{day[6:8]}" if len(day) == 8 else ""


def resolve_quote_history_selection(
    code: str, *, days: int | None = None, start: str | None = None, end: str | None = None,
) -> dict[str, Any]:
    """报价历史与经纪商成交历史共用的区间与债券解析。

    ``days`` 为预设（取最近 N 个有快照文件的交易日）；``start``/``end`` 为
    自定义区间（YYYY-MM-DD，最长 30 天）。两者互斥。
    返回 {"code","bare","name","selected","range_start","range_end"}。
    """
    if days is not None and (start or end):
        raise ValueError("预设天数与自定义区间不能同时提供")
    all_days = sorted(_history_days_index())
    if days is not None:
        try:
            count = int(days)
        except (TypeError, ValueError):
            raise ValueError("天数参数无效") from None
        if not 1 <= count <= QUOTE_HISTORY_MAX_RANGE_DAYS:
            raise ValueError(f"天数仅支持1至{QUOTE_HISTORY_MAX_RANGE_DAYS}天")
        selected = all_days[-count:]
        range_start, range_end = (selected[0], selected[-1]) if selected else ("", "")
    else:
        range_start = _quote_history_day_param(start, "开始日期")
        range_end = _quote_history_day_param(end, "结束日期")
        if range_start > range_end:
            raise ValueError("开始日期不能晚于结束日期")
        span = (
            datetime.strptime(range_end, "%Y%m%d") - datetime.strptime(range_start, "%Y%m%d")
        ).days + 1
        if span > QUOTE_HISTORY_MAX_RANGE_DAYS:
            raise ValueError(f"自定义区间最长{QUOTE_HISTORY_MAX_RANGE_DAYS}天")
        selected = [day for day in all_days if range_start <= day <= range_end]
    code = normalize_code(code)
    if not code:
        raise KeyError("未找到该债券")
    _, by_code, _ = _bond_indexes()
    bond = by_code.get(code) or by_code.get(bare_code(code))
    if not bond:
        raise KeyError("未找到该债券")
    code = normalize_code(bond.get("code"))
    return {
        "code": code,
        "bare": bare_code(code),
        "name": bond.get("name") or "",
        "selected": selected,
        "range_start": range_start,
        "range_end": range_end,
    }


def build_quote_history(
    code: str, *, days: int | None = None, start: str | None = None, end: str | None = None,
) -> dict[str, Any]:
    """本券报价历史：所选周期内全部盘中时点，逐日配上一交易日中债估值。"""
    selection = resolve_quote_history_selection(code, days=days, start=start, end=end)
    code = selection["code"]
    bare = selection["bare"]
    selected = selection["selected"]
    range_start = selection["range_start"]
    range_end = selection["range_end"]
    days_index = _history_days_index()
    all_days = sorted(days_index)
    involved = [path for day in selected for path in days_index[day]]
    token = _detail_version(
        *involved, config.SPREAD_HISTORY_CACHE,
        extra=f"{code}|{range_start}|{range_end}",
    )
    cache_key = (code, range_start, range_end)
    with _quote_history_payload_lock:
        cached = _quote_history_payload_cache.get(cache_key)
        if cached and cached[0] == token:
            return cached[1]
    spread_model = _get_spread_model()
    history_cache = spread_model["history_cache"] or {}
    valuation_dates = sorted(history_cache)
    day_payloads = []
    for day in selected:
        valuation_yield, valuation_date = _daily_valuation(day, bare, history_cache, valuation_dates)
        snapshots = []
        for path, row in _day_quote_rows(day, days_index[day], code):
            observed_at = _history_name_to_at(path.name)
            cleaned = _clean_quote(row, valuation_yield, observed_at) if row is not None else None
            if cleaned:
                snapshots.append(cleaned)
            else:
                # 该时点本券无报价：保留时间点（图上留空档），表格渲染时跳过。
                snapshots.append({
                    "observed_at": observed_at, "absent": True, "bid": None, "ofr": None,
                })
        day_payloads.append({
            "date": _format_history_day(day),
            "valuation_yield": valuation_yield,
            "valuation_date": _format_history_day(valuation_date),
            "snapshots": snapshots,
        })
    payload = {
        "version": token,
        "code": code,
        "name": selection["name"],
        "range": {
            "start": _format_history_day(range_start),
            "end": _format_history_day(range_end),
            "trading_days": len(selected),
        },
        "available": {
            "earliest": _format_history_day(all_days[0]) if all_days else "",
            "latest": _format_history_day(all_days[-1]) if all_days else "",
        },
        "days": day_payloads,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _quote_history_payload_lock:
        _quote_history_payload_cache[cache_key] = (token, payload)
        if len(_quote_history_payload_cache) > QUOTE_HISTORY_PAYLOAD_CACHE_MAX_ENTRIES:
            stale_count = len(_quote_history_payload_cache) - QUOTE_HISTORY_PAYLOAD_CACHE_MAX_ENTRIES
            for stale in list(_quote_history_payload_cache)[:stale_count]:
                _quote_history_payload_cache.pop(stale, None)
    return payload


def quote_analysis(
    target: dict[str, Any], issuer_bonds: list[dict[str, Any]], yields: dict[str, float]
) -> dict[str, Any]:
    target_code = normalize_code(target.get("code"))
    current, current_index = _cached_quote_snapshot(SNAPSHOT_PATH, current=True)
    target_yield = yields.get(target_code) or yields.get(bare_code(target_code))
    latest = _clean_quote(current_index.get(target_code) or current_index.get(bare_code(target_code)), target_yield, str(current.get("generated_at") or ""))
    history = []
    for path in _selected_quote_history_paths():
        snapshot, index = _cached_quote_snapshot(path)
        quote = _clean_quote(index.get(target_code) or index.get(bare_code(target_code)), target_yield, str(snapshot.get("generated_at") or ""))
        if quote:
            history.append(quote)
    history.sort(key=lambda item: item.get("observed_at") or "")
    issuer_latest = []
    for bond in issuer_bonds:
        code = normalize_code(bond.get("code"))
        quote = current_index.get(code) or current_index.get(bare_code(code))
        if not quote:
            continue
        ytm = yields.get(code) or yields.get(bare_code(code))
        cleaned = _clean_quote(quote, ytm, str(current.get("generated_at") or ""))
        if cleaned and (cleaned.get("bid") is not None or cleaned.get("ofr") is not None):
            issuer_latest.append({
                "code": code,
                "name": bond.get("name") or "",
                "term": _number(bond.get("term")),
                "valuation_yield": _number(ytm),
                **cleaned,
            })
    issuer_latest.sort(key=lambda item: (item.get("term") is None, item.get("term") or 0))
    return {
        "snapshot_at": current.get("generated_at") or "",
        "latest": latest,
        "history": history,
        "history_days": len({str(item.get("observed_at") or "")[:10] for item in history}),
        "issuer_latest": issuer_latest,
    }


def _median(values: Iterable[Any]) -> float | None:
    clean = [float(value) for value in values if finite_number(value) is not None]
    return round(statistics.median(clean), 2) if clean else None


def _one_year_reference(cache_dates: dict[str, Any], current: str) -> str:
    try:
        target = (datetime.strptime(current, "%Y%m%d").date() - timedelta(days=365)).strftime("%Y%m%d")
    except ValueError:
        return ""
    candidates = [str(dt) for dt, snapshot in cache_dates.items() if str(dt) <= target and snapshot]
    return max(candidates) if candidates else ""


def spread_analysis(
    target: dict[str, Any], issuer_bonds: list[dict[str, Any]], yields: dict[str, float] | None = None,
) -> dict[str, Any]:
    model = _get_spread_model()
    payload = model["payload"]
    row_index = model["row_index"]
    dates = model["dates"]
    history_cache = model["history_cache"]
    one_year = model["one_year"]

    def values_for(code: str, row: dict[str, Any] | None) -> dict[str, float | None]:
        bare = bare_code(code)
        result = {
            "当前": finite_number((row or {}).get("spread_current")),
            "昨日": finite_number((row or {}).get("spread_yesterday")),
            "一周前": finite_number((row or {}).get("spread_week")),
            "一月前": finite_number((row or {}).get("spread_month")),
            "年初": finite_number((row or {}).get("spread_year_start")),
            "一年前": finite_number((history_cache.get(one_year, {}).get(bare) or {}).get("spread")) if one_year else None,
        }
        return {key: _number(value, 2) for key, value in result.items()}

    issuer_rows = []
    for bond in issuer_bonds:
        code = normalize_code(bond.get("code"))
        row = row_index.get(code) or row_index.get(bare_code(code))
        values = values_for(code, row)
        if not any(value is not None for value in values.values()):
            continue
        current_value = values.get("当前")
        issuer_rows.append({
            "code": code,
            "name": bond.get("name") or "",
            "term": _number(bond.get("term")),
            "yield": _number(
                (yields or {}).get(code) if (yields or {}).get(code) is not None
                else (yields or {}).get(bare_code(code))
            ),
            "values": values,
            "change_week": round(current_value - values["一周前"], 2) if current_value is not None and values.get("一周前") is not None else None,
            "change_ytd": round(current_value - values["年初"], 2) if current_value is not None and values.get("年初") is not None else None,
            "change_year": round(current_value - values["一年前"], 2) if current_value is not None and values.get("一年前") is not None else None,
        })
    issuer_rows.sort(key=lambda item: (item.get("term") is None, item.get("term") or 0))
    medians = {label: _median(row["values"].get(label) for row in issuer_rows) for label in dates}
    current_median = medians.get("当前")
    changes = {
        label: round(current_median - medians[label], 2)
        if current_median is not None and medians.get(label) is not None else None
        for label in ("昨日", "一周前", "年初", "一年前")
    }
    target_code = normalize_code(target.get("code"))
    target_row = row_index.get(target_code) or row_index.get(bare_code(target_code))
    return {
        "update_time": payload.get("update_time") or "",
        "dates": dates,
        "bond": values_for(target_code, target_row),
        "bond_curve_name": (target_row or {}).get("curve_name") or curve_for_bond(target),
        "issuer_medians": medians,
        "issuer_changes": changes,
        "issuer_bonds": issuer_rows,
    }


def credit_facility_analysis(bond: dict[str, Any]) -> dict[str, Any]:
    """主体最近授信（内评门户「全部每日有效主体授信」表，含可用对手限额与内评级别）。"""
    from juyuan_update.neiping_portal_fetch import load_portal_data

    issuer = str(bond.get("issuer") or "").strip()
    payload = load_portal_data() or {}
    limits = payload.get("limits") or {}
    ratings = payload.get("ratings") or {}
    available = bool(issuer and issuer in limits)
    limit_value = _number(limits.get(issuer), 2) if available else None
    return {
        "available": available,
        "issuer": issuer,
        "internal_rating": ratings.get(issuer) or "",
        "available_limit": limit_value,
        "data_date": str(payload.get("limits_date") or ""),
        "meets_recommend_threshold": bool(limit_value is not None and limit_value > 1),
        "note": "" if available else "内评门户暂无该主体的授信记录",
    }


def rating_compliance_analysis(code: str, issuer: str | None = None) -> dict[str, Any]:
    """合规630跟踪评级判定（复用二级择券工具的判定规则与评级事实缓存）。"""
    from juyuan_update.rating_compliance import evaluate_rating_compliance, load_rating_facts_cache

    cache = load_rating_facts_cache() or {}
    fact = (cache.get("facts") or {}).get(code)
    if fact:
        verdict = evaluate_rating_compliance(date.today(), fact)
    else:
        verdict = {"status": "unknown", "reason": "630评级缓存中无该债券记录"}
    issuer_dates = [str(d) for d in (fact or {}).get("issuer_dates") or [] if d]
    credit_dates = [str(d) for d in (fact or {}).get("credit_dates") or [] if d]
    rating = (fact or {}).get("issuer_rating") or {}
    agencies: dict[str, Any] = {}
    if issuer:
        status = (cache.get("issuer_status") or {}).get(str(issuer).strip()) or {}
        agencies = status.get("agencies") or {}
    return {
        "status": verdict.get("status") or "unknown",
        "reason": verdict.get("reason") or "",
        "issue_date": str((fact or {}).get("issue_date") or ""),
        "issuer_rating_latest": issuer_dates[-1] if issuer_dates else "",
        "issuer_rating_count": len(issuer_dates),
        "credit_rating_latest": credit_dates[-1] if credit_dates else "",
        "credit_rating_count": len(credit_dates),
        # 主体存续有效评级（研报口径）：True/False；None=缓存无该主体信息
        "issuer_rating_valid": rating.get("valid"),
        "issuer_rating_note": str(rating.get("note") or ""),
        "issuer_rating_agencies": agencies,
        "as_of": date.today().isoformat(),
        "cache_generated_at": str(cache.get("generated_at") or ""),
    }


def holding_position_analysis(bond: dict[str, Any]) -> dict[str, Any]:
    """单券持仓占比：信评持仓（亿元，向下取千万整数）/ 债券余额（亿元），口径与二级择券一致。"""
    from juyuan_update.unified_excel import holding_ratio_fields

    amount = finite_number(bond.get("holding_amount"))
    outstanding = finite_number(bond.get("outstanding_amount"))
    holding, outstanding, ratio = holding_ratio_fields(amount, outstanding)
    return {
        "is_holding": bool(bond.get("is_holding")),
        "holding_amount": _number(amount, 4),
        "holding_rounded": holding,
        "holding_date": str(bond.get("holding_date") or ""),
        "outstanding_amount": _number(outstanding, 4),
        "ratio_pct": ratio,
        "exceeds_threshold": bool(ratio is not None and ratio > HOLDING_RATIO_ALERT_PCT),
        "threshold_pct": HOLDING_RATIO_ALERT_PCT,
    }


def deterministic_summary(payload: dict[str, Any]) -> str:
    bond = payload["bond"]
    relative = payload["relative_value"]
    ride = payload["riding_return"]
    quotes = payload["quotes"]
    spreads = payload["spreads"]
    if bond.get("current_yield") is not None:
        sentences = [
            f"{bond['name']}（{bond['code']}）当前中债估值{bond['current_yield']:.4f}%"
            f"，剩余期限{bond['term']:.2f}年，隐含评级{bond['implied_rating'] or '未提供'}。"
        ]
    else:
        sentences = [
            f"{bond['name']}（{bond['code']}）剩余期限{bond['term']:.2f}年，当前暂无中债估值，估值相关诊断不可用。"
        ]
    gap = relative.get("rating_curve_gap_bp")
    if gap is not None:
        sentences.append(f"相对同期限{relative['rating_curve_name']}高出{gap:.1f}BP。" if gap >= 0 else f"相对同期限{relative['rating_curve_name']}低{-gap:.1f}BP。")
    issuer_curve = relative.get("issuer_curve") or {}
    if issuer_curve.get("available"):
        sentences.append(
            f"剔除本券后拟合的主体曲线残差为{issuer_curve['residual_bp']:.1f}BP，判断为{issuer_curve['convexity']}"
            f"（样本{issuer_curve['sample_count']}只，置信度{issuer_curve['confidence']}）。"
        )
    else:
        sentences.append(f"主体曲线{issuer_curve.get('reason', '样本不足')}，暂不判断个券凸点。")
    if ride.get("available"):
        actual = ride["actual"]["total_return_pct"]
        excess = ride.get("excess_return_pct")
        months = int(ride.get("horizon_months") or 3)
        sentences.append(f"{months}个月模型持有收益约{actual:.3f}%" + (f"，较评级基准券高{excess:.3f}个百分点。" if excess is not None else "。"))
    latest = quotes.get("latest") or {}
    if latest.get("ofr") is not None:
        sentences.append(f"最新Ofr为{latest['ofr']:.4f}%" + (f"，相对估值{latest['ofr_vs_valuation_bp']:+.1f}BP。" if latest.get("ofr_vs_valuation_bp") is not None else "。"))
    else:
        sentences.append("当前未发现有效卖盘。")
    weekly = (spreads.get("issuer_changes") or {}).get("一周前")
    if weekly is not None:
        sentences.append(f"主体债券利差中位数较一周前{'走阔' if weekly > 0 else '收窄'}{abs(weekly):.1f}BP。")
    compliance = payload.get("rating_compliance") or {}
    if compliance.get("status") == "fail":
        sentences.append(f"注意：该券{compliance.get('reason') or '不满足合规630跟踪评级要求'}，投前请务必确认。")
    elif compliance.get("issuer_rating_valid") is False:
        sentences.append(f"注意：{compliance.get('issuer_rating_note') or '主体无存续有效评级'}，投前请务必确认。")
    return "".join(sentences)


def _detail_version(*paths: Path, extra: str = "") -> str:
    parts = [DETAIL_SCHEMA_VERSION, extra]
    for path in paths:
        try:
            stat = path.stat()
            parts.append(f"{path}:{stat.st_mtime_ns}:{stat.st_size}")
        except OSError:
            parts.append(f"{path}:missing")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:20]


def _detail_source_paths() -> list[Path]:
    return [
        config.BOND_STATIC_JSON,
        config.BOND_PICKER_YIELDS_CACHE,
        config.SPREAD_JS,
        config.STD_DEV_JS,
        config.STD_DEV_CURVES_CACHE,
        config.PORTAL_DATA_JSON,
        config.RATING_FACTS_CACHE,
        config.SPREAD_HISTORY_CACHE,
        SNAPSHOT_PATH,
        *_selected_quote_history_paths(),
    ]


def _detail_source_token() -> str:
    return _detail_version(*_detail_source_paths())


def _record_detail_timing(elapsed_ms: float, *, cache_hit: bool) -> None:
    with _detail_cache_lock:
        _detail_timings.append(elapsed_ms)
        del _detail_timings[:-200]
        samples = sorted(_detail_timings)
    p50 = samples[len(samples) // 2]
    p95 = samples[min(len(samples) - 1, max(0, math.ceil(len(samples) * 0.95) - 1))]
    _logger.info(
        "bond_detail timing cache_hit=%s elapsed_ms=%.1f p50_ms=%.1f p95_ms=%.1f samples=%d",
        cache_hit, elapsed_ms, p50, p95, len(samples),
    )


def _build_bond_detail_uncached(
    code: str, *, exclude_exchange_tech: bool = True, horizon_months: int = 3,
) -> dict[str, Any]:
    started = time.perf_counter()
    stage_started = started
    stages: dict[str, float] = {}
    horizon_months = int(horizon_months)
    if horizon_months not in HOLDING_DAYS_BY_MONTHS:
        raise ValueError("骑乘期限仅支持3个月或6个月")
    horizon_days = HOLDING_DAYS_BY_MONTHS[horizon_months]
    code = normalize_code(code)
    _, by_code, by_issuer = _bond_indexes()
    bond = by_code.get(code) or by_code.get(bare_code(code))
    if not bond:
        raise KeyError("未找到该债券")
    code = normalize_code(bond.get("code"))
    yields, yield_payload = _yield_indexes()
    stages["read_model"] = (time.perf_counter() - stage_started) * 1000
    stage_started = time.perf_counter()
    current_yield = yields.get(code) or yields.get(bare_code(code))
    # 中债估值缺失（如SPB等无估值券种）不再阻断整页：估值相关模块
    # （估值位置/骑乘/主体曲线凸点）按各自"不可用"路径降级，
    # 授信、630合规、经纪商报价与AI信用研究不受影响。
    term = finite_number(bond.get("term"))
    if term is None:
        raise ValueError("该债券缺少剩余期限")
    issuer = str(bond.get("issuer") or "").strip()
    issuer_bonds = by_issuer.get(issuer, [])
    curve_name = curve_for_bond(bond)
    std_category = CURVE_TO_STD_CATEGORY.get(curve_name, "")
    curve_date, curve_day, _ = _curve_cache()
    rating_curve_yield = _curve_yield(curve_day, curve_name, term)
    gov_curve_yield = _curve_yield(curve_day, "国开债", term)
    horizon_term = max(term - horizon_days / 365.0, 0.08)
    rating_curve_horizon = _curve_yield(curve_day, curve_name, horizon_term)
    std_data = _cached_js_data(config.STD_DEV_JS)
    rating_market = rating_band_metrics(std_data, std_category, term) if std_category else {
        "available": False, "reason": "该券种暂未映射至两倍标准差曲线"
    }
    stages["curves"] = (time.perf_counter() - stage_started) * 1000
    stage_started = time.perf_counter()
    issuer_curve = issuer_curve_analysis(
        bond, issuer_bonds, yields, exclude_exchange_tech=exclude_exchange_tech,
        rating_curve_yield=lambda tenor: _curve_yield(curve_day, curve_name, tenor),
    )
    overlay_terms = [row.get("term") for row in issuer_curve.get("peers") or []]
    overlay_terms.append(term)
    rating_curve_points = _rating_curve_overlay(curve_day, curve_name, overlay_terms)
    details = fetch_instrument_details(code, str(bond.get("secode") or ""))
    riding = calculate_holding_returns(
        bond, details, str(yield_payload.get("trade_date") or curve_date),
        current_yield, rating_curve_yield, rating_curve_horizon, horizon_months=horizon_months,
    )
    stages["cashflow"] = (time.perf_counter() - stage_started) * 1000
    stage_started = time.perf_counter()
    quotes = quote_analysis(bond, issuer_bonds, yields)
    stages["quotes"] = (time.perf_counter() - stage_started) * 1000
    stage_started = time.perf_counter()
    spreads = spread_analysis(bond, issuer_bonds, yields)
    stages["spreads"] = (time.perf_counter() - stage_started) * 1000
    stage_started = time.perf_counter()
    credit_facility = credit_facility_analysis(bond)
    stages["credit_facility"] = (time.perf_counter() - stage_started) * 1000
    stage_started = time.perf_counter()
    rating_compliance = rating_compliance_analysis(code, issuer=bond.get("issuer"))
    stages["rating_compliance"] = (time.perf_counter() - stage_started) * 1000
    holding_position = holding_position_analysis(bond)
    relative = {
        "rating_curve_name": curve_name,
        "rating_curve_yield": _number(rating_curve_yield),
        "rating_curve_gap_bp": round((current_yield - rating_curve_yield) * 100, 2) if current_yield is not None and rating_curve_yield is not None else None,
        "government_curve_yield": _number(gov_curve_yield),
        "credit_spread_bp": round((rating_curve_yield - gov_curve_yield) * 100, 2) if rating_curve_yield is not None and gov_curve_yield is not None else None,
        "rating_curve_points": rating_curve_points,
        "issuer_curve": issuer_curve,
    }
    bond_payload = {
        **{key: bond.get(key) for key in (
            "name", "issuer", "implied_rating", "internal_rating", "entity", "ct", "sub", "tech",
            "guarantor", "issue_date", "effective_maturity_date", "term_source", "is_holding",
            "outstanding_amount",
        )},
        "code": code,
        "term": round(term, 4),
        "current_yield": round(current_yield, 4) if current_yield is not None else None,
        **{key: details.get(key) for key in (
            "coupon_rate", "maturity_date", "payment_mode", "payments_per_year", "payment_day_rules",
            "put_date", "redeem_date", "option_memo",
        )},
    }
    version = _detail_version(
        *_detail_source_paths(),
        extra=(f"{quotes.get('snapshot_at') or ''}|exclude_exchange_tech="
               f"{int(exclude_exchange_tech)}|horizon_months={horizon_months}"),
    )
    payload = {
        "version": version,
        "meta": {
            "valuation_date": str(yield_payload.get("trade_date") or ""),
            "curve_date": curve_date,
            "broker_snapshot_at": quotes.get("snapshot_at") or "",
            "spread_update_time": spreads.get("update_time") or "",
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "limitations": [
                "主体曲线仅使用当前缓存内同主体、同层级、无担保存续债",
                "骑乘收益为情景测算，不代表未来实际收益",
                "行业基本面模块按方案留待后续版本",
            ],
        },
        "bond": bond_payload,
        "rating_market": rating_market,
        "relative_value": relative,
        "riding_return": riding,
        "quotes": quotes,
        "spreads": spreads,
        "credit_facility": credit_facility,
        "rating_compliance": rating_compliance,
        "holding_position": holding_position,
        "data_quality": {
            "issuer_curve_confidence": issuer_curve.get("confidence") or "不足",
            "issuer_curve_samples": issuer_curve.get("sample_count") or 0,
            "excluded_exchange_tech_count": issuer_curve.get("excluded_exchange_tech_count") or 0,
            "quote_history_days": quotes.get("history_days") or 0,
            "cashflow_available": bool(riding.get("available")),
            "instrument_error": details.get("error") or "",
        },
    }
    payload["summary"] = {"text": deterministic_summary(payload)}
    _logger.info(
        "bond_detail stages code=%s read_model_ms=%.1f curves_ms=%.1f cashflow_ms=%.1f quotes_ms=%.1f "
        "spreads_ms=%.1f credit_facility_ms=%.1f rating_compliance_ms=%.1f total_ms=%.1f",
        code,
        stages["read_model"], stages["curves"], stages["cashflow"], stages["quotes"], stages["spreads"],
        stages["credit_facility"], stages["rating_compliance"], (time.perf_counter() - started) * 1000,
    )
    return payload


def build_bond_detail(
    code: str, *, exclude_exchange_tech: bool = True, horizon_months: int = 3,
) -> dict[str, Any]:
    """构建单券详情，并以数据版本为边界复用结果。

    结果缓存不以固定 TTL 作为新鲜度判断：任何债券池、估值、行情、利差或门户
    数据文件变化都会生成新 key；TTL 仅用于回收无人使用的旧版本结果。
    """
    horizon_months = int(horizon_months)
    if horizon_months not in HOLDING_DAYS_BY_MONTHS:
        raise ValueError("骑乘期限仅支持3个月或6个月")
    normalized_code = normalize_code(code)
    source_token = _detail_source_token()
    key = (source_token, normalized_code, bool(exclude_exchange_tech), horizon_months)
    started = time.perf_counter()
    now = time.monotonic()
    with _detail_cache_lock:
        cached = _detail_cache.get(key)
        if cached and now - cached[0] < DETAIL_CACHE_TTL_SECONDS:
            _record_detail_timing((time.perf_counter() - started) * 1000, cache_hit=True)
            return cached[1]
        work_lock = _detail_inflight.setdefault(key, threading.Lock())
    with work_lock:
        try:
            now = time.monotonic()
            with _detail_cache_lock:
                cached = _detail_cache.get(key)
                if cached and now - cached[0] < DETAIL_CACHE_TTL_SECONDS:
                    _record_detail_timing((time.perf_counter() - started) * 1000, cache_hit=True)
                    return cached[1]
            payload = _build_bond_detail_uncached(
                normalized_code,
                exclude_exchange_tech=exclude_exchange_tech,
                horizon_months=horizon_months,
            )
            with _detail_cache_lock:
                _detail_cache[key] = (time.monotonic(), payload)
                while len(_detail_cache) > DETAIL_CACHE_MAX_ENTRIES:
                    _detail_cache.pop(next(iter(_detail_cache)))
            _record_detail_timing((time.perf_counter() - started) * 1000, cache_hit=False)
            return payload
        finally:
            with _detail_cache_lock:
                _detail_inflight.pop(key, None)


def _reset_detail_caches_for_test() -> None:
    """测试辅助：清空进程内性能缓存。"""
    global _read_model, _spread_model
    with _read_model_lock:
        _read_model = None
    with _spread_model_lock:
        _spread_model = None
    with _js_cache_lock:
        _js_cache.clear()
    with _quote_cache_lock:
        _quote_cache.clear()
    with _quote_history_day_lock:
        _quote_history_day_cache.clear()
    with _quote_history_payload_lock:
        _quote_history_payload_cache.clear()
    with _detail_cache_lock:
        _detail_cache.clear()
        _detail_inflight.clear()
        _detail_timings.clear()
