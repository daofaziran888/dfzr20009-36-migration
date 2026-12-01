"""评分结果文字解析：把存量自由文本拆成结构化分数/等级。

解析规则保持确定性，且对无法识别的原文保持保守：
- 能识别分数或等级关键词的，给出结构化结果；
- 「待评定」类文本解析为 pending（待评定，不是零分）；
- 其余无法解析的文本一律返回 unparseable，保留原文待人工复核，
  任何调用方都不得把它自动记为通过或零分。
"""
from __future__ import annotations

import re
from typing import Any

# 顺序敏感：不合格/不及格 必须排在 合格/及格 之前匹配。
GRADE_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("不合格", "不及格"), "fail", "不合格"),
    (("优秀",), "pass", "优秀"),
    (("良好",), "pass", "良好"),
    (("合格", "及格"), "pass", "合格"),
)

PENDING_KEYWORDS = ("待评定", "待考", "待定", "待评分", "暂无", "未评", "未评分")

_SCORE_IN_TEXT = re.compile(r"(\d{1,3})\s*分")
_PURE_SCORE = re.compile(r"\d{1,3}")


def parse_score_text(raw: Any) -> dict[str, Any]:
    """把评分原文解析为结构化片段。

    返回字段：
    - structured_score: int | None
    - structured_grade: str | None（优秀/良好/合格/不合格）
    - result: pass / fail / pending / unparseable
    - parse_status: parsed / unparseable
    """
    text = str(raw or "").strip()

    score: int | None = None
    match = _SCORE_IN_TEXT.search(text)
    if match is None and _PURE_SCORE.fullmatch(text):
        match = _PURE_SCORE.fullmatch(text)
    if match is not None:
        candidate = int(match.group(1))
        if 0 <= candidate <= 100:
            score = candidate

    grade: str | None = None
    result: str | None = None
    for keywords, grade_result, grade_name in GRADE_RULES:
        if any(keyword in text for keyword in keywords):
            result = grade_result
            grade = grade_name
            break

    if result is None and score is not None:
        result = "pass" if score >= 60 else "fail"

    if result is None:
        if not text:
            return {
                "structured_score": None,
                "structured_grade": None,
                "result": "pending",
                "parse_status": "parsed",
            }
        # 明确表达“尚未评定”的文本按待评定处理（不是零分）；
        # 仅整段即待评定措辞时才命中，避免把含“暂无结论”的模糊评语误判。
        if any(text == keyword for keyword in PENDING_KEYWORDS):
            return {
                "structured_score": None,
                "structured_grade": None,
                "result": "pending",
                "parse_status": "parsed",
            }
        # 无法解析：保留原文待复核，不得自动记成通过或零分。
        return {
            "structured_score": None,
            "structured_grade": None,
            "result": "unparseable",
            "parse_status": "unparseable",
        }

    return {
        "structured_score": score,
        "structured_grade": grade,
        "result": result,
        "parse_status": "parsed",
    }
