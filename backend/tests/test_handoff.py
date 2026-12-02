"""中标交接 / 改派交接契约测试。

覆盖任务要求的交错次序与不变量：
- 甲确认接车响应中断后，甲、乙凭各自收到的交接编号查到同一笔原处理结果（幂等）；
- 同一运输需求任意时刻只有一个可真正下发的承运方；
- 调度按改派交接单核验承运方与接单资格，放行关联唯一运单，被接替方旧派车请求无效；
- 下发前后分别尝试改派；已发车运单不能被未完成改派重新归属；
- 承运商交还（临时拒单）→ 改派 → 接单 → 放行链路；
- 通用 /api/handoff 资源契约与 DispatchService 携带交接编号的联动。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path


class HandoffFlowTests(unittest.TestCase):
    """每个测试方法使用独立临时数据库与种子数据。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "handoff-test.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        from app.store import store, _txn_ctx
        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        from contextlib import closing
        from app.seed import SEED_ROWS
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        self.tmp.cleanup()

    # ── 场景夹具 ──

    def _fixture(self, name: str = "交接测试货物"):
        from app.services.shipment import ShipmentService
        from app.services.carrier import CarrierService
        from app.services.bid import BidService
        from app.services.rating import RatingService
        from app.services.match import MatchService

        ship_svc = ShipmentService()
        ship, missing = ship_svc.create_entry({
            "货物品名": name, "起运地": "南京", "目的地": "武汉",
            "要求到达日期": "2027-06-30",
        })
        self.assertEqual(missing, [])
        ship_svc.run_action(ship["id"], "发布需求")

        carrier_svc = CarrierService()
        carrier_svc.create_entry({"公司名称": "甲", "运力规模": "500", "信用评级": "A"})
        carrier_svc.create_entry({"公司名称": "乙", "运力规模": "300", "信用评级": "B"})

        rating_svc = RatingService()
        rating_svc.create_entry({"承运商": "甲", "准时率": "98.0", "完好率": "99.0", "服务评分": "99.0"})
        rating_svc.create_entry({"承运商": "乙", "准时率": "80.0", "完好率": "80.0", "服务评分": "75.0"})

        bid_svc = BidService()
        bid_a, _ = bid_svc.create_entry({
            "承运商": "甲", "投标运单": str(ship["id"]), "报价金额": 8000.0, "承诺时效": "3",
        })
        bid_svc.run_action(bid_a["id"], "提交报价")
        bid_b, _ = bid_svc.create_entry({
            "承运商": "乙", "投标运单": str(ship["id"]), "报价金额": 8600.0, "承诺时效": "5",
        })
        bid_svc.run_action(bid_b["id"], "提交报价")

        match = MatchService().run_matching(ship["id"])
        MatchService().run_action(match["id"], "确认匹配")
        self.assertEqual(match["推荐承运商"], "甲")
        return {"ship": ship, "sid": ship["id"], "bid_a": bid_a, "bid_b": bid_b, "match": match}

    def _handoff(self):
        from app.services.handoff import HandoffService
        return HandoffService()

    # ── 编号与幂等 ──

    def test_award_issues_unique_number_and_persists(self):
        f = self._fixture()
        h = self._handoff()
        entry, info = h.issue_award(shipment_id=f["sid"], match_id=f["match"]["id"])
        self.assertEqual(entry["交接类型"], "中标交接")
        self.assertTrue(str(entry["交接编号"]).startswith("HJ-"))
        self.assertEqual(entry["status"], "待接单")
        self.assertEqual(entry["承运商"], "甲")
        self.assertEqual(h.get_by_no(entry["交接编号"])["承运商"], "甲")
        self.assertFalse(info["replayed"])

    def test_accept_interrupted_response_replays_original(self):
        f = self._fixture()
        h = self._handoff()
        award, _ = h.issue_award(shipment_id=f["sid"], carrier="甲", bid_id=f["bid_a"]["id"])
        no_a = award["交接编号"]

        first, info1 = h.accept(handoff_no=no_a, request_id="REQ-A-1")
        receipt = first["接单回执编号"]
        self.assertEqual(first["status"], "已接单")
        self.assertFalse(info1["replayed"])
        self.assertTrue(receipt.startswith("ACC-"))

        # 同一接单请求重试（断线后客户端重发）
        retry, info2 = h.accept(handoff_no=no_a, request_id="REQ-A-1")
        self.assertTrue(info2["replayed"])
        self.assertEqual(retry["接单回执编号"], receipt)

        # 不带请求号的重复确认 / 凭编号查询
        again, info3 = h.accept(handoff_no=no_a)
        self.assertTrue(info3["replayed"])
        self.assertEqual(again["接单回执编号"], receipt)

        _entry, view = h.query_by_no(no_a)
        self.assertEqual(view["原处理结果"]["结果"], "接单成功")
        self.assertEqual(view["原处理结果"]["接单回执编号"], receipt)
        self.assertTrue(view["接单资格"])
        # 流水只有一次真实接单事件
        accept_events = [e for e in _entry["流转记录"] if e["动作"] == "确认接车"]
        self.assertEqual(len(accept_events), 1)

    def test_carrier_mismatch_rejected(self):
        f = self._fixture()
        h = self._handoff()
        award, _ = h.issue_award(shipment_id=f["sid"], carrier="甲", bid_id=f["bid_a"]["id"])
        from app.services.handoff import HandoffError
        with self.assertRaises(HandoffError) as cm:
            h.accept(handoff_no=award["交接编号"], carrier="乙")
        self.assertEqual(cm.exception.status_code, 403)

    # ── 核心交错叙事 ──

    def test_interleaved_confirm_and_reassign_single_effective_carrier(self):
        f = self._fixture()
        h = self._handoff()
        sid = f["sid"]

        # 甲收到中标编号并确认接车（服务端已处理，响应断线）
        award_a, _ = h.issue_award(shipment_id=sid, match_id=f["match"]["id"])
        no_a = award_a["交接编号"]
        acc_a, _ = h.accept(handoff_no=no_a, request_id="REQ-JIA")
        receipt_a = acc_a["接单回执编号"]

        # 采购员同时从乙的另一份有效报价发起改派
        re_b, re_info = h.reassign(
            shipment_id=sid, carrier="乙", bid_id=f["bid_b"]["id"],
            reason="甲确认接车断线，改派乙", request_id="REQ-REASSIGN-B",
        )
        no_b = re_b["交接编号"]
        self.assertEqual(re_b["交接类型"], "改派交接")
        self.assertEqual(re_b["原交接编号"], no_a)
        self.assertEqual(re_info["superseded"], [no_a])

        # 两份接单请求并存后的对账：甲单失效但原结果可查
        a_now = h.get_by_no(no_a)
        self.assertEqual(a_now["status"], "已失效")
        self.assertEqual(a_now["接替交接编号"], no_b)
        self.assertEqual(a_now["接单回执编号"], receipt_a)
        _ea, va = h.query_by_no(no_a)
        self.assertEqual(va["原处理结果"]["结果"], "接单成功")
        self.assertEqual(va["原处理结果"]["接单回执编号"], receipt_a)
        self.assertFalse(va["接单资格"])
        self.assertEqual(va["当前有效交接编号"], no_b)
        self.assertEqual(va["当前应接车承运商"], "乙")

        # 乙凭自己的编号查询并接单
        _eb, vb0 = h.query_by_no(no_b)
        self.assertEqual(vb0["当前状态"], "待接单")
        acc_b, _ = h.accept(handoff_no=no_b, request_id="REQ-YI")
        self.assertEqual(acc_b["status"], "已接单")
        _eb2, vb = h.query_by_no(no_b)
        self.assertEqual(vb["原处理结果"]["结果"], "接单成功")

        # 任意时刻只有一个已接单承运方
        accepted = [r for r in h._for_shipment(sid) if r["status"] == "已接单"]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["承运商"], "乙")

        # 甲的旧单不能放行
        from app.services.handoff import HandoffError
        with self.assertRaises(HandoffError) as cm:
            h.release(handoff_no=no_a)
        self.assertEqual(cm.exception.code, "not_ready")

        # 调度按改派交接单放行
        rel, info = h.release(handoff_no=no_b, vehicle="沪B-02")
        self.assertEqual(rel["status"], "已放行")
        self.assertEqual(rel["承运商"], "乙")
        self.assertTrue(rel["关联运单"])
        self.assertIn("唯一运单", info["message"])

        # 重复放行幂等
        rel2, info2 = h.release(handoff_no=no_b)
        self.assertTrue(info2["replayed"])
        self.assertEqual(rel2["关联运单"], rel["关联运单"])

        matrix = h.action_matrix(sid)
        self.assertEqual(matrix["当前应接车承运商"], "乙")
        self.assertFalse(matrix["可真正下发"])  # 已放行
        a_order = next(o for o in matrix["交接单"] if o["交接编号"] == no_a)
        a_release = next(a for a in a_order["可执行动作"] if a["action"] == "release")
        self.assertFalse(a_release["allowed"])

    def test_release_voids_replaced_party_old_dispatch_and_keeps_unique_waybill(self):
        f = self._fixture()
        h = self._handoff()
        from app.services.dispatch import DispatchService
        from app.store import store

        sid = f["sid"]
        award_a, _ = h.issue_award(shipment_id=sid, carrier="甲", bid_id=f["bid_a"]["id"])
        no_a = award_a["交接编号"]
        h.accept(handoff_no=no_a)
        re_b, _ = h.reassign(shipment_id=sid, carrier="乙", bid_id=f["bid_b"]["id"])
        no_b = re_b["交接编号"]
        h.accept(handoff_no=no_b)

        # 不一致现场：甲链路上已经产生过一份旧派车请求（调度单 + 自动运单）
        old_dispatch, missing = DispatchService().create_entry({
            "承运商": "甲", "分配运单": str(sid), "车辆编号": "沪A-OLD",
            "发车时间": "2027-07-01 08:00",
        })
        self.assertEqual(missing, [])
        DispatchService().run_action(old_dispatch["id"], "下发调度")

        rel, _ = h.release(handoff_no=no_b, vehicle="沪B-NEW")
        wb_no = rel["运单编号"]

        dispatches = [d for d in store.rows("dispatch") if str(d.get("分配运单")) == str(sid)]
        old_d = next(d for d in dispatches if d["id"] == old_dispatch["id"])
        new_d = next(d for d in dispatches if d.get("交接编号") == no_b)
        self.assertEqual(old_d["status"], "已撤回")
        self.assertIn("旧派车请求无效", old_d["失效原因"])
        self.assertEqual(new_d["status"], "已确认")
        self.assertEqual(new_d["承运商"], "乙")

        waybills = store.rows("waybill")
        old_wb = next(w for w in waybills if str(w.get("调度单号")) == str(old_dispatch["id"]))
        self.assertEqual(old_wb["status"], "已撤回")
        active = [
            w for w in waybills
            if str(w.get("调度单号")) in {str(d["id"]) for d in dispatches}
            and w.get("status") != "已撤回"
        ]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["登记编号"], wb_no)
        self.assertEqual(active[0].get("承运商"), "乙")

    def test_release_requires_accepted_and_existing_handoff(self):
        f = self._fixture()
        h = self._handoff()
        award, _ = h.issue_award(shipment_id=f["sid"], carrier="甲", bid_id=f["bid_a"]["id"])
        from app.services.handoff import HandoffError
        with self.assertRaises(HandoffError) as cm:
            h.release(handoff_no=award["交接编号"])
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(cm.exception.code, "not_ready")
        with self.assertRaises(HandoffError) as cm2:
            h.release(handoff_no="HJ-NOT-EXIST")
        self.assertEqual(cm2.exception.status_code, 404)

    # ── 下发前后改派闸门 ──

    def test_reassign_blocked_after_release_and_after_departure(self):
        f = self._fixture()
        h = self._handoff()
        from app.services.handoff import HandoffError
        from app.store import store

        sid = f["sid"]
        award_a, _ = h.issue_award(shipment_id=sid, carrier="甲", bid_id=f["bid_a"]["id"])
        no_a = award_a["交接编号"]
        h.accept(handoff_no=no_a)
        re_b, _ = h.reassign(shipment_id=sid, carrier="乙", bid_id=f["bid_b"]["id"])
        no_b = re_b["交接编号"]
        h.accept(handoff_no=no_b)
        rel, _ = h.release(handoff_no=no_b, vehicle="沪B-1")

        # 下发后、发车前
        with self.assertRaises(HandoffError) as cm:
            h.reassign(shipment_id=sid, carrier="甲", bid_id=f["bid_a"]["id"])
        self.assertEqual(cm.exception.code, "already_released")

        # 确认发车
        dep, _ = h.mark_departed(handoff_no=no_b)
        self.assertEqual(dep["发车状态"], "已发车")

        # 已发车后改派：硬保护
        with self.assertRaises(HandoffError) as cm2:
            h.reassign(shipment_id=sid, carrier="甲", bid_id=f["bid_a"]["id"],
                       reason="发车后仍改派")
        self.assertEqual(cm2.exception.status_code, 409)
        self.assertEqual(cm2.exception.code, "waybill_departed")

        # 运单仍归乙，且没有新增交接单
        wb = store.find("waybill", int(rel["关联运单"]))
        self.assertEqual(wb.get("承运商"), "乙")
        self.assertEqual(wb.get("发车状态"), "已发车")
        self.assertEqual([r["交接编号"] for r in h._for_shipment(sid)], [no_a, no_b])

        # 重复发车幂等
        _dep2, info = h.mark_departed(handoff_no=no_b)
        self.assertTrue(info["replayed"])

    # ── 交还路径 ──

    def test_return_then_reassign_flow(self):
        f = self._fixture()
        h = self._handoff()
        from app.services.handoff import HandoffError

        sid = f["sid"]
        award_a, _ = h.issue_award(shipment_id=sid, carrier="甲", bid_id=f["bid_a"]["id"])
        no_a = award_a["交接编号"]
        back, info = h.give_back(handoff_no=no_a, reason="甲临时车辆故障拒单")
        self.assertEqual(back["status"], "已交还")
        self.assertTrue(back["abnormal"])
        self.assertIn("交还", info["message"])

        with self.assertRaises(HandoffError) as cm:
            h.accept(handoff_no=no_a)
        self.assertEqual(cm.exception.code, "returned")

        re_b, re_info = h.reassign(shipment_id=sid, carrier="乙", bid_id=f["bid_b"]["id"],
                                   reason="原承运商临时拒单")
        no_b = re_b["交接编号"]
        self.assertEqual(re_info["superseded"], [])  # 原单已是终态交还
        h.accept(handoff_no=no_b)
        rel, _ = h.release(handoff_no=no_b, vehicle="粤D-8")
        self.assertEqual(rel["status"], "已放行")
        self.assertEqual(rel["运单编号"], f"WAYB-{int(rel['关联运单']):04d}")

    def test_reassign_requires_valid_other_bid_and_carrier(self):
        from app.services.handoff import HandoffError
        from app.services.shipment import ShipmentService
        from app.services.bid import BidService
        f = self._fixture()
        h = self._handoff()
        sid = f["sid"]
        h.issue_award(shipment_id=sid, carrier="甲", bid_id=f["bid_a"]["id"])
        # 不存在的承运商
        with self.assertRaises(HandoffError) as cm:
            h.reassign(shipment_id=sid, carrier="幽灵承运", bid_id=9999)
        self.assertEqual(cm.exception.status_code, 404)
        # 同一承运商不能改派给自己
        with self.assertRaises(HandoffError) as cm2:
            h.reassign(shipment_id=sid, carrier="甲", bid_id=f["bid_a"]["id"])
        self.assertEqual(cm2.exception.code, "same_carrier")
        # 报价不属于该需求（用另一票需求的有效报价充当改派依据）
        other_ship, _ = ShipmentService().create_entry({
            "货物品名": "别的货", "起运地": "北京", "目的地": "上海", "要求到达日期": "2027-07-01",
        })
        other_bid, _ = BidService().create_entry({
            "承运商": "乙", "投标运单": str(other_ship["id"]), "报价金额": 5000.0, "承诺时效": "3",
        })
        BidService().run_action(other_bid["id"], "提交报价")
        with self.assertRaises(HandoffError) as cm3:
            h.reassign(shipment_id=sid, carrier="乙", bid_id=other_bid["id"])
        self.assertEqual(cm3.exception.status_code, 422)
        self.assertEqual(cm3.exception.code, "bid_mismatch")

    def test_late_accept_after_supersede_without_receipt_does_not_revive(self):
        """交错反向次序：改派先于甲的确认落库；甲迟到的接单不能复活旧单。"""
        f = self._fixture()
        h = self._handoff()
        from app.services.handoff import HandoffError
        sid = f["sid"]
        award_a, _ = h.issue_award(shipment_id=sid, carrier="甲", bid_id=f["bid_a"]["id"])
        no_a = award_a["交接编号"]
        re_b, _ = h.reassign(shipment_id=sid, carrier="乙", bid_id=f["bid_b"]["id"])
        no_b = re_b["交接编号"]
        self.assertEqual(h.get_by_no(no_a)["status"], "已失效")

        with self.assertRaises(HandoffError) as cm:
            h.accept(handoff_no=no_a, request_id="LATE-A")
        self.assertEqual(cm.exception.code, "superseded")

        _ea, view = h.query_by_no(no_a)
        self.assertEqual(view["原处理结果"]["结果"], "未生效")
        self.assertEqual(view["当前应接车承运商"], "乙")

        h.accept(handoff_no=no_b)
        rel, _ = h.release(handoff_no=no_b)
        self.assertEqual(rel["status"], "已放行")

    # ── 通用资源契约与 Dispatch 联动 ──

    def test_generic_create_and_chinese_actions(self):
        f = self._fixture()
        h = self._handoff()
        entry, missing = h.create_entry({
            "交接类型": "中标交接", "运输需求": str(f["sid"]), "承运商": "甲",
        })
        self.assertEqual(missing, [])
        self.assertTrue(entry["交接编号"].startswith("HJ-"))
        self.assertEqual(entry["status"], "待接单")

        done, msg = h.run_action(entry["id"], "确认接车")
        self.assertIsNotNone(done)
        self.assertEqual(done["status"], "已接单")
        receipt = done["接单回执编号"]

        # 通用动作重复执行同样幂等返回原回执
        again, _ = h.run_action(entry["id"], "确认接车")
        self.assertEqual(again["接单回执编号"], receipt)

        bad, bad_msg = h.run_action(entry["id"], "不存在的动作")
        self.assertIsNone(bad)
        self.assertIn("不属于", bad_msg)

        # 交还动作
        back, _ = h.run_action(entry["id"], "临时拒单")
        self.assertEqual(back["status"], "已交还")

    def test_dispatch_service_handoff_gate_and_seal(self):
        f = self._fixture()
        h = self._handoff()
        from app.services.dispatch import DispatchService

        sid = f["sid"]
        award_a, _ = h.issue_award(shipment_id=sid, carrier="甲", bid_id=f["bid_a"]["id"])
        no_a = award_a["交接编号"]
        h.accept(handoff_no=no_a)

        dispatch_svc = DispatchService()
        d, missing = dispatch_svc.create_entry({
            "承运商": "甲", "分配运单": str(sid), "车辆编号": "沪A-GATE",
            "发车时间": "2027-07-02 08:00", "交接编号": no_a,
        })
        self.assertEqual(missing, [])
        done, msg = dispatch_svc.run_action(d["id"], "下发调度")
        self.assertIsNotNone(done, msg)
        self.assertEqual(done["status"], "已确认")

        ha = h.get_by_no(no_a)
        self.assertEqual(ha["status"], "已放行")
        self.assertEqual(ha["调度编号"], str(d["id"]))
        self.assertTrue(ha["关联运单"])
        self.assertEqual(ha["运单编号"], f"WAYB-{int(ha['关联运单']):04d}")

        # 未接单的交接单携带编号下发 → 前置核验拦截，调度单不被确认
        award_b, _ = h.issue_award(shipment_id=sid, carrier="乙", bid_id=f["bid_b"]["id"])
        no_b = award_b["交接编号"]
        d2, _ = dispatch_svc.create_entry({
            "承运商": "乙", "分配运单": str(sid), "车辆编号": "沪B-GATE",
            "发车时间": "2027-07-03 08:00", "交接编号": no_b,
        })
        blocked, err = dispatch_svc.run_action(d2["id"], "下发调度")
        self.assertIsNone(blocked)
        self.assertIn("尚未完成接单", err)
        self.assertEqual(dispatch_svc.get_entry(d2["id"])["status"], "草稿")

    def test_reassign_request_id_replays_after_chain_advanced(self):
        """同一改派请求号在放行之后重试，仍返回原改派单，不被下发闸门拦截、不新建单。"""
        f = self._fixture()
        h = self._handoff()
        sid = f["sid"]
        award_a, _ = h.issue_award(shipment_id=sid, carrier="甲", bid_id=f["bid_a"]["id"])
        h.accept(handoff_no=award_a["交接编号"])
        re_b, _ = h.reassign(
            shipment_id=sid, carrier="乙", bid_id=f["bid_b"]["id"], request_id="RA-ONCE",
        )
        no_b = re_b["交接编号"]
        h.accept(handoff_no=no_b)
        h.release(handoff_no=no_b)

        again, info = h.reassign(
            shipment_id=sid, carrier="乙", bid_id=f["bid_b"]["id"], request_id="RA-ONCE",
        )
        self.assertTrue(info["replayed"])
        self.assertEqual(again["交接编号"], no_b)
        self.assertEqual(len(h._for_shipment(sid)), 2)

    def test_router_functions_and_openapi_contract(self):
        from app.routers.handoff import (
            award as award_ep, accept as accept_ep, query_by_no as query_ep,
            reassign as reassign_ep, release as release_ep, action_matrix as matrix_ep,
        )
        f = self._fixture()
        sid = f["sid"]

        r = award_ep({"运输需求": sid, "承运商": "甲", "报价编号": f["bid_a"]["id"]})
        self.assertTrue(r["ok"])
        no_a = r["entry"]["交接编号"]

        r = accept_ep({"交接编号": no_a, "接单请求号": "EP-A"})
        self.assertEqual(r["entry"]["status"], "已接单")
        receipt = r["entry"]["接单回执编号"]
        r2 = accept_ep({"编号": no_a, "接单请求号": "EP-A"})
        self.assertTrue(r2["replayed"])
        self.assertEqual(r2["entry"]["接单回执编号"], receipt)

        q = query_ep(no_a)
        self.assertEqual(q["result"]["承运商"], "甲")
        self.assertEqual(q["result"]["原处理结果"]["接单回执编号"], receipt)

        rr = reassign_ep({"运输需求": sid, "承运商": "乙", "报价编号": f["bid_b"]["id"]})
        no_b = rr["entry"]["交接编号"]
        self.assertEqual(rr["superseded"], [no_a])

        ra = accept_ep({"交接编号": no_b})
        self.assertEqual(ra["entry"]["status"], "已接单")
        rel = release_ep({"交接编号": no_b, "车辆编号": "沪C-EP"})
        self.assertEqual(rel["entry"]["status"], "已放行")

        matrix = matrix_ep(str(sid))
        self.assertTrue(matrix["ok"])
        self.assertEqual(matrix["result"]["当前应接车承运商"], "乙")

        # OpenAPI 暴露语义路径
        from app.main import app
        schema = app.openapi()
        for path in [
            "/api/handoff/award", "/api/handoff/reassign", "/api/handoff/accept",
            "/api/handoff/by-no/{handoff_no}", "/api/handoff/release",
            "/api/handoff/shipment/{shipment_id}/matrix", "/api/handoff/query",
        ]:
            self.assertIn(path, schema["paths"], f"OpenAPI 缺少 {path}")


if __name__ == "__main__":
    unittest.main()
