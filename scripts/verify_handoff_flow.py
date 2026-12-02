#!/usr/bin/env python3
"""中标交接 / 改派交接 端到端核验脚本（任务验收演示）。

按需求规定的次序完整走一遍：
  实验一（下发前，甲确认 × 乙改派交错）：
    建需求/甲(中标)/乙(另一份有效报价) → 甲收编号 → 甲确认接车但响应断线
    → 甲凭编号/重试取回原结果 → 采购员据乙的有效报价改派（生成乙的改派交接单）
    → 乙接单 → 调度按改派交接单核验放行，关联唯一运单，甲的旧派车请求作废
    → 打印甲、乙两家实际可执行动作。
  实验二（下发后分别尝试改派）：
    放行后、发车前改派 → 被拒（已放行并关联唯一运单）；
    确认发车后再改派 → 被拒（已发车运单不得重新归属），运单仍归乙。
  实验三（原承运商临时拒单 / 交还路径）：
    甲交还 → 采购员改派乙 → 乙接单 → 放行成功。
  --http 时额外启动 uvicorn，用真实 HTTP 接口验证编号查询、幂等重试与 409 规则。

用法：
  backend/.venv/bin/python ../scripts/verify_handoff_flow.py
  backend/.venv/bin/python ../scripts/verify_handoff_flow.py --http
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

# 每个进程使用独立临时库，保证可重复执行。
_TMP = tempfile.mkdtemp(prefix="handoff-verify-")
os.environ.setdefault("WORKBENCH_DB", str(Path(_TMP) / "workbench.sqlite3"))
os.environ.setdefault("DISPATCH_DB", str(Path(_TMP) / "dispatch.sqlite3"))

PASS = 0
FAIL = 0
CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, label: str, detail: str = "") -> bool:
    global PASS, FAIL
    CHECKS.append((bool(cond), label))
    if cond:
        PASS += 1
        print(f"  ✅ {label}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  ❌ {label}" + (f" — {detail}" if detail else ""))
    return bool(cond)


def hr(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def seed_fresh_db() -> None:
    """重建与 unittest 相同的种子库（18 个示例模块）。"""
    from app.store import store
    from app.seed import SEED_ROWS
    with closing(store.connect()) as db, db:
        db.execute("DROP TABLE IF EXISTS modules")
        db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
        db.executemany(
            "INSERT OR IGNORE INTO modules VALUES (?,?)",
            [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
        )


def build_bidding_fixture(shipment_name: str = "核验运输需求"):
    """创建一票需求、甲/乙两家承运商与两份已确认报价，并让甲综合评分中标。"""
    from app.services.shipment import ShipmentService
    from app.services.carrier import CarrierService
    from app.services.bid import BidService
    from app.services.rating import RatingService
    from app.services.match import MatchService

    ship_svc = ShipmentService()
    ship, missing = ship_svc.create_entry({
        "货物品名": shipment_name, "起运地": "南京", "目的地": "武汉",
        "要求到达日期": "2027-06-30",
    })
    assert not missing, missing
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
    assert match["推荐承运商"] == "甲", f"期望甲中标，实际 {match['推荐承运商']}"
    return ship, bid_a, bid_b, match


def print_matrix(h, sid: int) -> None:
    matrix = h.action_matrix(sid)
    print(f"\n  【动作矩阵】需求 {sid} 当前有效交接：{matrix['当前有效交接编号']} "
          f"→ 承运方「{matrix['当前应接车承运商']}」（状态 {matrix['当前状态']}，可放行={matrix['可真正下发']}）")
    for order in matrix["交接单"]:
        print(f"    · {order['交接编号']} [{order['交接类型']}] 承运商={order['承运商']} "
              f"状态={order['状态']} 接单资格={order['接单资格']}")
        for act in order["可执行动作"]:
            mark = "可执行" if act["allowed"] else "禁止  "
            reason = f"（{act['reason']}）" if act.get("reason") else ("（幂等返回原结果）" if act.get("replay") else "")
            print(f"        - [{mark}] {act['role']}：{act['label']} {reason}")


def experiment_one() -> tuple[str, str, int]:
    hr("实验一：下发前 —— 甲确认接车（断线）× 采购员改派给乙 的交错次序")
    from app.services.handoff import HandoffService, HandoffError
    from app.services.dispatch import DispatchService
    from app.store import store

    ship, bid_a, bid_b, match = build_bidding_fixture("交错核验货物")
    sid = ship["id"]
    h = HandoffService()

    # 1) 甲收到中标交接单与编号
    award_a, info = h.issue_award(shipment_id=sid, match_id=match["id"])
    no_a = award_a["交接编号"]
    check(award_a["交接类型"] == "中标交接" and no_a, "甲收到中标交接单与唯一编号", no_a)

    # 2) 甲确认接车；服务端已落库，但客户端响应断线（脚本中以“调用后不取结果 + 重试/查询”模拟）
    acc_a, acc_info = h.accept(handoff_no=no_a, request_id="REQ-JIA-CONFIRM-001")
    receipt_a = acc_a["接单回执编号"]
    check(acc_a["status"] == "已接单" and receipt_a, "甲的确认接车在服务端处理成功",
          f"回执 {receipt_a}（响应在回程中断线）")

    # 3) 甲用同一接单请求重试 —— 必须返回原处理结果，不产生第二份接单
    retry_a, retry_info = h.accept(handoff_no=no_a, request_id="REQ-JIA-CONFIRM-001")
    check(retry_info["replayed"] is True and retry_a["接单回执编号"] == receipt_a,
          "甲断线后同请求重试 → 幂等返回原接单结果", receipt_a)

    # 4) 甲凭收到的编号查询原处理结果
    _entry_a, view_a = h.query_by_no(no_a)
    check(view_a["原处理结果"]["结果"] == "接单成功"
          and view_a["原处理结果"]["接单回执编号"] == receipt_a,
          "甲凭编号查到原处理结果（接单成功 + 原回执）")

    # 5) 采购员同时（交错次序：甲确认已落库后）从乙的另一份有效报价发起改派
    reassign_b, re_info = h.reassign(
        shipment_id=sid, carrier="乙", bid_id=bid_b["id"],
        reason="甲确认接车响应中断，采购员依据乙的有效报价改派",
        request_id="REQ-REASSIGN-B-001",
    )
    no_b = reassign_b["交接编号"]
    check(reassign_b["交接类型"] == "改派交接" and no_b != no_a, "采购员向乙发起改派，生成改派交接单", no_b)
    check(no_a in re_info["superseded"], "改派原子接替甲的中标交接单", f"失效单：{re_info['superseded']}")

    # 6) 同一票需求此刻存在两份接单请求的历史：甲单已失效但原接单结果保留
    entry_a_after = h.get_by_no(no_a)
    check(entry_a_after["status"] == "已失效"
          and entry_a_after.get("接替交接编号") == no_b
          and entry_a_after.get("接单回执编号") == receipt_a,
          "甲单当前资格失效，但首次接单事实（回执/时间/流水）保留可查")
    _ea, va2 = h.query_by_no(no_a)
    check(va2["接单资格"] is False and va2["当前应接车承运商"] == "乙"
          and va2["当前有效交接编号"] == no_b,
          "采购员视角：当前还应接车的是乙（唯一有效交接）")

    # 7) 乙凭改派单编号查询并确认接车
    _eb, view_b0 = h.query_by_no(no_b)
    check(view_b0["当前状态"] == "待接单" and view_b0["接单资格"] is False, "乙收到改派交接单，状态待接单")
    acc_b, acc_b_info = h.accept(handoff_no=no_b, request_id="REQ-YI-CONFIRM-001")
    receipt_b = acc_b["接单回执编号"]
    check(acc_b["status"] == "已接单" and receipt_b, "乙确认接车成功", receipt_b)
    # 乙重复确认同样幂等
    acc_b2, b2info = h.accept(handoff_no=no_b)
    check(b2info["replayed"] and acc_b2["接单回执编号"] == receipt_b, "乙重复确认 → 返回原结果")
    _eb2, view_b = h.query_by_no(no_b)
    check(view_b["原处理结果"]["结果"] == "接单成功", "乙凭自己的编号查到原处理结果")

    # 8) 不一致现场：甲那边已存在一份旧派车请求（调度单 + 自动运单）
    old_dispatch, _ = DispatchService().create_entry({
        "承运商": "甲", "分配运单": str(sid), "车辆编号": "沪A-OLD-01",
        "发车时间": "2027-07-01 08:00",
    })
    DispatchService().run_action(old_dispatch["id"], "下发调度")
    check(True, "构造甲的旧派车请求（原推荐链路口径）", f"调度单 id={old_dispatch['id']}")

    # 9) 调度根据改派交接单核验承运方与接单资格，放行成功并关联唯一运单
    release_b, rel_info = h.release(handoff_no=no_b, vehicle="沪B-NEW-02", operator="调度员·王")
    waybill_no_b = release_b["运单编号"]
    dispatch_no_b = release_b["调度单号"]
    check(release_b["status"] == "已放行" and waybill_no_b and dispatch_no_b,
          "调度按乙的改派交接单核验放行", f"{dispatch_no_b} → {waybill_no_b}")

    # 10) 幂等放行：重复放行不生成第二张运单
    rel_replay, rel_re_info = h.release(handoff_no=no_b)
    check(rel_re_info["replayed"] and rel_replay["运单编号"] == waybill_no_b,
          "重复放行幂等返回同一调度单/运单", waybill_no_b)

    # 11) 甲的旧派车请求无效：调度单撤回、其运单作废；需求下唯一有效运单归乙
    disp_rows = store.rows("dispatch")
    wb_rows = store.rows("waybill")
    dispatches_s = [d for d in disp_rows if str(d.get("分配运单")) == str(sid)]
    old_d = next(d for d in dispatches_s if d["id"] == old_dispatch["id"])
    new_d = next(d for d in dispatches_s if d.get("交接编号") == no_b)
    check(old_d["status"] == "已撤回" and "旧派车请求无效" in str(old_d.get("失效原因")),
          "被接替方甲的旧派车请求已作废", old_d.get("失效原因", "")[:48])
    check(new_d["status"] == "已确认" and new_d["承运商"] == "乙", "乙的调度单为唯一有效调度")
    active_wb = [
        w for w in wb_rows
        if str(w.get("调度单号")) in {str(d["id"]) for d in dispatches_s} and w.get("status") != "已撤回"
    ]
    check(len(active_wb) == 1 and active_wb[0].get("承运商") == "乙"
          and active_wb[0]["登记编号"] == waybill_no_b,
          "一票需求只关联唯一有效运单且归属乙", waybill_no_b)
    old_wb = next((w for w in wb_rows if str(w.get("调度单号")) == str(old_dispatch["id"])), None)
    check(old_wb is not None and old_wb["status"] == "已撤回", "甲旧派车请求生成的运单一并作废")

    # 12) 凭甲编号尝试放行 → 必须被拒
    try:
        h.release(handoff_no=no_a)
        check(False, "凭甲的旧交接单放行被拒绝")
    except HandoffError as exc:
        check(exc.status_code == 409 and exc.code == "not_ready",
              "凭甲的已失效交接单放行 → 409 拒绝", exc.message[:60])

    # 13) 动作矩阵
    print_matrix(h, sid)
    return no_a, no_b, sid


def experiment_two(no_a: str, no_b: str, sid: int) -> None:
    hr("实验二：下发前后分别尝试改派 —— 检查改派闸门与运单归属")
    from app.services.handoff import HandoffService, HandoffError
    from app.store import store
    h = HandoffService()

    # 2a) 下发（放行）之后、发车之前再改派：已放行并关联唯一运单 → 不生效
    try:
        h.reassign(shipment_id=sid, carrier="甲",
                   bid_id=next(b["id"] for b in store.rows("bid")
                               if b.get("承运商") == "甲" and str(b.get("投标运单")) == str(sid)
                               and b.get("status") == "已确认"),
                   reason="放行后采购员再次尝试改派回甲")
        check(False, "放行后（未发车）改派被拒绝")
    except HandoffError as exc:
        check(exc.status_code == 409 and exc.code == "already_released",
              "下发后、发车前尝试改派 → 409 already_released", exc.message[:70])
    orders_before = {o["交接编号"]: o["状态"] for o in h.action_matrix(sid)["交接单"]}
    check(orders_before[no_b] == "已放行" and no_a in orders_before, "改派尝试未新增/改写交接单")

    # 2b) 调度确认发车
    dep, dep_info = h.mark_departed(handoff_no=no_b)
    check(dep["发车状态"] == "已发车", "乙的运单确认发车", dep.get("实际发车时间", ""))
    wb = store.find("waybill", int(dep["关联运单"]))
    check(wb is not None and wb.get("发车状态") == "已发车", "运单模块同步标记已发车")

    # 2c) 已发车后再改派 → R5 硬保护
    try:
        h.reassign(shipment_id=sid, carrier="甲",
                   bid_id=next(b["id"] for b in store.rows("bid")
                               if b.get("承运商") == "甲" and str(b.get("投标运单")) == str(sid)
                               and b.get("status") == "已确认"),
                   reason="发车后仍尝试改派")
        check(False, "已发车后改派被拒绝")
    except HandoffError as exc:
        check(exc.status_code == 409 and exc.code == "waybill_departed",
              "已发车后尝试改派 → 409 waybill_departed（未完成改派不能重新归属）", exc.message[:70])

    # 2d) 运单仍归乙，且没有产生第三份交接单
    rel_entry = h.get_by_no(no_b)
    wb_after = store.find("waybill", int(rel_entry["关联运单"]))
    check(wb_after.get("承运商") == "乙" and wb_after.get("发车状态") == "已发车",
          "已发车运单始终归属乙，未被改派重新归属", wb_after["登记编号"])
    all_nos = [r["交接编号"] for r in h._for_shipment(sid)]
    check(all_nos == [no_a, no_b], f"改派失败没有生成新交接单（现有 {all_nos}）")

    # 2e) 两家在发车后的实际动作
    print_matrix(h, sid)
    qa, va = h.query_by_no(no_a)
    qb, vb = h.query_by_no(no_b)
    a_can_accept_replay = any(a["action"] == "accept" and a["allowed"] for a in va["可执行动作"])
    a_release = next(a for a in va["可执行动作"] if a["action"] == "release")
    b_depart = next(a for a in vb["可执行动作"] if a["action"] == "depart")
    check(a_can_accept_replay, "甲仍可用旧编号查询/幂等取回原接单结果（不能恢复资格）")
    check(a_release["allowed"] is False, "甲的旧派车放行动作被明确禁止", a_release.get("reason", ""))
    check(b_depart["allowed"] is False, "乙发车后确认发车动作幂等关闭")
    check(vb["接单资格"] is False and vb["当前状态"] == "已放行", "乙当前为已放行在途承运方")


def experiment_three() -> None:
    hr("实验三：原承运商临时拒单（交还）→ 采购员据另一份有效报价改派给乙")
    from app.services.handoff import HandoffService, HandoffError
    h = HandoffService()
    ship, bid_a, bid_b, _match = build_bidding_fixture("交还改派货物")
    sid = ship["id"]
    award_a, _ = h.issue_award(shipment_id=sid, carrier="甲", bid_id=bid_a["id"])
    no_a = award_a["交接编号"]
    back, info = h.give_back(handoff_no=no_a, reason="甲临时车辆故障，无法接车")
    check(back["status"] == "已交还" and back["abnormal"] is True, "甲临时拒单并交还交接单", info["message"][:50])
    # 已交还单不能再接单
    try:
        h.accept(handoff_no=no_a)
        check(False, "已交还的甲单不能再接单")
    except HandoffError as exc:
        check(exc.code == "returned", "甲对已交还单再次接单 → 409 returned")
    re_b, info_b = h.reassign(shipment_id=sid, carrier="乙", bid_id=bid_b["id"],
                               reason="原承运商临时拒单，改派乙")
    no_b = re_b["交接编号"]
    check(re_b["交接类型"] == "改派交接" and info_b["superseded"] == [],
          "交还路径下改派单正常建立（原单已是终态交还）", no_b)
    h.accept(handoff_no=no_b)
    rel, ri = h.release(handoff_no=no_b, vehicle="粤D-88")
    check(rel["status"] == "已放行" and rel.get("运单编号"), "交还→改派→接单→放行 全链路成功",
          f"{ri['dispatch_no']} → {ri['waybill_no']}")
    matrix = h.action_matrix(sid)
    check(matrix["当前应接车承运商"] == "乙" and matrix["可真正下发"] is False
          and matrix["当前状态"] == "已放行", "采购员看板唯一指向乙")
    print_matrix(h, sid)


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_call(base: str, method: str, path: str, payload: dict | None = None,
              expect_status: int | None = None):
    url = base + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = json.loads(exc.read().decode("utf-8"))
        if expect_status is not None:
            check(exc.code == expect_status, f"HTTP {method} {path} → {exc.code}（期望 {expect_status}）",
                  body.get("message", "")[:70])
        else:
            check(False, f"HTTP {method} {path} 意外失败", f"{exc.code} {body}")
        return exc.code, body


def run_http_experiment() -> None:
    hr("HTTP 实验：真实 uvicorn + /api/handoff 语义接口（含中文键与幂等重试）")
    port = free_port()
    env = dict(os.environ)
    env["WORKBENCH_DB"] = str(Path(_TMP) / "http-wb.sqlite3")
    env["DISPATCH_DB"] = str(Path(_TMP) / "http-disp.sqlite3")
    log = open(Path(_TMP) / "uvicorn.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(BACKEND_DIR), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        ready = False
        for _ in range(60):
            try:
                with urllib.request.urlopen(base + "/api/health", timeout=2) as r:
                    if r.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.5)
        check(ready, "uvicorn 服务启动并通过 /api/health")
        if not ready:
            print(Path(_TMP / "uvicorn.log").read_text(encoding="utf-8")[-2000:])
            return

        # 用通用资源接口准备需求/承运商/报价（与前端同一套契约）
        def post(path: str, values: dict):
            return http_call(base, "POST", path, {"values": values})

        st, r = post("/api/shipment", {"货物品名": "HTTP核验", "起运地": "上海", "目的地": "北京",
                                       "要求到达日期": "2027-08-01"})
        sid = r["entry"]["id"]
        http_call(base, "POST", f"/api/shipment/{sid}/actions", {"action": "发布需求"})
        post("/api/carrier", {"公司名称": "甲", "运力规模": "100", "信用评级": "A"})
        post("/api/carrier", {"公司名称": "乙", "运力规模": "100", "信用评级": "B"})
        post("/api/rating", {"承运商": "甲", "准时率": "95", "完好率": "96"})
        post("/api/rating", {"承运商": "乙", "准时率": "88", "完好率": "90"})
        _, ra = post("/api/bid", {"承运商": "甲", "投标运单": str(sid), "报价金额": 9000, "承诺时效": "3"})
        bid_a = ra["entry"]["id"]
        http_call(base, "POST", f"/api/bid/{bid_a}/actions", {"action": "提交报价"})
        _, rb = post("/api/bid", {"承运商": "乙", "投标运单": str(sid), "报价金额": 8800, "承诺时效": "4"})
        bid_b = rb["entry"]["id"]
        http_call(base, "POST", f"/api/bid/{bid_b}/actions", {"action": "提交报价"})

        st, aw = http_call(base, "POST", "/api/handoff/award",
                          {"运输需求": sid, "承运商": "甲", "报价编号": bid_a})
        no_a = aw["entry"]["交接编号"]
        check(st == 200 and no_a, "HTTP 发起中标交接", no_a)

        st, ac1 = http_call(base, "POST", f"/api/handoff/{no_a}/accept",
                            {"接单请求号": "HTTP-REQ-A-1"})
        receipt = ac1["entry"]["接单回执编号"]
        st, ac2 = http_call(base, "POST", "/api/handoff/accept",
                            {"编号": no_a, "接单请求号": "HTTP-REQ-A-1"}, expect_status=200)
        check(ac2.get("replayed") is True and ac2["entry"]["接单回执编号"] == receipt,
              "HTTP 断线重试（同请求号/中文编号键）返回原结果")

        st, q1 = http_call(base, "GET", f"/api/handoff/by-no/{no_a}")
        check(q1["result"]["原处理结果"]["接单回执编号"] == receipt, "HTTP 甲按编号查询原处理结果")
        with urllib.request.urlopen(
            f"{base}/api/handoff/query?{urllib.parse.urlencode({'编号': no_a})}", timeout=10
        ) as r:
            qq = json.loads(r.read().decode())
        check(qq["result"]["交接编号"] == no_a, "HTTP /api/handoff/query?编号= 同样可查")

        st, re_ = http_call(base, "POST", "/api/handoff/reassign",
                            {"运输需求": sid, "承运商": "乙", "报价编号": bid_b,
                             "改派原因": "HTTP 交错改派"})
        no_b = re_["entry"]["交接编号"]
        check(re_.get("superseded") == [no_a], "HTTP 改派接替甲单", str(re_.get("superseded")))

        st, qb = http_call(base, "GET", f"/api/handoff/by-no/{no_b}")
        check(qb["result"]["承运商"] == "乙" and qb["result"]["当前状态"] == "待接单", "HTTP 乙编号可查改派单")
        http_call(base, "POST", f"/api/handoff/{no_b}/accept", {"承运商": "乙"})
        st, rel = http_call(base, "POST", "/api/handoff/release",
                            {"交接编号": no_b, "车辆编号": "京B-HTTP-1"})
        wb_no = rel["entry"]["运单编号"]
        check(rel["entry"]["status"] == "已放行" and wb_no, "HTTP 调度放行关联唯一运单", wb_no)

        st, mat = http_call(base, "GET", f"/api/handoff/shipment/{sid}/matrix")
        check(mat["result"]["当前应接车承运商"] == "乙", "HTTP 动作矩阵指向乙")

        http_call(base, "POST", f"/api/handoff/{no_b}/depart", {})
        st, blocked = http_call(base, "POST", "/api/handoff/reassign",
                                {"运输需求": sid, "承运商": "甲", "报价编号": bid_a},
                                expect_status=409)
        check(blocked.get("code") == "waybill_departed", "HTTP 发车后改派返回 409 waybill_departed")

        # 通用资源接口也能看到 handoff 模块与中文动作
        st, lst = http_call(base, "GET", f"/api/handoff?size=50")
        check(st == 200 and lst["total"] >= 2, "GET /api/handoff 通用资源列表可用", f"total={lst.get('total')}")
        hid_b = rel["entry"]["id"]
        st, act = http_call(base, "POST", f"/api/handoff/{hid_b}/actions", {"action": "确认发车"})
        check(act["ok"] is True and act["entry"]["发车状态"] == "已发车",
              "通用 actions 端点中文动作「确认发车」路由到交接服务")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def main() -> int:
    seed_fresh_db()
    no_a, no_b, sid = experiment_one()
    experiment_two(no_a, no_b, sid)
    experiment_three()
    if "--http" in sys.argv:
        run_http_experiment()

    hr("核验汇总")
    print(f"  通过 {PASS} 项，失败 {FAIL} 项；临时库目录：{_TMP}")
    if FAIL:
        print("  ❌ 存在未通过的核验项")
        return 1
    print("  ✅ 全部核验通过：交接单完整反映 接单 / 交还 / 改派 流转，"
          "一票需求任意时刻只有一个可下发承运方，已发车运单未被未完成改派重新归属。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
