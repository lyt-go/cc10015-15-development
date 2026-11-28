"""站位恢复请求领域服务：关联改线撤回回执，逐站办理原作业资格。

* 每条请求都带 ``关联回执``，可通过回执回查整批影响范围。
* 恢复只改未来安排，不触碰已实地作业的坐标。
* 单站失败只把该站标为“恢复失败”，其余站位可继续办理；回执结论在全部
  可恢复站位办完后一次性发布。
"""
from __future__ import annotations

import time
from typing import Any

from app.services.base import BaseModuleService
from app.services.route_change_common import (
    find_station,
    is_worked,
    work_coordinate,
)
from app.store import store

RECEIPT_MODULE = "route_change_withdrawal"


class StationRestoreRequestService(BaseModuleService):
    MODULE = "station_restore_request"
    ENTITY = "站位恢复请求"
    OPERATION_TERM = "办理恢复"
    LIST_FIELDS = [
        "回执编号", "航次编号", "站位编号", "分类", "恢复状态", "恢复来源版本",
        "原作业资格", "下次作业资格", "原经纬度坐标", "原作业坐标",
        "下次经纬度坐标", "下次计划作业时间", "备注说明",
    ]
    REQUIRED_FIELDS = ["回执编号", "站位编号"]
    STATUS_ORDER = ["待恢复", "已恢复", "恢复失败", "待复核", "已复核"]
    ACTION_RULES = {"办理恢复": "已恢复", "标记复核": "已复核"}
    NEGATIVE_ACTIONS = ["标记复核"]

    # ------------------------------------------------------------------
    # 对外动作：办理恢复 / 标记复核
    # ------------------------------------------------------------------
    def run_action(
        self, entry_id: int, action: str, params: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        request = store.find(self.MODULE, entry_id)
        if request is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action in ("办理恢复", "办理原作业资格"):
            return self._restore_one(request)
        if action == "标记复核":
            return self._mark_reviewed(request, params or {})
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    def _receipt(self, request: dict[str, Any]) -> dict[str, Any] | None:
        receipt_id = int(request.get("关联回执", 0) or 0)
        if receipt_id:
            return store.find(RECEIPT_MODULE, receipt_id)
        receipt_no = str(request.get("回执编号") or "")
        return store.find_one_by(RECEIPT_MODULE, "撤回编号", receipt_no)

    def _restore_one(
        self, request: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        if request.get("恢复状态") == "已恢复":
            # 已恢复的站位不重复改动，重送直接返回原结果。
            return request, f"站位 {request.get('站位编号')} 已恢复，无需再次改动"
        if request.get("恢复状态") == "已复核":
            return request, f"站位 {request.get('站位编号')} 已由领队复核，不再自动恢复"
        if request.get("分类") == "待复核" and not request.get("复核结论"):
            return None, f"站位 {request.get('站位编号')} 需领队复核后才能办理"

        receipt = self._receipt(request)
        if receipt is None:
            return None, "关联的改线撤回回执不存在"
        if receipt.get("status") == "已退回":
            return None, "回执已退回，不能办理恢复"
        if receipt.get("status") == "已发布":
            return None, "回执结论已发布，不再逐站办理"

        voyage = str(request.get("航次编号") or receipt.get("航次编号") or "")
        code = str(request.get("站位编号") or "")
        station = find_station(voyage, code)
        if station is None:
            request["恢复状态"] = "恢复失败"
            request["status"] = "恢复失败"
            request["失败原因"] = f"站位 {code} 不在航次「{voyage}」的布设清单中"
            request["pending"] = True
            return request, request["失败原因"]

        if str(station.get("航次编号")) != voyage:
            request["恢复状态"] = "恢复失败"
            request["status"] = "恢复失败"
            request["失败原因"] = "禁止跨航次恢复同号站位"
            request["pending"] = True
            return request, request["失败原因"]

        if not str(request.get("下次经纬度坐标") or "").strip():
            request["恢复状态"] = "恢复失败"
            request["status"] = "恢复失败"
            request["失败原因"] = "缺少恢复依据坐标"
            request["pending"] = True
            return request, request["失败原因"]

        with store.transaction():
            if is_worked(station):
                # 已作业：保留原作业记录，只登记下次安排。
                request["原作业坐标"] = work_coordinate(station)
                self._write_next_arrangement(station, request)
                request["恢复状态"] = "已复核"
                request["status"] = "已复核"
                request["pending"] = False
                request["恢复时间"] = time.strftime("%Y-%m-%d %H:%M:%S")
                return request, "已作业站位保留原作业坐标，仅登记下次安排"

            # 未作业：只暂存待生效安排，回执发布结论时才整批生效。
            station["待生效经纬度坐标"] = request.get("下次经纬度坐标", "")
            station["待生效水深数据"] = request.get("下次水深数据", "")
            station["待生效采样类型"] = request.get("下次采样类型", "")
            station["待生效计划作业时间"] = request.get("下次计划作业时间", "")
            station["待生效作业资格"] = request.get("下次作业资格", "")
            station["待生效安排版本"] = request.get("恢复来源版本")
            station["待生效回执编号"] = request.get("回执编号")
            station["恢复状态"] = "待生效"
            station["恢复回执编号"] = request.get("回执编号")
            station["plan_changed"] = False

            request["恢复状态"] = "已恢复"
            request["status"] = "已恢复"
            request["pending"] = False
            request["失败原因"] = ""
            request["恢复时间"] = time.strftime("%Y-%m-%d %H:%M:%S")

        return request, f"站位 {code} 已暂存第{request.get('恢复来源版本')}次改线的未来安排，待回执发布时生效"

    def _write_next_arrangement(
        self, station: dict[str, Any], request: dict[str, Any]
    ) -> None:
        station["下次安排版本"] = request.get("恢复来源版本")
        station["下次经纬度坐标"] = request.get("下次经纬度坐标", "")
        station["下次水深数据"] = request.get("下次水深数据", "")
        station["下次采样类型"] = request.get("下次采样类型", "")
        station["下次计划作业时间"] = request.get("下次计划作业时间", "")
        station["下次作业资格"] = request.get("下次作业资格", "")
        station["下次安排说明"] = (
            f"第{request.get('恢复来源版本')}次改线，"
            f"计划 {request.get('下次计划作业时间', '')}"
        )
        station["恢复回执编号"] = request.get("回执编号")

    def _mark_reviewed(
        self, request: dict[str, Any], params: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        if request.get("恢复状态") == "已恢复":
            return None, "站位已恢复，无需再标记复核"
        adopted = bool(params.get("是否采用")) or str(params.get("复核结论", "")) in (
            "采用", "已采用", "是", "true", "True")
        request["补交是否采用"] = "是" if adopted else "否"
        request["复核人"] = params.get("领队") or params.get("复核人") or ""
        request["复核结论"] = "采用补交" if adopted else "不采用补交"
        if adopted:
            request["恢复状态"] = "已复核"
            request["status"] = "已复核"
            request["pending"] = False
        else:
            request["pending"] = True
        return request, (
            f"站位 {request.get('站位编号')} 复核完成："
            f"{'采用' if adopted else '不采用'}补交"
        )

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def by_receipt(self, receipt_id: int) -> list[dict[str, Any]]:
        return [
            dict(row) for row in store.rows(self.MODULE)
            if int(row.get("关联回执", 0)) == int(receipt_id)
        ]

    def unrecovered(self, receipt_id: int) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self.by_receipt(receipt_id)
            if row.get("恢复状态") in ("待恢复", "恢复失败")
        ]
