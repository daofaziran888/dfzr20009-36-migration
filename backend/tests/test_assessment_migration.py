"""考核评分文字迁移到结构化结果的端到端规则测试。

覆盖：
- 启动迁移：文字解析为结构化分数/等级，无法解析保留待复核，不自动通过或零分；
- 同一学员身份约束：只允许同一原考评、同一学员转出/更正；
- 86 分在途案件：新版入口提交 90 分更正，旧入口在结构化确认前不得办结；
- 定案唯一：同一案只有一份 current 已定案，重启归一化幂等；
- 评级申报：只采信可确认的结构化结果，迁移中/待复核不能定案新申请；
- 历史回查：已定案评级可回查原 86 分证据，更正不篡改历史。
"""
from __future__ import annotations

import json
import pytest
import sqlite3
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from app.store import store
from app.seed import SEED_ROWS
from app.domain.score_text import parse_score_text

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = f"{tmpdir}/test_workbench.sqlite3"
    monkeypatch.setenv("WORKBENCH_DB", db_path)

    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(p))
    db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
    db.executemany(
        "INSERT OR IGNORE INTO modules VALUES (?,?)",
        [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
    )
    db.commit()
    db.close()

    store.path = p
    store.active.set(None)
    store.__init__()
    yield


def current_result(source_id: int) -> dict:
    rows = [
        r for r in store.rows("assessment_result")
        if r.get("source_assessment_id") == source_id and r.get("current")
    ]
    assert len(rows) == 1
    return rows[0]


# ==================== 1. 评分文字解析 ====================

def test_parser_handles_all_text_shapes():
    assert parse_score_text("优秀(92分)") == {
        "structured_score": 92, "structured_grade": "优秀",
        "result": "pass", "parse_status": "parsed"}
    assert parse_score_text("良好(86分)")["structured_score"] == 86
    assert parse_score_text("不合格(55分)")["result"] == "fail"
    assert parse_score_text("合格(60分)")["result"] == "pass"
    parsed = parse_score_text("评委意见另附，暂无结论")
    assert parsed["parse_status"] == "unparseable"
    assert parsed["result"] == "unparseable"
    assert parsed["structured_score"] is None
    pending = parse_score_text("待评定")
    assert pending["result"] == "pending" and pending["structured_score"] is None


def test_unparseable_text_never_becomes_pass_or_zero():
    """无法解析的原文保留待复核，结构化分数不得自动变成 0 或通过。"""
    with store.edit("assessment"):
        rows = store.rows("assessment")
        entry_id = max(int(r["id"]) for r in rows) + 1
        rows.append({
            "id": entry_id, "status": "待确认", "pending": True, "abnormal": False,
            "考核项目": "评语模糊考核", "参评学员": "王小明",
            "评分结果": "表现尚可，具体分数见纸质材料",
            "考评日期": "2025-06-01", "登记编号": "ASSE-X",
            "负责人": "李宗仁", "生效版本": "v1.0", "备注说明": "",
            "apprentice_id": 1, "result": "pending",
        })
    store.__init__()  # 重新触发迁移

    migrated = [
        r for r in store.rows("assessment_result")
        if r.get("source_assessment_id") == entry_id
    ]
    assert len(migrated) == 1
    record = migrated[0]
    assert record["parse_status"] == "unparseable"
    assert record["migration_status"] == "待复核"
    assert record["structured_score"] is None
    assert record["result"] == "unparseable"

    # 待复核结果不能确认定案。
    resp = client.post(f"/api/assessment_result/{record['id']}/actions",
                       json={"action": "确认定案"})
    assert resp.json()["ok"] is False
    assert "待复核" in resp.json()["message"]


# ==================== 2. 启动迁移与幂等 ====================

def test_startup_migration_creates_structured_results_for_legacy_rows():
    assessments = store.rows("assessment")
    results = store.rows("assessment_result")
    assert len(results) == len(assessments)

    # 86 分在途案件被解析为 86 分、良好、通过、当前在用但未定案。
    record = current_result(6)
    assert record["structured_score"] == 86
    assert record["structured_grade"] == "良好"
    assert record["result"] == "pass"
    assert record["apprentice_id"] == 6
    assert record["current"] is True
    assert record["status"] == "待确认"
    assert record["评分原文"] == "良好(86分)"


def test_migration_is_idempotent_across_restart():
    before = store.rows("assessment_result")
    store.__init__()
    store.__init__()
    after = store.rows("assessment_result")
    assert len(after) == len(before)
    # 每个原考评仍恰好一份 current。
    for source_id in {r["source_assessment_id"] for r in after}:
        currents = [r for r in after
                    if r.get("source_assessment_id") == source_id and r.get("current")]
        assert len(currents) == 1


# ==================== 3. 同一学员身份约束 ====================

def test_correction_rejects_different_apprentice_identity():
    """更正只允许同一学员的同一身份，跨学员转出被拒绝。"""
    resp = client.post("/api/assessment_result", json={"values": {
        "结构化评分": "90分", "结构化等级": "优秀",
        "评分原文": "优秀(90分)", "source_assessment_id": 6,
        "apprentice_id": 1,  # 与原考评学员 6 不一致
    }})
    assert resp.json()["ok"] is False
    assert "同一学员" in resp.json()["message"]


def test_correction_requires_existing_source_assessment():
    resp = client.post("/api/assessment_result", json={"values": {
        "结构化评分": "90分", "结构化等级": "优秀",
        "source_assessment_id": 999, "apprentice_id": 6,
    }})
    assert resp.json()["ok"] is False
    assert "原考评" in resp.json()["message"]


# ==================== 4. 86→90 更正与旧入口办结拦截 ====================

def test_correction_90_freezes_86_and_blocks_legacy_finalization():
    # 旧入口在更正前尝试继续原评议并办结：此时结构化结果待确认，必须被拦截。
    early = client.post("/api/assessment/6/actions", json={"action": "确认考评"})
    assert early.json()["ok"] is False
    assert "结构化结果确认" in early.json()["message"]

    # 新版入口由考评老师提交 90 分更正。
    correction = client.post("/api/assessment_result", json={"values": {
        "结构化评分": "90", "结构化等级": "优秀",
        "评分原文": "优秀(90分)", "source_assessment_id": 6,
        "apprentice_id": 6,
    }})
    assert correction.json()["ok"] is True
    new_record = correction.json()["entry"]
    assert new_record["structured_score"] == 90
    assert new_record["version"] == 2
    assert new_record["supersedes_id"] is not None
    assert new_record["current"] is True
    assert new_record["status"] == "待确认"

    # 旧 86 分版本被冻结但保留可回查。
    old_versions = [
        r for r in store.rows("assessment_result")
        if r.get("source_assessment_id") == 6
    ]
    frozen = [r for r in old_versions if not r["current"]]
    assert len(frozen) == 1 and frozen[0]["structured_score"] == 86
    assert frozen[0]["migration_status"] == "已被更正"

    # 更正后旧入口仍不能办结：90 分结构化结果尚未确认。
    blocked = client.post("/api/assessment/6/actions", json={"action": "确认考评"})
    assert blocked.json()["ok"] is False
    assert "结构化结果确认" in blocked.json()["message"]

    # 确认 90 分结构化结果定案。
    finalized = client.post(
        f"/api/assessment_result/{new_record['id']}/actions",
        json={"action": "确认定案"})
    assert finalized.json()["ok"] is True
    assert finalized.json()["entry"]["定案分数"] == 90

    # 原考评被回写为已确认，分数与结构化定案一致。
    source = store.find("assessment", 6)
    assert source["status"] == "已确认"
    assert source["migration_state"] == "finalized"
    assert source["定案结构化分数"] == 90

    # 同一案只有一份 current 已定案。
    all_versions = [r for r in store.rows("assessment_result")
                    if r.get("source_assessment_id") == 6]
    current = [r for r in all_versions if r["current"]]
    assert len(current) == 1 and current[0]["id"] == new_record["id"]
    confirmed = [r for r in all_versions
                 if r["status"] == "已确认" and r["current"]]
    assert len(confirmed) == 1


def test_duplicate_finalization_is_rejected():
    """同一原考评不允许两份实际定案。"""
    correction = client.post("/api/assessment_result", json={"values": {
        "结构化评分": "90", "结构化等级": "优秀",
        "评分原文": "优秀(90分)", "source_assessment_id": 6,
        "apprentice_id": 6,
    }})
    new_id = correction.json()["entry"]["id"]
    assert client.post(f"/api/assessment_result/{new_id}/actions",
                       json={"action": "确认定案"}).json()["ok"] is True

    # 再提交一版更正并尝试定案，旧 current 已确认——允许生成新版本但只有新版可定案，
    # 旧版已被冻结，重复对旧版定案必须失败。
    second = client.post("/api/assessment_result", json={"values": {
        "结构化评分": "95", "结构化等级": "优秀",
        "评分原文": "优秀(95分)", "source_assessment_id": 6,
        "apprentice_id": 6,
    }})
    assert second.json()["ok"] is True
    frozen_old = client.post(f"/api/assessment_result/{new_id}/actions",
                             json={"action": "确认定案"})
    assert frozen_old.json()["ok"] is False
    assert "替代" in frozen_old.json()["message"]


# ==================== 5. 评级申报只认可确认的结构化结果 ====================

def test_review_blocked_while_structured_result_migrating():
    # 为学员 6 建一笔评级申报，迁移中不能定案。
    created = client.post("/api/review", json={"values": {
        "申报级别": "省级非遗传承人", "技艺类别": "景德镇青花",
        "推荐单位": "江西省文旅厅", "apprentice_id": 6,
    }})
    review_id = created.json()["entry"]["id"]

    resp = client.post(f"/api/review/{review_id}/actions", json={"action": "提交申报"})
    assert resp.json()["ok"] is False
    assert "迁移确认中" in resp.json()["message"]

    # 完成 90 分更正并定案后，新申请才能按可确认结构化结果定案。
    correction = client.post("/api/assessment_result", json={"values": {
        "结构化评分": "90", "结构化等级": "优秀",
        "评分原文": "优秀(90分)", "source_assessment_id": 6,
        "apprentice_id": 6,
    }})
    new_id = correction.json()["entry"]["id"]
    assert client.post(f"/api/assessment_result/{new_id}/actions",
                       json={"action": "确认定案"}).json()["ok"] is True

    done = client.post(f"/api/review/{review_id}/actions", json={"action": "提交申报"})
    assert done.json()["ok"] is True
    entry = done.json()["entry"]
    assert entry["assessment_result_id"] == new_id
    assert entry["assessment_id"] == 6
    assert entry["定案结构化分数"] == 90


def test_historical_finalized_review_remains_and_keeps_86_evidence():
    """已停在迁移中的原案件补齐新成绩后继续；历史定案仍可回查 86 分。"""
    # 先把 86 分版本定案，模拟更正前已经办结的历史案件。
    first = current_result(6)
    assert client.post(f"/api/assessment_result/{first['id']}/actions",
                       json={"action": "确认定案"}).json()["ok"] is True

    review = client.post("/api/review", json={"values": {
        "申报级别": "市级非遗传承人", "技艺类别": "景德镇青花",
        "推荐单位": "景德镇市文旅局", "apprentice_id": 6,
    }})
    review_id = review.json()["entry"]["id"]
    assert client.post(f"/api/review/{review_id}/actions",
                       json={"action": "提交申报"}).json()["ok"] is True
    historical_review = store.find("review", review_id)
    assert historical_review["定案结构化分数"] == 86

    # 之后考评被更正为 90 分：历史定案不被篡改，86 分证据仍可回查。
    correction = client.post("/api/assessment_result", json={"values": {
        "结构化评分": "90", "结构化等级": "优秀",
        "评分原文": "优秀(90分)", "source_assessment_id": 6,
        "apprentice_id": 6,
    }})
    new_id = correction.json()["entry"]["id"]
    assert client.post(f"/api/assessment_result/{new_id}/actions",
                       json={"action": "确认定案"}).json()["ok"] is True

    # 历史评级仍是已确认，关联的是 86 分那版结构化结果。
    historical_review = store.find("review", review_id)
    assert historical_review["status"] == "已确认"
    old_result = store.find("assessment_result", historical_review["assessment_result_id"])
    assert old_result["structured_score"] == 86
    assert old_result["评分原文"] == "良好(86分)"

    # 当前在用结果已是 90 分，且全案只有一份 current 定案。
    latest = current_result(6)
    assert latest["id"] == new_id and latest["structured_score"] == 90
    finals = [r for r in store.rows("assessment_result")
              if r.get("source_assessment_id") == 6
              and r["status"] == "已确认" and r["current"]]
    assert len(finals) == 1


# ==================== 6. 新登记考评自动转出结构化结果 ====================

def test_new_assessment_spawns_structured_result_and_requires_confirmation():
    resp = client.post("/api/assessment", json={"values": {
        "考核项目": "新增实操考核", "参评学员": "王小明",
        "评分结果": "优秀(88分)", "apprentice_id": 1,
    }})
    assert resp.json()["ok"] is True
    assessment_id = resp.json()["entry"]["id"]

    record = current_result(assessment_id)
    assert record["structured_score"] == 88
    assert record["apprentice_id"] == 1
    assert record["status"] == "待确认"

    # 结构化结果确认前旧入口办结被拦截。
    blocked = client.post(f"/api/assessment/{assessment_id}/actions",
                          json={"action": "确认考评"})
    assert blocked.json()["ok"] is False
