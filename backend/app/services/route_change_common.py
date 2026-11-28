"""改线版本公共工具：版本快照、站位安排比较与“是否已实地作业”判定。

这些函数只读写内存仓库，不承载状态流转；状态流转仍在各领域服务里完成。
调用方必须自己持有 ``store.transaction()`` 锁，避免读到一半新一半旧的站位。
"""
from __future__ import annotations

from typing import Any

from app.store import store

# 一次“站位安排”包含的字段。恢复只改这些计划性字段，实际作业字段单独保存。
ARRANGEMENT_FIELDS: tuple[str, ...] = (
    "站位编号",
    "经纬度坐标",
    "水深数据",
    "采样类型",
    "计划作业时间",
    "作业资格",
)

# 实际作业凭据字段：恢复未来安排时绝对不能倒改这些字段。
WORK_RECORD_FIELDS: tuple[str, ...] = (
    "实际作业坐标",
    "原作业坐标",
    "实际作业时间",
    "作业记录编号",
)


def version_rows(voyage_no: str) -> list[dict[str, Any]]:
    """按航次取版本历史，按版本号升序返回。"""
    rows = [
        v for v in store.route_change_versions()
        if str(v.get("航次编号")) == str(voyage_no)
    ]
    return sorted(rows, key=lambda v: int(v.get("version", 0)))


def find_version(voyage_no: str, version: int | str | None) -> dict[str, Any] | None:
    """精确查找某个航次的某个改线版本。"""
    if version is None:
        return None
    for row in version_rows(voyage_no):
        if int(row.get("version", 0)) == int(version):
            return row
    return None


def previous_version(voyage_no: str, version: int | str) -> dict[str, Any] | None:
    """取该改线版本之前最近的一个版本，作为撤回后的恢复依据。"""
    target = int(version)
    candidates = [
        row for row in version_rows(voyage_no)
        if int(row.get("version", 0)) < target
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda row: int(row.get("version", 0)))


def snapshot_map(version: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """把版本里的站位快照转成 {站位编号: 快照}。"""
    if not version:
        return {}
    result: dict[str, dict[str, Any]] = {}
    for item in version.get("站位快照", []) or []:
        code = str(item.get("站位编号", "")).strip()
        if code:
            result[code] = dict(item)
    return result


def arrangement_from_snapshot(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """从版本快照中抽出安排字段。"""
    snapshot = snapshot or {}
    return {field: snapshot.get(field) for field in ARRANGEMENT_FIELDS}


def arrangement_of_station(row: dict[str, Any]) -> dict[str, Any]:
    """从站位记录中抽出安排字段。"""
    return {field: row.get(field) for field in ARRANGEMENT_FIELDS}


def same_arrangement(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """比较两份安排是否等价（只比较计划性字段）。"""
    for field in ARRANGEMENT_FIELDS:
        if field == "站位编号":
            continue
        if str(left.get(field) or "") != str(right.get(field) or ""):
            return False
    return True


def station_rows(voyage_no: str) -> list[dict[str, Any]]:
    """取某航次的全部站位记录。

    注意：不同航次可能有同号站位（如甲的 S14 与乙的 S14），所有恢复动作都必须
    先用航次编号过滤，再按站位编号定位，禁止只按站位编号跨航次修改。
    """
    return [
        row for row in store.rows("station_deploy")
        if str(row.get("航次编号")) == str(voyage_no)
    ]


def find_station(voyage_no: str, station_code: str) -> dict[str, Any] | None:
    for row in station_rows(voyage_no):
        if str(row.get("站位编号")) == str(station_code):
            return row
    return None


def find_station_by_id(entry_id: int) -> dict[str, Any] | None:
    return store.find("station_deploy", entry_id)


def is_worked(row: dict[str, Any] | None) -> bool:
    """判断站位是否已经实地作业。

    只要存在实际作业时间或实际作业坐标，就视为作业已发生；此时改线撤回只能
    记录“下次安排”，不能把作业坐标倒改成旧安排。
    """
    if not row:
        return False
    if str(row.get("status")) == "已作业":
        return True
    return bool(row.get("实际作业时间")) or bool(row.get("实际作业坐标"))


def work_coordinate(row: dict[str, Any] | None) -> str:
    """返回已作业站位的原始作业坐标（优先实际作业坐标）。"""
    if not row:
        return ""
    return str(
        row.get("实际作业坐标")
        or row.get("原作业坐标")
        or row.get("经纬度坐标")
        or ""
    )
