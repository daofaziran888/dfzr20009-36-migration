"""结构化考评结果领域服务。

结构化结果是评分文字迁移后的权威版本，关键约束：
- 只允许同一学员（apprentice_id 一致）的同一原考评（source_assessment_id）转出；
- 评分更正生成新版本，旧版本冻结（current=False）但保留可回查，不删除、不改分；
- 同一原考评至多一份 current 且「已确认」的定案；
- 不可解析（待复核）或迁移中的结果不能确认定案，也不会被评级申报采信；
- 确认定案时回写原考评状态与定案快照，保证两侧一致。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.domain.score_text import parse_score_text
from app.store import store


class AssessmentResultService(BaseModuleService):
    MODULE = "assessment_result"
    ENTITY = "结构化考评结果"
    OPERATION_TERM = "提交更正"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "结构化评分", "结构化等级", "评分原文", "考评日期",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["结构化评分", "结构化等级"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "提交更正": "待确认",
        "提交确认": "待确认",
        "确认定案": "已确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---------- 登记 / 更正 ----------

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 结构化结果与原考评分属两个模块，使用两个顺序事务，避免跨模块写丢失。
        with store.edit(self.MODULE):
            entry, errors = self._create_entry(values)
        if entry is None:
            return None, errors
        with store.edit("assessment"):
            source = store.find("assessment", entry["source_assessment_id"])
            if source is not None:
                # 原考评进入迁移在途状态，旧入口不得在结构化结果确认前办结。
                source["migration_state"] = "migrating"
        return entry, []

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        source_id = values.get("source_assessment_id")
        if source_id is None:
            return None, ["结构化考评结果必须由同一学员的原考评转出，缺少原考评ID"]
        try:
            source_id = int(source_id)
        except (TypeError, ValueError):
            return None, [f"原考评ID {source_id} 非法"]

        source = store.find("assessment", source_id)
        if source is None:
            return None, [f"原考评 {source_id} 不存在，无法转出结构化结果"]

        apprentice_id = values.get("apprentice_id")
        try:
            apprentice_id = int(apprentice_id) if apprentice_id is not None else None
        except (TypeError, ValueError):
            apprentice_id = None
        # 同一身份：只允许同一学员原考评转成同一身份的结构化结果。
        if apprentice_id != source.get("apprentice_id"):
            return None, [
                "迁移只允许同一学员的原考评转成同一身份的结构化结果，学员身份不一致"
            ]
        apprentice = store.find("apprentice", apprentice_id) if apprentice_id is not None else None
        if apprentice is None:
            return None, [f"参评学员ID {apprentice_id} 不存在"]

        rows = store.rows(self.MODULE)

        # 同一原考评只允许一份在用（current）结果。
        # 在途（未确认）案件允许直接提交更正，旧版本冻结为历史；
        # 已定案案件也允许再更正，但同一案始终只保留一份 current 定案，
        # 重复定案由确认动作的唯一约束拦截。
        current = next(
            (r for r in rows
             if r.get("source_assessment_id") == source_id and r.get("current")),
            None,
        )

        raw_text = str(values.get("评分原文") or source.get("评分结果") or "").strip()
        parsed = parse_score_text(raw_text)
        # 显式传入的结构化分数优先（新版入口由考评老师录入）。
        explicit_score = values.get("structured_score")
        score: int | None = parsed["structured_score"]
        if explicit_score not in (None, ""):
            try:
                score = int(explicit_score)
            except (TypeError, ValueError):
                return None, [f"结构化分数 {explicit_score} 非法"]
            if not 0 <= score <= 100:
                return None, ["结构化分数须在 0~100 之间"]
        grade = values.get("structured_grade") or parsed["structured_grade"]
        result = values.get("result") or parsed["result"]
        parse_status = parsed["parse_status"]

        # 冻结同一原考评的旧版本：保留原文与分数供历史回查，不再作为当前结果。
        for row in rows:
            if row.get("source_assessment_id") == source_id and row.get("current"):
                row["current"] = False
                row["migration_status"] = "已被更正"
                row["备注说明"] = f"{row.get('备注说明', '')}；已被更正版本替代".strip("；")

        version = max(
            (int(r.get("version", 1)) for r in rows
             if r.get("source_assessment_id") == source_id),
            default=0,
        ) + 1
        supersedes_id = current["id"] if current is not None else None
        entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1

        entry = {
            "id": entry_id,
            "status": "待确认",
            "pending": True,
            "abnormal": False,
            "结构化评分": f"{score}分" if score is not None else "待复核",
            "结构化等级": grade or "待复核",
            "评分原文": raw_text,
            "考评日期": values.get("考评日期") or source.get("考评日期", ""),
            "登记编号": values.get("登记编号") or f"ASRE-{source_id:04d}-V{version}",
            "负责人": values.get("负责人") or source.get("负责人", ""),
            "生效版本": "v2.0",
            "备注说明": values.get("备注说明")
            or ("评分更正新版本" if supersedes_id is not None else "结构化转出"),
            "apprentice_id": apprentice_id,
            "source_assessment_id": source_id,
            "structured_score": score,
            "structured_grade": grade,
            "result": result,
            "parse_status": parse_status,
            "migration_status": "待复核" if parse_status == "unparseable" else "迁移中",
            "version": version,
            "supersedes_id": supersedes_id,
            "current": True,
            "迁移来源": "新版入口更正" if supersedes_id is not None else "新版入口",
        }
        rows.append(entry)
        return entry, []

    # ---------- 状态流转 ----------

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            outcome = self._run_action(entry_id, action)
        if outcome[0] is None:
            return outcome
        # 确认定案后在独立事务回写原考评，保证原考评与结构化结果一致。
        if action == "确认定案":
            source_id = outcome[0].get("source_assessment_id")
            finalized = outcome[0]
            with store.edit("assessment"):
                source = store.find("assessment", source_id)
                if source is not None:
                    source["status"] = "已确认"
                    source["pending"] = False
                    source["result"] = finalized.get("result")
                    source["migration_state"] = "finalized"
                    source["finalized_result_id"] = finalized["id"]
                    source["定案结构化分数"] = finalized.get("structured_score")
        return outcome

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action == "确认定案":
            if not entry.get("current"):
                return None, "该结构化结果已被更正版本替代，不能再确认定案"
            if entry.get("parse_status") == "unparseable":
                return None, "评分原文无法解析，已保留待复核，不能自动记为通过或零分，须人工复核后再定案"
            if entry.get("result") == "pending" or entry.get("structured_score") is None:
                return None, "结构化评分尚未确认，须等结构化结果确认后再定案"
            source_id = entry.get("source_assessment_id")
            duplicate = next(
                (r for r in store.rows(self.MODULE)
                 if r.get("source_assessment_id") == source_id
                 and r.get("id") != entry_id
                 and r.get("status") == "已确认"
                 and r.get("current")),
                None,
            )
            if duplicate is not None:
                return None, f"原考评 {source_id} 已有定案结构化结果（ID {duplicate['id']}），同一案只保留一份定案"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS

        if action == "确认定案":
            entry["migration_status"] = "已定案"
            entry["定案分数"] = entry.get("structured_score")
            entry["定案结果"] = entry.get("result")
        return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["passed"] = sum(
            1 for r in rows if r.get("result") == "pass" and r.get("current"))
        base["unparseable"] = sum(
            1 for r in rows if r.get("parse_status") == "unparseable")
        base["finalized"] = sum(
            1 for r in rows if r.get("status") == "已确认" and r.get("current"))
        return base
