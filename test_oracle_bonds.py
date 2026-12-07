import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch


from juyuan_update import config
from juyuan_update.db import _select_cnbd_yield
from juyuan_update.oracle_bonds import (
    INCLUDED_BOND_TYPE2,
    NEW_LISTING_WINDOW_DAYS,
    _fetch_changed_secodes,
    _row_to_bond,
    build_incremental_oracle_universe,
    compare_bond_universes,
    effective_maturity_date,
    is_perpetual_bond,
    remaining_term,
    refresh_oracle_bond_universe,
)
from juyuan_update.fund_index_mysql import refresh_fund_index
from juyuan_update.unified_excel import (
    get_bond_picker_bonds,
    get_spread_monitor_bonds,
    rating_below,
)


def _wuhan_mtn_row(maturity="20280201", option_dates=("20261207",), is_valid=1):
    """24武汉城投MTN001 主表行：回售日 2026-12-07、最终到期 2028-02-01。"""
    return (
        "102480398", "001005", "SEC4", "24武汉城投MTN001", "武汉市城市建设投资开发集团有限公司",
        "641", "20240201", maturity, "2.8466+1.1534", "",
        option_dates, None, 0, 1, "", None, is_valid, "1", "20",
        "COMP1", 20.0,
    )


class ExerciseTermTests(unittest.TestCase):
    def test_expanded_types_exclude_only_project_revenue_note(self):
        self.assertTrue({"311", "321", "611", "612", "621"}.issubset(INCLUDED_BOND_TYPE2))
        self.assertNotIn("1011", INCLUDED_BOND_TYPE2)

    def test_three_plus_two_uses_first_exercise_leg(self):
        effective, source = effective_maturity_date(
            as_of=date(2026, 7, 31),
            start_date="20250101",
            maturity_date="20300101",
            option_memo="3+2",
        )
        self.assertEqual(effective, date(2028, 1, 1))
        self.assertEqual(source, "option_memo_first_leg")
        self.assertAlmostEqual(remaining_term(effective, date(2026, 7, 31)), 1.4219, places=4)

    def test_oracle_exercise_date_wins_over_final_maturity(self):
        effective, source = effective_maturity_date(
            as_of=date(2026, 7, 31),
            start_date="20250101",
            maturity_date="20300101",
            put_date="20280101",
            redeem_date="20290101",
            option_memo="3+2",
        )
        self.assertEqual(effective, date(2028, 1, 1))
        self.assertEqual(source, "oracle_exercise_date")

    def test_passed_exercise_rolls_to_final_maturity(self):
        """3+2 行权日已过但未行权（仍有余额）：期限落到最终到期日，保留在池内。"""
        effective, source = effective_maturity_date(
            as_of=date(2026, 9, 16),
            start_date="20230310",
            maturity_date="20280310",
            option_dates=["20260310"],
            option_memo="3+2",
        )
        self.assertEqual(effective, date(2028, 3, 10))
        self.assertEqual(source, "maturity_date")

    def test_passed_exercise_rolls_to_next_future_option_date(self):
        """多行权窗口（如 3+2+2）：首窗已过则推进到下一个未到的行权日。"""
        effective, source = effective_maturity_date(
            as_of=date(2026, 9, 16),
            start_date="20210310",
            maturity_date="20310310",
            option_dates=["20240310", "20270310"],
            option_memo="3+2+2",
        )
        self.assertEqual(effective, date(2027, 3, 10))
        self.assertEqual(source, "oracle_exercise_date")

    def test_row_with_passed_put_keeps_maturity_term(self):
        row = (
            "115010", "001002", "SEC3", "23测试01", "测试公司",
            "621", "20230310", "20280310", "3+2", "回售",
            ("20260310",), None, 0, 0, "", None, 1, "1", "20",
            "COMP1", 8.5,
        )
        bond, reason = _row_to_bond(row, "AA", date(2026, 9, 16))
        self.assertIsNone(reason)
        self.assertEqual(bond["term_source"], "maturity_date")
        self.assertEqual(bond["outstanding_amount"], 8.5)
        self.assertEqual(bond["effective_maturity_date"], "2028-03-10")
        self.assertGreater(bond["term"], 1.0)
        self.assertLess(bond["term"], 2.0)

    def test_near_exercise_rolls_to_final_maturity(self):
        """回售日进入下限窗口（不足0.2年）但最终到期仍够长：滚到到期口径留在池内。"""
        bond, reason = _row_to_bond(_wuhan_mtn_row(), "AAA", date(2026, 11, 27))
        self.assertIsNone(reason)
        self.assertEqual(bond["code"], "102480398.IB")
        self.assertEqual(bond["term_source"], "maturity_date")
        self.assertEqual(bond["effective_maturity_date"], "2028-02-01")
        self.assertEqual(bond["pending_exercise_date"], "2026-12-07")
        self.assertAlmostEqual(bond["term"], 1.1808, places=4)

    def test_exercise_outside_window_keeps_exercise_term(self):
        """回售日尚在下限窗口之外：沿用行权期限口径，不提前滚到期。"""
        bond, reason = _row_to_bond(_wuhan_mtn_row(), "AAA", date(2026, 9, 24))
        self.assertIsNone(reason)
        self.assertEqual(bond["term_source"], "oracle_exercise_date")
        self.assertEqual(bond["effective_maturity_date"], "2026-12-07")
        self.assertEqual(bond["pending_exercise_date"], "")

    def test_near_exercise_rolls_to_next_exercise_date(self):
        """多行权窗口：首个行权日临近则落到下一个够长的行权日，而非直接跳到最终到期。"""
        row = _wuhan_mtn_row(maturity="20331207", option_dates=("20261207", "20270607"))
        bond, reason = _row_to_bond(row, "AAA", date(2026, 11, 27))
        self.assertIsNone(reason)
        self.assertEqual(bond["term_source"], "oracle_exercise_date")
        self.assertEqual(bond["effective_maturity_date"], "2027-06-07")
        self.assertEqual(bond["pending_exercise_date"], "2026-12-07")

    def test_memo_only_near_exercise_rolls_to_final_maturity(self):
        """只有条款期限（无 Oracle 行权日）的券：首窗口临近同样滚到到期。"""
        row = (
            "102500001", "001005", "SEC5", "25测试GN001", "测试公司",
            "641", "20251210", "20271210", "1+1", "",
            None, None, 0, 0, "", None, 1, "1", "20",
            "COMP1", 5.0,
        )
        bond, reason = _row_to_bond(row, "AA+", date(2026, 11, 27))
        self.assertIsNone(reason)
        self.assertEqual(bond["term_source"], "maturity_date")
        self.assertEqual(bond["effective_maturity_date"], "2027-12-10")
        self.assertEqual(bond["pending_exercise_date"], "2026-12-10")

    def test_near_exercise_with_near_final_maturity_is_dropped(self):
        """行权日与最终到期都不足下限才是真正临近到期，照旧剔除。"""
        bond, reason = _row_to_bond(_wuhan_mtn_row(maturity="20270115"), "AAA", date(2026, 11, 27))
        self.assertIsNone(bond)
        self.assertEqual(reason, "term_below_minimum")

    def test_plus_n_and_named_perpetual_are_excluded(self):
        self.assertTrue(is_perpetual_bond(option_memo="3+N"))
        self.assertTrue(is_perpetual_bond(name="26某银行永续债01"))
        self.assertFalse(is_perpetual_bond(option_memo="3+2"))

    def test_filtered_row_contains_oracle_exercise_term(self):
        row = (
            "102600001", "001005", "SEC1", "26测试MTN001", "测试公司",
            "641", "20250101", "20300101", "3+2", "回售",
            None, None, 0, 1, "", None, 1, "1", "20",
            "COMP1", 15.0,
        )
        bond, reason = _row_to_bond(row, "AA+", date(2026, 7, 31))
        self.assertIsNone(reason)
        self.assertEqual(bond["code"], "102600001.IB")
        self.assertEqual(bond["term_source"], "option_memo_first_leg")
        self.assertEqual(bond["ct"], "是")

    def test_future_issue_is_excluded_from_historical_snapshot(self):
        row = (
            "102600002", "001005", "SEC2", "26测试MTN002", "测试公司",
            "641", "20260801", "20300101", "", "",
            None, None, 0, 0, "", None, 1, "1", "20",
            "COMP1", 5.0,
        )
        bond, reason = _row_to_bond(row, "AA+", date(2026, 7, 31))
        self.assertIsNone(bond)
        self.assertEqual(reason, "not_issued")

    def test_cnbd_valuation_prefers_datasource_one_type_one(self):
        rows = [
            ("001005", "1", "2", 2.50),
            ("001005", "1", "1", 2.45),
            ("001005", "5", "1", 2.40),
        ]
        self.assertEqual(_select_cnbd_yield(rows), 2.45)


class ReconciliationTests(unittest.TestCase):
    def test_comparison_surfaces_large_universe_difference(self):
        result = compare_bond_universes(
            [{"code": "A"}, {"code": "B"}, {"code": "C"}],
            [{"code": "B"}, {"code": "C"}, {"code": "D"}],
        )
        self.assertEqual(result["intersection"], 2)
        self.assertEqual(result["old_only"], 1)
        self.assertEqual(result["new_only"], 1)
        self.assertGreater(result["symmetric_diff_ratio"], 0.1)

    def test_large_first_cutover_writes_candidate_without_overwriting_old_pool(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            bond_json = root / "bond.json"
            candidate_json = root / "candidate.json"
            report_json = root / "report.json"
            bond_json.write_text(
                '{"source_file":"excel:old","bonds":[{"code":"A.IB"},{"code":"B.IB"}]}',
                encoding="utf-8",
            )
            new_bonds = [{"code": "C.IB"}]
            with (
                patch.object(config, "BOND_STATIC_JSON", bond_json),
                patch.object(config, "ORACLE_BOND_CANDIDATE_JSON", candidate_json),
                patch.object(config, "ORACLE_BOND_RECONCILIATION_JSON", report_json),
                patch("juyuan_update.oracle_bonds.build_full_oracle_universe", return_value=(new_bonds, {"selected": 1})),
                patch("juyuan_update.oracle_bonds.FORCE_SWITCH", False),
                patch("juyuan_update.oracle_bonds.MAX_SWITCH_DIFF_RATIO", 0.1),
            ):
                result = refresh_oracle_bond_universe(object(), "20260731")
            self.assertFalse(result["applied"])
            self.assertIn("A.IB", bond_json.read_text(encoding="utf-8"))
            self.assertIn("C.IB", candidate_json.read_text(encoding="utf-8"))
            self.assertTrue(report_json.exists())

    def test_force_switch_applies_large_diff(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            bond_json = root / "bond.json"
            report_json = root / "report.json"
            bond_json.write_text(
                '{"source_file":"excel:old","bonds":[{"code":"A.IB"},{"code":"B.IB"}]}',
                encoding="utf-8",
            )
            new_bonds = [{"code": "C.IB"}]
            with (
                patch.object(config, "BOND_STATIC_JSON", bond_json),
                patch.object(config, "ORACLE_BOND_CANDIDATE_JSON", root / "candidate.json"),
                patch.object(config, "ORACLE_BOND_RECONCILIATION_JSON", report_json),
                patch("juyuan_update.oracle_bonds.build_full_oracle_universe", return_value=(new_bonds, {"selected": 1})),
                patch("juyuan_update.oracle_bonds.FORCE_SWITCH", False),
                patch("juyuan_update.oracle_bonds.MAX_SWITCH_DIFF_RATIO", 0.1),
            ):
                result = refresh_oracle_bond_universe(object(), "20260731", force=True)
            self.assertTrue(result["applied"])
            self.assertTrue(result["forced"])
            self.assertIn("C.IB", bond_json.read_text(encoding="utf-8"))

    def test_incremental_reprocesses_passed_exercise_bonds(self):
        """存量券行权窗口已过：重新推导到下一里程碑，而不是按过期行权日剔除。"""
        current = {
            "oracle_watermark": "2026-09-16 08:30:00",
            "bonds": [{
                "code": "115010.SH", "secode": "SEC3", "name": "23测试01",
                "effective_maturity_date": "2026-03-10", "term": -0.18,
                "term_source": "oracle_exercise_date",
            }],
        }
        row = (
            "115010", "001002", "SEC3", "23测试01", "测试公司",
            "621", "20230310", "20280310", "3+2", "回售",
            ("20260310",), None, 0, 0, "", None, 1, "1", "20",
            "COMP1", 8.5,
        )
        with (
            patch("juyuan_update.oracle_bonds._fetch_changed_secodes", return_value=set()),
            patch("juyuan_update.oracle_bonds._fetch_rows_by_secode", return_value={"SEC3": row}),
            patch("juyuan_update.oracle_bonds._fetch_latest_ratings", return_value={"SEC3": "AA"}),
            patch("juyuan_update.oracle_bonds._fetch_entity_types", return_value={}),
        ):
            bonds, counts = build_incremental_oracle_universe(object(), "20260916", current)
        self.assertEqual(counts.get("incremental_passed_exercise"), 1)
        self.assertEqual([bond["code"] for bond in bonds], ["115010.SH"])
        self.assertEqual(bonds[0]["term_source"], "maturity_date")
        self.assertGreater(bonds[0]["term"], 1.0)

    def test_incremental_removes_fully_matured_bond(self):
        """已到期兑付的券在重推导后被移除，不再滞留池内。"""
        current = {
            "oracle_watermark": "2026-09-16 08:30:00",
            "bonds": [{
                "code": "115010.SH", "secode": "SEC3", "name": "23测试01",
                "effective_maturity_date": "2026-03-10", "term": -0.18,
                "term_source": "oracle_exercise_date",
            }],
        }
        row = (
            "115010", "001002", "SEC3", "23测试01", "测试公司",
            "621", "20230310", "20260901", "", "",
            ("20260310",), None, 0, 0, "", None, 1, "1", "20",
            "COMP1", 8.5,
        )
        with (
            patch("juyuan_update.oracle_bonds._fetch_changed_secodes", return_value=set()),
            patch("juyuan_update.oracle_bonds._fetch_rows_by_secode", return_value={"SEC3": row}),
            patch("juyuan_update.oracle_bonds._fetch_latest_ratings", return_value={"SEC3": "AA"}),
            patch("juyuan_update.oracle_bonds._fetch_entity_types", return_value={}),
        ):
            bonds, counts = build_incremental_oracle_universe(object(), "20260916", current)
        self.assertEqual(bonds, [])
        self.assertEqual(counts.get("term_below_minimum"), 1)

    def test_incremental_rolls_near_exercise_bond_instead_of_dropping(self):
        """存量券行权日进入下限窗口：重判后滚到到期口径，不再被出口的期限下限剔除。"""
        current = {
            "oracle_watermark": "2026-11-27 08:30:00",
            "bonds": [{
                "code": "102480398.IB", "secode": "SEC4", "name": "24武汉城投MTN001",
                "effective_maturity_date": "2026-12-07", "term": 0.1973,
                "term_source": "oracle_exercise_date",
            }],
        }
        with (
            patch("juyuan_update.oracle_bonds._fetch_changed_secodes", return_value=set()),
            patch("juyuan_update.oracle_bonds._fetch_rows_by_secode", return_value={"SEC4": _wuhan_mtn_row()}),
            patch("juyuan_update.oracle_bonds._fetch_latest_ratings", return_value={"SEC4": "AAA"}),
            patch("juyuan_update.oracle_bonds._fetch_entity_types", return_value={}),
        ):
            bonds, counts = build_incremental_oracle_universe(object(), "20261127", current)
        self.assertEqual(counts.get("incremental_near_exercise"), 1)
        self.assertNotIn("term_below_minimum", counts)
        self.assertEqual([bond["code"] for bond in bonds], ["102480398.IB"])
        self.assertEqual(bonds[0]["term_source"], "maturity_date")
        self.assertEqual(bonds[0]["effective_maturity_date"], "2028-02-01")
        self.assertEqual(bonds[0]["pending_exercise_date"], "2026-12-07")
        self.assertGreater(bonds[0]["term"], 1.0)
        # 已滚到到期口径的次日不再触发临近重判（不重拉 Oracle）
        with (
            patch("juyuan_update.oracle_bonds._fetch_changed_secodes", return_value=set()),
            patch("juyuan_update.oracle_bonds._fetch_rows_by_secode", return_value={}) as idle_fetch,
            patch("juyuan_update.oracle_bonds._fetch_latest_ratings", return_value={}),
            patch("juyuan_update.oracle_bonds._fetch_entity_types", return_value={}),
        ):
            _, next_counts = build_incremental_oracle_universe(
                object(), "20261128", {**current, "bonds": bonds},
            )
        self.assertEqual(next_counts.get("incremental_near_exercise"), 0)
        self.assertEqual(idle_fetch.call_args.args[1], [])
        self.assertEqual(next_counts.get("selected"), 1)

    def test_incremental_rejudges_after_pending_exercise_passes(self):
        """提前滚到到期口径的券：被跨过的行权日过后重判，Oracle 已标记行权的移除。"""
        rolled = {
            "code": "102480398.IB", "secode": "SEC4", "name": "24武汉城投MTN001",
            "effective_maturity_date": "2028-02-01", "term": 1.15,
            "term_source": "maturity_date", "pending_exercise_date": "2026-12-07",
        }
        current = {"oracle_watermark": "2026-12-08 08:30:00", "bonds": [rolled]}
        for label, row, kept in (
            ("未行权", _wuhan_mtn_row(), True),
            ("已全额行权", _wuhan_mtn_row(is_valid=0), False),
        ):
            with (
                patch("juyuan_update.oracle_bonds._fetch_changed_secodes", return_value=set()),
                patch("juyuan_update.oracle_bonds._fetch_rows_by_secode", return_value={"SEC4": row}),
                patch("juyuan_update.oracle_bonds._fetch_latest_ratings", return_value={"SEC4": "AAA"}),
                patch("juyuan_update.oracle_bonds._fetch_entity_types", return_value={}),
            ):
                bonds, counts = build_incremental_oracle_universe(object(), "20261208", current)
            with self.subTest(label):
                self.assertEqual(counts.get("incremental_passed_exercise"), 1)
                self.assertEqual(len(bonds) == 1, kept)
                if kept:
                    self.assertEqual(bonds[0]["effective_maturity_date"], "2028-02-01")
                    self.assertEqual(bonds[0]["pending_exercise_date"], "")
                else:
                    self.assertEqual(counts.get("invalid"), 1)

    def test_incremental_drops_maturity_basis_bond_near_final_maturity(self):
        """到期口径且最终到期不足下限：真临近到期照旧剔除，且不必重拉 Oracle。"""
        current = {
            "oracle_watermark": "2026-11-27 08:30:00",
            "bonds": [{
                "code": "102480398.IB", "secode": "SEC4", "name": "24武汉城投MTN001",
                "effective_maturity_date": "2027-01-15", "term": 0.1342,
                "term_source": "maturity_date",
            }],
        }
        with (
            patch("juyuan_update.oracle_bonds._fetch_changed_secodes", return_value=set()),
            patch("juyuan_update.oracle_bonds._fetch_rows_by_secode", return_value={}) as fetch_rows,
            patch("juyuan_update.oracle_bonds._fetch_latest_ratings", return_value={}),
            patch("juyuan_update.oracle_bonds._fetch_entity_types", return_value={}),
        ):
            bonds, counts = build_incremental_oracle_universe(object(), "20261127", current)
        self.assertEqual(bonds, [])
        self.assertEqual(counts.get("term_below_minimum"), 1)
        # 重判集为空：不为此类券发起 Oracle 行查询
        self.assertEqual(fetch_rows.call_args.args[1], [])

    def test_pool_missing_balance_column_forces_full_refresh(self):
        """存量池整体缺 outstanding_amount 键（旧代码全量构建）：强制全量重建补列。"""
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            bond_json = root / "bond.json"
            bond_json.write_text(
                json.dumps({
                    "source_file": "oracle:TQ_BD_NEWESTBASICINFO",
                    "last_full_refresh": "2026-09-21",
                    "oracle_watermark": "2026-09-21 09:00:00",
                    "bonds": [
                        {"code": "A.IB", "secode": "SEC1", "effective_maturity_date": "2030-01-01"},
                        {"code": "B.IB", "secode": "SEC2", "effective_maturity_date": "2030-01-01"},
                    ],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            new_bonds = [
                {"code": "A.IB", "outstanding_amount": 10.0},
                {"code": "B.IB", "outstanding_amount": 20.0},
            ]
            with (
                patch.object(config, "BOND_STATIC_JSON", bond_json),
                patch.object(config, "ORACLE_BOND_CANDIDATE_JSON", root / "candidate.json"),
                patch.object(config, "ORACLE_BOND_RECONCILIATION_JSON", root / "report.json"),
                patch("juyuan_update.oracle_bonds.build_full_oracle_universe", return_value=(new_bonds, {"selected": 2})) as full_build,
                patch("juyuan_update.oracle_bonds.build_incremental_oracle_universe") as incremental_build,
            ):
                result = refresh_oracle_bond_universe(object(), "20260922")
            full_build.assert_called_once()
            incremental_build.assert_not_called()
            self.assertTrue(result["schema_stale_forced_full"])
            self.assertEqual(result["refresh_mode"], "full")
            self.assertTrue(result["applied"])
            saved = json.loads(bond_json.read_text(encoding="utf-8"))
            self.assertEqual([bond["outstanding_amount"] for bond in saved["bonds"]], [10.0, 20.0])

    def test_pool_with_balance_column_stays_incremental(self):
        """池内已有余额列（含合法 None）时不受缺列守卫影响，维持增量刷新。"""
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            bond_json = root / "bond.json"
            bond_json.write_text(
                json.dumps({
                    "source_file": "oracle:TQ_BD_NEWESTBASICINFO",
                    "last_full_refresh": "2026-09-21",
                    "oracle_watermark": "2026-09-21 09:00:00",
                    "bonds": [
                        {"code": "A.IB", "secode": "SEC1", "effective_maturity_date": "2030-01-01", "outstanding_amount": 10.0},
                        {"code": "B.IB", "secode": "SEC2", "effective_maturity_date": "2030-01-01", "outstanding_amount": None},
                    ],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            carried = [
                {"code": "A.IB", "outstanding_amount": 10.0, "term": 3.3},
                {"code": "B.IB", "outstanding_amount": None, "term": 3.3},
            ]
            with (
                patch.object(config, "BOND_STATIC_JSON", bond_json),
                patch.object(config, "ORACLE_BOND_CANDIDATE_JSON", root / "candidate.json"),
                patch.object(config, "ORACLE_BOND_RECONCILIATION_JSON", root / "report.json"),
                patch("juyuan_update.oracle_bonds.build_full_oracle_universe") as full_build,
                patch("juyuan_update.oracle_bonds.build_incremental_oracle_universe", return_value=(carried, {"selected": 2})),
            ):
                result = refresh_oracle_bond_universe(object(), "20260922")
            full_build.assert_not_called()
            self.assertFalse(result["schema_stale_forced_full"])
            self.assertEqual(result["refresh_mode"], "incremental")
            self.assertTrue(result["applied"])


class _FakeCursor:
    """按 SQL 关键字分发的仿游标：execute 记录参数，fetchall 返回 canned 结果。"""

    def __init__(self, results_by_keyword, executed=None):
        self._results_by_keyword = results_by_keyword
        self._executed = executed if executed is not None else []
        self._pending = []

    def execute(self, sql, binds=None):
        self._executed.append((sql, binds))
        for keyword, rows in self._results_by_keyword.items():
            if keyword in sql:
                self._pending = rows
                return
        self._pending = []

    def fetchall(self):
        return self._pending


class _FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


class ChangedSecodesTests(unittest.TestCase):
    """DATA_DOWNLOAD_TIME 全表为 NULL 时，新发债靠上市日窗口兜底进增量重判集。"""

    def test_recent_listings_join_changed_set_with_window_bind(self):
        executed = []
        cursor = _FakeCursor(
            {
                "DATA_DOWNLOAD_TIME": [("SEC_OLD",)],  # 下载时间检测（现网恒空，留兼容）
                "LISTDATE": [("SEC_NEW1",), ("SEC_NEW2",)],
            },
            executed,
        )
        changed = _fetch_changed_secodes(_FakeConn(cursor), "2026-10-26 08:30:00")
        self.assertEqual(changed, {"SEC_OLD", "SEC_NEW1", "SEC_NEW2"})
        # 上市日窗口 = 水位日 - NEW_LISTING_WINDOW_DAYS，LISTDATE 为 YYYYMMDD 字符串
        listing_calls = [(sql, binds) for sql, binds in executed if "LISTDATE" in sql]
        self.assertEqual(len(listing_calls), 1)
        from datetime import date as _date, timedelta as _timedelta
        expected = (_date(2026, 10, 26) - _timedelta(days=NEW_LISTING_WINDOW_DAYS)).strftime("%Y%m%d")
        self.assertEqual(listing_calls[0][1]["window_start"], expected)
        # 上市日查询只看 ISVALID=1 的主表
        self.assertIn("ISVALID = 1", listing_calls[0][0])
        self.assertIn("TQ_BD_NEWESTBASICINFO", listing_calls[0][0])

    def test_bad_watermark_keeps_download_time_results(self):
        cursor = _FakeCursor({"DATA_DOWNLOAD_TIME": [("SEC_OLD",)]})
        changed = _fetch_changed_secodes(_FakeConn(cursor), "not-a-date")
        self.assertEqual(changed, {"SEC_OLD"})
        self.assertNotIn("LISTDATE", "".join(sql for sql, _ in cursor._executed))

    @staticmethod
    def _master_row(secode, name="25测试01", symbol="184831"):
        return (
            symbol, "001002", secode, name, "测试公司",
            "621", "20250101", "20280101", "", "",
            (), None, 0, 0, "", None, 1, "1", "20",
            "COMP1", 8.5,
        )

    def test_incremental_dedups_multi_secode_new_bond(self):
        """同券多条 secode 主表行（跨市场/双挂）：新增时按代码去重只入池一次。"""
        current = {"oracle_watermark": "2026-10-26 08:30:00", "bonds": []}
        with (
            patch("juyuan_update.oracle_bonds._fetch_changed_secodes", return_value={"S1", "S2"}),
            patch("juyuan_update.oracle_bonds._fetch_rows_by_secode", return_value={
                "S1": self._master_row("S1"), "S2": self._master_row("S2"),
            }),
            patch("juyuan_update.oracle_bonds._fetch_latest_ratings", return_value={"S1": "AA", "S2": "AA"}),
            patch("juyuan_update.oracle_bonds._fetch_entity_types", return_value={}),
        ):
            bonds, counts = build_incremental_oracle_universe(object(), "20261026", current)
        self.assertEqual([bond["code"] for bond in bonds], ["184831.SH"])
        self.assertEqual(counts.get("upserted"), 2)
        self.assertEqual(counts.get("code_deduped"), 1)

    def test_incremental_prefers_existing_secode_for_duplicate_code(self):
        """池内已有同码券时，另一 secode 行的新数据不顶掉池内条目。"""
        current = {
            "oracle_watermark": "2026-10-26 08:30:00",
            "bonds": [{
                "code": "184831.SH", "secode": "S1", "name": "25测试01",
                "effective_maturity_date": "2028-01-01", "term": 1.2,
            }],
        }
        with (
            patch("juyuan_update.oracle_bonds._fetch_changed_secodes", return_value={"S2"}),
            patch("juyuan_update.oracle_bonds._fetch_rows_by_secode", return_value={
                "S2": self._master_row("S2", name="25测试01改"),
            }),
            patch("juyuan_update.oracle_bonds._fetch_latest_ratings", return_value={"S2": "AA"}),
            patch("juyuan_update.oracle_bonds._fetch_entity_types", return_value={}),
        ):
            bonds, counts = build_incremental_oracle_universe(object(), "20261026", current)
        self.assertEqual(len(bonds), 1)
        self.assertEqual(bonds[0]["secode"], "S1")
        self.assertEqual(bonds[0]["name"], "25测试01")


class PickerYieldsPoolCoverageTests(unittest.TestCase):
    """估值查询覆盖全量静态池：无内评券不在择券清单，但详查页同样需要中债估值。"""

    def test_yields_query_covers_full_pool_beyond_picker_filter(self):
        from juyuan_update import generators

        picker_bonds = [{"code": "102600001.IB", "issuer": "测试AAA公司"}]
        pool_bonds = [
            {"code": "102600001.IB", "issuer": "测试AAA公司"},
            {"code": "102281460.IB", "issuer": "珠海华发实业"},  # 无内评，被择券清单过滤
        ]
        captured = {}

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_fetch(conn, symbols, trade_date):
            captured["symbols"] = list(symbols)
            return {symbol: 1.5 for symbol in symbols}

        with (
            patch.object(generators, "get_bond_picker_bonds", return_value=picker_bonds),
            patch.object(generators, "load_bond_static", return_value={"bonds": pool_bonds}),
            patch.object(generators, "connect", return_value=_Conn()),
            patch.object(generators, "latest_cnbd_valuation_date", return_value="20261026"),
            patch.object(generators, "fetch_cnbd_yields_by_symbol", side_effect=fake_fetch),
            patch.object(generators, "fetch_bond_rating_facts", return_value=None),
            patch.object(generators, "fetch_issuer_rating_raw", return_value=None),
            patch.object(
                generators, "save_bond_picker_yields_cache",
                return_value={"yields": {}, "trade_date": "20261026"},
            ),
        ):
            generators.generate_bond_picker_yields()
        self.assertIn("102281460.IB", captured["symbols"])
        self.assertEqual(len(captured["symbols"]), 2)  # 池内去重，无重复入参


class SpreadMonitorRatingFilterTests(unittest.TestCase):
    """利差监控清单剔除隐含评级低于CCC的违约债；池本身与其他档位不受影响。"""

    @staticmethod
    def _pool_payload():
        return {
            "source_file": "oracle:test",
            "bonds": [
                {"code": "102600001.IB", "name": "26测试MTN001", "term": 3.0, "implied_rating": "AA(2)"},
                {"code": "155557.SH", "name": "H19当代1", "term": 0.36, "implied_rating": "CC"},
                {"code": "112810.SZ", "name": "18渤租05", "term": 2.0, "implied_rating": "C"},
                {"code": "112997.SZ", "name": "19启迪G2", "term": 1.0, "implied_rating": "CC"},
                {"code": "111111.SH", "name": "26测试弱资质", "term": 2.0, "implied_rating": "BB"},
                {"code": "222222.SH", "name": "26测试无评级", "term": 2.0, "implied_rating": ""},
            ],
        }

    def test_monitor_list_drops_sub_ccc_bonds(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            bond_json = Path(directory) / "bond.json"
            bond_json.write_text(json.dumps(self._pool_payload(), ensure_ascii=False), encoding="utf-8")
            with (
                patch.object(config, "BOND_STATIC_JSON", bond_json),
                patch("juyuan_update.unified_excel.apply_portal_metadata", lambda bonds: 0),
            ):
                bonds = get_spread_monitor_bonds()
            codes = {bond["code"] for bond in bonds}
            self.assertNotIn("155557.SH", codes)
            self.assertNotIn("112810.SZ", codes)
            self.assertNotIn("112997.SZ", codes)
            self.assertIn("102600001.IB", codes)
            self.assertIn("111111.SH", codes)  # BB 高于 CCC，保留
            self.assertIn("222222.SH", codes)  # 空评级不算低于 CCC，保留

    def test_rating_below_requires_known_rating(self):
        self.assertTrue(rating_below("CC", "CCC"))
        self.assertTrue(rating_below("C", "CCC"))
        self.assertFalse(rating_below("CCC", "CCC"))
        self.assertFalse(rating_below("BB", "CCC"))
        self.assertFalse(rating_below("", "CCC"))
        self.assertFalse(rating_below("#N/A", "CCC"))


class PickerUniverseTests(unittest.TestCase):
    """二级择券清单不再按内评/担保过滤：全量池展示，低内评/无内评/被担保券均保留。

    此前 25泰城G1（内评 BB+）等券即使有经纪商报价也不出现在择券工具中。
    """

    @staticmethod
    def _pool_payload():
        return {
            "source_file": "oracle:test",
            "bonds": [
                {"code": "102600001.IB", "name": "26测试MTN001", "term": 3.0, "internal_rating": "AAA"},
                {"code": "243448.SH", "name": "25泰城G1", "term": 3.76, "internal_rating": ""},
                {"code": "111112.SH", "name": "26测试低内评", "term": 2.0, "internal_rating": "BB+"},
                {"code": "222223.SH", "name": "26测试担保债", "term": 2.0, "internal_rating": "AA", "guarantor": "测试担保公司"},
            ],
        }

    def test_picker_list_keeps_unrated_guaranteed_and_low_rated_bonds(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            bond_json = Path(directory) / "bond.json"
            bond_json.write_text(json.dumps(self._pool_payload(), ensure_ascii=False), encoding="utf-8")
            with (
                patch.object(config, "BOND_STATIC_JSON", bond_json),
                patch("juyuan_update.unified_excel.apply_portal_metadata", lambda bonds: 0),
            ):
                bonds = get_bond_picker_bonds()
            codes = {bond["code"] for bond in bonds}
            self.assertEqual(codes, {"102600001.IB", "243448.SH", "111112.SH", "222223.SH"})


class FundIndexMysqlTests(unittest.TestCase):
    class _FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def execute(self, sql, args):
            pass

        def fetchall(self):
            return self._rows

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeConnection:
        def __init__(self, cursor):
            self._cursor = cursor

        def cursor(self):
            return self._cursor

        def close(self):
            pass

    _CREDS = patch.dict(
        "os.environ", {"FUND_INDEX_DB_USER": "u", "FUND_INDEX_DB_PASSWORD": "p"}
    )

    def test_refresh_writes_frozen_json(self):
        rows = [
            {"TRADE_DT": "20260730", "S_DQ_CLOSE": 123.45},
            {"TRADE_DT": "20260731", "S_DQ_CLOSE": 123.67},
            {"TRADE_DT": "20260801", "S_DQ_CLOSE": 0},        # 非正收盘价剔除
            {"TRADE_DT": "20260731", "S_DQ_CLOSE": 123.99},   # 同日重复取最后一条
        ]
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            fund_json = Path(directory) / "fund.json"
            connection = self._FakeConnection(self._FakeCursor(rows))
            with (
                patch.object(config, "STRATEGY_FUND_PRICES_FROZEN", fund_json),
                patch("pymysql.connect", return_value=connection),
                self._CREDS,
            ):
                result = refresh_fund_index()

            self.assertEqual(result["fund_prices"], 2)
            self.assertEqual(result["fund_start"], "2026-07-30")
            self.assertEqual(result["fund_end"], "2026-07-31")
            import json
            saved = json.loads(fund_json.read_text(encoding="utf-8"))
            self.assertEqual(saved[-1], {"date": "2026-07-31", "close": 123.99})

    def test_missing_credentials_raises_clear_error(self):
        import os

        saved = {k: os.environ.pop(k, None) for k in
                 ("FUND_INDEX_DB_USER", "FUND_INDEX_DB_PASSWORD")}
        try:
            with self.assertRaises(RuntimeError) as ctx:
                refresh_fund_index()
            self.assertIn("FUND_INDEX_DB_USER", str(ctx.exception))
        finally:
            for key, value in saved.items():
                if value is not None:
                    os.environ[key] = value

    def test_empty_result_keeps_previous_cache(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            fund_json = Path(directory) / "fund.json"
            fund_json.write_text('[{"date": "2026-07-30", "close": 1.0}]', encoding="utf-8")
            connection = self._FakeConnection(self._FakeCursor([]))
            with (
                patch.object(config, "STRATEGY_FUND_PRICES_FROZEN", fund_json),
                patch("pymysql.connect", return_value=connection),
                self._CREDS,
            ):
                with self.assertRaises(RuntimeError):
                    refresh_fund_index()
            # 查询为空时保留旧缓存
            self.assertIn("2026-07-30", fund_json.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
