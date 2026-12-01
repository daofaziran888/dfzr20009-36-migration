"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS
from app.domain.score_text import parse_score_text

ASSESSMENT_RESULT_MODULE = "assessment_result"


def _migrate_legacy_assessments(db: sqlite3.Connection) -> None:
    """把存量评分结果文字迁移为结构化考评结果（幂等）。

    约束：
    - 只允许同一学员（apprentice_id 一致）的原考评转出结构化结果；
    - 不可解析的原文保留为待复核，不自动记通过或零分；
    - 同一原考评只保留一份 current 已定案/在用版本，历史版本冻结可回查；
    - 已存在的迁移结果不会重复生成，重启安全。
    """
    assessments = Store.read(db, "assessment")
    results = Store.read(db, ASSESSMENT_RESULT_MODULE)

    # 启动归一化：同一 source_assessment_id 至多一份 current，取最高版本。
    by_source: dict[int, list[dict]] = {}
    for row in results:
        source_id = row.get("source_assessment_id")
        if source_id is not None:
            by_source.setdefault(int(source_id), []).append(row)
    for siblings in by_source.values():
        latest = max(siblings, key=lambda r: int(r.get("version", 1)))
        for row in siblings:
            row["current"] = row is latest

    current_source_ids = {
        int(row["source_assessment_id"])
        for row in results
        if row.get("source_assessment_id") is not None
    }

    next_id = max((int(row.get("id", 0)) for row in results), default=0) + 1
    now = "迁移转换"
    for assessment in assessments:
        source_id = int(assessment["id"])
        if source_id in current_source_ids:
            continue
        parsed = parse_score_text(assessment.get("评分结果"))
        apprentice_id = assessment.get("apprentice_id")
        results.append(
            {
                "id": next_id,
                "status": assessment.get("status", "草稿"),
                "pending": bool(assessment.get("pending", True)),
                "abnormal": bool(assessment.get("abnormal", False)),
                "结构化评分": (
                    f"{parsed['structured_score']}分"
                    if parsed["structured_score"] is not None
                    else "待复核"
                ),
                "结构化等级": parsed["structured_grade"] or "待复核",
                "评分原文": assessment.get("评分结果", ""),
                "考评日期": assessment.get("考评日期", ""),
                "登记编号": f"ASRE-{source_id:04d}",
                "负责人": assessment.get("负责人", ""),
                "生效版本": "v2.0",
                "备注说明": "存量评分文字迁移生成",
                "apprentice_id": apprentice_id,
                "source_assessment_id": source_id,
                "structured_score": parsed["structured_score"],
                "structured_grade": parsed["structured_grade"],
                "result": parsed["result"],
                "parse_status": parsed["parse_status"],
                "migration_status": (
                    "待复核"
                    if parsed["parse_status"] == "unparseable"
                    else ("已定案" if assessment.get("status") == "已确认" else "迁移中")
                ),
                "version": 1,
                "supersedes_id": None,
                "current": True,
                "迁移来源": now,
            }
        )
        next_id += 1

    if results:
        db.execute(
            "INSERT INTO modules(name, records) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET records=excluded.records",
            (ASSESSMENT_RESULT_MODULE, json.dumps(results, ensure_ascii=False)),
        )


class Store:
    def __init__(self, path: str | Path | None = None):
        # 显式传入或已分配的路径优先（测试夹具会直接重置 store.path），
        # 否则回退到 WORKBENCH_DB 环境变量与默认运行库。
        if path is not None:
            self.path = Path(path)
        elif not getattr(self, "path", None):
            self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )
            _migrate_legacy_assessments(db)

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            token = self.active.set((db, module, records))
            try:
                yield
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), module),
                )
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        with closing(self.connect()) as db:
            return sorted(
                name for (name,) in db.execute("SELECT name FROM modules")
            )

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records = active
            return records if module == current else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def cross_ref(self, module, field: str, value):
        """跨模块查询：在指定模块中按字段值查找记录。"""
        rows = self.rows(module)
        return [row for row in rows if row.get(field) == value]

    def cross_ref_one(self, module, field: str, value):
        """跨模块查询单条记录。"""
        results = self.cross_ref(module, field, value)
        return results[0] if results else None

    def cross_exists(self, module, field: str, value) -> bool:
        """检查跨模块记录是否存在。"""
        return any(row.get(field) == value for row in self.rows(module))

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
