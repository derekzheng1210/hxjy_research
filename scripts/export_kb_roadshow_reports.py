# -*- coding: utf-8 -*-
"""导出固收中心员工的路演安排与上传的外部报告为 Excel。

数据源：内部知识库 SQLite（D:\\juyuan_credit_data\\internal_knowledge_base\\knowledge_base.db）
口径：录入人/上传人归属 users.org='固收中心'；外部报告 = reportType='external' 且未删除。
用法：python scripts/export_kb_roadshow_reports.py [输出路径]
"""
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR.parent / "juyuan_credit_data" / "internal_knowledge_base" / "knowledge_base.db"

XLSX_SKILL_DIR = Path(os.environ.get(
    "XLSX_SKILL_DIR",
    r"C:\Users\ficc\.zcode\cli\plugins\cache\zcode-plugins-official\spreadsheets\0.2.10\skills\xlsx",
))
for sub in (XLSX_SKILL_DIR, XLSX_SKILL_DIR / "templates"):
    sys.path.insert(0, str(sub))

from base import (  # noqa: E402
    FONT_NAME, NEUTRAL_600, font_caption, setup_sheet, style_header_row,
    style_data_row, auto_fit_columns, auto_fit_row_heights, align_date,
)
from openpyxl import Workbook  # noqa: E402
from openpyxl.utils import get_column_letter  # noqa: E402

THEME_LABELS = {
    "macro_rate": "宏观利率", "credit": "信用", "multi_asset": "多资产",
    "quant": "量化", "fixed_income_plus": "固收+", "equity": "权益",
    "other": "其他",
}
FORMAT_LABELS = {"online": "线上", "offline": "线下", "hybrid": "线上线下"}


def fetch_rows(conn):
    roadshows = [
        dict(r) for r in conn.execute(
            "SELECT rs.* FROM roadshow_schedule rs "
            "JOIN users u ON u.id = rs.created_by "
            "WHERE u.org = '固收中心' ORDER BY rs.event_time"
        )
    ]
    reports = []
    for r in conn.execute(
        "SELECT rep.payload, rep.created_at FROM reports rep "
        "JOIN users u ON u.id = json_extract(rep.payload, '$.uploadedById') "
        "WHERE json_extract(rep.payload, '$.reportType') = 'external' "
        "AND rep.deleted_at IS NULL AND u.org = '固收中心' "
        "ORDER BY json_extract(rep.payload, '$.reportDate'), rep.created_at"
    ):
        p = json.loads(r["payload"])
        p["_created_at"] = r["created_at"]
        reports.append(p)
    return roadshows, reports


def _dt(value):
    """'2026-12-17T10:00' → ('2026-12-17', '10:00')；带时区的只取本地段。"""
    if not value:
        return "", ""
    raw = str(value).split("+")[0]
    date_part, _, time_part = raw.partition("T")
    return date_part, time_part[:5]


def _join_list(value):
    if isinstance(value, list):
        return "、".join(str(v) for v in value if v)
    return str(value or "")


def build_roadshow_sheet(ws, rows):
    headers = ["日期", "时间", "形式", "路演机构", "主讲人", "主题",
               "组织人", "会议室/腾讯会议", "录入人", "录入时间"]
    last_col = len(headers) + 1
    setup_sheet(ws, title="固收中心路演安排", last_col=last_col)
    for col, h in enumerate(headers, start=2):
        ws.cell(row=4, column=col, value=h)
    style_header_row(ws, row_num=4, col_start=2, col_end=last_col)
    for i, row in enumerate(rows):
        date_part, time_part = _dt(row["event_time"])
        end_part = _dt(row["end_time"])[1]
        when = time_part if not end_part else f"{time_part}-{end_part}"
        venue = row["meeting_room"] or row["tencent_meeting_id"]
        created_date, created_time = _dt(row["created_at"])
        values = [
            date_part, when, FORMAT_LABELS.get(row["format"], row["format"]),
            row["institution"], row["presenter"], row["topic"],
            row["organizer"], venue, row["created_by_name"],
            f"{created_date} {created_time}".strip(),
        ]
        row_num = 5 + i
        for col, value in enumerate(values, start=2):
            ws.cell(row=row_num, column=col, value=value)
        style_data_row(ws, row_num=row_num, col_start=2, col_end=last_col, row_index=i)
        ws.cell(row=row_num, column=2).alignment = align_date()
        ws.cell(row=row_num, column=3).alignment = align_date()
    ws.freeze_panes = "D5"
    ws.auto_filter.ref = f"B4:{get_column_letter(last_col)}{4 + len(rows)}"
    auto_fit_columns(ws, min_width=8, max_width=40, header_row=4, data_start_row=5)
    auto_fit_row_heights(ws, header_row=4, data_start_row=5)
    note = ws.cell(row=6 + len(rows), column=2, value=(
        f"共 {len(rows)} 场（按录入人归属固收中心统计），数据来源：内部知识库，"
        f"导出时间 {datetime.now():%Y-%m-%d %H:%M}"
    ))
    note.font = font_caption()
    return len(rows)


def build_report_sheet(ws, rows):
    headers = ["报告日期", "标题", "来源机构", "来源作者", "主题分类", "标签",
               "推荐语", "文件类型", "文件大小", "上传人", "上传时间"]
    last_col = len(headers) + 1
    setup_sheet(ws, title="固收中心上传的外部报告", last_col=last_col)
    for col, h in enumerate(headers, start=2):
        ws.cell(row=4, column=col, value=h)
    style_header_row(ws, row_num=4, col_start=2, col_end=last_col)
    for i, p in enumerate(rows):
        uploaded_date, uploaded_time = _dt(p.get("uploadedAt"))
        values = [
            p.get("reportDate", ""), p.get("title", ""),
            p.get("sourceInstitution", ""), p.get("sourceAuthor", ""),
            THEME_LABELS.get(p.get("theme") or "", p.get("theme") or "其他"),
            _join_list(p.get("tags")), p.get("recommendation", ""),
            p.get("fileType", ""), p.get("fileSize", ""),
            p.get("uploadedByName", ""), f"{uploaded_date} {uploaded_time}".strip(),
        ]
        row_num = 5 + i
        for col, value in enumerate(values, start=2):
            ws.cell(row=row_num, column=col, value=value)
        style_data_row(ws, row_num=row_num, col_start=2, col_end=last_col, row_index=i)
        ws.cell(row=row_num, column=2).alignment = align_date()
        ws.cell(row=row_num, column=12).alignment = align_date()
    ws.freeze_panes = "D5"
    ws.auto_filter.ref = f"B4:{get_column_letter(last_col)}{4 + len(rows)}"
    auto_fit_columns(ws, min_width=8, max_width=40, header_row=4, data_start_row=5)
    auto_fit_row_heights(ws, header_row=4, data_start_row=5)
    note = ws.cell(row=6 + len(rows), column=2, value=(
        f"共 {len(rows)} 份（按上传人归属固收中心统计，含外部报告类型、不含内部/调研/路演纪要），"
        f"数据来源：内部知识库，导出时间 {datetime.now():%Y-%m-%d %H:%M}"
    ))
    note.font = font_caption()
    return len(rows)


def main():
    if not DB_PATH.is_file():
        raise SystemExit(f"数据库不存在：{DB_PATH}")
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        roadshows, reports = fetch_rows(conn)
    finally:
        conn.close()

    default_out = BASE_DIR / "outputs" / f"固收中心路演与外部报告_{datetime.now():%Y%m%d}.xlsx"
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else default_out
    out.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    n1 = build_roadshow_sheet(wb.active, roadshows)
    wb.active.title = "路演安排"
    n2 = build_report_sheet(wb.create_sheet("外部报告"), reports)
    wb.properties.creator = "Z.ai"
    wb.save(out)
    print(f"saved: {out}")
    print(f"roadshows={n1} external_reports={n2}")


if __name__ == "__main__":
    main()
