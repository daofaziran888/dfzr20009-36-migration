"""评级申报领域服务：申报时拉取考核记录，校验学徒考核已通过。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ReviewService(BaseModuleService):
    MODULE = "review"
    ENTITY = "申报材料"
    OPERATION_TERM = "提交申报"
    ACTION_HOLD = None
    LIST_FIELDS = ["申报级别", "技艺类别", "推荐单位", "材料提交日", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["申报级别", "技艺类别", "推荐单位"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交申报": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._run_action(entry_id, action)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 提交申报时核对结构化评分与原始凭据：只认可当前在用、已定案、可解析且通过的结构化结果。
        if action == "提交申报":
            apprentice_id = entry.get("apprentice_id")
            if apprentice_id:
                apprentice = store.find("apprentice", apprentice_id)
                if apprentice is None:
                    return None, f"关联学徒ID {apprentice_id} 不存在"
                if apprentice.get("status") != "已确认":
                    return None, f"学徒 {apprentice.get('学员姓名', '')} 状态为 {apprentice.get('status', '')}，须先确认学徒记录"
                # 仅采信同一学员、当前在用、已确认定案、可解析且通过的结构化考评结果。
                structured = [
                    r for r in store.rows("assessment_result")
                    if r.get("apprentice_id") == apprentice_id
                    and r.get("current")
                    and r.get("status") == "已确认"
                    and r.get("parse_status") == "parsed"
                    and r.get("result") == "pass"
                ]
                if not structured:
                    in_flight = [
                        r for r in store.rows("assessment_result")
                        if r.get("apprentice_id") == apprentice_id and r.get("current")
                    ]
                    if any(r.get("parse_status") == "unparseable" for r in in_flight):
                        return None, (
                            f"学徒 {apprentice.get('学员姓名', '')} 的考评原文无法解析，"
                            "已保留待复核，不能自动记为通过，须人工复核后再申报"
                        )
                    if any(r.get("status") != "已确认" for r in in_flight):
                        return None, (
                            f"学徒 {apprentice.get('学员姓名', '')} 的结构化考评结果仍在迁移确认中，"
                            "须等结构化结果确认定案后再申报"
                        )
                    return None, f"学徒 {apprentice.get('学员姓名', '')} 没有可确认的结构化考评结果（已通过并定案），无法进行评级申报"
                chosen = max(structured, key=lambda r: int(r.get("version", 1)))
                # 自动关联结构化结果及其原始考评凭据。
                entry["assessment_result_id"] = chosen["id"]
                entry["assessment_id"] = chosen.get("source_assessment_id")
                entry["定案结构化分数"] = chosen.get("structured_score")

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["with_assessment"] = sum(1 for r in rows if r.get("assessment_id"))
        base["with_apprentice"] = sum(1 for r in rows if r.get("apprentice_id"))
        return base