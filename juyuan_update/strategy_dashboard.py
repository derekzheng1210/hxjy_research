"""生成独立的信用骑乘策略页。页面和回测共用同一套定价、约束和排序。"""
import datetime
import json
import math
import os
import re
from pathlib import Path

from . import config
from .db import connect, latest_curve_date

OUTPUT_HTML = config.STRATEGY_HTML
FROZEN_FUND_JSON = config.STRATEGY_FUND_PRICES_FROZEN
CURVES_CACHE_JSON = config.STRATEGY_CURVES_CACHE
BACKTEST_START = "2023-01-03"
TENORS = [*range(1, 11), 15, 20, 30]
# 仅用于估值的相邻期限不作为候选券。
NODES = [0, 0.08, 0.25, 0.5, 0.75, *range(1, 11), 14, 15, 19, 20, 29, 30]
ORACLE_CURVE_TO_VARIETY = {
    "国债": "国债", "国开债": "国开债",
    "中短票AAA": "AAA信用债", "中短票AA+": "AA+信用债",
    "大行二级资本债": "大行二级资本债", "股份行二级资本债": "股份行二级资本债",
}
VARIETIES = list(ORACLE_CURVE_TO_VARIETY.values())
CACHE_SCHEMA = {"nodes": NODES, "codes": {
    k: config.CURVE_CODE_OVERRIDES[k] for k in ORACLE_CURVE_TO_VARIETY
}}


def _dash_date(value):
    text = str(value)
    return f"{text[:4]}-{text[4:6]}-{text[6:8]}" if len(text) >= 8 and "-" not in text else text[:10]


def _compact_date(value):
    return str(value).replace("-", "")[:8]


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _extract_js_const_array(html_text: str, const_name: str) -> list:
    marker = f"const {const_name} = "
    start = html_text.find(marker)
    if start < 0:
        raise RuntimeError(f"现有策略 HTML 中未找到 {const_name}")
    start += len(marker)
    decoder = json.JSONDecoder()
    value, _ = decoder.raw_decode(html_text[start:])
    if not isinstance(value, list):
        raise RuntimeError(f"{const_name} 不是数组")
    return value


def ensure_frozen_fund_prices() -> list[dict]:
    if FROZEN_FUND_JSON.exists():
        data = json.loads(FROZEN_FUND_JSON.read_text(encoding="utf-8"))
    else:
        if not OUTPUT_HTML.exists():
            raise RuntimeError(f"冻结基金指数不存在，且无法从旧策略页提取: {OUTPUT_HTML}")
        html = OUTPUT_HTML.read_text(encoding="utf-8")
        data = _extract_js_const_array(html, "FUND_PRICES")
        FROZEN_FUND_JSON.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(FROZEN_FUND_JSON, json.dumps(data, ensure_ascii=False, indent=2))
    rows = []
    for row in data:
        try:
            dt = str(row.get("date", ""))[:10]
            close = float(row.get("close"))
        except Exception:
            continue
        if re.match(r"^\d{4}-\d{2}-\d{2}$", dt) and close > 0:
            rows.append({"date": dt, "close": close})
    if not rows:
        raise RuntimeError(f"冻结基金指数为空或格式错误: {FROZEN_FUND_JSON}")
    rows.sort(key=lambda x: x["date"])
    return rows


def load_cached_oracle_curves(start_date: str, end_date: str) -> dict | None:
    payload = load_oracle_curves_cache_payload()
    if payload is None:
        return None
    data = payload.get("curves_by_date", {})
    cached_start = payload.get("start_date", "")
    cached_end = payload.get("end_date", "")
    if not data or cached_start > start_date or cached_end < end_date:
        return None
    return _normalize_cached_curves(data, start_date, end_date)


def load_oracle_curves_cache_payload() -> dict | None:
    if not CURVES_CACHE_JSON.exists():
        return None
    try:
        payload = json.loads(CURVES_CACHE_JSON.read_text(encoding="utf-8"))
        return payload if payload.get("schema") == CACHE_SCHEMA else None
    except Exception:
        return None


def _normalize_cached_curves(data: dict, start_date: str, end_date: str) -> dict | None:
    sliced = {d: data[d] for d in sorted(data) if start_date <= d <= end_date}
    if not sliced:
        return None
    return {
        d: {
            variety: {int(k) if str(k).isdigit() else float(k): float(v) for k, v in curve.items()}
            for variety, curve in day.items()
        }
        for d, day in sliced.items()
    }


def _next_calendar_date(date_str: str) -> str:
    dt = datetime.datetime.strptime(_compact_date(date_str), "%Y%m%d").date()
    return (dt + datetime.timedelta(days=1)).strftime("%Y-%m-%d")


def _previous_calendar_date(date_str: str) -> str:
    dt = datetime.datetime.strptime(_compact_date(date_str), "%Y%m%d").date()
    return (dt - datetime.timedelta(days=1)).strftime("%Y-%m-%d")


def save_cached_oracle_curves(curves_by_date: dict, oracle_latest: str) -> None:
    existing = (load_oracle_curves_cache_payload() or {}).get("curves_by_date", {})
    existing.update(curves_by_date)
    if not existing:
        return
    payload = {
        "schema": CACHE_SCHEMA, "start_date": min(existing), "end_date": max(existing),
        "oracle_latest": oracle_latest, "curves_by_date": existing,
    }
    atomic_write_text(CURVES_CACHE_JSON, json.dumps(payload, ensure_ascii=False))


def get_oracle_curves_cached(start_date: str, end_date: str, oracle_latest: str, progress=None) -> dict:
    cached = load_cached_oracle_curves(start_date, end_date)
    if cached is not None:
        if progress:
            progress(f"读取 Oracle 曲线缓存 {start_date} ~ {end_date}", 42)
        return cached

    payload = load_oracle_curves_cache_payload()
    data = (payload or {}).get("curves_by_date", {})
    cached_start = (payload or {}).get("start_date", "")
    cached_end = (payload or {}).get("end_date", "")
    if data and cached_start <= start_date and cached_end < end_date:
        fetch_start = _next_calendar_date(cached_end)
        if progress:
            progress(f"读取 Oracle 曲线增量 {fetch_start} ~ {end_date}", 42)
        new_curves = fetch_oracle_curves(fetch_start, end_date)
        save_cached_oracle_curves(new_curves, oracle_latest)
        normalized = _normalize_cached_curves({**data, **new_curves}, start_date, end_date)
        if normalized is not None:
            return normalized

    if data and cached_start > start_date and cached_end >= end_date:
        fetch_end = _previous_calendar_date(cached_start)
        if progress:
            progress(f"读取 Oracle 曲线补充 {start_date} ~ {fetch_end}", 42)
        new_curves = fetch_oracle_curves(start_date, fetch_end)
        save_cached_oracle_curves(new_curves, oracle_latest)
        normalized = _normalize_cached_curves({**new_curves, **data}, start_date, end_date)
        if normalized is not None:
            return normalized

    if progress:
        progress(f"读取 Oracle 策略曲线 {start_date} ~ {end_date}", 42)
    curves = fetch_oracle_curves(start_date, end_date)
    save_cached_oracle_curves(curves, oracle_latest)
    return curves


def fetch_oracle_curves(start_date: str, end_date: str) -> dict:
    start_ymd = _compact_date(start_date)
    end_ymd = _compact_date(end_date)
    with connect() as conn:
        curves = strategy_curve_codes()
        missing = [key for key in config.STRATEGY_CURVE_DEFS if key not in curves]
        if missing:
            raise RuntimeError("未找到策略曲线: " + ", ".join(missing))
        series = {key: {} for key in curves}
        for chunk_start, chunk_end in _calendar_chunks(start_ymd, end_ymd, days=62):
            chunk_series = fetch_strategy_curve_series(conn, curves, chunk_start, chunk_end)
            for key, by_tenor in chunk_series.items():
                target = series.setdefault(key, {})
                for tenor, values in by_tenor.items():
                    target.setdefault(tenor, {}).update(values)
    base_series = series.get("国开债", {})
    dates = sorted({dt for values in base_series.values() for dt in values})
    if not dates:
        raise RuntimeError("未查询到策略曲线交易日")

    curves_by_date = {}
    for dt in dates:
        day = {v: {} for v in VARIETIES}
        for oracle_key, variety in ORACLE_CURVE_TO_VARIETY.items():
            by_tenor = series.get(oracle_key, {})
            for tenor, values in by_tenor.items():
                value = values.get(dt)
                if value is not None and math.isfinite(value) and value > 0:
                    day[variety][int(tenor) if float(tenor).is_integer() else float(tenor)] = float(value)
        if any(day[v] for v in VARIETIES):
            curves_by_date[_dash_date(dt)] = day
    if not curves_by_date:
        raise RuntimeError("Oracle 曲线结果为空")
    return curves_by_date


def strategy_curve_codes() -> dict[str, dict]:
    curves = {}
    for key, name in config.STRATEGY_CURVE_DEFS.items():
        code = config.CURVE_CODE_OVERRIDES.get(key)
        if code:
            curves[key] = {"code": code, "name": name, "type": "1", "keyword": name}
    return curves


def _calendar_chunks(start_ymd: str, end_ymd: str, days: int = 92):
    start = datetime.datetime.strptime(start_ymd, "%Y%m%d").date()
    end = datetime.datetime.strptime(end_ymd, "%Y%m%d").date()
    current = start
    while current <= end:
        chunk_end = min(current + datetime.timedelta(days=days - 1), end)
        yield current.strftime("%Y%m%d"), chunk_end.strftime("%Y%m%d")
        current = chunk_end + datetime.timedelta(days=1)


def fetch_strategy_curve_series(conn, curve_codes: dict[str, dict], start_date: str, end_date: str) -> dict:
    code_to_key = {str(meta["code"]): key for key, meta in curve_codes.items()}
    if not code_to_key:
        return {}
    binds = {
        "start_date": start_date,
        "end_date": end_date,
        **{f"c{i}": code for i, code in enumerate(code_to_key)},
        **{f"t{i}": tenor for i, tenor in enumerate(NODES)},
    }
    code_placeholders = ",".join(f":c{i}" for i in range(len(code_to_key)))
    tenor_placeholders = ",".join(f":t{i}" for i in range(len(NODES)))
    cur = conn.cursor()
    cur.arraysize = 4000
    cur.execute(
        f"""
        SELECT TRADEDATE, YCURVECODE, MATURITY, YIELD
        FROM TQ_QT_YIELDCURVE
        WHERE TRADEDATE >= :start_date
          AND TRADEDATE <= :end_date
          AND YCURVECODE IN ({code_placeholders})
          AND YCURVETYPE = '1'
          AND MATURITY IN ({tenor_placeholders})
          AND ISVALID = 1
        ORDER BY TRADEDATE, YCURVECODE, MATURITY
        """,
        binds,
    )
    result = {key: {} for key in curve_codes}
    for trade_date, curve_code, maturity, value in cur.fetchall():
        if maturity is None or value is None:
            continue
        key = code_to_key.get(str(curve_code))
        if not key:
            continue
        result.setdefault(key, {}).setdefault(float(maturity), {})[str(trade_date)] = float(value)
    return result


def generate_html(curves: dict, fund: list[dict]) -> str:
    """Bundle the engine with the snapshot so a page can never mix model versions."""
    root = Path(__file__).parent
    template = (root / "riding.html").read_text(encoding="utf-8")
    def encode(obj):
        return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", r"\u003c")
    html = template.replace("/*ENGINE*/", (root / "riding_model.js").read_text(encoding="utf-8"))
    html = html.replace("/*VIEW*/", (root / "riding_view.js").read_text(encoding="utf-8"))
    html = html.replace("/*DATA*/", encode({"curves": curves, "tenors": TENORS, "names": VARIETIES}))
    return html.replace("/*FUND*/", encode(fund))


def build_dashboard(progress=None) -> dict:
    if progress:
        progress("核对曲线日期与基金指数", 36)
    fund = ensure_frozen_fund_prices()
    with connect() as conn:
        latest = _dash_date(latest_curve_date(conn))
    curves = get_oracle_curves_cached(BACKTEST_START, latest, latest, progress)
    if not curves or max(curves) != latest:
        raise RuntimeError(f"未获取最新策略曲线 {latest}，保留原页面")
    if progress:
        progress("生成组合配置与逐日估值回测页面", 82)
    atomic_write_text(OUTPUT_HTML, generate_html(curves, fund))
    return {
        "latest_date": latest, "oracle_latest": latest, "backtest_end": latest,
        "frozen_fund_end": fund[-1]["date"], "curve_days": len(curves),
        "backtest_curve_days": len(curves), "fund_days": len(fund), "output": str(OUTPUT_HTML),
    }


# 保留旧任务入口。增量更新数据后始终重新打包完整历史。
build_dashboard_fast = build_dashboard

if __name__ == "__main__":
    print(json.dumps(build_dashboard(), ensure_ascii=False, indent=2))
