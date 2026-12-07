import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

_TMP = tempfile.TemporaryDirectory()
os.environ["PRICE_DEMO_DB"] = os.path.join(_TMP.name, "test.db")
os.environ["PRICE_DEMO_SEED"] = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "seed", "seed.json")
)
os.environ["FLASK_SECRET"] = "test-secret"

import app as app_module  # noqa: E402

SEED_HEAD_TXN = "T-20251118-001"
SEED_NEXT_TXN = "T-20251119-001"
SEED_CHAIN_TXN = "T-20251119-004"
SEED_MID_TXN = "T-20251119-005"
SEED_TAIL_TXN = "T-20251120-001"


def applied_seqs(payload):
    return [r["seq"] for t in payload["applied"] for r in t["rows"]]


class Base(unittest.TestCase):
    def setUp(self):
        app_module.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app_module.app.test_client()
        self.client.post("/reset", follow_redirects=True)

    def db_rows(self):
        with app_module.closing(app_module.connect()) as conn:
            products = [tuple(r) for r in conn.execute(
                "SELECT sku, price_cents, version FROM branch_products ORDER BY sku"
            )]
            queue = [tuple(r) for r in conn.execute(
                "SELECT seq, txn_id, sku, old_price, new_price, expected_ver, new_ver "
                "FROM main_queue ORDER BY seq"
            )]
            state = tuple(conn.execute(
                "SELECT cursor_seq, revision FROM sync_state WHERE id = 1"
            ).fetchone())
        return products, queue, state

    def products(self):
        return {p[0]: (p[1], p[2]) for p in self.db_rows()[0]}

    def last_trial(self):
        with app_module.closing(app_module.connect()) as conn:
            row = conn.execute(
                "SELECT * FROM trials ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        return row

    def trial_payload(self):
        return app_module.json.loads(self.last_trial()["payload"])

    def trial(self):
        resp = self.client.post("/trial", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        row = self.last_trial()
        self.assertIsNotNone(row, "试跑未创建")
        return row

    def edit(self, sku, price=None, version=None):
        data = {"sku": sku}
        if price is not None:
            data["price"] = str(price)
        if version is not None:
            data["version"] = str(version)
        resp = self.client.post("/branch/edit", data=data, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        return resp

    def confirm(self, trial_id):
        return self.client.post(
            "/confirm", data={"trial_id": trial_id}, follow_redirects=True
        )


class TestWholeTransactionSkip(Base):
    def test_trial_is_read_only_and_skips_entire_head_transaction(self):
        before = self.db_rows()
        trial = self.trial()
        self.assertEqual(before, self.db_rows(), "试跑不得写入任何业务数据")
        payload = self.trial_payload()
        self.assertIsNone(payload["conflict"])
        self.assertTrue(payload["queue_tail_reached"])
        self.assertEqual(payload["skipped"]["txn_id"], SEED_HEAD_TXN)
        self.assertEqual([r["seq"] for r in payload["skipped"]["rows"]], [1, 2, 3],
                         "队首多行事务必须整笔列出并跳过")
        # 只跳过，不在 applied 中出现，也不改副本
        self.assertEqual(applied_seqs(payload), [4, 5, 6, 7, 8, 9])
        self.assertEqual([t["txn_id"] for t in payload["applied"]],
                         [SEED_NEXT_TXN, SEED_CHAIN_TXN, SEED_MID_TXN, SEED_TAIL_TXN])

    def test_confirm_skips_all_head_rows_and_keeps_them_untouched(self):
        trial = self.trial()
        resp = self.confirm(trial["id"])
        self.assertEqual(resp.status_code, 200)
        prod = self.products()
        # 队首事务的 A-1001、A-1002 都保持副本原值，不被跳过动作改动
        self.assertEqual(prod["A-1001"], (1299, 4))
        self.assertEqual(prod["A-1002"], (899, 2))
        # 后续事务整笔落库；A-1003 在本笔内连续两次改价后又被下一笔改
        self.assertEqual(prod["A-1003"], (1590, 5))
        self.assertEqual(prod["A-1004"], (550, 6))
        self.assertEqual(prod["A-1005"], (420, 3))
        self.assertEqual(self.db_rows()[2][0], 9, "游标落在最后一笔的末行")
        self.assertEqual(self.last_trial()["accepted"], 1)

    def test_trailing_mismatches_cover_all_skipped_head_products(self):
        self.trial()
        payload = self.trial_payload()
        mismatched_skus = {m["sku"] for m in payload["trailing_mismatches"]}
        self.assertEqual(mismatched_skus, {"A-1001", "A-1002"},
                         "被跳过那笔里仍有价差/版本差的商品都要列出")
        a1 = next(m for m in payload["trailing_mismatches"] if m["sku"] == "A-1001")
        a2 = next(m for m in payload["trailing_mismatches"] if m["sku"] == "A-1002")
        self.assertEqual({i["field"] for i in a1["issues"]}, {"price"})
        self.assertEqual({i["field"] for i in a2["issues"]}, {"price", "version"})


class TestIntraTransactionChain(Base):
    def test_same_sku_twice_in_one_transaction_uses_prior_row_value(self):
        self.trial()
        payload = self.trial_payload()
        chain = next(t for t in payload["applied"] if t["txn_id"] == SEED_CHAIN_TXN)
        self.assertEqual([(r["seq"], r["old_price"], r["new_price"],
                           r["old_version"], r["new_version"]) for r in chain["rows"]],
                         [(5, 1890, 1790, 2, 3), (6, 1790, 1690, 3, 4)])
        self.assertFalse(chain["rows"][0]["within_txn_prior"])
        self.assertTrue(chain["rows"][1]["within_txn_prior"])
        self.assertEqual(chain["rows"][1]["prior_seq"], 5)

    def test_chain_applies_to_copy_in_commit(self):
        trial = self.trial()
        self.confirm(trial["id"])
        self.assertEqual(self.products()["A-1003"], (1590, 5))


class TestMidTransactionConflict(Base):
    def test_conflict_in_second_row_discards_first_row_of_same_transaction(self):
        self.edit("A-1004", price="5.50")  # 冲突点：T-MID 第二行，原价应为 5.90
        self.trial()
        payload = self.trial_payload()
        # 冲突前整笔通过的事务保留
        self.assertEqual([t["txn_id"] for t in payload["applied"]],
                         [SEED_NEXT_TXN, SEED_CHAIN_TXN])
        self.assertEqual(applied_seqs(payload), [4, 5, 6])
        c = payload["conflict"]
        self.assertEqual((c["seq"], c["txn_id"], c["sku"]), (8, SEED_MID_TXN, "A-1004"))
        self.assertEqual((c["txn_seq"], c["txn_last_seq"]), (7, 8))
        self.assertEqual(c["row_in_txn"], 2)
        # 同一笔里冲突前的 A-1005 推演被整笔丢弃
        self.assertEqual([r["seq"] for r in c["discarded_rows"]], [7])
        self.assertEqual(sorted(r["seq"] for t in payload["applied"] for r in t["rows"]),
                         [4, 5, 6])
        self.assertFalse(payload["queue_tail_reached"])
        self.assertEqual(payload["trailing_mismatches"], [])
        self.assertTrue(c["expected_text"])
        self.assertTrue(c["actual_text"])

    def test_conflict_trial_is_read_only(self):
        self.edit("A-1004", price="5.50")
        before = self.db_rows()
        self.trial()
        self.assertEqual(before, self.db_rows(), "含中途冲突的试跑同样不得写库")

    def test_conflict_reports_expected_and_actual_for_price_and_version(self):
        self.edit("A-1004", price="5.50", version="7")
        self.trial()
        payload = self.trial_payload()
        c = payload["conflict"]
        fields = {m["field"] for m in c["mismatches"]}
        self.assertEqual(fields, {"price", "version"})
        self.assertEqual(c["expected_version"], 5)
        self.assertEqual(c["actual_version"], 7)
        self.assertEqual(c["expected_text"], "¥5.90")

    def test_confirm_rejected_for_unfinished_trial_and_writes_nothing(self):
        self.edit("A-1004", price="5.50")
        trial = self.trial()
        before = self.db_rows()
        resp = self.confirm(trial["id"])
        self.assertEqual(before, self.db_rows(), "含冲突的试跑不得提交任何数据")
        self.assertIn("未走到队尾", resp.get_data(as_text=True))
        self.assertEqual(self.last_trial()["accepted"], 2)


class TestLegacySingleRowVolumes(Base):
    """旧数据卷：每行一笔事务（无多行分组），从已保存的游标续跑。"""

    LEGACY_QUEUE = [
        # (sku, old_price, new_price, expected_ver, new_ver)，每行一个独立 txn_id
        ("A-1002", 899, 849, 2, 3),
        ("A-1005", 450, 420, 2, 3),
        ("A-1004", 590, 550, 5, 6),
        ("A-1003", 1990, 1890, 1, 2),
        ("A-1003", 1890, 1790, 2, 3),
    ]

    def _load_legacy(self, cursor):
        self.client.post("/reset", follow_redirects=True)
        with app_module.closing(app_module.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM main_queue")
            conn.execute("DELETE FROM trials")
            for i, (sku, old_p, new_p, old_v, new_v) in enumerate(
                    self.LEGACY_QUEUE, start=1):
                conn.execute(
                    "INSERT INTO main_queue (seq, txn_id, txn_label, sku, old_price, new_price, "
                    "expected_ver, new_ver, submitted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (i, f"LEGACY-{i}", f"旧事务 {i}", sku, old_p, new_p, old_v, new_v,
                     app_module.now_iso()),
                )
            conn.execute(
                "UPDATE sync_state SET cursor_seq = ?, revision = revision + 1, updated_at = ? "
                "WHERE id = 1",
                (cursor, app_module.now_iso()),
            )
            conn.execute("COMMIT")

    def test_legacy_cursor_resumes_with_single_row_transactions(self):
        self._load_legacy(cursor=1)  # 旧卷已处理第 1 行，从第 2 行续跑
        self.trial()
        payload = self.trial_payload()
        self.assertIsNone(payload["conflict"])
        # 第 2 行成为新队首（单行事务），整笔跳过
        self.assertEqual(payload["skipped"]["txn_id"], "LEGACY-2")
        self.assertEqual(payload["skipped"]["row_count"], 1)
        self.assertEqual(applied_seqs(payload), [3, 4, 5])
        self.assertTrue(payload["queue_tail_reached"])
        trial = self.last_trial()
        self.confirm(trial["id"])
        self.assertEqual(self.db_rows()[2][0], 5, "续跑后游标落在末行")

    def test_legacy_trial_row_is_ignored_and_superseded(self):
        with app_module.closing(app_module.connect()) as conn:
            conn.execute(
                "INSERT INTO trials (id, created_at, expires_at, fingerprint, payload, accepted) "
                "VALUES ('legacy', ?, ?, 'x', ?, 0)",
                ("2025-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00",
                 app_module.json.dumps({"trial_version": 1, "skipped": {"seq": 1},
                                        "applied": []})),
            )
        self.assertIsNone(self.client.get("/api/state").json["trial"])
        self.trial()
        with app_module.closing(app_module.connect()) as conn:
            accepted = conn.execute(
                "SELECT accepted FROM trials WHERE id = 'legacy'"
            ).fetchone()["accepted"]
        self.assertEqual(accepted, 2, "旧版试跑应被新试跑取代")

    def test_legacy_confirm_applies_single_row_transactions(self):
        self._load_legacy(cursor=0)
        trial = self.trial()
        self.confirm(trial["id"])
        self.assertEqual(self.products()["A-1003"], (1790, 3))
        self.assertEqual(self.db_rows()[2][0], 5)


class TestValidationAndInvalidation(Base):
    def test_branch_edit_after_trial_rejects_confirm(self):
        trial = self.trial()
        self.edit("A-1004", price="5.80")
        before = self.db_rows()
        resp = self.confirm(trial["id"])
        self.assertEqual(before, self.db_rows(), "失效试跑不得写入")
        self.assertIn("副本或队列有变动", resp.get_data(as_text=True))
        self.assertEqual(self.last_trial()["accepted"], 2)

    def test_intra_txn_chain_is_revalidated_at_commit(self):
        trial = self.trial()
        # 改 A-1003 版本会让 T-NEXT（第一笔）就冲突，确认必须被拒
        self.edit("A-1003", version="2")
        before = self.db_rows()
        self.confirm(trial["id"])
        self.assertEqual(before, self.db_rows())
        self.assertEqual(self.last_trial()["accepted"], 2)

    def test_queue_append_after_trial_rejects_confirm(self):
        trial = self.trial()
        self.client.post("/queue/append", data={"sku": "A-1003"}, follow_redirects=True)
        before = self.db_rows()
        resp = self.confirm(trial["id"])
        self.assertEqual(before, self.db_rows())
        self.assertIn("拒绝确认", resp.get_data(as_text=True))

    def test_new_trial_supersedes_previous(self):
        first = self.trial()
        second = self.trial()
        resp = self.confirm(first["id"])
        self.assertIn("找不到待确认的试跑", resp.get_data(as_text=True))
        self.assertEqual(self.db_rows()[2][0], 0)
        self.assertEqual(self.confirm(second["id"]).status_code, 200)
        self.assertEqual(self.db_rows()[2][0], 9)

    def test_retrial_after_edit_becomes_confirmable(self):
        self.edit("A-1004", price="5.50")
        self.trial()
        self.edit("A-1004", price="5.90")
        trial = self.trial()
        payload = app_module.json.loads(trial["payload"])
        self.assertIsNone(payload["conflict"])
        self.confirm(trial["id"])
        self.assertEqual(self.db_rows()[2][0], 9)

    def test_ui_marks_trial_stale(self):
        self.trial()
        self.edit("A-1004", price="5.80")
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("试跑已失效", page)
        self.assertIn("当前试跑已失效，请重新试跑", page)

    def test_confirm_twice_is_rejected(self):
        trial = self.trial()
        self.confirm(trial["id"])
        before = self.db_rows()
        resp = self.confirm(trial["id"])
        self.assertEqual(before, self.db_rows(), "重复确认不得再次写入")
        self.assertIn("找不到待确认的试跑", resp.get_data(as_text=True))


class TestUiAndApi(Base):
    def test_pages_render_with_multi_row_head(self):
        page = self.client.get("/").get_data(as_text=True)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertIn("整笔跳过", page)
        self.assertIn("T-20251118-001", page)

    def test_trial_page_shows_transaction_structure(self):
        self.trial()
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("整笔跳过队首事务", page)
        self.assertIn("整笔通过", page)
        self.assertIn("承接本笔", page)

    def test_api_state_shape(self):
        data = self.client.get("/api/state").json
        self.assertEqual(data["state"]["cursor_seq"], 0)
        self.assertEqual([q["seq"] for q in data["pending"]], list(range(1, 10)))
        self.assertIsNone(data["trial"])

    def test_bad_edit_is_rejected(self):
        resp = self.edit("A-1001", price="abc")
        self.assertIn("价格必须是数字", resp.get_data(as_text=True))

    def test_unknown_sku_edit_is_rejected(self):
        resp = self.client.post(
            "/branch/edit", data={"sku": "NOPE", "price": "1.00"}, follow_redirects=True
        )
        self.assertIn("副本中没有商品", resp.get_data(as_text=True))

    def test_empty_queue_trial_redirects_with_error(self):
        with app_module.closing(app_module.connect()) as conn:
            conn.execute("UPDATE sync_state SET cursor_seq = 9 WHERE id = 1")
        resp = self.client.post("/trial", follow_redirects=True)
        self.assertIn("队列已空", resp.get_data(as_text=True))

    def test_healthz(self):
        self.assertEqual(self.client.get("/healthz").json, {"ok": True})


class TestGrouping(unittest.TestCase):
    def test_consecutive_same_txn_grouped_and_non_consecutive_kept_apart(self):
        rows = [
            {"seq": 1, "txn_id": "X", "txn_label": "X", "sku": "a"},
            {"seq": 2, "txn_id": "X", "txn_label": "X", "sku": "b"},
            {"seq": 3, "txn_id": "Y", "txn_label": "Y", "sku": "c"},
            {"seq": 4, "txn_id": "X", "txn_label": "X", "sku": "d"},
        ]
        groups = app_module.group_transactions(rows)
        self.assertEqual([(g["txn_id"], g["seq"], g["last_seq"], len(g["rows"]))
                          for g in groups],
                         [("X", 1, 2, 2), ("Y", 3, 3, 1), ("X", 4, 4, 1)])


if __name__ == "__main__":
    unittest.main()
