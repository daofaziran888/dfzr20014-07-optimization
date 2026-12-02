"""中标交接 / 改派交接语义接口。

所有写接口同时接受中文业务字段与英文别名（如 ``交接编号`` / ``handoff_no``），
便于承运商端、采购员端与调度端按各自编号接入。业务规则冲突由
``HandoffError`` 抛出，main 中统一映射为 4xx。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body

from app.services.handoff import HandoffError, HandoffService

router = APIRouter(prefix="/api/handoff", tags=["中标交接"])
svc = HandoffService()


def pick(body: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """按候选键顺序取第一个非空值，兼容中英文字段命名。"""
    for key in keys:
        if key in body and body[key] is not None and str(body[key]).strip() != "":
            return body[key]
    return default


def _ok(message: str, entry: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": True, "message": message}
    if entry is not None:
        payload["entry"] = entry
    payload.update(extra)
    return payload


@router.post("/award", summary="发起中标交接（向中标承运商下发交接单）")
@router.post("/issue", summary="发起中标交接（别名 /issue）")
def award(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, info = svc.issue_award(
        shipment_id=pick(body, "运输需求", "运输需求id", "shipment_id", "shipmentId", "需求id"),
        carrier=pick(body, "承运商", "中标承运商", "carrier"),
        match_id=pick(body, "匹配id", "匹配结果id", "match_id", "matchId"),
        bid_id=pick(body, "报价编号", "报价id", "bid_id", "bidId"),
        vehicle=pick(body, "车辆编号", "车牌", "vehicle", "plate", default="") or "",
        operator=pick(body, "负责人", "操作方", "operator") or "采购员",
        reason=pick(body, "备注说明", "备注", "原因", "reason") or "",
        request_id=pick(body, "请求号", "幂等键", "request_id", "requestId", "idempotency_key"),
    )
    return _ok(info["message"], entry, **{k: v for k, v in info.items() if k != "message"})


@router.post("/reassign", summary="发起改派交接（基于另一份有效报价）")
@router.post("/transfer", summary="发起改派交接（别名 /transfer）")
def reassign(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, info = svc.reassign(
        shipment_id=pick(body, "运输需求", "运输需求id", "shipment_id", "shipmentId", "需求id"),
        carrier=pick(body, "承运商", "改派承运商", "新承运商", "carrier"),
        bid_id=pick(body, "报价编号", "报价id", "bid_id", "bidId"),
        reason=pick(body, "改派原因", "原因", "reason", default="") or "",
        from_no=pick(body, "原交接编号", "原交接号", "from_no", "fromNo"),
        operator=pick(body, "负责人", "操作方", "operator") or "采购员",
        request_id=pick(body, "请求号", "幂等键", "request_id", "requestId", "idempotency_key"),
    )
    return _ok(info["message"], entry, **{k: v for k, v in info.items() if k != "message"})


@router.post("/accept", summary="承运商确认接车（按交接编号，幂等）")
@router.post("/confirm", summary="承运商确认接车（别名 /confirm，幂等）")
def accept(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, info = svc.accept(
        handoff_no=pick(body, "交接编号", "编号", "交接号", "handoff_no", "handoffNo", "no"),
        entry_id=pick(body, "id", "交接单id"),
        carrier=pick(body, "承运商", "carrier"),
        request_id=pick(body, "接单请求号", "请求号", "request_id", "requestId"),
        operator=pick(body, "操作方", "operator"),
    )
    return _ok(info["message"], entry, **{k: v for k, v in info.items() if k != "message"})


@router.post("/{handoff_no}/accept", summary="按交接编号确认接车（路径形式，幂等）")
@router.post("/{handoff_no}/confirm", summary="按交接编号确认接车（别名 /confirm）")
def accept_by_no(handoff_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, info = svc.accept(
        handoff_no=handoff_no,
        carrier=pick(body, "承运商", "carrier"),
        request_id=pick(body, "接单请求号", "请求号", "request_id", "requestId"),
        operator=pick(body, "操作方", "operator"),
    )
    return _ok(info["message"], entry, **{k: v for k, v in info.items() if k != "message"})


@router.post("/{handoff_no}/return", summary="承运商交还交接（临时拒单）")
@router.post("/{handoff_no}/reject", summary="承运商临时拒单/交还（别名 /reject）")
def return_by_no(handoff_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, info = svc.give_back(
        handoff_no=handoff_no,
        reason=pick(body, "交还原因", "拒单原因", "原因", "reason", default="") or "",
        carrier=pick(body, "承运商", "carrier"),
        operator=pick(body, "操作方", "operator"),
    )
    return _ok(info["message"], entry, **{k: v for k, v in info.items() if k != "message"})


@router.post("/release", summary="调度按交接单核验放行，关联唯一运单")
@router.post("/dispatch", summary="调度按交接单核验放行（别名 /dispatch）")
def release(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, info = svc.release(
        handoff_no=pick(body, "交接编号", "编号", "改派交接编号", "handoff_no", "handoffNo", "no"),
        entry_id=pick(body, "id", "交接单id"),
        vehicle=pick(body, "车辆编号", "车牌", "vehicle", "plate", default="") or "",
        operator=pick(body, "调度员", "负责人", "操作方", "operator") or "调度",
        request_id=pick(body, "放行请求号", "请求号", "request_id", "requestId"),
        dispatch_time=pick(body, "发车时间", "调度时间", "dispatch_time"),
    )
    return _ok(info["message"], entry, **{k: v for k, v in info.items() if k != "message"})


@router.post("/{handoff_no}/release", summary="按交接编号调度放行（路径形式）")
@router.post("/{handoff_no}/dispatch", summary="按交接编号调度放行（别名 /dispatch）")
def release_by_no(handoff_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, info = svc.release(
        handoff_no=handoff_no,
        vehicle=pick(body, "车辆编号", "车牌", "vehicle", "plate", default="") or "",
        operator=pick(body, "调度员", "负责人", "operator") or "调度",
        request_id=pick(body, "放行请求号", "请求号", "request_id"),
        dispatch_time=pick(body, "发车时间", "dispatch_time"),
    )
    return _ok(info["message"], entry, **{k: v for k, v in info.items() if k != "message"})


@router.post("/{handoff_no}/depart", summary="确认发车（之后改派不得重新归属运单）")
def depart_by_no(handoff_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, info = svc.mark_departed(
        handoff_no=handoff_no,
        operator=pick(body, "调度员", "负责人", "operator") or "调度",
        at=pick(body, "发车时间", "实际发车时间", "at"),
    )
    return _ok(info["message"], entry, **{k: v for k, v in info.items() if k != "message"})


@router.get("/query", summary="按交接编号查询原处理结果（断线恢复）")
def query(编号: str | None = None, handoff_no: str | None = None, no: str | None = None) -> dict[str, Any]:
    code = 编号 or handoff_no or no
    _entry, view = svc.query_by_no(code)
    return {"ok": True, "message": "查询成功", "result": view}


@router.get("/by-no/{handoff_no}", summary="按交接编号查询交接单与原处理结果")
def query_by_no(handoff_no: str) -> dict[str, Any]:
    _entry, view = svc.query_by_no(handoff_no)
    return {"ok": True, "message": "查询成功", "result": view}


@router.get("/shipment/{shipment_id}/current", summary="查询某运输需求当前有效交接与应接车承运商")
def current_for_shipment(shipment_id: str) -> dict[str, Any]:
    current = svc.current_handoff(shipment_id)
    if current is None:
        return {"ok": True, "message": "该需求尚无交接单", "result": None}
    _entry, view = svc.query_by_no(current["交接编号"])
    return {"ok": True, "message": "查询成功", "result": view}


@router.get("/shipment/{shipment_id}/matrix", summary="汇总交错流转下两家承运商实际可执行的动作")
def action_matrix(shipment_id: str) -> dict[str, Any]:
    return {"ok": True, "message": "动作矩阵", "result": svc.action_matrix(shipment_id)}


# 让 HandoffError 在路由层也能被统一转换（main 中另有全局处理器）。
__all__ = ["router", "svc"]
