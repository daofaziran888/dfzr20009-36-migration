"""考核评估领域服务：确认考评后联动更新学徒状态，校验学徒已确认。

旧版读取入口仍保留，但确认考评（办结）必须以结构化考评结果为准：
- 结构化结果待确认 / 迁移中 / 待复核时，旧入口不得把原案办结，须等结构化结果确认；
- 新登记考评会同步转出一份结构化结果，保证两版数据同学员、同身份；
- 结构化结果确认定案后由其服务回写原考评状态。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.domain.score_text import parse_score_text
from app.store import store


class AssessmentService(BaseModuleService):
    MODULE = "assessment"
    ENTITY = "考核记录"
    OPERATION_TERM = "确认考评"
    ACTION_HOLD = None
    LIST_FIELDS = ["考核项目", "参评学员", "评分结果", "考评日期", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["考核项目", "参评学员", "评分结果"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认考评": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 先在考评事务内完成登记，再在独立事务转出结构化结果，避免嵌套写事务。
        with store.edit(self.MODULE):
            entry, errors = self._create_entry(values)
        if entry is None:
            return None, errors
        self._spawn_structured_result(entry)
        return entry, []

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 校验参评学员是否存在且已确认
        apprentice_id = values.get("apprentice_id")
        if apprentice_id is not None:
            aid = int(apprentice_id) if not isinstance(apprentice_id, int) else apprentice_id
            apprentice = store.find("apprentice", aid)
            if apprentice is None:
                return None, [f"参评学员ID {apprentice_id} 不存在"]
            if apprentice.get("status") != "已确认":
                return None, [f"参评学员 {apprentice.get('学员姓名', '')} 状态为 {apprentice.get('status', '')}，须先确认学徒"]
            # 自动填充学员姓名
            values["参评学员"] = apprentice.get("学员姓名", values.get("参评学员", ""))

        entry, errors = super()._create_entry(values)
        if entry is None:
            return None, errors
        # 基类仅保留清单字段，结构化迁移需要同学员身份，这里补齐关联ID。
        if apprentice_id is not None:
            entry["apprentice_id"] = int(apprentice_id)
        entry["migration_state"] = "migrating"
        return entry, []

    @staticmethod
    def _spawn_structured_result(entry: dict[str, Any]) -> None:
        """新登记考评同步转出结构化结果（同一学员、同一原考评）。"""
        parsed = parse_score_text(entry.get("评分结果"))
        with store.edit("assessment_result"):
            rows = store.rows("assessment_result")
            next_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            rows.append(
                {
                    "id": next_id,
                    "status": "待确认",
                    "pending": True,
                    "abnormal": False,
                    "结构化评分": (
                        f"{parsed['structured_score']}分"
                        if parsed["structured_score"] is not None
                        else "待复核"
                    ),
                    "结构化等级": parsed["structured_grade"] or "待复核",
                    "评分原文": entry.get("评分结果", ""),
                    "考评日期": entry.get("考评日期", ""),
                    "登记编号": f"ASRE-{entry['id']:04d}-V1",
                    "负责人": entry.get("负责人", ""),
                    "生效版本": "v2.0",
                    "备注说明": "新登记考评自动转出，待结构化确认",
                    "apprentice_id": entry.get("apprentice_id"),
                    "source_assessment_id": entry["id"],
                    "structured_score": parsed["structured_score"],
                    "structured_grade": parsed["structured_grade"],
                    "result": parsed["result"],
                    "parse_status": parsed["parse_status"],
                    "migration_status": "待复核" if parsed["parse_status"] == "unparseable" else "迁移中",
                    "version": 1,
                    "supersedes_id": None,
                    "current": True,
                    "迁移来源": "新登记自动转出",
                }
            )
        entry["migration_state"] = "migrating"

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 旧读取入口的办结动作：必须等结构化结果确认，不能在更正前抢办结。
        if action == "确认考评":
            structured = self._current_structured_result(entry_id)
            if structured is None:
                return None, "缺少结构化考评结果，须先完成结构化迁移后再办结"
            if structured.get("parse_status") == "unparseable":
                return None, "评分原文无法解析，已保留待复核，不能自动记为通过或零分，须人工复核"
            if structured.get("status") != "已确认":
                return None, (
                    f"结构化考评结果仍为「{structured.get('status')}」，"
                    "应等结构化结果确认定案，不能凭更正前的受理直接办结原案"
                )
            if structured.get("structured_score") is None:
                return None, "结构化评分尚未确认，须等结构化结果确认后再办结"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        if action == "确认考评":
            entry["migration_state"] = "finalized"
        return entry, f"{self.ENTITY}已{action}"

    @staticmethod
    def _current_structured_result(entry_id: int) -> dict[str, Any] | None:
        return next(
            (r for r in store.rows("assessment_result")
             if r.get("source_assessment_id") == entry_id and r.get("current")),
            None,
        )

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["passed"] = sum(1 for r in rows if r.get("result") == "pass")
        base["failed"] = sum(1 for r in rows if r.get("result") == "fail")
        return base
