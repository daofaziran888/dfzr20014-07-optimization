"""中标交接 / 改派交接领域服务。

一张运输需求（shipment）在任意时刻只允许一个“可真正下发”的承运方。
交接单（handoff）是推荐承运商与调度之间的交接凭证，完整记录三类实际流转：

- 接单：承运商凭收到的「交接编号」确认接车；确认响应断线时，重复请求或
  按编号查询都返回同一笔原处理结果（幂等，不产生第二份接单）。
- 交还：承运商临时拒单 / 交还交接单，该单不再具备接单资格。
- 改派：采购员依据另一份有效报价发起改派，生成新的「改派交接单」并原子
  接替旧交接单；旧单上已落库的接单结果作为历史事实保留，但当前资格失效。

调度放行只认当前「已接单」的交接单：核验承运方与接单资格后生成唯一调度单
与唯一运单，并把同一需求下被接替一方的旧派车请求（及由其生成的运单）作废。
已发车运单受保护：放行之后（尤其确认发车之后）的改派不能重新归属该运单。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class HandoffError(Exception):
    """交接业务规则冲突；HTTP 层映射为对应 4xx 响应。"""

    def __init__(self, message: str, status_code: int = 409, code: str = "handoff_conflict"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


# 交接单状态机
WAIT = "待接单"          # 已送达承运商，等待确认接车
ACCEPTED = "已接单"      # 承运商已确认接车，持有当前接单资格
RETURNED = "已交还"      # 承运商临时拒单 / 交还
SUPERSEDED = "已失效"    # 被更新的改派交接单接替，旧派车资格作废
RELEASED = "已放行"      # 调度已凭本单核验放行并关联唯一运单

HANDOFF_TYPES = ("中标交接", "改派交接")
DEPARTED = "已发车"
NOT_DEPARTED = "未发车"


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class HandoffService(BaseModuleService):
    MODULE = "handoff"
    ENTITY = "交接单"
    OPERATION_TERM = "确认接车"
    LIST_FIELDS = [
        "交接编号", "交接类型", "运输需求", "需求编号", "承运商",
        "报价编号", "报价金额", "原交接编号", "改派原因",
        "接单回执编号", "接单时间", "交还原因", "交还时间",
        "车辆编号", "调度单号", "调度编号", "关联运单", "运单编号",
        "放行时间", "发车状态", "实际发车时间",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["交接类型", "运输需求", "承运商"]
    STATUS_ORDER = [WAIT, ACCEPTED, RETURNED, SUPERSEDED, RELEASED]
    ACTION_RULES = {
        "确认接车": ACCEPTED,
        "接单": ACCEPTED,
        "承运商确认接车": ACCEPTED,
        "确认接车请求": ACCEPTED,
        "交还交接": RETURNED,
        "交还": RETURNED,
        "承运商交还": RETURNED,
        "临时拒单": RETURNED,
        "调度放行": RELEASED,
        "放行": RELEASED,
    }
    NEGATIVE_ACTIONS = ["交还交接", "交还", "承运商交还", "临时拒单"]

    # ── 基础工具 ──

    @staticmethod
    def _now() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _number(hid: int) -> str:
        return f"HJ-{datetime.now():%Y%m%d}-{hid:04d}"

    @staticmethod
    def _event(entry: dict[str, Any], action: str, actor: str, result: str, detail: str = "") -> None:
        ledger = entry.setdefault("流转记录", [])
        ledger.append({
            "时间": HandoffService._now(),
            "动作": action,
            "操作方": actor or "系统",
            "结果": result,
            "说明": detail,
        })

    def _find_row(self, module: str, value: Any) -> dict[str, Any] | None:
        """按 id 查找，兼容字符串/数字编号。"""
        if value is None:
            return None
        rows = store.rows(module)
        if isinstance(value, int):
            return next((r for r in rows if r.get("id") == value), None)
        text = str(value)
        by_id = next((r for r in rows if str(r.get("id")) == text), None)
        return by_id

    def get_by_no(self, no: str) -> dict[str, Any] | None:
        if no is None:
            return None
        return next(
            (r for r in store.rows(self.MODULE) if str(r.get("交接编号")) == str(no)),
            None,
        )

    def _locate(self, handoff_no: Any = None, entry_id: Any = None) -> dict[str, Any]:
        entry = None
        if handoff_no is not None and str(handoff_no).strip():
            entry = self.get_by_no(str(handoff_no).strip())
            if entry is None:
                # 允许把数字 id 当作编号传入
                entry = store.find(self.MODULE, _as_int(handoff_no)) if _as_int(handoff_no) is not None else None
        if entry is None and entry_id is not None:
            entry = store.find(self.MODULE, _as_int(entry_id) or entry_id)
        if entry is None:
            raise HandoffError(f"交接单 {handoff_no or entry_id} 不存在或已归档", 404, "handoff_not_found")
        return entry

    def _for_shipment(self, shipment_id: Any) -> list[dict[str, Any]]:
        return [
            r for r in store.rows(self.MODULE)
            if str(r.get("运输需求")) == str(shipment_id)
        ]

    def current_handoff(self, shipment_id: Any) -> dict[str, Any] | None:
        """该需求当前应执行的交接单：已放行优先，其次最新已接单，再次最新待接单。"""
        rows = sorted(self._for_shipment(shipment_id), key=lambda r: int(r.get("id", 0)))
        released = [r for r in rows if r.get("status") == RELEASED]
        if released:
            return released[-1]
        accepted = [r for r in rows if r.get("status") == ACCEPTED]
        if accepted:
            return accepted[-1]
        waiting = [r for r in rows if r.get("status") == WAIT]
        if waiting:
            return waiting[-1]
        return rows[-1] if rows else None

    def dispatchable_handoff(self, shipment_id: Any) -> dict[str, Any] | None:
        """当前唯一具备放行资格（已接单且未被接替）的交接单。"""
        accepted = [
            r for r in self._for_shipment(shipment_id)
            if r.get("status") == ACCEPTED
        ]
        if len(accepted) > 1:
            # 理论上原子接替已保证不会出现；出现时以最新一单为准并交由放行核验。
            return sorted(accepted, key=lambda r: int(r.get("id", 0)))[-1]
        return accepted[0] if accepted else None

    # ── 通用登记契约（/api/handoff 与 BaseModuleService 骨架兼容） ──

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        htype = str(values.get("交接类型", "")).strip()
        if htype and htype not in HANDOFF_TYPES:
            return f"交接类型必须为{'、'.join(HANDOFF_TYPES)}之一"
        sid = values.get("运输需求")
        if sid not in (None, "") and not any(
            str(r.get("id")) == str(sid) for r in store.rows("shipment")
        ):
            return f"运输需求 {sid} 不存在"
        carrier = values.get("承运商")
        if carrier and not any(r.get("公司名称") == str(carrier) for r in store.rows("carrier")):
            return f"承运商「{carrier}」不存在"
        return None

    def _on_created(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        # 通用登记骨架会把 LIST_FIELDS 中未提供的字段置为 None，这里统一补齐领域默认值。
        defaults = {
            "交接编号": self._number(int(entry["id"])),
            "交接类型": "中标交接",
            "原交接编号": "",
            "接替交接编号": "",
            "报价编号": "",
            "报价金额": "",
            "改派原因": "",
            "接单回执编号": "",
            "接单时间": "",
            "接单请求号": "",
            "交还原因": "",
            "交还时间": "",
            "车辆编号": "",
            "调度单号": "",
            "调度编号": "",
            "关联运单": "",
            "运单编号": "",
            "放行时间": "",
            "发车状态": NOT_DEPARTED,
            "实际发车时间": "",
            "改派请求号": "",
            "放行请求号": "",
            "发起请求号": "",
        }
        for field, default in defaults.items():
            if entry.get(field) in (None, ""):
                entry[field] = default
        entry.setdefault("流转记录", [])
        self._event(entry, "交接单登记", values.get("负责人") or "系统", "已登记",
                    f"{entry['交接类型']} {entry['交接编号']} 已建立")

    # ── 动作可用性（两家承运商实际能执行的动作） ──

    def available_actions(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        """按交接单当前状态给出角色可执行动作清单；allowed=False 时附带原因。"""
        status = entry.get("status")
        actions: list[dict[str, Any]] = [
            {"action": "query", "label": "凭交接编号查询原处理结果", "role": "承运商/采购员", "allowed": True},
        ]
        if status == WAIT:
            actions.extend([
                {"action": "accept", "label": "确认接车（接单）", "role": "承运商", "allowed": True},
                {"action": "return", "label": "交还交接（临时拒单）", "role": "承运商", "allowed": True},
            ])
        elif status == ACCEPTED:
            actions.extend([
                {"action": "accept", "label": "重复确认接车（幂等返回原接单结果）", "role": "承运商", "allowed": True, "replay": True},
                {"action": "return", "label": "交还交接（临时拒单）", "role": "承运商", "allowed": True},
                {"action": "release", "label": "调度核验并放行", "role": "调度", "allowed": True},
            ])
        elif status == RELEASED:
            departed = entry.get("发车状态") == DEPARTED
            actions.extend([
                {"action": "release", "label": "重复放行（幂等返回原调度单/运单）", "role": "调度", "allowed": True, "replay": True},
                {"action": "depart", "label": "确认发车", "role": "调度", "allowed": not departed,
                 "reason": "" if not departed else "运单已确认发车"},
                {"action": "view_waybill", "label": f"查看关联运单 {entry.get('运单编号') or ''}".strip(),
                 "role": "调度/承运商", "allowed": bool(entry.get("关联运单"))},
                {"action": "reassign", "label": "下发后改派", "role": "采购员", "allowed": False,
                 "reason": "已放行并关联唯一运单，改派不能重新归属"},
            ])
        elif status == RETURNED:
            actions.append(
                {"action": "reassign", "label": "采购员依据另一份有效报价发起改派", "role": "采购员", "allowed": True}
            )
        elif status == SUPERSEDED:
            has_accept = bool(entry.get("接单回执编号"))
            actions.extend([
                {"action": "accept", "label": "旧单接单响应重试（返回原处理结果）", "role": "承运商",
                 "allowed": has_accept, "replay": True,
                 "reason": "" if has_accept else "接单未及生效，本单已被改派接替"},
                {"action": "release", "label": "旧派车请求放行", "role": "调度", "allowed": False,
                 "reason": f"本单已被 {entry.get('接替交接编号') or '改派交接单'} 接替，旧派车请求无效"},
                {"action": "return", "label": "交还旧交接单", "role": "承运商", "allowed": False,
                 "reason": "本单已被改派接替，无需交还"},
            ])
        return actions

    def action_matrix(self, shipment_id: Any) -> dict[str, Any]:
        """汇总一张需求下全部交接单与各方实际可执行动作。"""
        current = self.current_handoff(shipment_id)
        preview = self.reassign_preview(shipment_id)
        orders = []
        for entry in sorted(self._for_shipment(shipment_id), key=lambda r: int(r.get("id", 0))):
            orders.append({
                "id": entry.get("id"),
                "交接编号": entry.get("交接编号"),
                "交接类型": entry.get("交接类型"),
                "承运商": entry.get("承运商"),
                "状态": entry.get("status"),
                "接单资格": entry.get("status") == ACCEPTED,
                "原交接编号": entry.get("原交接编号", ""),
                "接替交接编号": entry.get("接替交接编号", ""),
                "关联运单": entry.get("运单编号") or entry.get("关联运单"),
                "发车状态": entry.get("发车状态", NOT_DEPARTED),
                "可执行动作": self.available_actions(entry),
            })
        return {
            "运输需求": str(shipment_id),
            "当前有效交接编号": current.get("交接编号") if current else None,
            "当前应接车承运商": current.get("承运商") if current else None,
            "当前状态": current.get("status") if current else None,
            "可真正下发": bool(current and current.get("status") == ACCEPTED),
            "改派预检": preview,
            "交接单": orders,
        }

    def reassign_preview(self, shipment_id: Any, carrier: str | None = None) -> dict[str, Any]:
        """只读预检：当前能否对该需求发起改派（不写数据）。"""
        try:
            self._assert_reassign_allowed(shipment_id)
        except HandoffError as exc:
            return {"allowed": False, "code": exc.code, "reason": exc.message}
        if carrier:
            if not any(r.get("公司名称") == carrier for r in store.rows("carrier")):
                return {"allowed": False, "code": "carrier_not_found", "reason": f"承运商「{carrier}」不存在"}
            basis = self._find_confirmed_bid(shipment_id, carrier)
            if basis is None:
                return {"allowed": False, "code": "no_valid_bid",
                        "reason": f"承运商「{carrier}」没有对需求 {shipment_id} 的已确认有效报价"}
        return {"allowed": True, "code": "ok", "reason": "可依据有效报价发起改派"}

    # ── 编号查询：断线后凭各自编号找回原处理结果 ──

    def query_by_no(self, handoff_no: str) -> tuple[dict[str, Any], dict[str, Any]]:
        entry = self.get_by_no(handoff_no)
        if entry is None:
            raise HandoffError(f"交接编号 {handoff_no} 不存在", 404, "handoff_not_found")
        sid = entry.get("运输需求")
        current = self.current_handoff(sid)
        view = {
            "交接编号": entry.get("交接编号"),
            "交接类型": entry.get("交接类型"),
            "运输需求": sid,
            "需求编号": entry.get("需求编号", ""),
            "承运商": entry.get("承运商"),
            "当前状态": entry.get("status"),
            "接单资格": entry.get("status") == ACCEPTED,
            "原处理结果": self.original_result(entry),
            "当前有效交接编号": current.get("交接编号") if current else None,
            "当前应接车承运商": current.get("承运商") if current else None,
            "本单是否当前有效": bool(
                current and current.get("id") == entry.get("id")
                and entry.get("status") in (WAIT, ACCEPTED, RELEASED)
            ),
            "关联调度单": entry.get("调度单号") or entry.get("调度编号"),
            "关联运单": entry.get("运单编号") or entry.get("关联运单"),
            "发车状态": entry.get("发车状态", NOT_DEPARTED),
            "流转记录": entry.get("流转记录", []),
            "可执行动作": self.available_actions(entry),
        }
        return entry, view

    @staticmethod
    def original_result(entry: dict[str, Any]) -> dict[str, Any]:
        """把一次被中断的接单响应还原为稳定的“原处理结果”。"""
        if entry.get("接单回执编号"):
            return {
                "动作": "确认接车",
                "结果": "接单成功",
                "接单回执编号": entry.get("接单回执编号"),
                "接单时间": entry.get("接单时间"),
                "说明": "该结果为首次接单的原处理结果；响应中断后凭交接编号查询或重试均返回本结果，不重复接单。",
            }
        status = entry.get("status")
        if status == SUPERSEDED:
            return {
                "动作": "确认接车",
                "结果": "未生效",
                "说明": f"本交接单已被 {entry.get('接替交接编号') or '改派交接单'} 接替，原接单请求不再产生接车资格。",
            }
        if status == RETURNED:
            return {
                "动作": "承运商交还",
                "结果": "已交还",
                "交还原因": entry.get("交还原因", ""),
                "交还时间": entry.get("交还时间"),
            }
        if status == RELEASED:
            return {"动作": "调度放行", "结果": "已放行",
                    "放行时间": entry.get("放行时间"), "关联运单": entry.get("运单编号")}
        return {"动作": "确认接车", "结果": "待处理", "说明": "尚未收到有效的接单确认。"}

    # ── 发起中标交接 ──

    def _find_confirmed_bid(self, shipment_id: Any, carrier: str) -> dict[str, Any] | None:
        bids = [
            b for b in store.rows("bid")
            if str(b.get("投标运单")) == str(shipment_id)
            and b.get("承运商") == carrier
            and b.get("status") == "已确认"
        ]
        if not bids:
            return None
        return sorted(bids, key=lambda b: int(b.get("id", 0)))[-1]

    def issue_award(
        self,
        *,
        shipment_id: Any,
        carrier: str | None = None,
        match_id: Any = None,
        bid_id: Any = None,
        vehicle: str = "",
        operator: str = "采购员",
        reason: str = "",
        request_id: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with store.edit(self.MODULE):
            shipment = self._find_row("shipment", shipment_id)
            if shipment is None:
                raise HandoffError(f"运输需求 {shipment_id} 不存在", 404, "shipment_not_found")

            # 幂等优先：同一中标请求号的重试返回原交接单。
            if request_id:
                replay = next(
                    (r for r in self._for_shipment(shipment_id) if r.get("发起请求号") == request_id),
                    None,
                )
                if replay is not None:
                    return replay, {"replayed": True, "handoff_no": replay["交接编号"],
                                   "message": "中标交接请求已处理，返回原交接单"}

            bid = None
            if bid_id is not None and str(bid_id).strip() != "":
                bid = self._find_row("bid", bid_id)
                if bid is None:
                    raise HandoffError(f"报价记录 {bid_id} 不存在", 404, "bid_not_found")
                if str(bid.get("投标运单")) != str(shipment_id):
                    raise HandoffError("该报价不属于指定运输需求，不能作为中标依据", 422, "bid_mismatch")
                if bid.get("status") != "已确认":
                    raise HandoffError("只能依据已确认的有效报价发起中标交接", 409, "bid_not_confirmed")
                carrier = carrier or bid.get("承运商")

            if match_id is not None and str(match_id).strip() != "":
                match = self._find_row("match", match_id)
                if match is None:
                    raise HandoffError(f"匹配结果 {match_id} 不存在", 404, "match_not_found")
                carrier = carrier or match.get("推荐承运商")

            if not carrier:
                # 未显式指定时，取该需求最新已确认匹配的推荐承运商。
                matches = [
                    m for m in store.rows("match")
                    if str(shipment_id) in str(m.get("备注说明", ""))
                    and m.get("推荐承运商")
                ]
                if matches:
                    carrier = sorted(matches, key=lambda m: int(m.get("id", 0)))[-1].get("推荐承运商")
            if not carrier:
                raise HandoffError("无法确定中标承运商：请提供承运商、匹配结果或有效报价", 422, "carrier_required")

            carrier_row = next(
                (r for r in store.rows("carrier") if r.get("公司名称") == carrier), None
            )
            if carrier_row is None:
                raise HandoffError(f"承运商「{carrier}」不在承运商库中", 404, "carrier_not_found")

            if bid is None:
                bid = self._find_confirmed_bid(shipment_id, carrier)

            rows = store.rows(self.MODULE)
            hid = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            no = self._number(hid)
            now = self._now()
            entry: dict[str, Any] = {
                "id": hid,
                "交接编号": no,
                "交接类型": "中标交接",
                "运输需求": str(shipment_id),
                "需求编号": shipment.get("登记编号", ""),
                "承运商": carrier,
                "报价编号": str(bid["id"]) if bid else "",
                "报价金额": bid.get("报价金额", "") if bid else "",
                "原交接编号": "",
                "接替交接编号": "",
                "改派原因": "",
                "接单回执编号": "",
                "接单时间": "",
                "接单请求号": "",
                "交还原因": "",
                "交还时间": "",
                "车辆编号": vehicle or "",
                "调度单号": "",
                "调度编号": "",
                "关联运单": "",
                "运单编号": "",
                "放行时间": "",
                "发车状态": NOT_DEPARTED,
                "实际发车时间": "",
                "发起请求号": request_id or "",
                "改派请求号": "",
                "放行请求号": "",
                "流转记录": [],
                "status": WAIT,
                "pending": True,
                "abnormal": False,
                "登记编号": no,
                "负责人": operator,
                "生效版本": "v1",
                "备注说明": reason or f"运输需求{shipment_id}中标交接，通知「{carrier}」确认接车",
            }
            rows.append(entry)
            self._event(entry, "中标交接下发", operator, "已送达",
                        f"中标交接单 {no} 已发送给「{carrier}」；承运商凭本编号确认接车或查询处理结果")
            return entry, {"replayed": False, "handoff_no": no,
                           "message": f"已向中标承运商「{carrier}」下发中标交接单 {no}"}

    # ── 承运商确认接车（幂等） ──

    def accept(
        self,
        *,
        handoff_no: str | None = None,
        entry_id: Any = None,
        carrier: str | None = None,
        request_id: str | None = None,
        operator: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with store.edit(self.MODULE):
            entry = self._locate(handoff_no, entry_id)
            actor = operator or entry.get("承运商")
            if carrier and str(carrier).strip() and carrier != entry.get("承运商"):
                raise HandoffError(
                    f"交接单 {entry['交接编号']} 的承运方是「{entry.get('承运商')}」，「{carrier}」无权确认",
                    403, "carrier_mismatch",
                )

            # 同一接单请求号重试：直接返回首次处理结果。
            if request_id and entry.get("接单请求号") == request_id and entry.get("接单回执编号"):
                return entry, {
                    "replayed": True, "receipt_no": entry.get("接单回执编号"),
                    "message": "重复的接单请求，返回首次接单的原处理结果",
                }

            # 已接单 / 已放行后的任何确认重试（典型：响应断线后重发或凭编号回查）：
            # 接单结果不可变，返回原回执，不重复接单。
            if entry.get("接单回执编号") and entry.get("status") in (ACCEPTED, RELEASED):
                return entry, {
                    "replayed": True, "receipt_no": entry.get("接单回执编号"),
                    "message": f"接单已于 {entry.get('接单时间')} 处理完成，回执 {entry.get('接单回执编号')}；本次为断线重试，返回原结果",
                }

            if entry.get("status") == SUPERSEDED:
                if entry.get("接单回执编号"):
                    # 先接单后被改派接替：原接单结果仍可凭编号查到，但资格已被新单接替。
                    return entry, {
                        "replayed": True, "superseded": True,
                        "receipt_no": entry.get("接单回执编号"),
                        "message": f"原接单结果有效（回执 {entry.get('接单回执编号')}），但本单已被 {entry.get('接替交接编号')} 接替，不再具备下发资格",
                    }
                raise HandoffError(
                    f"交接单 {entry['交接编号']} 已被改派交接单 {entry.get('接替交接编号')} 接替，该接单请求不能生效",
                    409, "superseded",
                )

            if entry.get("status") == RETURNED:
                raise HandoffError(f"交接单 {entry['交接编号']} 已交还，不能再确认接车", 409, "returned")

            if entry.get("status") != WAIT:
                raise HandoffError(f"交接单当前状态为「{entry.get('status')}」，不能执行确认接车", 409, "invalid_state")

            # 一票需求至多一个已接单承运方（原子接替之外的兜底校验）。
            for other in self._for_shipment(entry.get("运输需求")):
                if other.get("id") != entry.get("id") and other.get("status") in (ACCEPTED, RELEASED):
                    raise HandoffError(
                        f"运输需求 {entry.get('运输需求')} 已有交接单 {other.get('交接编号')} 接单/放行，"
                        "同一时刻只能有一个可真正下发的承运方",
                        409, "duplicate_accept",
                    )

            now = self._now()
            receipt = f"ACC-{int(entry['id']):04d}"
            entry["status"] = ACCEPTED
            entry["pending"] = True
            entry["接单回执编号"] = receipt
            entry["接单时间"] = now
            entry["接单请求号"] = request_id or f"REQ-{int(entry['id']):04d}-{now.replace('-', '').replace(' ', '').replace(':', '')}"
            self._event(entry, "确认接车", actor, "接单成功",
                        f"接单回执 {receipt}；若响应中断，承运商可凭交接编号 {entry['交接编号']} 查询本原处理结果")
            return entry, {"replayed": False, "receipt_no": receipt,
                           "message": f"「{entry.get('承运商')}」已确认接车，接单回执 {receipt}"}

    # ── 承运商交还（临时拒单） ──

    def give_back(
        self,
        *,
        handoff_no: str | None = None,
        entry_id: Any = None,
        reason: str = "",
        carrier: str | None = None,
        operator: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with store.edit(self.MODULE):
            entry = self._locate(handoff_no, entry_id)
            actor = operator or entry.get("承运商")
            if carrier and str(carrier).strip() and carrier != entry.get("承运商"):
                raise HandoffError(f"「{carrier}」无权交还交接单 {entry['交接编号']}", 403, "carrier_mismatch")

            if entry.get("status") == RETURNED:
                return entry, {"replayed": True, "message": "交接单已交还，返回原记录"}
            if entry.get("status") == RELEASED:
                raise HandoffError(
                    f"交接单 {entry['交接编号']} 已调度放行并关联运单 {entry.get('运单编号')}，不能交还；"
                    "已发车运单不得重新归属", 409, "released")
            if entry.get("status") == SUPERSEDED:
                raise HandoffError(
                    f"交接单 {entry['交接编号']} 已被 {entry.get('接替交接编号')} 改派接替，无需交还",
                    409, "superseded")
            if entry.get("status") not in (WAIT, ACCEPTED):
                raise HandoffError(f"交接单状态「{entry.get('status')}」不支持交还", 409, "invalid_state")

            now = self._now()
            entry["status"] = RETURNED
            entry["pending"] = True
            entry["abnormal"] = True
            entry["交还原因"] = reason or "承运商临时拒单"
            entry["交还时间"] = now
            self._event(entry, "承运商交还", actor, "已交还",
                        f"原因：{entry['交还原因']}；该承运方退出本需求，采购员可依据其他有效报价改派")
            return entry, {"replayed": False,
                           "message": f"「{entry.get('承运商')}」已交还 {entry['交接编号']}（{entry['交还原因']}）"}

    # ── 采购员发起改派（基于另一份有效报价） ──

    def _assert_reassign_allowed(self, shipment_id: Any) -> None:
        """下发/发车保护：已放行链或已发车运单不得被改派重新归属。"""
        for h in self._for_shipment(shipment_id):
            if h.get("status") == RELEASED:
                departed = h.get("发车状态") == DEPARTED
                wb = None
                if h.get("关联运单"):
                    wb = store.find("waybill", _as_int(h.get("关联运单")) or h.get("关联运单"))
                if wb and wb.get("发车状态") == DEPARTED:
                    departed = True
                if departed:
                    raise HandoffError(
                        f"运输需求 {shipment_id} 的运单 {h.get('运单编号') or h.get('关联运单')} 已发车，"
                        "一次未完成的改派不能重新归属已发车运单",
                        409, "waybill_departed",
                    )
                raise HandoffError(
                    f"运输需求 {shipment_id} 已凭交接单 {h.get('交接编号')} 调度放行并关联唯一运单 "
                    f"{h.get('运单编号') or h.get('关联运单')}；下发后的改派不生效，如需变更请先撤销调度与运单",
                    409, "already_released",
                )
        # 兼容未经交接单放行、但调度/运单模块中已确认且标记发车的旧链路。
        for d in store.rows("dispatch"):
            if str(d.get("分配运单")) != str(shipment_id) or d.get("status") != "已确认":
                continue
            for w in store.rows("waybill"):
                if str(w.get("调度单号")) == str(d.get("id")) and w.get("发车状态") == DEPARTED:
                    raise HandoffError(
                        f"运输需求 {shipment_id} 已有运单 {w.get('登记编号')} 发车，改派不能重新归属",
                        409, "waybill_departed",
                    )

    def reassign(
        self,
        *,
        shipment_id: Any,
        carrier: str,
        bid_id: Any = None,
        reason: str = "",
        from_no: str | None = None,
        operator: str = "采购员",
        request_id: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if not carrier or not str(carrier).strip():
            raise HandoffError("改派必须指定新承运商", 422, "carrier_required")
        carrier = str(carrier).strip()
        with store.edit(self.MODULE):
            shipment = self._find_row("shipment", shipment_id)
            if shipment is None:
                raise HandoffError(f"运输需求 {shipment_id} 不存在", 404, "shipment_not_found")

            # 幂等优先：同一改派请求号的重试无论需求流转到哪一步，都返回原改派交接单。
            if request_id:
                replay = next(
                    (r for r in self._for_shipment(shipment_id) if r.get("改派请求号") == request_id),
                    None,
                )
                if replay is not None:
                    chain = self._for_shipment(shipment_id)
                    return replay, {
                        "replayed": True, "handoff_no": replay["交接编号"],
                        "superseded": [r["交接编号"] for r in chain
                                       if r.get("接替交接编号") == replay["交接编号"]],
                        "message": "改派请求已处理，返回原改派交接单",
                    }

            if not any(r.get("公司名称") == carrier for r in store.rows("carrier")):
                raise HandoffError(f"改派承运商「{carrier}」不在承运商库中", 404, "carrier_not_found")

            # 下发前后闸门（含已发车保护）。
            self._assert_reassign_allowed(shipment_id)

            # 改派依据：显式报价或该承运商对本需求的最新有效报价。
            bid = None
            if bid_id is not None and str(bid_id).strip() != "":
                bid = self._find_row("bid", bid_id)
                if bid is None:
                    raise HandoffError(f"报价记录 {bid_id} 不存在", 404, "bid_not_found")
                if str(bid.get("投标运单")) != str(shipment_id):
                    raise HandoffError("改派依据报价不属于该运输需求", 422, "bid_mismatch")
                if bid.get("status") != "已确认":
                    raise HandoffError("改派只能基于另一份已确认的有效报价", 409, "bid_not_confirmed")
                if bid.get("承运商") != carrier:
                    raise HandoffError("报价承运商与改派目标承运商不一致", 422, "bid_carrier_mismatch")
            else:
                bid = self._find_confirmed_bid(shipment_id, carrier)
                if bid is None:
                    raise HandoffError(
                        f"承运商「{carrier}」对运输需求 {shipment_id} 没有已确认的有效报价，不能改派",
                        409, "no_valid_bid",
                    )

            existing_chain = sorted(self._for_shipment(shipment_id), key=lambda r: int(r.get("id", 0)))
            predecessor = None
            if from_no:
                predecessor = self.get_by_no(str(from_no).strip())
                if predecessor is None or str(predecessor.get("运输需求")) != str(shipment_id):
                    raise HandoffError(f"原交接编号 {from_no} 不属于运输需求 {shipment_id}", 404, "from_not_found")
            else:
                active = [r for r in existing_chain if r.get("status") in (WAIT, ACCEPTED, RETURNED)]
                if active:
                    predecessor = active[-1]
                elif existing_chain:
                    predecessor = existing_chain[-1]

            if predecessor is not None and predecessor.get("承运商") == carrier:
                raise HandoffError(
                    f"改派目标「{carrier}」与当前交接承运商相同；改派必须选择另一家有效报价承运商",
                    409, "same_carrier",
                )

            rows = store.rows(self.MODULE)
            hid = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            no = self._number(hid)
            now = self._now()
            entry: dict[str, Any] = {
                "id": hid,
                "交接编号": no,
                "交接类型": "改派交接",
                "运输需求": str(shipment_id),
                "需求编号": shipment.get("登记编号", ""),
                "承运商": carrier,
                "报价编号": str(bid["id"]),
                "报价金额": bid.get("报价金额", ""),
                "原交接编号": predecessor.get("交接编号", "") if predecessor else "",
                "接替交接编号": "",
                "改派原因": reason or f"原交接流转异常，采购员依据报价 BID-{bid['id']:04d} 改派给「{carrier}」",
                "接单回执编号": "",
                "接单时间": "",
                "接单请求号": "",
                "交还原因": "",
                "交还时间": "",
                "车辆编号": "",
                "调度单号": "",
                "调度编号": "",
                "关联运单": "",
                "运单编号": "",
                "放行时间": "",
                "发车状态": NOT_DEPARTED,
                "实际发车时间": "",
                "发起请求号": "",
                "改派请求号": request_id or f"REASSIGN-{hid:04d}-{now.replace('-', '').replace(' ', '').replace(':', '')}",
                "放行请求号": "",
                "流转记录": [],
                "status": WAIT,
                "pending": True,
                "abnormal": False,
                "登记编号": no,
                "负责人": operator,
                "生效版本": "v1",
                "备注说明": f"改派交接：依据「{carrier}」有效报价（金额 {bid.get('报价金额')}）接替 "
                           f"{predecessor.get('交接编号') if predecessor else '原中标交接'}",
            }
            rows.append(entry)
            self._event(entry, "改派发起", operator, "待接单",
                        f"改派交接单 {no} 已发送给「{carrier}」（依据报价记录 {bid['id']}）；"
                        f"原交接单 {entry['原交接编号'] or '无'} 的接单/派车资格将被接替")

            # 原子接替：同一需求下所有尚未放行的在途交接单一律失效。
            superseded_nos: list[str] = []
            for old in existing_chain:
                if old.get("id") == hid:
                    continue
                if old.get("status") in (WAIT, ACCEPTED):
                    old["status"] = SUPERSEDED
                    old["pending"] = False
                    old["abnormal"] = True
                    old["接替交接编号"] = no
                    superseded_nos.append(old["交接编号"])
                    self._event(
                        old, "被改派接替", operator, "已失效",
                        f"被改派交接单 {no}（承运商「{carrier}」）接替；"
                        + ("已落库的接单结果保留可查，但当前接单资格与旧派车请求无效"
                           if old.get("接单回执编号") else "尚未完成接单，本单不再作为下发依据"),
                    )
                elif old.get("status") == RETURNED and not old.get("接替交接编号"):
                    old["接替交接编号"] = no
                    self._event(old, "改派衔接", operator, "已衔接",
                                f"原交还单 {old['交接编号']} 由改派交接单 {no} 接续")

            return entry, {
                "replayed": False,
                "handoff_no": no,
                "superseded": superseded_nos,
                "current_no": no,
                "message": f"已发起改派：改派交接单 {no} 发给「{carrier}」；"
                           f"旧交接单 {('、'.join(superseded_nos) or '无')} 已失效",
            }

    # ── 调度核验放行：唯一调度单 + 唯一运单 + 旧派车请求作废 ──

    def verify_release_readiness(self, handoff_no: str, carrier: str | None = None) -> str | None:
        """供 DispatchService 下发调度前调用的只读核验；返回 None 表示通过。"""
        entry = self.get_by_no(handoff_no)
        if entry is None:
            return f"交接单 {handoff_no} 不存在，不能按交接单放行"
        if carrier and entry.get("承运商") != carrier:
            return f"调度承运商「{carrier}」与交接单 {handoff_no} 的承运方「{entry.get('承运商')}」不一致"
        if entry.get("status") == RELEASED and entry.get("关联运单"):
            return None  # 幂等放行
        if entry.get("status") != ACCEPTED:
            return (f"交接单 {handoff_no} 当前状态为「{entry.get('status')}」，"
                    f"承运商「{entry.get('承运商')}」尚未完成接单，不具备放行资格")
        other = next(
            (h for h in self._for_shipment(entry.get("运输需求"))
             if h.get("id") != entry.get("id") and h.get("status") == RELEASED),
            None,
        )
        if other is not None:
            return f"运输需求已由交接单 {other.get('交接编号')} 放行，一票需求只能关联一个运单"
        return None

    def _invalidate_competitors(self, shipment_id: Any, keep_dispatch_id: int, handoff_no: str) -> None:
        """作废同一需求下被接替方的旧派车请求及其自动生成的运单。"""
        for d in store.rows("dispatch"):
            if str(d.get("分配运单")) != str(shipment_id):
                continue
            if int(d.get("id", 0)) == int(keep_dispatch_id):
                continue
            if d.get("status") == "已撤回":
                continue
            d["status"] = "已撤回"
            d["pending"] = False
            d["abnormal"] = True
            d["失效原因"] = f"被交接单 {handoff_no} 放行接替：调度以改派交接单核验的承运方为准，旧派车请求无效"
            for w in store.rows("waybill"):
                if str(w.get("调度单号")) == str(d.get("id")) and w.get("status") != "已撤回":
                    w["status"] = "已撤回"
                    w["pending"] = False
                    w["abnormal"] = True
                    w["作废原因"] = f"对应旧派车请求 {d.get('登记编号') or d.get('id')} 已被 {handoff_no} 接替作废"

    def _seal_release(
        self,
        entry: dict[str, Any],
        *,
        shipment_id: Any,
        dispatch_id: int,
        dispatch_no: str,
        waybill_id: int,
        waybill_no: str,
        vehicle: str,
        operator: str,
        now: str,
    ) -> None:
        entry["status"] = RELEASED
        entry["pending"] = False
        entry["abnormal"] = False
        entry["调度编号"] = str(dispatch_id)
        entry["调度单号"] = dispatch_no
        entry["关联运单"] = str(waybill_id)
        entry["运单编号"] = waybill_no
        entry["放行时间"] = now
        if vehicle:
            entry["车辆编号"] = vehicle
        self._event(entry, "调度核验", operator or "调度", "核验通过",
                    f"依据交接单 {entry['交接编号']} 核验承运方「{entry.get('承运商')}」与当前接单资格：通过")
        self._event(entry, "放行成功", operator or "调度", "已放行",
                    f"生成调度单 {dispatch_no} 并关联唯一运单 {waybill_no}；被接替方旧派车请求同步作废")
        self._invalidate_competitors(shipment_id, dispatch_id, entry["交接编号"])

    def release(
        self,
        *,
        handoff_no: str | None = None,
        entry_id: Any = None,
        vehicle: str = "",
        operator: str = "调度",
        request_id: str | None = None,
        dispatch_time: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with store.edit(self.MODULE):
            entry = self._locate(handoff_no, entry_id)
            no = entry["交接编号"]

            if request_id and entry.get("放行请求号") == request_id and entry.get("status") == RELEASED:
                return entry, {"replayed": True, "dispatch_id": entry.get("调度编号"),
                               "dispatch_no": entry.get("调度单号"), "waybill_id": entry.get("关联运单"),
                               "waybill_no": entry.get("运单编号"),
                               "message": "放行请求已处理，返回原调度单与运单"}
            if entry.get("status") == RELEASED and entry.get("关联运单"):
                return entry, {"replayed": True, "dispatch_id": entry.get("调度编号"),
                               "dispatch_no": entry.get("调度单号"), "waybill_id": entry.get("关联运单"),
                               "waybill_no": entry.get("运单编号"),
                               "message": f"交接单 {no} 已放行，重复放行返回原关联运单 {entry.get('运单编号')}"}

            readiness_error = self.verify_release_readiness(no, carrier=entry.get("承运商"))
            if readiness_error:
                raise HandoffError(readiness_error, 409, "not_ready")

            sid = entry.get("运输需求")
            now = self._now()
            departure = dispatch_time or datetime.now().strftime("%Y-%m-%d %H:%M")
            try:
                dep_dt = datetime.strptime(departure, "%Y-%m-%d %H:%M")
                eta = (dep_dt + timedelta(hours=48)).strftime("%Y-%m-%d %H:%M")
            except (ValueError, TypeError):
                eta = (datetime.now() + timedelta(hours=48)).strftime("%Y-%m-%d %H:%M")

            dispatch_rows = store.rows("dispatch")
            did = max((int(r.get("id", 0)) for r in dispatch_rows), default=0) + 1
            d_no = f"DISP-{did:04d}"
            waybill_rows = store.rows("waybill")
            wid = max((int(r.get("id", 0)) for r in waybill_rows), default=0) + 1
            w_no = f"WAYB-{wid:04d}"
            plate = vehicle or entry.get("车辆编号") or ""

            dispatch_row = {
                "id": did,
                "承运商": entry.get("承运商"),
                "分配运单": str(sid),
                "车辆编号": plate,
                "发车时间": departure,
                "登记编号": d_no,
                "负责人": operator,
                "生效版本": "v1",
                "备注说明": f"由交接单 {no} 核验放行",
                "交接编号": no,
                "失效原因": "",
                "status": "已确认",
                "pending": False,
                "abnormal": False,
            }
            dispatch_rows.append(dispatch_row)

            waybill_row = {
                "id": wid,
                "调度单号": str(did),
                "实际装车时间": departure,
                "预计到达": eta,
                "签收状态": "未签收",
                "发车状态": NOT_DEPARTED,
                "实际发车时间": "",
                "登记编号": w_no,
                "负责人": operator,
                "生效版本": "v1",
                "备注说明": f"交接单 {no} 放行时关联的唯一运单（承运商 {entry.get('承运商')}）",
                "交接编号": no,
                "承运商": entry.get("承运商"),
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            waybill_rows.append(waybill_row)

            entry["放行请求号"] = request_id or f"REL-{int(entry['id']):04d}-{now.replace('-', '').replace(' ', '').replace(':', '')}"
            self._seal_release(
                entry, shipment_id=sid, dispatch_id=did, dispatch_no=d_no,
                waybill_id=wid, waybill_no=w_no, vehicle=plate, operator=operator, now=now,
            )
            return entry, {
                "replayed": False, "dispatch_id": did, "dispatch_no": d_no,
                "waybill_id": wid, "waybill_no": w_no,
                "message": f"调度已按交接单 {no} 核验「{entry.get('承运商')}」接单资格并放行，"
                           f"关联唯一运单 {w_no}；被接替方旧派车请求已作废",
            }

    def seal_from_dispatch(
        self,
        handoff_no: str,
        dispatch_entry: dict[str, Any],
        waybill_entry: dict[str, Any],
        operator: str | None = None,
    ) -> dict[str, Any]:
        """通用 DispatchService「下发调度」携带交接编号时的收尾绑定（在调度事务提交后调用）。"""
        with store.edit(self.MODULE):
            entry = self.get_by_no(handoff_no)
            if entry is None:
                raise HandoffError(f"交接单 {handoff_no} 不存在", 404, "handoff_not_found")
            if entry.get("status") == RELEASED and entry.get("关联运单"):
                return entry
            if entry.get("status") != ACCEPTED:
                raise HandoffError(
                    f"交接单 {handoff_no} 未处于已接单状态（当前：{entry.get('status')}），不能绑定调度放行",
                    409, "not_ready")
            now = self._now()
            did = int(dispatch_entry["id"])
            d_no = dispatch_entry.get("登记编号") or f"DISP-{did:04d}"
            wid = int(waybill_entry["id"])
            w_no = waybill_entry.get("登记编号") or f"WAYB-{wid:04d}"
            self._seal_release(
                entry, shipment_id=dispatch_entry.get("分配运单") or entry.get("运输需求"),
                dispatch_id=did, dispatch_no=d_no, waybill_id=wid, waybill_no=w_no,
                vehicle=dispatch_entry.get("车辆编号", "") or "",
                operator=operator or dispatch_entry.get("负责人") or "调度", now=now,
            )
            return entry

    # ── 确认发车：触发已发车保护 ──

    def mark_departed(
        self,
        *,
        handoff_no: str | None = None,
        entry_id: Any = None,
        operator: str = "调度",
        at: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with store.edit(self.MODULE):
            entry = self._locate(handoff_no, entry_id)
            if entry.get("status") != RELEASED:
                raise HandoffError(
                    f"交接单 {entry['交接编号']} 尚未放行（当前：{entry.get('status')}），不能确认发车",
                    409, "not_released")
            if entry.get("发车状态") == DEPARTED:
                return entry, {"replayed": True,
                              "message": f"运单 {entry.get('运单编号')} 已于 {entry.get('实际发车时间')} 发车"}
            now = at or self._now()
            entry["发车状态"] = DEPARTED
            entry["实际发车时间"] = now
            if entry.get("关联运单"):
                wb = store.find("waybill", _as_int(entry["关联运单"]) or entry["关联运单"])
                if wb is not None:
                    wb["发车状态"] = DEPARTED
                    wb["实际发车时间"] = now
            self._event(entry, "确认发车", operator, "已发车",
                        f"运单 {entry.get('运单编号')} 于 {now} 发车；此后改派不得重新归属本运单")
            return entry, {"replayed": False, "message": f"运单 {entry.get('运单编号')} 已确认发车"}

    # ── 通用动作入口（/api/handoff/{id}/actions 兼容） ──

    def run_action(self, entry_id: Any, action: str, remark: str | None = None):  # type: ignore[override]
        action = (action or "").strip()
        routed = {
            "确认接车": "accept", "接单": "accept", "承运商确认接车": "accept", "确认接车请求": "accept",
            "交还交接": "return", "交还": "return", "承运商交还": "return", "临时拒单": "return",
            "调度放行": "release", "放行": "release",
            "确认发车": "depart", "发车": "depart",
        }.get(action)
        try:
            if routed == "accept":
                _entry, info = self.accept(entry_id=entry_id)
                return _entry, info.get("message", "交接单已确认接车")
            if routed == "return":
                _entry, info = self.give_back(entry_id=entry_id, reason=remark or "")
                return _entry, info.get("message", "交接单已交还")
            if routed == "release":
                _entry, info = self.release(entry_id=entry_id)
                return _entry, info.get("message", "交接单已调度放行")
            if routed == "depart":
                _entry, info = self.mark_departed(entry_id=entry_id)
                return _entry, info.get("message", "运单已确认发车")
        except HandoffError as exc:
            return None, exc.message
        return super().run_action(entry_id, action)

    # ── 领域语言别名（供不同调用方按业务动词直接调用） ──

    def issue_winning(self, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """发起中标交接（issue_award 的语义别名）。"""
        return self.issue_award(**kwargs)

    def create_reassign(self, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """发起改派交接（reassign 的语义别名）。"""
        return self.reassign(**kwargs)

    def confirm_accept(self, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """承运商确认接车（accept 的语义别名）。"""
        return self.accept(**kwargs)

    def reject_or_return(self, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """承运商临时拒单/交还（give_back 的语义别名）。"""
        return self.give_back(**kwargs)

    def dispatch_release(self, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """调度核验放行（release 的语义别名）。"""
        return self.release(**kwargs)

    def confirm_departed(self, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """确认发车（mark_departed 的语义别名）。"""
        return self.mark_departed(**kwargs)

    def query_handoff(self, handoff_no: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """按交接编号查询原处理结果（query_by_no 的语义别名）。"""
        return self.query_by_no(handoff_no)
