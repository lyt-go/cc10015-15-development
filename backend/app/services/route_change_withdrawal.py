"""改线撤回回执领域服务：调查队撤回某次航次改线，并核算哪些已布设站位可恢复、
哪些仍得由领队复核。

设计要点：
* 一次撤回只作用于回执所属航次，航次内按站位编号定位；禁止跨航次复原同号站位。
* 改线版本历史独立保存，撤回后旧版本（如第一次改线）仍保留为历史依据。
* 恢复只改“未来安排”字段，已实地作业的坐标保留在原作业记录中，绝不倒改。
* 受理、发布都在 ``store.transaction()`` 内完成；发布失败整批回滚，不留下
  一半新站位、一半旧站位的中间态。
* 重复送同一撤回请求（断线重连）返回同一批受影响站位，已恢复的站位直接跳过。
"""
from __future__ import annotations

import copy
import time
from typing import Any

from app.services.base import BaseModuleService
from app.services.route_change_common import (
    arrangement_from_snapshot,
    find_station,
    find_version,
    is_worked,
    previous_version,
    same_arrangement,
    snapshot_map,
    station_rows,
    version_rows,
    work_coordinate,
)
from app.store import store

RESTORE_MODULE = "station_restore_request"
LATE_REVIEW_MODULE = "station_late_review"

# 受影响站位的稳定排序，保证重送请求返回同一批站位。
def _station_sort_key(code: str) -> tuple:
    digits = "".join(ch for ch in code if ch.isdigit())
    prefix = "".join(ch for ch in code if not ch.isdigit())
    return (prefix, int(digits) if digits else 0, code)


class RouteChangeWithdrawalService(BaseModuleService):
    MODULE = "route_change_withdrawal"
    ENTITY = "改线撤回回执"
    OPERATION_TERM = "受理撤回"
    LIST_FIELDS = [
        "撤回编号", "航次编号", "撤回改线版本", "改线名称", "申请人", "申请时间",
        "回执状态", "可恢复站位", "待复核站位", "恢复说明", "备注说明",
    ]
    REQUIRED_FIELDS = ["航次编号", "撤回改线版本", "申请人"]
    STATUS_ORDER = ["待受理", "复核中", "已发布", "已退回"]
    ACTION_RULES = {"受理撤回": "复核中", "发布结论": "已发布", "退回撤回": "已退回"}
    NEGATIVE_ACTIONS = ["退回撤回"]

    # ------------------------------------------------------------------
    # 登记：同一航次同一改线版本的撤回请求只建一张回执，重送返回原回执。
    # ------------------------------------------------------------------
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        voyage = str(values.get("航次编号") or "").strip()
        version = str(values.get("撤回改线版本") or "").strip()
        with store.transaction():
            existing = self._find_receipt(voyage, version)
            if existing is not None:
                existing["重送次数"] = int(existing.get("重送次数", 0)) + 1
                return existing, []

            rows = store.rows(self.MODULE)
            entry_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
            entry: dict[str, Any] = {
                "id": entry_id,
                "撤回编号": f"WDRW-{entry_id:04d}",
                "航次编号": voyage,
                "撤回改线版本": version,
                "申请人": values.get("申请人"),
                "申请时间": values.get("申请时间"),
                "备注说明": values.get("备注说明"),
                "status": "待受理",
                "pending": True,
                "abnormal": False,
            }
            for field in self.LIST_FIELDS:
                if field not in entry:
                    entry[field] = values.get(field)
            entry["撤回编号"] = entry.get("撤回编号") or f"WDRW-{entry_id:04d}"
            entry["关联改线版本"] = version
            entry["batch_key"] = f"{voyage}:{version}"
            entry["受影响站位"] = []
            entry["可恢复站位"] = ""
            entry["待复核站位"] = ""
            entry["恢复说明"] = "待受理"
            entry["晚到复核"] = ""
            entry["复核是否采用"] = ""
            entry["下次安排说明"] = ""
            entry["重送次数"] = 0
            rows.append(entry)
            return entry, []

    def _find_receipt(self, voyage: str, version: str) -> dict[str, Any] | None:
        for row in store.rows(self.MODULE):
            if (str(row.get("航次编号")) == voyage
                    and str(row.get("撤回改线版本")) == str(version)):
                return row
        return None

    # ------------------------------------------------------------------
    # 动作分派
    # ------------------------------------------------------------------
    def run_action(
        self, entry_id: int, action: str, params: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        params = params or {}

        if action == "受理撤回":
            return self._accept(entry)
        if action == "登记晚到复核":
            return self._register_late_review(entry, params)
        if action == "发布结论":
            return self._publish(entry)
        if action == "退回撤回":
            return self._reject(entry)

        # 其余动作回落到通用状态机（当前没有）
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        return None, f"动作「{action}」请使用改线撤回专用接口办理"

    # ------------------------------------------------------------------
    # 受理：核算受影响站位，生成恢复请求；重复受理返回同一批站位。
    # ------------------------------------------------------------------
    def _accept(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") == "已退回":
            return None, "回执已退回，不能受理"
        if entry.get("status") == "已发布":
            return entry, (
                "撤回结论已发布（重送返回同一批受影响站位："
                f"{self._codes(entry.get('受影响站位') or [])}）"
            )
        if entry.get("status") == "复核中":
            affected = entry.get("受影响站位") or []
            return entry, (
                f"撤回已受理（重送返回同一批受影响站位："
                f"{self._codes(affected)}）"
            )

        voyage = str(entry.get("航次编号") or "")
        version = str(entry.get("撤回改线版本") or "")
        current = find_version(voyage, version)
        if current is None:
            return None, f"航次「{voyage}」不存在第 {version} 次改线，无法撤回"
        prev = previous_version(voyage, version)
        if prev is None:
            return None, f"航次「{voyage}」第 {version} 次改线没有更早版本，无法确定恢复依据"

        current_map = snapshot_map(current)
        prev_map = snapshot_map(prev)

        batch_key = entry.get("batch_key") or f"{voyage}:{version}"

        with store.transaction():
            # 双重检查：并发送来的第二个受理请求在锁内看到复核中，返回同一批站位，
            # 不会重复生成恢复请求。
            if entry.get("status") == "复核中" and entry.get("受影响站位"):
                return entry, (
                    "撤回已受理（重送返回同一批受影响站位："
                    f"{self._codes(entry.get('受影响站位') or [])}）"
                )
            # 若上次受理中途失败、只写了一半恢复请求，先清理本回执的半成品再重建。
            existing = self._requests_for(entry)
            if existing:
                keep_ids = {int(r["id"]) for r in existing}
                store.rows(RESTORE_MODULE)[:] = [
                    r for r in store.rows(RESTORE_MODULE)
                    if int(r.get("id", 0)) not in keep_ids
                ]

            affected: list[dict[str, Any]] = []
            restorable: list[str] = []
            review_codes: list[str] = []
            unchanged: list[str] = []

            for station in sorted(station_rows(voyage), key=lambda r: _station_sort_key(str(r.get("站位编号", "")))):
                code = str(station.get("站位编号", ""))
                if code not in current_map:
                    continue
                next_snapshot = prev_map.get(code)
                next_arr = arrangement_from_snapshot(next_snapshot)

                if next_snapshot is None:
                    category = "待复核"
                    reason = "更早版本没有该站位安排，需领队确认恢复口径"
                elif same_arrangement(arrangement_from_snapshot(current_map[code]), next_arr):
                    category = "无需恢复"
                    reason = "两版安排一致，无需改动"
                elif is_worked(station):
                    category = "待复核"
                    reason = "已完成实地作业，原作业坐标保留，恢复只能记录下次安排"
                else:
                    category = "可恢复"
                    reason = "未作业，可按更早版本恢复未来安排"

                if category == "无需恢复":
                    unchanged.append(code)
                    continue

                request = self._build_restore_request(
                    entry=entry,
                    station=station,
                    category=category,
                    reason=reason,
                    next_version=int(prev.get("version", 0)),
                    next_arr=next_arr,
                    batch_key=batch_key,
                )
                self._append_request(request)

                affected.append({
                    "站位编号": code,
                    "航次编号": voyage,
                    "分类": category,
                    "原因": reason,
                    "恢复状态": request["恢复状态"],
                    "恢复来源版本": request["恢复来源版本"],
                    "原经纬度坐标": request.get("原经纬度坐标", ""),
                    "原作业坐标": request.get("原作业坐标", ""),
                    "下次经纬度坐标": request.get("下次经纬度坐标", ""),
                    "下次计划作业时间": request.get("下次计划作业时间", ""),
                })
                if category == "可恢复":
                    restorable.append(code)
                else:
                    review_codes.append(code)

            entry["status"] = "复核中"
            entry["pending"] = True
            entry["abnormal"] = False
            entry["可恢复站位"] = "、".join(restorable)
            entry["待复核站位"] = "、".join(review_codes)
            entry["无需恢复站位"] = "、".join(unchanged)
            entry["受影响站位"] = affected
            entry["恢复说明"] = (
                f"可恢复 {len(restorable)} 个、待领队复核 {len(review_codes)} 个；"
                f"恢复依据为第 {prev.get('version')} 次改线"
            )
            entry["恢复依据版本"] = int(prev.get("version", 0))
            entry["恢复依据名称"] = prev.get("改线名称", "")
            entry["历史依据保留"] = [v.get("version") for v in version_rows(voyage)]
            entry["其他航次同号站位"] = self._other_voyage_same_codes(voyage, affected)
            entry["受理时间"] = entry.get("申请时间") or ""
            entry["pending"] = True

        return entry, (
            f"撤回已受理：可恢复站位 {self._codes(restorable)}，"
            f"待领队复核站位 {self._codes(review_codes)}"
        )

    def _build_restore_request(
        self,
        *,
        entry: dict[str, Any],
        station: dict[str, Any],
        category: str,
        reason: str,
        next_version: int,
        next_arr: dict[str, Any],
        batch_key: str,
    ) -> dict[str, Any]:
        rows = store.rows(RESTORE_MODULE)
        req_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        worked = is_worked(station)
        return {
            "id": req_id,
            "关联回执": int(entry["id"]),
            "回执编号": entry.get("撤回编号", ""),
            "航次编号": entry.get("航次编号", ""),
            "站位编号": station.get("站位编号", ""),
            "分类": category,
            "恢复状态": "待恢复" if category == "可恢复" else "待复核",
            "恢复来源版本": next_version,
            "恢复依据": reason,
            "原作业资格": next_arr.get("作业资格") or station.get("作业资格", ""),
            "原经纬度坐标": station.get("经纬度坐标", ""),
            "原作业坐标": work_coordinate(station) if worked else "",
            "下次经纬度坐标": next_arr.get("经纬度坐标", ""),
            "下次水深数据": next_arr.get("水深数据", ""),
            "下次采样类型": next_arr.get("采样类型", ""),
            "下次计划作业时间": next_arr.get("计划作业时间", ""),
            "下次作业资格": next_arr.get("作业资格") or station.get("作业资格", ""),
            "是否已实地作业": worked,
            "补交是否采用": "",
            "备注说明": reason,
            "batch_key": batch_key,
            "status": "待恢复" if category == "可恢复" else "待复核",
            "pending": True,
            "abnormal": False,
        }

    def _append_request(self, request: dict[str, Any]) -> None:
        store.rows(RESTORE_MODULE).append(request)

    # ------------------------------------------------------------------
    # 晚到复核：与撤回同到，记录是否采用以及下一次用哪个安排。
    # ------------------------------------------------------------------
    def _register_late_review(
        self, entry: dict[str, Any], params: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") == "已退回":
            return None, "回执已退回，不能登记复核"
        if entry.get("status") == "待受理":
            return None, "请先受理撤回，再登记晚到复核"

        voyage = str(entry.get("航次编号") or "")
        codes = self._normalise_codes(
            params.get("涉及站位")
            or params.get("站位编号")
            or entry.get("待复核站位")
            or entry.get("可恢复站位")
            or ""
        )
        if not codes:
            return None, "晚到复核缺少涉及站位"

        decision = str(params.get("复核结论") or "").strip()
        adopted = decision in ("采用", "已采用", "采用补交", "是", "true", "True") or bool(
            params.get("是否采用")
        )
        if not decision:
            decision = "采用" if adopted else "不采用"

        leader = params.get("领队") or params.get("复核人") or ""
        submitted = params.get("补交内容") or params.get("补交说明") or ""
        next_arrangements = params.get("下次安排") or {}
        next_summary = params.get("下次安排说明") or ""

        # 断线重送同一份晚到复核：不重复建记录，直接回放原结论。
        existing_review = self._find_late_review(entry, codes, decision)
        if existing_review is not None:
            entry["晚到复核"] = "、".join(codes)
            entry["复核是否采用"] = "是" if existing_review.get("是否采用") else "否"
            entry["复核结论"] = existing_review.get("复核结论", decision)
            entry["复核领队"] = existing_review.get("领队", leader)
            entry["下次安排说明"] = (
                existing_review.get("下次安排说明") or entry.get("下次安排说明")
                or self._next_summary(entry, codes)
            )
            return entry, (
                f"晚到复核已登记（重送回放原结论）：{entry['晚到复核']}，"
                f"补交{'已采用' if existing_review.get('是否采用') else '未采用'}"
            )

        with store.transaction():
            review_rows = store.rows(LATE_REVIEW_MODULE)
            review_id = max((int(r.get("id", 0)) for r in review_rows), default=0) + 1
            review = {
                "id": review_id,
                "关联回执": int(entry["id"]),
                "回执编号": entry.get("撤回编号", ""),
                "航次编号": voyage,
                "涉及站位": "、".join(codes),
                "补交内容": submitted,
                "复核结论": decision,
                "是否采用": adopted,
                "领队": leader,
                "复核时间": params.get("复核时间") or "",
                "下次安排说明": next_summary,
                "备注说明": params.get("备注说明") or "",
                "status": "已采用" if adopted else "未采用",
                "pending": False,
                "abnormal": not adopted,
            }
            review_rows.append(review)

            # 更新受影响站位的复核状态与下次安排
            for request in self._requests_for(entry):
                if str(request.get("站位编号")) not in codes:
                    continue
                request["补交是否采用"] = "是" if adopted else "否"
                explicit = self._arrangement_for_code(next_arrangements, request["站位编号"])
                if explicit:
                    request["下次经纬度坐标"] = explicit.get(
                        "经纬度坐标", request.get("下次经纬度坐标", ""))
                    request["下次水深数据"] = explicit.get(
                        "水深数据", request.get("下次水深数据", ""))
                    request["下次采样类型"] = explicit.get(
                        "采样类型", request.get("下次采样类型", ""))
                    request["下次计划作业时间"] = explicit.get(
                        "计划作业时间", request.get("下次计划作业时间", ""))
                    if explicit.get("作业资格"):
                        request["下次作业资格"] = explicit["作业资格"]
                if adopted and request.get("恢复状态") == "待复核":
                    # 领队已复核：保留原作业坐标，只允许走“下次安排”。
                    request["恢复状态"] = "已复核"
                    request["status"] = "已复核"
                    request["pending"] = False
                    request["复核结论"] = "采用补交"
                elif not adopted and request.get("恢复状态") == "待复核":
                    # 领队明确不采用补交：回执可继续发布，但该站位不自动恢复，
                    # 保持原安排并标记需重新提交复核。
                    request["复核结论"] = "不采用补交"
                    request["复核人"] = leader
                    request["恢复状态"] = "复核不采用"
                    request["status"] = "复核不采用"
                    request["pending"] = True
                    request["备注说明"] = "领队不采用补交，站位保持原安排，需重新提交复核"

            entry["晚到复核"] = "、".join(codes)
            entry["复核是否采用"] = "是" if adopted else "否"
            entry["复核结论"] = decision
            entry["复核领队"] = leader
            entry["下次安排说明"] = next_summary or self._next_summary(entry, codes)
            entry["晚到复核时间"] = review.get("复核时间", "")
            entry["pending"] = True

        return entry, (
            f"晚到复核已登记：{entry['晚到复核']}，"
            f"补交{'已采用' if adopted else '未采用'}，"
            f"下一次安排：{entry['下次安排说明']}"
        )

    def _find_late_review(
        self, entry: dict[str, Any], codes: list[str], decision: str
    ) -> dict[str, Any] | None:
        wanted = set(codes)
        for review in self.late_reviews(entry["id"]):
            existing_codes = set(
                part.strip()
                for part in str(review.get("涉及站位", "")).split("、")
                if part.strip()
            )
            if existing_codes == wanted and str(review.get("复核结论", "")) == decision:
                return review
        return None

    def _arrangement_for_code(self, arrangements: Any, code: str) -> dict[str, Any] | None:
        if isinstance(arrangements, dict):
            value = arrangements.get(code)
            return value if isinstance(value, dict) else None
        if isinstance(arrangements, list):
            for item in arrangements:
                if isinstance(item, dict) and str(item.get("站位编号")) == code:
                    return item
        return None

    def _next_summary(self, entry: dict[str, Any], codes: list[str]) -> str:
        parts = []
        for request in self._requests_for(entry):
            if str(request.get("站位编号")) in codes:
                parts.append(
                    f"{request['站位编号']}→{request.get('下次经纬度坐标', '')}"
                    f"（第{request.get('恢复来源版本')}次改线，"
                    f"计划 {request.get('下次计划作业时间', '')}）"
                )
        return "；".join(parts) or "按撤回依据版本执行"

    # ------------------------------------------------------------------
    # 发布结论：整批恢复，失败整批回滚，已恢复站位跳过。
    # ------------------------------------------------------------------
    def _publish(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") == "已退回":
            return None, "回执已退回，不能发布结论"
        if entry.get("status") == "待受理":
            return None, "请先受理撤回，再发布结论"
        if entry.get("status") == "已发布":
            return entry, (
                f"撤回结论已发布（重送返回同一批受影响站位："
                f"{self._codes(entry.get('受影响站位') or [])}）"
            )

        voyage = str(entry.get("航次编号") or "")
        requests = self._requests_for(entry)

        unresolved = [
            r for r in requests
            if r.get("恢复状态") == "待复核" and not r.get("复核结论")
        ]
        if unresolved:
            return None, (
                "以下站位仍需领队复核，不能发布结论："
                + "、".join(str(r.get("站位编号")) for r in unresolved)
            )

        retryable = [r for r in requests if r.get("恢复状态") in ("待恢复", "恢复失败")]

        with store.transaction():
            # 整批快照：任何一步失败都回滚，绝不留下半新半旧。
            station_snapshot = {int(r["id"]): copy.deepcopy(r) for r in station_rows(voyage)}
            request_snapshot = {int(r["id"]): copy.deepcopy(r) for r in requests}
            entry_snapshot = copy.deepcopy(entry)

            failed: list[dict[str, Any]] = []
            for request in retryable:
                ok, message = self._apply_restore_request(request, voyage)
                if not ok:
                    request["恢复状态"] = "恢复失败"
                    request["status"] = "恢复失败"
                    request["失败原因"] = message
                    request["pending"] = True
                    failed.append({"站位编号": request["站位编号"], "原因": message})
                else:
                    # 已作业站位在 _apply_restore_request 内会被标为已复核，
                    # 这里按实际结果落状态，不能一律写成已恢复。
                    request["恢复状态"] = request.get("恢复状态") or "已恢复"
                    request["status"] = request.get("恢复状态")
                    request["pending"] = False
                    request["恢复时间"] = time.strftime("%Y-%m-%d %H:%M:%S")

            if failed:
                # 回滚站位与请求，只保留失败标记，避免半发布。
                self._restore_snapshot(
                    entry, station_snapshot, request_snapshot, entry_snapshot)
                for request in self._requests_for(entry):
                    match = next(
                        (f for f in failed if f["站位编号"] == request.get("站位编号")), None)
                    if match is not None:
                        request["恢复状态"] = "恢复失败"
                        request["status"] = "恢复失败"
                        request["失败原因"] = match["原因"]
                        request["pending"] = True
                entry["status"] = "复核中"
                entry["pending"] = True
                entry["abnormal"] = True
                entry["未恢复站位"] = "、".join(f["站位编号"] for f in failed)
                entry["恢复说明"] = (
                    "发布失败，整批维持原安排（不留下半新半旧）："
                    + "；".join(f["站位编号"] + "：" + f["原因"] for f in failed)
                )
                entry["待续办站位"] = "、".join(
                    r["站位编号"] for r in requests if r.get("恢复状态") == "待恢复"
                )
                return None, (
                    f"撤回结论未发布：{'、'.join(f['站位编号'] for f in failed)} 恢复失败，"
                    "整批保持原安排；可继续办理未恢复站位后再发布"
                )

            # 已复核的作业站位只写“下次安排”，不动原作业坐标。
            for request in requests:
                if request.get("恢复状态") == "已复核":
                    self._apply_next_arrangement_only(request, voyage)

            # 未作业站位的暂存安排整批生效，发布那一刻才切换，不存在半新半旧。
            self._commit_staged(voyage)

            entry["status"] = "已发布"
            entry["pending"] = False
            entry["abnormal"] = False
            entry["发布结论"] = "已撤回并恢复可恢复站位，已作业站位保留原作业记录"
            entry["恢复说明"] = self._publish_summary(entry, requests)
            entry["未恢复站位"] = ""
            entry["受影响站位"] = [
                {
                    **item,
                    "恢复状态": self._request_status(entry, item["站位编号"]),
                    "下次经纬度坐标": self._request_next_coord(entry, item["站位编号"]),
                }
                for item in (entry.get("受影响站位") or [])
            ]
            entry["历史依据保留"] = [v.get("version") for v in version_rows(voyage)]

        return entry, (
            f"撤回结论已发布：{entry.get('恢复说明', '')}；"
            f"历史依据保留第 {entry.get('历史依据保留', [])} 次改线"
        )

    def _apply_restore_request(
        self, request: dict[str, Any], voyage: str
    ) -> tuple[bool, str]:
        code = str(request.get("站位编号") or "")
        station = find_station(voyage, code)
        if station is None:
            return False, f"站位 {code} 不在航次「{voyage}」的布设清单中"
        if str(station.get("航次编号")) != voyage:
            return False, f"站位 {code} 属于航次「{station.get('航次编号')}」，禁止跨航次恢复"
        if request.get("恢复状态") == "已恢复":
            return True, "已恢复，无需再次改动"
        if not str(request.get("下次经纬度坐标") or "").strip():
            return False, f"站位 {code} 缺少恢复依据坐标"

        if is_worked(station):
            # 已实地作业：原坐标属于作业记录，恢复未来安排不得倒改。
            self._apply_next_arrangement_only(request, voyage)
            request["恢复状态"] = "已复核"
            request["status"] = "已复核"
            request["pending"] = False
            request["恢复时间"] = time.strftime("%Y-%m-%d %H:%M:%S")
            return True, "已作业站位保留原作业坐标，仅登记下次安排"

        # 未作业站位：只暂存“待生效安排”，发布结论时才整批落到当前安排，
        # 避免撤回尚未发布时同一次作业指派读到半新半旧的站位。
        station["待生效经纬度坐标"] = request.get("下次经纬度坐标", "")
        station["待生效水深数据"] = request.get("下次水深数据", "")
        station["待生效采样类型"] = request.get("下次采样类型", "")
        station["待生效计划作业时间"] = request.get("下次计划作业时间", "")
        station["待生效作业资格"] = request.get("下次作业资格", "")
        station["待生效安排版本"] = request.get("恢复来源版本")
        station["待生效回执编号"] = request.get("回执编号")
        station["恢复状态"] = "待生效"
        station["恢复回执编号"] = request.get("回执编号")
        request["恢复状态"] = "已恢复"
        request["status"] = "已恢复"
        request["恢复时间"] = time.strftime("%Y-%m-%d %H:%M:%S")
        return True, "已暂存更早版本的未来安排，发布结论时生效"

    def _commit_staged(self, voyage: str) -> list[str]:
        """发布时把暂存的未来安排整批落到当前安排，一次性生效。"""
        committed: list[str] = []
        for station in station_rows(voyage):
            if station.get("恢复状态") != "待生效":
                continue
            station["经纬度坐标"] = station.get("待生效经纬度坐标") or station.get("经纬度坐标")
            if station.get("待生效水深数据"):
                station["水深数据"] = station["待生效水深数据"]
            if station.get("待生效采样类型"):
                station["采样类型"] = station["待生效采样类型"]
            if station.get("待生效计划作业时间"):
                station["计划作业时间"] = station["待生效计划作业时间"]
            if station.get("待生效作业资格"):
                station["作业资格"] = station["待生效作业资格"]
            station["当前安排版本"] = station.get("待生效安排版本")
            station["恢复状态"] = "已恢复"
            station["plan_changed"] = False
            station["下次安排版本"] = station.get("待生效安排版本")
            station["下次安排说明"] = (
                f"按第{station.get('待生效安排版本')}次改线恢复，"
                f"计划 {station.get('待生效计划作业时间', '')}"
            )
            for key in (
                "待生效经纬度坐标", "待生效水深数据", "待生效采样类型",
                "待生效计划作业时间", "待生效作业资格", "待生效安排版本",
                "待生效回执编号",
            ):
                station.pop(key, None)
            committed.append(str(station.get("站位编号")))
        return committed

    def _apply_next_arrangement_only(self, request: dict[str, Any], voyage: str) -> None:
        """只写下次安排，不触碰经纬度坐标与实际作业记录。"""
        station = find_station(voyage, str(request.get("站位编号") or ""))
        if station is None:
            return
        station["下次安排版本"] = request.get("恢复来源版本")
        station["下次经纬度坐标"] = request.get("下次经纬度坐标", "")
        station["下次水深数据"] = request.get("下次水深数据", "")
        station["下次采样类型"] = request.get("下次采样类型", "")
        station["下次计划作业时间"] = request.get("下次计划作业时间", "")
        station["下次作业资格"] = request.get("下次作业资格", "")
        station["下次安排说明"] = (
            f"第{request.get('恢复来源版本')}次改线，计划 {request.get('下次计划作业时间', '')}"
        )
        station["恢复回执编号"] = request.get("回执编号")
        if request.get("补交是否采用"):
            station["补交是否采用"] = request["补交是否采用"]

    def _restore_snapshot(
        self,
        entry: dict[str, Any],
        station_snapshot: dict[int, dict[str, Any]],
        request_snapshot: dict[int, dict[str, Any]],
        entry_snapshot: dict[str, Any],
    ) -> None:
        for row in store.rows("station_deploy"):
            before = station_snapshot.get(int(row.get("id", 0)))
            if before is not None:
                row.clear()
                row.update(copy.deepcopy(before))
        for row in store.rows(RESTORE_MODULE):
            before = request_snapshot.get(int(row.get("id", 0)))
            if before is not None:
                row.clear()
                row.update(copy.deepcopy(before))
        entry.clear()
        entry.update(copy.deepcopy(entry_snapshot))

    def _publish_summary(self, entry: dict[str, Any], requests: list[dict[str, Any]]) -> str:
        restored = [r["站位编号"] for r in requests if r.get("恢复状态") == "已恢复"]
        reviewed = [r["站位编号"] for r in requests if r.get("恢复状态") == "已复核"]
        pending = [r["站位编号"] for r in requests if r.get("恢复状态") == "待复核"]
        parts = []
        if restored:
            parts.append(f"已恢复 {self._codes(restored)}")
        if reviewed:
            parts.append(f"已作业仅登记下次安排 {self._codes(reviewed)}")
        if pending:
            parts.append(f"仍需领队复核 {self._codes(pending)}")
        return "；".join(parts) or "无需恢复"

    def _reject(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") == "已发布":
            return None, "已发布的撤回结论不能退回"
        entry["status"] = "已退回"
        entry["pending"] = False
        entry["abnormal"] = True
        entry["恢复说明"] = "撤回申请已退回，站位保持原安排"
        return entry, "撤回申请已退回"

    # ------------------------------------------------------------------
    # 查询辅助
    # ------------------------------------------------------------------
    def _requests_for(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            row for row in store.rows(RESTORE_MODULE)
            if int(row.get("关联回执", 0)) == int(entry.get("id", 0))
        ]

    def _other_voyage_same_codes(
        self, voyage: str, affected: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for item in affected:
            code = item["站位编号"]
            for other in store.rows("station_deploy"):
                if (str(other.get("航次编号")) != voyage
                        and str(other.get("站位编号")) == code):
                    result.append({
                        "站位编号": code,
                        "航次编号": other.get("航次编号"),
                        "经纬度坐标": other.get("经纬度坐标"),
                        "说明": "仅登记，撤回不得改动该航次同号站位",
                    })
        return result

    def _request_status(self, entry: dict[str, Any], code: str) -> str:
        for request in self._requests_for(entry):
            if str(request.get("站位编号")) == code:
                return str(request.get("恢复状态", ""))
        return ""

    def _request_next_coord(self, entry: dict[str, Any], code: str) -> str:
        for request in self._requests_for(entry):
            if str(request.get("站位编号")) == code:
                return str(request.get("下次经纬度坐标", ""))
        return ""

    def _codes(self, items: Any) -> str:
        if isinstance(items, str):
            return items
        if not items:
            return "无"
        parts = []
        for item in items:
            if isinstance(item, dict):
                parts.append(str(item.get("站位编号", "")))
            else:
                parts.append(str(item))
        return "、".join(part for part in parts if part) or "无"

    def _normalise_codes(self, value: Any) -> list[str]:
        if isinstance(value, (list, tuple)):
            return [str(v).strip() for v in value if str(v).strip()]
        return [
            part.strip()
            for part in str(value).replace(",", "、").replace("，", "、").split("、")
            if part.strip()
        ]

    # ------------------------------------------------------------------
    # 回查
    # ------------------------------------------------------------------
    def affected_stations(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        return {
            "回执": entry.get("撤回编号"),
            "航次编号": entry.get("航次编号"),
            "撤回改线版本": entry.get("撤回改线版本"),
            "回执状态": entry.get("status"),
            "受影响站位": copy.deepcopy(entry.get("受影响站位") or []),
            "可恢复站位": entry.get("可恢复站位", ""),
            "待复核站位": entry.get("待复核站位", ""),
            "恢复依据版本": entry.get("恢复依据版本"),
            "历史依据保留": entry.get("历史依据保留", []),
            "其他航次同号站位": copy.deepcopy(entry.get("其他航次同号站位") or []),
            "晚到复核": entry.get("晚到复核", ""),
            "复核是否采用": entry.get("复核是否采用", ""),
            "下次安排说明": entry.get("下次安排说明", ""),
        }

    def restore_requests(self, entry_id: int) -> list[dict[str, Any]]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return []
        return [copy.deepcopy(r) for r in self._requests_for(entry)]

    def late_reviews(self, entry_id: int) -> list[dict[str, Any]]:
        return [
            copy.deepcopy(row) for row in store.rows(LATE_REVIEW_MODULE)
            if int(row.get("关联回执", 0)) == int(entry_id)
        ]

    def completed_work(self, entry_id: int) -> dict[str, Any] | None:
        """供调查队回查：本航次已实地作业的站位及其原作业记录。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        voyage = str(entry.get("航次编号") or "")
        worked = []
        for station in sorted(
            station_rows(voyage), key=lambda r: _station_sort_key(str(r.get("站位编号", "")))
        ):
            if not is_worked(station):
                continue
            worked.append({
                "站位编号": station.get("站位编号"),
                "航次编号": station.get("航次编号"),
                "状态": station.get("status"),
                "原作业坐标": work_coordinate(station),
                "实际作业坐标": station.get("实际作业坐标", ""),
                "实际作业时间": station.get("实际作业时间", ""),
                "作业记录编号": station.get("作业记录编号", ""),
                "当前计划坐标": station.get("经纬度坐标"),
                "下次安排版本": station.get("下次安排版本"),
                "下次经纬度坐标": station.get("下次经纬度坐标", ""),
                "恢复回执编号": station.get("恢复回执编号", ""),
            })
        return {
            "回执": entry.get("撤回编号"),
            "航次编号": voyage,
            "已完成作业站位": worked,
            "说明": "已作业坐标属于原作业记录，改线撤回不得倒改",
        }

    def versions(self, voyage_no: str | None = None) -> list[dict[str, Any]]:
        rows = version_rows(voyage_no) if voyage_no else list(store.route_change_versions())
        if voyage_no is None:
            rows = sorted(
                rows,
                key=lambda v: (str(v.get("航次编号", "")), int(v.get("version", 0))),
            )
        return [copy.deepcopy(row) for row in rows]

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["cross_reference"] = {
            "pending_restore": sum(
                1 for r in store.rows(RESTORE_MODULE) if r.get("恢复状态") == "待恢复"
            ),
            "pending_review": sum(
                1 for r in store.rows(RESTORE_MODULE) if r.get("恢复状态") == "待复核"
            ),
            "published_receipts": sum(1 for r in rows if r.get("status") == "已发布"),
            "late_reviews": len(store.rows(LATE_REVIEW_MODULE)),
        }
        return base
