from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta
from typing import Iterable

from . import config
from .unified_excel import (
    load_bond_static,
    load_json,
    normalize_bond_code,
    normalize_rating,
    save_bond_static,
    write_json,
)


# 财汇 TQ_BD_PROBASICINFO/TQ_BD_NEWESTBASICINFO 的 BONDTYPE2 口径。
# 511/512 为政策性银行债，522 为商业银行混合资本债，1011 为项目收益票据，均不纳入。
INCLUDED_BOND_TYPE2 = (
    "311",  # 汇金债券
    "321",  # 中国铁道部一般债券
    "521",  # 商业银行普通金融债
    "523",  # 商业银行次级金融债
    "531",  # 保险公司普通金融债
    "532",  # 保险公司次级金融债
    "541",  # 证券公司普通金融债
    "542",  # 证券公司次级金融债
    "543",  # 证券公司短期融资券
    "590",  # 其他金融机构金融债
    "611",  # 中央企业债券
    "612",  # 地方企业债券
    "621",  # 普通公司债
    "631",  # 一般短期融资券
    "632",  # 超短期融资债券
    "641",  # 中期票据
)

EXCLUDED_POLICY_BANKS = ("国家开发银行", "中国进出口银行", "中国农业发展银行")
MIN_REMAINING_TERM = float(os.environ.get("JUYUAN_BOND_MIN_REMAINING_TERM", "0.2"))
FULL_REFRESH_DAYS = max(1, int(os.environ.get("JUYUAN_BOND_FULL_REFRESH_DAYS", "7")))
# 增量刷新的新发债兜底窗口（自然日）：DATA_DOWNLOAD_TIME 全表为 NULL 时按
# 上市日回看 N 天重判，覆盖聚源主表行晚于上市日生成的情况。
NEW_LISTING_WINDOW_DAYS = max(1, int(os.environ.get("JUYUAN_BOND_NEW_LISTING_WINDOW_DAYS", "14")))
MAX_SWITCH_DIFF_RATIO = float(os.environ.get("JUYUAN_BOND_MAX_SWITCH_DIFF_RATIO", "0.10"))
FORCE_SWITCH = os.environ.get("JUYUAN_BOND_FORCE_SWITCH", "0") == "1"

_DATE_RE = re.compile(r"^\d{8}$")
_OPTION_TERM_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*\+")
_PERPETUAL_RE = re.compile(r"\+\s*N\b", re.I)


def _yyyymmdd(value) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    text = str(value or "").strip().replace("-", "")[:8]
    return text if _DATE_RE.match(text) else ""


def _date(value) -> date | None:
    text = _yyyymmdd(value)
    if not text or text <= "19010101":
        return None
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None


def is_perpetual_bond(name: str = "", option_memo: str = "", exercise_type: str = "") -> bool:
    text = " ".join(str(value or "") for value in (name, option_memo, exercise_type))
    return "永续" in text or bool(_PERPETUAL_RE.search(text))


def _option_dates_from(value) -> list[date]:
    """把行权日字段（单值或可迭代）规范成有效日期列表。"""
    if value is None:
        return []
    if isinstance(value, (str, date, datetime)):
        value = [value]
    return [d for d in (_date(item) for item in value) if d]


def effective_maturity_date(
    *,
    as_of: date,
    start_date=None,
    maturity_date=None,
    put_date=None,
    redeem_date=None,
    option_dates=None,
    option_memo: str = "",
) -> tuple[date | None, str]:
    """Return the effective maturity: the earliest exercise date still ahead,
    or the legal final maturity once every exercise window has passed.

    Direct Oracle PUTDATE/REDEEMDATE fields win while an exercise window is
    still ahead; some 3+2 bonds only expose the structure in CVTBDEXPIREMEMP,
    so the first leg is derived from STARTDATE.  When a window has passed and
    the bond keeps an outstanding balance (the usual 3+2 case: almost nobody
    exercises), the term rolls to the next exercise date or the final
    maturity instead of dropping the bond.
    """
    oracle_dates = (
        _option_dates_from(option_dates)
        + _option_dates_from(put_date)
        + _option_dates_from(redeem_date)
    )
    future_oracle = sorted(d for d in oracle_dates if d > as_of)
    if future_oracle:
        return future_oracle[0], "oracle_exercise_date"

    match = _OPTION_TERM_RE.search(str(option_memo or ""))
    start = _date(start_date)
    if match and start:
        first_leg = start + timedelta(days=round(float(match.group(1)) * 365))
        if first_leg > as_of:
            return first_leg, "option_memo_first_leg"

    return _date(maturity_date), "maturity_date"


def remaining_term(effective_date: date | None, as_of: date) -> float | None:
    if not effective_date:
        return None
    return round((effective_date - as_of).days / 365.0, 4)


def _wind_code(symbol, exchange) -> str:
    bare = str(symbol or "").strip().upper()
    if not bare:
        return ""
    # Interbank symbols are commonly 7-9 digits and must remain one .IB bond
    # even when the master table also carries cross-market SECODE rows.
    if len(bare) != 6:
        return normalize_bond_code(bare)
    exchange_text = str(exchange or "").strip()
    suffix = {
        "001005": ".IB",
        "001002": ".SH",
        "001006": ".SH",
        "001003": ".SZ",
        "001007": ".SZ",
    }.get(exchange_text)
    return bare + suffix if suffix else normalize_bond_code(bare)


def _batched(values: list[str], size: int = 500):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _fetch_latest_ratings(conn, secodes: Iterable[str]) -> dict[str, str]:
    secodes = list(dict.fromkeys(str(value) for value in secodes if value))
    ratings: dict[str, tuple[str, str]] = {}
    cur = conn.cursor()
    for batch in _batched(secodes):
        binds = {f"s{i}": value for i, value in enumerate(batch)}
        placeholders = ",".join(f":s{i}" for i in range(len(batch)))
        cur.execute(
            f"""
            SELECT SECODE, STDCREDIT, HIDECREDITDATE
            FROM TQ_BD_NEWHIDECREDIT
            WHERE SECODE IN ({placeholders})
              AND CREDITSOURCE = '1'
              AND HIDECREDITSTATUS = '1'
              AND ISVALID = 1
              AND STDCREDIT IS NOT NULL
            """,
            binds,
        )
        for secode, rating, rating_date in cur.fetchall():
            key = str(secode)
            candidate = (normalize_rating(rating), _yyyymmdd(rating_date))
            if candidate[0] and (key not in ratings or candidate[1] > ratings[key][1]):
                ratings[key] = candidate
    return {key: value[0] for key, value in ratings.items()}


def _candidate_sql(extra_where: str = "", *, restrict_types: bool = True) -> str:
    type_filter = ""
    if restrict_types:
        type_list = ",".join(f"'{value}'" for value in INCLUDED_BOND_TYPE2)
        type_filter = f"AND n.BONDTYPE2 IN ({type_list})"
    return f"""
        SELECT n.SYMBOL, n.EXCHANGE, n.SECODE, n.BONDSNAME, n.COMPNAME,
               n.BONDTYPE2, n.STARTDATE, n.MATURITYDATE,
               n.CVTBDEXPIREMEMP, n.EXERTYPE,
               NULL AS PUTDATE, NULL AS REDEEMDATE,
               n.ISSUBDEBT, n.ISCITYINVERT, n.GUARANTOR,
               n.DATA_DOWNLOAD_TIME, n.ISVALID, n.RAISEMODE, n.CALCAMODE,
               n.ISSUECOMPCODE, NVL(n.CURRENTAMT, n.ACTISSAMT)
        FROM TQ_BD_NEWESTBASICINFO n
        WHERE n.SYMBOL IS NOT NULL
          {type_filter}
          {extra_where}
    """


def _attach_option_dates(conn, rows: list[tuple]) -> list[tuple]:
    """Attach all valid exercise dates (put + redeem) without duplicating master rows.

    全部行权日都保留而非只留最早一个：首个窗口过了但未行权时，期限要
    落到下一个行权日（或最终到期日），需要后面的日期才能推进。
    """
    secodes = list(dict.fromkeys(str(row[2]) for row in rows if row[2]))
    option_dates: dict[str, tuple[str, ...]] = {}
    cur = conn.cursor()
    for batch in _batched(secodes):
        binds = {f"s{i}": value for i, value in enumerate(batch)}
        placeholders = ",".join(f":s{i}" for i in range(len(batch)))
        cur.execute(
            f"""
            SELECT SECODE, PUTDATE, REDEEMDATE
            FROM TQ_BD_BASICINFO
            WHERE SECODE IN ({placeholders})
              AND ISVALID = 1
            """,
            binds,
        )
        for secode, put_date, redeem_date in cur.fetchall():
            key = str(secode)
            dates = set(option_dates.get(key) or ())
            for value in (put_date, redeem_date):
                text = _yyyymmdd(value)
                if text > "19010101":
                    dates.add(text)
            if dates:
                option_dates[key] = tuple(sorted(dates))
    attached = []
    for row in rows:
        values = list(row)
        values[10] = option_dates.get(str(row[2])) or None
        values[11] = None
        attached.append(tuple(values))
    return attached


def _fetch_full_rows(conn, as_of: date) -> list[tuple]:
    cur = conn.cursor()
    cur.arraysize = 5000
    cur.execute(
        _candidate_sql(
            """
            AND n.ISVALID = 1
            AND n.RAISEMODE = '1'
            AND n.CALCAMODE = '20'
            AND (n.STARTDATE IS NULL OR n.STARTDATE <= :as_of)
            AND n.MATURITYDATE > :as_of
            AND n.COMPNAME NOT LIKE '%国家开发银行%'
            AND n.COMPNAME NOT LIKE '%中国进出口银行%'
            AND n.COMPNAME NOT LIKE '%中国农业发展银行%'
            """
        ),
        {"as_of": as_of.strftime("%Y%m%d")},
    )
    return _attach_option_dates(conn, cur.fetchall())


def _fetch_entity_types(conn, company_codes: Iterable[str]) -> dict[str, tuple[str, str, str]]:
    company_codes = list(dict.fromkeys(str(value) for value in company_codes if value))
    result: dict[str, tuple[str, str, str]] = {}
    cur = conn.cursor()
    label_by_prefix = {
        "A01": "中央国有企业",
        "A02": "地方国有企业",
        "A04": "民营企业",
        "A05": "集体企业",
        "A06": "外资企业",
        "A07": "公众企业",
    }
    for batch in _batched(company_codes):
        binds = {f"c{i}": value for i, value in enumerate(batch)}
        placeholders = ",".join(f":c{i}" for i in range(len(batch)))
        cur.execute(
            f"""
            SELECT COMPCODE, ORGTYPECODE, SORGTYPECODE
            FROM TQ_COMP_ORGTYPE
            WHERE COMPCODE IN ({placeholders})
              AND CLASSTYPE = 'A'
              AND ISVALID = 1
            """,
            binds,
        )
        for company_code, org_type, sub_type in cur.fetchall():
            key = str(company_code)
            org_text = str(org_type or "")
            sub_text = str(sub_type or "")
            prefix = next((item for item in label_by_prefix if org_text.startswith(item)), "")
            label = label_by_prefix.get(prefix, "其他企业")
            result.setdefault(key, (label, org_text, sub_text))
    return result


def _row_to_bond(
    row: tuple,
    rating: str,
    as_of: date,
    entity_meta: tuple[str, str, str] | None = None,
) -> tuple[dict | None, str | None]:
    (
        symbol, exchange, secode, name, issuer, bond_type2, start_date,
        maturity_date, option_memo, exercise_type, option_dates, _unused_redeem,
        is_subdebt, is_city, guarantor, download_time, is_valid,
        raise_mode, calc_mode, issue_company_code, outstanding_amount,
    ) = row
    if str(is_valid or "") != "1":
        return None, "invalid"
    if str(raise_mode or "") != "1":
        return None, "not_public"
    if str(calc_mode or "") != "20":
        return None, "not_fixed_rate"
    if str(bond_type2 or "") not in INCLUDED_BOND_TYPE2:
        return None, "bond_type"
    if any(keyword in str(issuer or "") for keyword in EXCLUDED_POLICY_BANKS):
        return None, "policy_bank"
    issue_date = _date(start_date)
    if issue_date and issue_date > as_of:
        return None, "not_issued"
    if not rating:
        return None, "no_implied_rating"
    if is_perpetual_bond(str(name or ""), str(option_memo or ""), str(exercise_type or "")):
        return None, "perpetual"

    # 行权日临近（不足 MIN_REMAINING_TERM）不剔券：跨过该行权日看下一个里程碑
    # （下一行权日，否则最终到期日）。此前直接按 term_below_minimum 剔除，回售/赎回日
    # 前 MIN_REMAINING_TERM 起整段消失（3+2、5+2、2+1 等结构普遍中招：详查 404、择券
    # 不显示），且掉出池后增量刷新不再重判，要等周度全量才回池。被跨过的行权日记入
    # pending_exercise_date，该日过后增量刷新重判，Oracle 已标记行权/兑付的移除。
    candidates = _option_dates_from(option_dates)
    memo = str(option_memo or "")
    pending_exercise_date = ""
    while True:
        effective_date, term_source = effective_maturity_date(
            as_of=as_of,
            start_date=start_date,
            maturity_date=maturity_date,
            option_dates=candidates,
            option_memo=memo,
        )
        term = remaining_term(effective_date, as_of)
        if term is None:
            return None, "missing_term"
        if term >= MIN_REMAINING_TERM or term_source == "maturity_date":
            break
        pending_exercise_date = pending_exercise_date or effective_date.strftime("%Y-%m-%d")
        candidates = [item for item in candidates if item > effective_date]
        memo = ""
    if term < MIN_REMAINING_TERM:
        return None, "term_below_minimum"

    code = _wind_code(symbol, exchange)
    entity, entity_type_code, entity_subtype_code = entity_meta or ("其他企业", "", "")
    return {
        "code": code,
        "raw_code": str(symbol or "").strip(),
        "secode": str(secode or ""),
        "name": str(name or "").strip(),
        "term": term,
        "term_source": term_source,
        "effective_maturity_date": effective_date.strftime("%Y-%m-%d") if effective_date else "",
        # 因临近不足下限而被跨过的行权日（YYYY-MM-DD），其余为空
        "pending_exercise_date": pending_exercise_date,
        "issue_date": issue_date.strftime("%Y-%m-%d") if issue_date else "",
        "implied_rating": rating,
        "issuer": str(issuer or "").strip(),
        "entity": entity,
        "entity_type_code": entity_type_code,
        "entity_subtype_code": entity_subtype_code,
        "issue_company_code": str(issue_company_code or ""),
        "ct": "是" if str(is_city or "") == "1" else "否",
        "sub": "是" if str(is_subdebt or "") == "1" else "否",
        "tech": "是" if "科创" in str(name or "") else "否",
        "guarantor": str(guarantor or "").strip(),
        "internal_rating": "",
        "is_holding": False,
        "bond_type2": str(bond_type2 or ""),
        "oracle_download_time": str(download_time or ""),
        # 债券余额（亿元）：优先最新余额 CURRENTAMT，缺失时回落实际发行额 ACTISSAMT
        "outstanding_amount": round(float(outstanding_amount), 4) if outstanding_amount is not None else None,
    }, None


def build_full_oracle_universe(conn, as_of_date: str) -> tuple[list[dict], dict]:
    as_of = datetime.strptime(as_of_date.replace("-", ""), "%Y%m%d").date()
    rows = _fetch_full_rows(conn, as_of)
    ratings = _fetch_latest_ratings(conn, (row[2] for row in rows))
    entities = _fetch_entity_types(conn, (row[19] for row in rows))
    counts: dict[str, int] = {"oracle_rows": len(rows)}
    bonds_by_code: dict[str, dict] = {}
    for row in rows:
        bond, reason = _row_to_bond(
            row,
            ratings.get(str(row[2]), ""),
            as_of,
            entities.get(str(row[19]), None),
        )
        if reason:
            counts[reason] = counts.get(reason, 0) + 1
        elif bond:
            bonds_by_code.setdefault(bond["code"], bond)
    bonds = sorted(bonds_by_code.values(), key=lambda item: item["code"])
    counts["selected"] = len(bonds)
    return bonds, counts


def _fetch_changed_secodes(conn, watermark: str) -> set[str]:
    """Read only recently downloaded master/rating rows between full reconciliations."""
    changed: set[str] = set()
    cur = conn.cursor()
    for table in ("TQ_BD_NEWESTBASICINFO", "TQ_BD_NEWHIDECREDIT"):
        cur.execute(
            f"""
            SELECT SECODE
            FROM {table}
            WHERE DATA_DOWNLOAD_TIME > TO_DATE(:watermark, 'YYYY-MM-DD HH24:MI:SS')
              AND SECODE IS NOT NULL
            """,
            {"watermark": watermark},
        )
        changed.update(str(row[0]) for row in cur.fetchall() if row[0])
    # 聚源库的 DATA_DOWNLOAD_TIME 实测全表为 NULL（两表合计 126 万行无值，
    # 2026-10 核查），下载时间检测实际抓不到任何变更——新发债要等每周全量
    # 重建才进池，滞后最长 7 天（详查页新券查不到/无中债估值）。按上市日
    # 窗口兜底：水位日前 N 天内上市的券每日重新判定，上市次日即可进池；
    # 窗口重叠重判幂等，成本为千级 secode 的批量查询。评级/余额等存量字段
    # 变更仍靠每周全量重建。LISTDATE 为 VARCHAR2(YYYYMMDD)，定长字符串
    # 比较与日期序一致。
    try:
        window_start = datetime.strptime(watermark[:10], "%Y-%m-%d").date() - timedelta(
            days=NEW_LISTING_WINDOW_DAYS
        )
    except ValueError:
        return changed
    cur.execute(
        """
        SELECT SECODE
        FROM TQ_BD_NEWESTBASICINFO
        WHERE ISVALID = 1
          AND LISTDATE >= :window_start
          AND SECODE IS NOT NULL
        """,
        {"window_start": window_start.strftime("%Y%m%d")},
    )
    changed.update(str(row[0]) for row in cur.fetchall() if row[0])
    return changed


def _fetch_rows_by_secode(conn, secodes: Iterable[str]) -> dict[str, tuple]:
    secodes = list(dict.fromkeys(str(value) for value in secodes if value))
    rows: dict[str, tuple] = {}
    cur = conn.cursor()
    for batch in _batched(secodes):
        binds = {f"s{i}": value for i, value in enumerate(batch)}
        placeholders = ",".join(f":s{i}" for i in range(len(batch)))
        cur.execute(
            _candidate_sql(
                f"AND n.SECODE IN ({placeholders})",
                restrict_types=False,
            ),
            binds,
        )
        for row in _attach_option_dates(conn, cur.fetchall()):
            rows.setdefault(str(row[2]), row)
    return rows


def build_incremental_oracle_universe(
    conn,
    as_of_date: str,
    current_payload: dict,
) -> tuple[list[dict], dict]:
    as_of = datetime.strptime(as_of_date.replace("-", ""), "%Y%m%d").date()
    watermark = str(current_payload.get("oracle_watermark") or current_payload.get("generated_at") or "")[:19]
    if not watermark:
        return build_full_oracle_universe(conn, as_of_date)

    changed_secodes = _fetch_changed_secodes(conn, watermark)
    bonds_by_secode = {
        str(item.get("secode") or ""): dict(item)
        for item in current_payload.get("bonds") or []
        if item.get("secode")
    }
    original_secodes = set(bonds_by_secode)
    # 存量券的行权窗口刚过：未行权仍有余额的，期限推进到下一行权日/到期日，
    # 而不是按过期行权日剔除；已全额行权/兑付的由 Oracle 主表重判后移除。
    # 行权窗口临近（不足 MIN_REMAINING_TERM）同样重判：重判后滚到到期口径，
    # 不再被出口的期限下限剔除（否则临近行权日的券每天掉一批且无人捞回）。
    # 已提前滚到期的券带 pending_exercise_date，该日过后再重判一次。
    passed_secodes: set[str] = set()
    near_secodes: set[str] = set()
    for bond in current_payload.get("bonds") or []:
        secode = str(bond.get("secode") or "")
        if not secode:
            continue
        stored_effective = _date(bond.get("effective_maturity_date"))
        pending_exercise = _date(bond.get("pending_exercise_date"))
        if (stored_effective is not None and stored_effective <= as_of) or (
            pending_exercise is not None and pending_exercise <= as_of
        ):
            passed_secodes.add(secode)
        elif (
            stored_effective is not None
            and bond.get("term_source") != "maturity_date"
            and remaining_term(stored_effective, as_of) < MIN_REMAINING_TERM
        ):
            near_secodes.add(secode)
    reprocess = sorted(set(changed_secodes) | passed_secodes | near_secodes)
    changed_rows = _fetch_rows_by_secode(conn, reprocess)
    ratings = _fetch_latest_ratings(conn, reprocess)
    entities = _fetch_entity_types(conn, (row[19] for row in changed_rows.values()))
    counts = {
        "incremental_changed_secodes": len(changed_secodes),
        "incremental_passed_exercise": len(passed_secodes),
        "incremental_near_exercise": len(near_secodes),
    }

    for secode in reprocess:
        row = changed_rows.get(secode)
        if row is None:
            bonds_by_secode.pop(secode, None)
            counts["removed_missing"] = counts.get("removed_missing", 0) + 1
            continue
        bond, reason = _row_to_bond(
            row,
            ratings.get(secode, ""),
            as_of,
            entities.get(str(row[19]), None),
        )
        if bond:
            bonds_by_secode[secode] = bond
            counts["upserted"] = counts.get("upserted", 0) + 1
        else:
            bonds_by_secode.pop(secode, None)
            counts[reason or "removed"] = counts.get(reason or "removed", 0) + 1

    # 同券跨市场/多版本的 secode 行不止一个（同一 SYMBOL 两条主表行），
    # 全量构建按代码 setdefault 去重；增量按 secode 重判后同码多行会同时
    # 在场，出口同样按代码去重——原池已有的 secode 优先（池内条目稳定，
    # 与上一轮全量的选择保持一致），全新券保留首见。
    by_code: dict[str, dict] = {}
    for bond in bonds_by_secode.values():
        code = str(bond.get("code") or "").strip().upper()
        existing = by_code.get(code)
        if existing is None or (
            str(bond.get("secode") or "") in original_secodes
            and str(existing.get("secode") or "") not in original_secodes
        ):
            by_code[code] = bond
    counts["code_deduped"] = len(bonds_by_secode) - len(by_code)

    # Even without Oracle changes, remaining exercise terms move every day.
    refreshed: list[dict] = []
    for bond in by_code.values():
        effective = _date(bond.get("effective_maturity_date"))
        term = remaining_term(effective, as_of)
        if term is None or term < MIN_REMAINING_TERM:
            counts["term_below_minimum"] = counts.get("term_below_minimum", 0) + 1
            continue
        bond["term"] = term
        refreshed.append(bond)
    refreshed.sort(key=lambda item: item["code"])
    counts["selected"] = len(refreshed)
    return refreshed, counts


def compare_bond_universes(old_bonds: list[dict], new_bonds: list[dict]) -> dict:
    old_codes = {str(item.get("code") or "").upper() for item in old_bonds if item.get("code")}
    new_codes = {str(item.get("code") or "").upper() for item in new_bonds if item.get("code")}
    intersection = old_codes & new_codes
    denominator = max(len(old_codes), 1)
    return {
        "old_total": len(old_codes),
        "new_total": len(new_codes),
        "intersection": len(intersection),
        "old_only": len(old_codes - new_codes),
        "new_only": len(new_codes - old_codes),
        "old_only_sample": sorted(old_codes - new_codes)[:100],
        "new_only_sample": sorted(new_codes - old_codes)[:100],
        "symmetric_diff_ratio": round(len(old_codes ^ new_codes) / denominator, 6),
    }


def refresh_oracle_bond_universe(conn, as_of_date: str, *, force: bool | None = None) -> dict:
    """Build the Oracle pool and protect the first Excel-to-Oracle cutover.

    Oracle is read in one filtered master-table pass plus indexed rating batches.
    The approved production pool is cached locally; daily term recalculation then
    needs no historical Oracle scan.  A full reconciliation is repeated weekly.
    ``force`` 显式覆盖差异阈值（管理页核对候选池后应用）；缺省沿用
    JUYUAN_BOND_FORCE_SWITCH 环境变量。
    """
    current = load_bond_static()
    old_bonds = list(current.get("bonds") or [])
    source_is_oracle = str(current.get("source_file") or "").startswith("oracle:")
    last_full_text = str(current.get("last_full_refresh") or "")[:10]
    try:
        last_full = datetime.strptime(last_full_text, "%Y-%m-%d").date()
    except ValueError:
        last_full = None
    as_of = datetime.strptime(as_of_date.replace("-", ""), "%Y%m%d").date()
    # 余额等列是后补进 _row_to_bond 的：增量刷新对未变更券原样携带旧字典，
    # 全量构建早于新列的池子会无限期缺列（如 2026-09 余额缺失）。检测到
    # 存量池整体无该键时强制全量重建，不等每周例行。
    schema_stale = bool(old_bonds) and all("outstanding_amount" not in bond for bond in old_bonds)
    full_refresh = (
        not source_is_oracle
        or last_full is None
        or (as_of - last_full).days >= FULL_REFRESH_DAYS
        or schema_stale
    )
    if full_refresh:
        new_bonds, filter_counts = build_full_oracle_universe(conn, as_of_date)
    else:
        new_bonds, filter_counts = build_incremental_oracle_universe(conn, as_of_date, current)
    comparison = compare_bond_universes(old_bonds, new_bonds)
    force_switch = FORCE_SWITCH if force is None else bool(force)
    over_threshold = bool(old_bonds and comparison["symmetric_diff_ratio"] > MAX_SWITCH_DIFF_RATIO)
    review_required = bool(over_threshold and not force_switch)
    report = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "as_of_date": as_of_date,
        "filter_counts": filter_counts,
        "comparison": comparison,
        "threshold": MAX_SWITCH_DIFF_RATIO,
        "review_required": review_required,
        "forced": bool(over_threshold and force_switch),
        "source_was_oracle": source_is_oracle,
        "schema_stale_forced_full": schema_stale,
        "refresh_mode": "full" if full_refresh else "incremental",
    }
    write_json(config.ORACLE_BOND_RECONCILIATION_JSON, report)

    if review_required:
        write_json(
            config.ORACLE_BOND_CANDIDATE_JSON,
            {**report, "total_bonds": len(new_bonds), "bonds": new_bonds},
        )
        return {**report, "applied": False, "total_bonds": len(new_bonds)}

    payload = save_bond_static(new_bonds, "oracle:TQ_BD_NEWESTBASICINFO+TQ_BD_BASICINFO+TQ_BD_NEWHIDECREDIT")
    payload["as_of_date"] = as_of_date
    payload["filter_counts"] = filter_counts
    payload["oracle_watermark"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload["last_full_refresh"] = (
        datetime.now().strftime("%Y-%m-%d") if full_refresh
        else current.get("last_full_refresh")
    )
    write_json(config.BOND_STATIC_JSON, payload)
    return {**report, "applied": True, "total_bonds": len(new_bonds)}


def load_oracle_reconciliation() -> dict:
    return load_json(config.ORACLE_BOND_RECONCILIATION_JSON, {})
