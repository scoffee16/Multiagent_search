"""持久化任务状态机、幂等执行记录与审计日志（data/anomalies.db）。

状态机流转：
    PENDING ─▶ PRECHECK_FAILED (前置拦截告警，不可审批执行)
       │
       ▼
    ANALYZING ─┬─▶ WAITING_APPROVAL ──┐
               ├─▶ NEEDS_HUMAN_REVIEW ┼─▶ APPROVED ─▶ EXECUTED
               └─▶ FALLBACK_MANUAL ───┴─▶ REJECTED

核心工程保障：
1. 严格状态机校验：非法流转抛 InvalidStateTransitionError；
2. 幂等写回：action_executions 以 idempotency_key 为主键，在进程锁 + SQLite 事务内防重，
   同一 idempotency_key 重试只返回既有回执，绝不二次调用下游执行器；
3. 不可变审计日志：每次状态变更自动记录 actor / from_status / to_status / comment / detail。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from engine.actions import execute_downstream_action

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ANOMALIES_DB_PATH = PROJECT_ROOT / "data" / "anomalies.db"

DECIDABLE_STATUSES: frozenset[str] = frozenset({"WAITING_APPROVAL", "NEEDS_HUMAN_REVIEW", "FALLBACK_MANUAL"})

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "PENDING": frozenset({"PRECHECK_FAILED", "ANALYZING", "FALLBACK_MANUAL"}),
    "ANALYZING": frozenset({"WAITING_APPROVAL", "NEEDS_HUMAN_REVIEW", "FALLBACK_MANUAL"}),
    "WAITING_APPROVAL": frozenset({"APPROVED", "REJECTED"}),
    "NEEDS_HUMAN_REVIEW": frozenset({"APPROVED", "REJECTED"}),
    "FALLBACK_MANUAL": frozenset({"APPROVED", "REJECTED"}),
    "APPROVED": frozenset({"EXECUTED", "REJECTED"}),
    "EXECUTED": frozenset(),
    "REJECTED": frozenset(),
    "PRECHECK_FAILED": frozenset(),
}


class InvalidStateTransitionError(ValueError):
    """状态机非法流转异常。"""


class TaskNotFoundError(KeyError):
    """异常任务不存在。"""


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


class AnomalyTaskStore:
    """异常巡检任务持久化状态机仓库（SQLite + RLock）。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        env_path = os.getenv("ANOMALIES_DB_PATH")
        self.db_path = Path(db_path or env_path or DEFAULT_ANOMALIES_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS anomaly_tasks (
                    task_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    window_start TEXT NOT NULL,
                    window_end TEXT NOT NULL,
                    trigger_type TEXT NOT NULL DEFAULT 'patrol',
                    status TEXT NOT NULL,
                    precheck_json TEXT NOT NULL DEFAULT '{}',
                    diagnosis_json TEXT NOT NULL DEFAULT '{}',
                    audit_json TEXT NOT NULL DEFAULT '{}',
                    confidence REAL NOT NULL DEFAULT 0.0,
                    recommended_action TEXT NOT NULL DEFAULT 'MANUAL_INVESTIGATION',
                    action_params_json TEXT NOT NULL DEFAULT '{}',
                    thread_id TEXT NOT NULL DEFAULT '',
                    reviewer_comment TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_anomaly_status ON anomaly_tasks(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_anomaly_tenant ON anomaly_tasks(tenant_id, created_at);

                CREATE TABLE IF NOT EXISTS action_executions (
                    idempotency_key TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    exec_status TEXT NOT NULL,
                    response_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_exec_task ON action_executions(task_id);

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    from_status TEXT NOT NULL,
                    to_status TEXT NOT NULL,
                    comment TEXT NOT NULL DEFAULT '',
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_task ON audit_logs(task_id, id);
                """
            )

    def _row_to_task(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "tenant_id": row["tenant_id"],
            "window_start": row["window_start"],
            "window_end": row["window_end"],
            "trigger_type": row["trigger_type"],
            "status": row["status"],
            "precheck": _json_loads(row["precheck_json"], {}),
            "diagnosis": _json_loads(row["diagnosis_json"], {}),
            "audit": _json_loads(row["audit_json"], {}),
            "confidence": float(row["confidence"] or 0.0),
            "recommended_action": row["recommended_action"],
            "action_params": _json_loads(row["action_params_json"], {}),
            "thread_id": row["thread_id"],
            "reviewer_comment": row["reviewer_comment"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _append_audit(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: str,
        actor: str,
        from_status: str,
        to_status: str,
        comment: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO audit_logs (task_id, actor, from_status, to_status, comment, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (task_id, actor, from_status, to_status, comment, _json_dumps(detail or {}), _now_iso()),
        )

    def create_task(
        self,
        *,
        window_start: str,
        window_end: str,
        tenant_id: str = "default",
        trigger_type: str = "patrol",
        precheck: dict[str, Any] | None = None,
        thread_id: str = "",
        actor: str = "rule_engine",
    ) -> dict[str, Any]:
        task_id = f"ANM-{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO anomaly_tasks (
                    task_id, tenant_id, window_start, window_end, trigger_type,
                    status, precheck_json, thread_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)
                """,
                (
                    task_id,
                    tenant_id,
                    window_start,
                    window_end,
                    trigger_type,
                    _json_dumps(precheck or {}),
                    thread_id or f"patrol-{task_id}",
                    now,
                    now,
                ),
            )
            self._append_audit(
                conn,
                task_id=task_id,
                actor=actor,
                from_status="",
                to_status="PENDING",
                comment="创建巡检排查任务",
            )
        return self.get_task(task_id)

    def transition_task(
        self,
        task_id: str,
        to_status: str,
        *,
        actor: str,
        comment: str = "",
        diagnosis: dict[str, Any] | None = None,
        audit: dict[str, Any] | None = None,
        confidence: float | None = None,
        recommended_action: str | None = None,
        action_params: dict[str, Any] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM anomaly_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskNotFoundError(f"任务不存在：{task_id}")

            from_status = str(row["status"])
            allowed = ALLOWED_TRANSITIONS.get(from_status, frozenset())
            if to_status not in allowed:
                raise InvalidStateTransitionError(
                    f"非法状态流转：{from_status} -> {to_status}（允许：{sorted(allowed)}）"
                )

            now = _now_iso()
            conn.execute(
                """
                UPDATE anomaly_tasks
                SET status = ?,
                    diagnosis_json = COALESCE(?, diagnosis_json),
                    audit_json = COALESCE(?, audit_json),
                    confidence = COALESCE(?, confidence),
                    recommended_action = COALESCE(?, recommended_action),
                    action_params_json = COALESCE(?, action_params_json),
                    reviewer_comment = CASE WHEN ? != '' THEN ? ELSE reviewer_comment END,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (
                    to_status,
                    _json_dumps(diagnosis) if diagnosis is not None else None,
                    _json_dumps(audit) if audit is not None else None,
                    float(confidence) if confidence is not None else None,
                    recommended_action,
                    _json_dumps(action_params) if action_params is not None else None,
                    comment,
                    comment,
                    now,
                    task_id,
                ),
            )
            self._append_audit(
                conn,
                task_id=task_id,
                actor=actor,
                from_status=from_status,
                to_status=to_status,
                comment=comment,
                detail=detail,
            )
        return self.get_task(task_id)

    def decide_task(
        self,
        task_id: str,
        *,
        decision: str,
        actor: str = "human_reviewer",
        comment: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """人工审批决策（带 idempotency_key 幂等防重与原子落库）。"""
        normalized = (decision or "").strip().lower()
        if normalized not in {"approve", "reject"}:
            raise ValueError("decision 仅支持 'approve' 或 'reject'")

        idem_key = (idempotency_key or "").strip() or f"{task_id}:{normalized}"

        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing_exec = conn.execute(
                "SELECT * FROM action_executions WHERE idempotency_key = ?",
                (idem_key,),
            ).fetchone()
            row = conn.execute(
                "SELECT * FROM anomaly_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskNotFoundError(f"任务不存在：{task_id}")

            current_status = str(row["status"])

            # 1. 幂等重放：相同 idempotency_key 已成功处理过，直接返回缓存回执，绝不重复写回
            if existing_exec is not None and str(existing_exec["exec_status"]) == "SUCCEEDED":
                if str(existing_exec["task_id"]) != task_id:
                    raise InvalidStateTransitionError(f"idempotency_key '{idem_key}' 已被其他任务占用")
                return {
                    "task": self._row_to_task(row),
                    "execution": {
                        "idempotency_key": idem_key,
                        "action_type": existing_exec["action_type"],
                        "exec_status": existing_exec["exec_status"],
                        "response": _json_loads(existing_exec["response_json"], {}),
                    },
                    "idempotent_replay": True,
                }

            # 2. 校验当前状态是否允许审批
            if current_status not in DECIDABLE_STATUSES:
                raise InvalidStateTransitionError(f"当前状态 {current_status} 不允许执行 {normalized} 审批决策")

            now = _now_iso()
            if normalized == "reject":
                conn.execute(
                    """
                    UPDATE anomaly_tasks
                    SET status = 'REJECTED', reviewer_comment = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (comment, now, task_id),
                )
                self._append_audit(
                    conn,
                    task_id=task_id,
                    actor=actor,
                    from_status=current_status,
                    to_status="REJECTED",
                    comment=comment or "人工驳回建议动作",
                )
                updated_row = conn.execute(
                    "SELECT * FROM anomaly_tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                return {
                    "task": self._row_to_task(updated_row),
                    "execution": None,
                    "idempotent_replay": False,
                }

            # 3. 批准链路：当前状态 -> APPROVED -> 调用幂等下游动作 -> EXECUTED
            action_type = str(row["recommended_action"] or "MANUAL_INVESTIGATION")
            params = _json_loads(row["action_params_json"], {})
            diagnosis = _json_loads(row["diagnosis_json"], {})
            merged_params = {
                **params,
                "evidence_orders": diagnosis.get("evidence_orders") or [],
                "evidence_skus": diagnosis.get("evidence_skus") or [],
                "estimated_impact_amount": diagnosis.get("estimated_impact_amount") or 0.0,
            }

            conn.execute(
                """
                UPDATE anomaly_tasks
                SET status = 'APPROVED', reviewer_comment = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (comment, now, task_id),
            )
            self._append_audit(
                conn,
                task_id=task_id,
                actor=actor,
                from_status=current_status,
                to_status="APPROVED",
                comment=comment or "人工批准执行建议动作",
                detail={"idempotency_key": idem_key, "action_type": action_type},
            )

            result = execute_downstream_action(action_type, task_id, merged_params)
            resp_dict = result.to_dict()

            conn.execute(
                """
                INSERT OR REPLACE INTO action_executions (
                    idempotency_key, task_id, action_type, payload_json,
                    exec_status, response_json, created_at
                ) VALUES (?, ?, ?, ?, 'SUCCEEDED', ?, ?)
                """,
                (
                    idem_key,
                    task_id,
                    action_type,
                    _json_dumps(merged_params),
                    _json_dumps(resp_dict),
                    _now_iso(),
                ),
            )
            conn.execute(
                "UPDATE anomaly_tasks SET status = 'EXECUTED', updated_at = ? WHERE task_id = ?",
                (_now_iso(), task_id),
            )
            self._append_audit(
                conn,
                task_id=task_id,
                actor="action_executor",
                from_status="APPROVED",
                to_status="EXECUTED",
                comment=result.message,
                detail={"idempotency_key": idem_key, "external_ref": result.external_ref},
            )
            final_row = conn.execute(
                "SELECT * FROM anomaly_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            return {
                "task": self._row_to_task(final_row),
                "execution": {
                    "idempotency_key": idem_key,
                    "action_type": action_type,
                    "exec_status": "SUCCEEDED",
                    "response": resp_dict,
                },
                "idempotent_replay": False,
            }

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM anomaly_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskNotFoundError(f"任务不存在：{task_id}")
            logs = conn.execute(
                "SELECT id, actor, from_status, to_status, comment, detail_json, created_at "
                "FROM audit_logs WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
            execs = conn.execute(
                "SELECT idempotency_key, action_type, exec_status, response_json, created_at "
                "FROM action_executions WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()

        task = self._row_to_task(row)
        task["audit_logs"] = [
            {
                "id": lg["id"],
                "actor": lg["actor"],
                "from_status": lg["from_status"],
                "to_status": lg["to_status"],
                "comment": lg["comment"],
                "detail": _json_loads(lg["detail_json"], {}),
                "created_at": lg["created_at"],
            }
            for lg in logs
        ]
        task["executions"] = [
            {
                "idempotency_key": ex["idempotency_key"],
                "action_type": ex["action_type"],
                "exec_status": ex["exec_status"],
                "response": _json_loads(ex["response_json"], {}),
                "created_at": ex["created_at"],
            }
            for ex in execs
        ]
        return task

    def list_tasks(
        self,
        *,
        status: str | None = None,
        tenant_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status.strip())
        if tenant_id:
            clauses.append("tenant_id = ?")
            params.append(tenant_id.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(int(limit), 200))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM anomaly_tasks {where} ORDER BY created_at DESC LIMIT ?",
                (*params, safe_limit),
            ).fetchall()
        return [self._row_to_task(r) for r in rows]


_default_store: AnomalyTaskStore | None = None
_store_lock = threading.Lock()


def get_anomaly_store() -> AnomalyTaskStore:
    global _default_store
    with _store_lock:
        if _default_store is None:
            _default_store = AnomalyTaskStore()
        return _default_store
