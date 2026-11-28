# -*- coding: utf-8 -*-
"""改线撤回回执与站位恢复的领域测试。

覆盖：
* 撤回第二次改线时禁止复原乙航次同号站位；
* 旧的第一/二版改线历史在撤回后仍保留；
* 恢复请求关联回执、恢复失败后可继续办理未恢复站位；
* 已实地作业的原作业坐标不被倒改，只登记下次安排；
* 撤回与晚到复核同到时，能认出补交是否采用以及下一次安排；
* 断线重送相同撤回请求返回同一批受影响站位，已恢复站位不重复改动；
* 已发布结论不会留下半新半旧站位；
* 场景串联：甲 S14/S15 晚到复核 + 断线重试，检查 S14 原坐标、S15 下次布设、乙同号站位。
"""
from __future__ import annotations

import pytest

from app.store import store
from app.services.route_change_withdrawal import RouteChangeWithdrawalService
from app.services.station_restore_request import StationRestoreRequestService


@pytest.fixture(autouse=True)
def reset_store():
    store.reset()


def _svc() -> RouteChangeWithdrawalService:
    return RouteChangeWithdrawalService()


def _restore_svc() -> StationRestoreRequestService:
    return StationRestoreRequestService()


def _station(voyage: str, code: str) -> dict:
    for row in store.rows("station_deploy"):
        if row.get("航次编号") == voyage and row.get("站位编号") == code:
            return row
    raise AssertionError(f"找不到 {voyage} 航次 {code} 站位")


def _codes(items) -> set[str]:
    return {str(item["站位编号"]) for item in items}


def _accept_with_late_review() -> dict:
    svc = _svc()
    entry, missing = svc.create_entry(
        {"航次编号": "甲", "撤回改线版本": "2", "申请人": "调查队"}
    )
    assert not missing
    entry, message = svc.run_action(entry["id"], "受理撤回")
    assert entry is not None, message
    return entry


# ----------------------------------------------------------------------
# 1. 撤回甲航次第二次改线：禁止复原乙航次站位
# ----------------------------------------------------------------------
def test_withdrawal_does_not_touch_other_voyage_same_code_stations():
    before_b = {
        (r["航次编号"], r["站位编号"]): dict(r)
        for r in store.rows("station_deploy")
        if r.get("航次编号") == "乙"
    }

    entry = _accept_with_late_review()
    _svc().run_action(
        entry["id"], "登记晚到复核",
        {"涉及站位": "S14、S15", "复核结论": "采用", "领队": "李领队"},
    )
    entry, message = _svc().run_action(entry["id"], "发布结论")
    assert entry is not None, message

    after_b = {
        (r["航次编号"], r["站位编号"]): dict(r)
        for r in store.rows("station_deploy")
        if r.get("航次编号") == "乙"
    }
    assert before_b == after_b, "撤回甲航次不得改动乙航次任何站位"
    # 乙的同号站位仍保持自己的坐标
    assert _station("乙", "S14")["经纬度坐标"] == "19.100N,113.100E"
    assert _station("乙", "S15")["经纬度坐标"] == "19.300N,113.300E"

    # 回执也要记录“其他航次同号站位”，供领队辨认
    other = entry["其他航次同号站位"]
    assert _codes(other) == {"S14", "S15"}
    assert {item["航次编号"] for item in other} == {"乙"}


# ----------------------------------------------------------------------
# 2. 旧的第一/二版改线历史在撤回后仍保留
# ----------------------------------------------------------------------
def test_route_change_history_retained_after_withdrawal():
    entry = _accept_with_late_review()
    _svc().run_action(entry["id"], "登记晚到复核", {"涉及站位": "S14、S15", "复核结论": "采用"})
    entry, message = _svc().run_action(entry["id"], "发布结论")
    assert entry is not None, message

    versions = _svc().versions("甲")
    numbers = [v["version"] for v in versions]
    assert numbers == [1, 2], "第一次和第二次改线的历史依据都要保留"
    assert entry["历史依据保留"] == [1, 2]
    # 第一次改线的快照仍然可读
    first = next(v for v in versions if v["version"] == 1)
    assert any(item["站位编号"] == "S14" for item in first["站位快照"])


# ----------------------------------------------------------------------
# 3. 恢复请求关联回执并办理原作业资格；失败后可继续办理未恢复站位
# ----------------------------------------------------------------------
def test_restore_requests_link_receipt_and_support_partial_retry(monkeypatch):
    entry = _accept_with_late_review()
    receipt_id = entry["id"]
    svc = _svc()
    requests = svc.restore_requests(receipt_id)
    assert {r["站位编号"] for r in requests} == {"S14", "S15"}
    assert all(r["关联回执"] == receipt_id for r in requests), "恢复请求必须关联回执"

    # 让 S15 的恢复临时失败：清空恢复依据坐标（直接改仓库里的请求行）
    s15_row = next(
        r for r in store.rows("station_restore_request") if r["站位编号"] == "S15"
    )
    s15_row["下次经纬度坐标"] = ""

    late = {"涉及站位": "S14、S15", "复核结论": "采用", "领队": "李领队"}
    _svc().run_action(receipt_id, "登记晚到复核", late)
    failed_entry, message = _svc().run_action(receipt_id, "发布结论")
    assert failed_entry is None, "S15 恢复失败时不应发布结论"
    assert "S15" in message

    # 未恢复站位可继续办理
    restore = _restore_svc()
    failed = restore.unrecovered(receipt_id)
    assert {r["站位编号"] for r in failed} == {"S15"}
    # 补上恢复依据后再次办理（改仓库里的请求行，按 id 定位）
    s15_id = next(r["id"] for r in failed if r["站位编号"] == "S15")
    s15_row = store.find("station_restore_request", s15_id)
    s15_row["下次经纬度坐标"] = "18.600N,112.400E"
    request, msg = restore.run_action(s15_id, "办理恢复")
    assert request is not None, msg
    assert request["恢复状态"] == "已恢复"

    # 整批发布
    entry, message = _svc().run_action(receipt_id, "发布结论")
    assert entry is not None, message
    assert entry["status"] == "已发布"
    assert _station("甲", "S15")["经纬度坐标"] == "18.600N,112.400E"


# ----------------------------------------------------------------------
# 4. 已实地作业：原作业坐标不倒改，只记录下次安排
# ----------------------------------------------------------------------
def test_worked_station_keeps_original_coordinates():
    entry = _accept_with_late_review()
    s14 = _station("甲", "S14")
    original_actual = s14["实际作业坐标"]
    original_coord = s14["经纬度坐标"]

    _svc().run_action(entry["id"], "登记晚到复核", {"涉及站位": "S14", "复核结论": "采用"})
    entry, message = _svc().run_action(entry["id"], "发布结论")
    assert entry is not None, message

    s14 = _station("甲", "S14")
    assert s14["实际作业坐标"] == original_actual, "已作业坐标属于原作业记录，不得倒改"
    assert s14["经纬度坐标"] == original_coord
    assert s14["下次经纬度坐标"] == "18.400N,112.200E", "恢复只能记录下一次安排"
    assert s14["下次安排版本"] == 1

    # 调查队回查能拿到原作业坐标
    completed = _svc().completed_work(entry["id"])
    s14_work = next(w for w in completed["已完成作业站位"] if w["站位编号"] == "S14")
    assert s14_work["原作业坐标"] == original_actual
    assert s14_work["当前计划坐标"] == original_coord


# ----------------------------------------------------------------------
# 5. 撤回与晚到复核同到：补交是否采用 + 下一次安排可辨认
# ----------------------------------------------------------------------
def test_late_review_records_adoption_and_next_arrangement():
    entry = _accept_with_late_review()
    entry, message = _svc().run_action(
        entry["id"], "登记晚到复核",
        {
            "涉及站位": "S14、S15",
            "补交内容": "S14 补交作业记录；S15 补交布设时间",
            "复核结论": "采用",
            "领队": "李领队",
            "下次安排说明": "S14 下次 18.400N,112.200E；S15 下次 18.600N,112.400E",
        },
    )
    assert entry is not None, message
    assert entry["复核是否采用"] == "是"
    assert entry["晚到复核"] == "S14、S15"
    assert "S14 下次" in entry["下次安排说明"]

    reviews = _svc().late_reviews(entry["id"])
    assert len(reviews) == 1
    assert reviews[0]["是否采用"] is True
    assert reviews[0]["领队"] == "李领队"

    requests = _svc().restore_requests(entry["id"])
    assert all(r["补交是否采用"] == "是" for r in requests)

    # 不采用时也要能辨认
    entry2, msg2 = _svc().run_action(
        entry["id"], "登记晚到复核",
        {"涉及站位": "S15", "复核结论": "不采用", "领队": "李领队"},
    )
    assert entry2 is not None, msg2
    assert entry2["复核是否采用"] == "否"


# ----------------------------------------------------------------------
# 6. 断线重送相同撤回请求：返回同一批受影响站位，已恢复不重复改
# ----------------------------------------------------------------------
def test_replayed_withdrawal_returns_same_affected_stations():
    svc = _svc()
    first, _ = svc.create_entry({"航次编号": "甲", "撤回改线版本": "2", "申请人": "调查队"})
    first, message = svc.run_action(first["id"], "受理撤回")
    assert first is not None, message
    first_codes = _codes(first["受影响站位"])

    # 模拟断线：重送同一个登记 + 受理请求
    replay, missing = svc.create_entry(
        {"航次编号": "甲", "撤回改线版本": "2", "申请人": "调查队"}
    )
    assert not missing
    assert replay["id"] == first["id"], "同一航次同一版本只应有一张回执"
    replay, message = svc.run_action(replay["id"], "受理撤回")
    assert replay is not None, message
    assert _codes(replay["受影响站位"]) == first_codes
    assert replay.get("重送次数", 0) >= 1

    # 恢复 S15 后，重发发布请求不应重复改动已恢复站位
    svc.run_action(replay["id"], "登记晚到复核", {"涉及站位": "S14、S15", "复核结论": "采用"})
    published, message = svc.run_action(replay["id"], "发布结论")
    assert published is not None, message
    s15_after_publish = _station("甲", "S15")["经纬度坐标"]

    replay_publish, message = svc.run_action(replay["id"], "发布结论")
    assert replay_publish is not None, message
    assert _station("甲", "S15")["经纬度坐标"] == s15_after_publish


# ----------------------------------------------------------------------
# 7. 已发布结论不留半新半旧
# ----------------------------------------------------------------------
def test_published_conclusion_has_no_mixed_state():
    entry = _accept_with_late_review()
    # 尚未复核 S14 时不得发布，避免出现“半个新 S15 + 半个旧 S14”
    blocked, message = _svc().run_action(entry["id"], "发布结论")
    assert blocked is None
    assert "S14" in message

    # 受理后、发布前，站位安排保持原样（不提前改动）
    assert _station("甲", "S15")["经纬度坐标"] == "18.700N,112.500E"
    assert _station("甲", "S15")["计划作业时间"] == "2026-10-22"

    _svc().run_action(entry["id"], "登记晚到复核", {"涉及站位": "S14", "复核结论": "采用"})
    published, message = _svc().run_action(entry["id"], "发布结论")
    assert published is not None, message
    assert published["status"] == "已发布"

    # 发布后：可恢复的 S15 已是新安排，已作业 S14 计划坐标未变、下次安排有记录
    s15 = _station("甲", "S15")
    s14 = _station("甲", "S14")
    assert s15["经纬度坐标"] == "18.600N,112.400E"
    assert s15["计划作业时间"] == "2026-10-16"
    assert s14["经纬度坐标"] == "18.500N,112.300E"
    assert s14["下次经纬度坐标"] == "18.400N,112.200E"
    # 没有残留的待生效字段
    assert "待生效经纬度坐标" not in s15


# ----------------------------------------------------------------------
# 8. 端到端场景：甲 S14/S15 晚到复核 + 断线重试
# ----------------------------------------------------------------------
def test_scenario_jia_s14_s15_with_late_review_and_reconnect():
    svc = _svc()
    receipt, missing = svc.create_entry(
        {"航次编号": "甲", "撤回改线版本": "2", "申请人": "调查队"}
    )
    assert not missing
    receipt, message = svc.run_action(receipt["id"], "受理撤回")
    assert receipt is not None, message

    # 晚到复核与撤回同到
    receipt, message = svc.run_action(
        receipt["id"], "登记晚到复核",
        {
            "涉及站位": "S14、S15",
            "补交内容": "S14 作业记录、S15 布设记录补交",
            "复核结论": "采用",
            "领队": "李领队",
        },
    )
    assert receipt is not None, message

    # 断线重试：重送发布
    first_publish, message = svc.run_action(receipt["id"], "发布结论")
    assert first_publish is not None, message
    retry_publish, message = svc.run_action(receipt["id"], "发布结论")
    assert retry_publish is not None, message

    # 检查已作业 S14：原坐标不变，下次 S15 布设生效，乙同号站位不变
    s14 = _station("甲", "S14")
    assert s14["实际作业坐标"] == "18.500N,112.300E"
    assert s14["经纬度坐标"] == "18.500N,112.300E"
    assert s14["下次经纬度坐标"] == "18.400N,112.200E"

    s15 = _station("甲", "S15")
    assert s15["经纬度坐标"] == "18.600N,112.400E"
    assert s15["计划作业时间"] == "2026-10-16"
    assert s15["status"] == "已布设"

    assert _station("乙", "S14")["经纬度坐标"] == "19.100N,113.100E"
    assert _station("乙", "S15")["经纬度坐标"] == "19.300N,113.300E"

    # 回执能认出补交采用与下次安排
    assert receipt["复核是否采用"] == "是"
    assert receipt["历史依据保留"] == [1, 2]
    assert _codes(receipt["其他航次同号站位"]) == {"S14", "S15"}


# ----------------------------------------------------------------------
# 9. 退回落路径不影响站位
# ----------------------------------------------------------------------
def test_rejected_withdrawal_leaves_stations_untouched():
    before = {
        (r.get("航次编号"), r["站位编号"]): dict(r)
        for r in store.rows("station_deploy")
    }
    svc = _svc()
    receipt, _ = svc.create_entry({"航次编号": "甲", "撤回改线版本": "2", "申请人": "调查队"})
    receipt, message = svc.run_action(receipt["id"], "受理撤回")
    assert receipt is not None, message
    receipt, message = svc.run_action(receipt["id"], "退回撤回")
    assert receipt is not None, message
    assert receipt["status"] == "已退回"

    after = {
        (r.get("航次编号"), r["站位编号"]): dict(r)
        for r in store.rows("station_deploy")
    }
    assert before == after


# ----------------------------------------------------------------------
# 10. 撤回不存在的改线版本应失败
# ----------------------------------------------------------------------
def test_withdraw_missing_version_fails():
    svc = _svc()
    receipt, _ = svc.create_entry({"航次编号": "甲", "撤回改线版本": "9", "申请人": "调查队"})
    result, message = svc.run_action(receipt["id"], "受理撤回")
    assert result is None
    assert "不存在" in message


# ----------------------------------------------------------------------
# 11. 并发重送受理：只生成一批恢复请求
# ----------------------------------------------------------------------
def test_concurrent_accept_generates_single_batch():
    import concurrent.futures

    svc = _svc()
    receipt, _ = svc.create_entry({"航次编号": "甲", "撤回改线版本": "2", "申请人": "调查队"})
    receipt_id = receipt["id"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [
            executor.submit(svc.run_action, receipt_id, "受理撤回") for _ in range(5)
        ]
        concurrent.futures.wait(futures)

    requests = svc.restore_requests(receipt_id)
    codes = [r["站位编号"] for r in requests]
    assert sorted(codes) == ["S14", "S15"], f"并发受理不应重复生成请求：{codes}"


# ----------------------------------------------------------------------
# 13. 领队不采用补交：回执可发布，但该站位保持原安排
# ----------------------------------------------------------------------
def test_rejected_late_review_keeps_station_unchanged_but_publishes():
    entry = _accept_with_late_review()
    receipt_id = entry["id"]
    s14_before = _station("甲", "S14")["经纬度坐标"]

    _svc().run_action(
        receipt_id, "登记晚到复核",
        {"涉及站位": "S14", "复核结论": "不采用", "领队": "李领队"},
    )
    result, message = _svc().run_action(receipt_id, "发布结论")
    assert result is not None, message
    assert result["status"] == "已发布"
    assert result["复核是否采用"] == "否"

    s14 = _station("甲", "S14")
    assert s14["经纬度坐标"] == s14_before, "不采用补交时已作业站位保持原安排"
    assert s14.get("下次经纬度坐标") in (None, ""), "不采用时不应写入下次安排"
    # 可恢复的 S15 照常恢复
    assert _station("甲", "S15")["经纬度坐标"] == "18.600N,112.400E"
    # 复核结论标记为不采用，领队事后可辨认
    requests = _svc().restore_requests(receipt_id)
    s14_req = next(r for r in requests if r["站位编号"] == "S14")
    assert s14_req["补交是否采用"] == "否"
    assert s14_req["复核结论"] == "不采用补交"

def test_publish_failure_rolls_back_all_stations():
    entry = _accept_with_late_review()
    receipt_id = entry["id"]
    orig = {code: _station("甲", code)["经纬度坐标"] for code in ("S14", "S15")}

    # 人为让 S15 的恢复依据失效，发布时 S15 失败
    s15_row = next(r for r in store.rows("station_restore_request") if r["站位编号"] == "S15")
    s15_row["下次经纬度坐标"] = ""

    _svc().run_action(receipt_id, "登记晚到复核", {"涉及站位": "S14、S15", "复核结论": "采用"})
    result, message = _svc().run_action(receipt_id, "发布结论")
    assert result is None, message

    # 整批保持原安排：S15 没有被改，S14 也没有被“下次安排”
    assert _station("甲", "S15")["经纬度坐标"] == orig["S15"]
    assert _station("甲", "S15").get("下次安排版本") is None
    assert _station("甲", "S14")["经纬度坐标"] == orig["S14"]
    assert _station("甲", "S14").get("下次经纬度坐标") is None
    # 回执仍在复核中，未发布
    assert _svc().get_entry(receipt_id)["status"] == "复核中"
