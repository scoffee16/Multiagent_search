"""单任务运行时护栏与熔断器（ContextVar 隔离）。

职责：
1. 限制单任务最大工具调用次数（防多 Agent 互相踢皮球）；
2. 检测同一工具 + 相同归一化参数的重复死循环调用；
3. 记录 SQL 错误与自愈重试次数（超过上限触发降级）；
4. 监控单任务超时预算，并收集本次运行真实触达的证据记录供 Auditor 核验。
"""

from __future__ import annotations

import json
import time
from collections import Counter
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any


def _canonical_args(args: dict[str, Any] | None) -> str:
    if not args:
        return "{}"
    try:
        return json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return repr(sorted(args.items()))


@dataclass
class GuardTrip:
    code: str
    tool_name: str
    reason: str


@dataclass
class ExecutionGuard:
    max_tool_calls: int = 15
    max_repeat_same_call: int = 2
    max_sql_retries: int = 3
    max_elapsed_sec: float = 90.0
    started_at: float = field(default_factory=time.perf_counter)
    total_tool_calls: int = 0
    call_fingerprints: Counter[str] = field(default_factory=Counter)
    sql_error_count: int = 0
    sql_error_history: list[dict[str, str]] = field(default_factory=list)
    trips: list[GuardTrip] = field(default_factory=list)
    observed_outputs: list[dict[str, str]] = field(default_factory=list)

    @property
    def tripped(self) -> bool:
        return len(self.trips) > 0

    def check_before_call(self, tool_name: str, args: dict[str, Any] | None = None) -> str | None:
        """工具执行前检查预算与死循环；若触发熔断返回拦截消息，否则返回 None。"""
        elapsed = time.perf_counter() - self.started_at
        if self.max_elapsed_sec > 0 and elapsed > self.max_elapsed_sec:
            reason = f"单任务耗时 {elapsed:.1f}s 超过上限 {self.max_elapsed_sec:.1f}s"
            self.trips.append(GuardTrip(code="TIMEOUT_TRIPPED", tool_name=tool_name, reason=reason))
            return f"[GUARD_TRIPPED:TIMEOUT_TRIPPED] {reason}。请停止继续调用工具，直接基于已有信息降级并标记人工复核。"

        if self.max_tool_calls > 0 and self.total_tool_calls >= self.max_tool_calls:
            reason = f"工具调用总次数已达上限 {self.max_tool_calls}"
            self.trips.append(GuardTrip(code="MAX_TOOL_CALLS_TRIPPED", tool_name=tool_name, reason=reason))
            return (
                f"[GUARD_TRIPPED:MAX_TOOL_CALLS_TRIPPED] {reason}。请停止继续调用工具，总结当前已采集证据并转人工复核。"
            )

        fp = f"{tool_name}::{_canonical_args(args)}"
        self.call_fingerprints[fp] += 1
        if self.max_repeat_same_call > 0 and self.call_fingerprints[fp] > self.max_repeat_same_call:
            reason = f"检测到重复死循环调用：{tool_name} 相同参数已调用 {self.call_fingerprints[fp]} 次"
            self.trips.append(GuardTrip(code="REPEAT_CALL_TRIPPED", tool_name=tool_name, reason=reason))
            return (
                f"[GUARD_TRIPPED:REPEAT_CALL_TRIPPED] {reason}。禁止使用相同参数重复重试，请更换策略或直接降级转人工。"
            )

        self.total_tool_calls += 1
        return None

    def record_sql_error(self, error_type: str, query: str, detail: str) -> tuple[int, bool]:
        """记录一次 SQL 异常，返回 (当前累计错误次数, 是否已达自愈重试上限)。"""
        self.sql_error_count += 1
        self.sql_error_history.append(
            {
                "error_type": error_type,
                "query": query[:300],
                "detail": detail[:300],
            }
        )
        exceeded = self.sql_error_count > self.max_sql_retries
        if exceeded:
            self.trips.append(
                GuardTrip(
                    code="SQL_SELF_HEAL_EXCEEDED",
                    tool_name="execute_sql_query",
                    reason=f"SQL 自愈错误累计 {self.sql_error_count} 次，超过上限 {self.max_sql_retries}",
                )
            )
        return self.sql_error_count, exceeded

    def record_output(self, tool_name: str, output_text: str) -> None:
        if output_text:
            self.observed_outputs.append({"tool": tool_name, "output": output_text[:4000]})

    def summary(self) -> dict[str, Any]:
        return {
            "tripped": self.tripped,
            "total_tool_calls": self.total_tool_calls,
            "sql_error_count": self.sql_error_count,
            "elapsed_sec": round(time.perf_counter() - self.started_at, 2),
            "trips": [{"code": t.code, "tool_name": t.tool_name, "reason": t.reason} for t in self.trips],
            "sql_error_history": list(self.sql_error_history),
        }


_current_guard: ContextVar[ExecutionGuard | None] = ContextVar("execution_guard", default=None)


def start_execution_guard(
    *,
    max_tool_calls: int = 15,
    max_repeat_same_call: int = 2,
    max_sql_retries: int = 3,
    max_elapsed_sec: float = 90.0,
) -> tuple[ExecutionGuard, Token[ExecutionGuard | None]]:
    guard = ExecutionGuard(
        max_tool_calls=max_tool_calls,
        max_repeat_same_call=max_repeat_same_call,
        max_sql_retries=max_sql_retries,
        max_elapsed_sec=max_elapsed_sec,
    )
    token = _current_guard.set(guard)
    return guard, token


def get_execution_guard() -> ExecutionGuard | None:
    return _current_guard.get()


def reset_execution_guard(token: Token[ExecutionGuard | None]) -> None:
    _current_guard.reset(token)
