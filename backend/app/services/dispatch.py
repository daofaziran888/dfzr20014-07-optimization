"""调度指令领域服务：货源匹配后下发调度，action完成后自动生成电子运单。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class DispatchService(BaseModuleService):
    MODULE = "dispatch"
    ENTITY = "调度单"
    OPERATION_TERM = "下发调度"
    ACTION_HOLD = None
    LIST_FIELDS = ["承运商", "分配运单", "车辆编号", "发车时间", "交接编号",
                   "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["承运商", "分配运单", "车辆编号", "发车时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"下发调度": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _pre_action_check(self, entry: dict[str, Any], action: str) -> str | None:
        # 调度单若携带交接编号，下发前必须按交接单核验承运方与当前接单资格。
        if action == "下发调度" and entry.get("交接编号"):
            from app.services.handoff import HandoffService
            return HandoffService().verify_release_readiness(
                str(entry["交接编号"]), carrier=entry.get("承运商")
            )
        return None

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        if action == "下发调度" and entry.get("status") == "已确认":
            waybill = self._generate_waybill_and_tracking(entry)
            if entry.get("交接编号") and waybill is not None:
                # 调度事务已提交；把交接单绑定到本次唯一调度单/运单并作废旧派车请求。
                from app.services.handoff import HandoffService
                HandoffService().seal_from_dispatch(
                    str(entry["交接编号"]), entry, waybill
                )

    def _generate_waybill_and_tracking(self, dispatch_entry: dict[str, Any]) -> dict[str, Any] | None:
        departure = dispatch_entry.get("发车时间", datetime.now().strftime("%Y-%m-%d %H:%M"))
        try:
            dep_dt = datetime.strptime(str(departure), "%Y-%m-%d %H:%M")
        except ValueError:
            dep_dt = datetime.now()
        eta = dep_dt + timedelta(hours=48)

        with store.edit("waybill"):
            wb_rows = store.rows("waybill")
            wb_id = max((int(r.get("id", 0)) for r in wb_rows), default=0) + 1
            waybill = {
                "id": wb_id,
                "调度单号": str(dispatch_entry.get("id", "")),
                "实际装车时间": departure,
                "预计到达": eta.strftime("%Y-%m-%d %H:%M"),
                "签收状态": "未签收",
                "发车状态": "未发车",
                "实际发车时间": "",
                "交接编号": dispatch_entry.get("交接编号", ""),
                "承运商": dispatch_entry.get("承运商", ""),
                "登记编号": f"WAYB-{wb_id:04d}",
                "负责人": dispatch_entry.get("负责人", ""),
                "生效版本": "v1",
                "备注说明": f"调度单{dispatch_entry.get('id')}自动生成",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            wb_rows.append(waybill)
            return waybill