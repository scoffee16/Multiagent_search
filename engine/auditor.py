"""交叉核验与置信度路由层（Auditor / Verifier）。

职责：
1. 强 Schema 解析 Agent 输出的结构化诊断（AnomalyDiagnosis）；
2. 反幻觉校验：反查数据库验证诊断引用的 order_no / sku 是否真实存在；
3. 交叉冲突检测：检测多子智能体结论冲突，或与前置确定性规则信号严重背离；
4. 置信度路由：触发熔断落 FALLBACK_MANUAL；缺证据/幻觉/冲突/低置信度强制落 NEEDS_HUMAN_REVIEW；
   仅高置信度且证据链完整才进入 WAITING_APPROVAL。
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import Engine, text

RootCauseType = Literal[
    "SKU_MAPPING_GAP",
    "WAREHOUSE_WRONG_SHIP",
    "FAKE_ORDER_SPIKE",
    "RECONCILE_DISCREPANCY",
    "GMV_DROP",
    "MIXED",
    "UNKNOWN",
]

ActionType = Literal[
    "CREATE_RECONCILE_ADJUSTMENT",
    "LOCK_WAREHOUSE_SKU",
    "PAUSE_AD_CAMPAIGN",
    "FLAG_FAKE_ORDERS",
    "NO_ACTION",
    "MANUAL_INVESTIGATION",
]

MIN_APPROVAL_CONFIDENCE = 0.65


class SubagentFinding(BaseModel):
    agent_name: str
    claimed_root_cause: str
    confidence: float = 0.5
    evidence_orders: list[str] = Field(default_factory=list)
    evidence_skus: list[str] = Field(default_factory=list)

    @field_validator("confidence")
    @classmethod
    def _clamp_conf(cls, value: float) -> float:
        return max(0.0, min(1.0, float(value)))


class AnomalyDiagnosis(BaseModel):
    root_cause_type: RootCauseType = "UNKNOWN"
    summary: str
    confidence: float = 0.5
    evidence_orders: list[str] = Field(default_factory=list)
    evidence_skus: list[str] = Field(default_factory=list)
    estimated_impact_amount: float = 0.0
    recommended_action: ActionType = "MANUAL_INVESTIGATION"
    action_params: dict[str, Any] = Field(default_factory=dict)
    subagent_findings: list[SubagentFinding] = Field(default_factory=list)

    @field_validator("confidence")
    @classmethod
    def _clamp_conf(cls, value: float) -> float:
        return max(0.0, min(1.0, float(value)))


@dataclass
class AuditResult:
    passed: bool
    route_status: str  # WAITING_APPROVAL | NEEDS_HUMAN_REVIEW | FALLBACK_MANUAL
    adjusted_confidence: float
    audit_flags: list[str] = field(default_factory=list)
    verified_orders: list[str] = field(default_factory=list)
    verified_skus: list[str] = field(default_factory=list)
    hallucinated_entities: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def parse_diagnosis_json(raw_text: str) -> AnomalyDiagnosis | None:
    """从模型文本回复中提取并校验 AnomalyDiagnosis JSON，失败返回 None。"""
    if not raw_text or not isinstance(raw_text, str):
        return None
    candidates: list[str] = []
    match = _JSON_BLOCK_RE.search(raw_text)
    if match:
        candidates.append(match.group(1))
    stripped = raw_text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)
    else:
        first_brace = stripped.find("{")
        last_brace = stripped.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            candidates.append(stripped[first_brace : last_brace + 1])

    for cand in candidates:
        try:
            data = json.loads(cand)
            return AnomalyDiagnosis.model_validate(data)
        except (json.JSONDecodeError, ValidationError):
            continue
    return None


def _verify_entities_in_db(
    engine: Engine,
    *,
    tenant_id: str,
    orders_to_check: list[str],
    skus_to_check: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """反查业务库，确认诊断引用的订单号与 SKU 真实存在，拦截模型幻觉编造。"""
    verified_orders: list[str] = []
    verified_skus: list[str] = []
    hallucinated: list[str] = []

    with engine.connect() as conn:
        known_orders: set[str] = set()
        if orders_to_check:
            rows = conn.execute(
                text("SELECT DISTINCT order_no FROM orders WHERE tenant_id = :t"),
                {"t": tenant_id},
            ).all()
            known_orders.update(str(r[0]) for r in rows if r[0])
            s_rows = conn.execute(
                text("SELECT DISTINCT order_no FROM settlements WHERE tenant_id = :t"),
                {"t": tenant_id},
            ).all()
            known_orders.update(str(r[0]) for r in s_rows if r[0])

        for ono in orders_to_check:
            clean = str(ono).strip()
            if not clean:
                continue
            if clean in known_orders:
                verified_orders.append(clean)
            else:
                hallucinated.append(f"order:{clean}")

        known_skus: set[str] = set()
        if skus_to_check:
            for sql in (
                "SELECT DISTINCT sku_code FROM orders WHERE tenant_id = :t",
                "SELECT DISTINCT erp_sku FROM sku_mapping WHERE tenant_id = :t",
                "SELECT DISTINCT platform_sku FROM sku_mapping WHERE tenant_id = :t",
                "SELECT DISTINCT platform_sku FROM settlements WHERE tenant_id = :t",
            ):
                rows = conn.execute(text(sql), {"t": tenant_id}).all()
                known_skus.update(str(r[0]) for r in rows if r[0])

        for sku in skus_to_check:
            clean = str(sku).strip()
            if not clean:
                continue
            if clean in known_skus:
                verified_skus.append(clean)
            else:
                hallucinated.append(f"sku:{clean}")

    return verified_orders, verified_skus, hallucinated


def audit_diagnosis(
    engine: Engine,
    diagnosis: AnomalyDiagnosis | None,
    *,
    precheck_signals: list[dict[str, Any]] | None = None,
    guard_summary: dict[str, Any] | None = None,
    tenant_id: str = "default",
    min_confidence: float = MIN_APPROVAL_CONFIDENCE,
) -> AuditResult:
    """交叉核验诊断结构、熔断状态、实体证据真实性与子智能体一致性。"""
    guard_summary = guard_summary or {}
    precheck_signals = precheck_signals or []

    # 1. 运行熔断或结构化解析失败 -> 直接安全降级
    if diagnosis is None:
        return AuditResult(
            passed=False,
            route_status="FALLBACK_MANUAL",
            adjusted_confidence=0.2,
            audit_flags=["UNPARSEABLE_DIAGNOSIS"],
            notes=["Agent 输出无法解析为合法 AnomalyDiagnosis JSON，已降级人工排查"],
        )

    if guard_summary.get("tripped"):
        trip_codes = [str(t.get("code") or "") for t in guard_summary.get("trips") or []]
        return AuditResult(
            passed=False,
            route_status="FALLBACK_MANUAL",
            adjusted_confidence=min(diagnosis.confidence, 0.30),
            audit_flags=["GUARD_TRIPPED", *trip_codes],
            notes=[f"执行期间触发护栏熔断（{', '.join(trip_codes)}），不自动推进审批，转人工兜底"],
        )

    flags: list[str] = []
    notes: list[str] = []
    conf = float(diagnosis.confidence)

    # 2. 实体证据链完整性检查
    unique_orders = list(dict.fromkeys(str(x).strip() for x in diagnosis.evidence_orders if str(x).strip()))
    unique_skus = list(dict.fromkeys(str(x).strip() for x in diagnosis.evidence_skus if str(x).strip()))

    if diagnosis.recommended_action not in {"NO_ACTION", "MANUAL_INVESTIGATION"} and not (unique_orders or unique_skus):
        flags.append("MISSING_EVIDENCE")
        notes.append("高危处置建议缺少具体 order_no 或 sku 证据支撑")
        conf = min(conf, 0.40)

    # 3. 数据库反查防幻觉
    verified_orders, verified_skus, hallucinated = _verify_entities_in_db(
        engine,
        tenant_id=tenant_id,
        orders_to_check=unique_orders,
        skus_to_check=unique_skus,
    )
    if hallucinated:
        flags.append("HALLUCINATED_EVIDENCE")
        notes.append(f"以下引用的单号/SKU 在业务库中不存在（疑似幻觉）：{', '.join(hallucinated)}")
        conf = min(conf, 0.30)

    # 4. 多子智能体交叉冲突 & 前置信号背离检查
    if len(diagnosis.subagent_findings) >= 2:
        claimed_causes = {
            f.claimed_root_cause.strip().upper() for f in diagnosis.subagent_findings if f.claimed_root_cause.strip()
        }
        if len(claimed_causes) > 1 and diagnosis.root_cause_type != "MIXED":
            flags.append("CONFLICTING_SUBAGENT_FINDINGS")
            notes.append(f"子智能体结论冲突（{', '.join(sorted(claimed_causes))}）且未标注 MIXED，强制人工复核")
            conf = min(conf, 0.45)

    high_precheck = [s for s in precheck_signals if s.get("severity") == "high"]
    if high_precheck and diagnosis.recommended_action == "NO_ACTION":
        flags.append("PRECHECK_SIGNAL_CONFLICT")
        notes.append("前置规则引擎检测到高危异动信号，但 Agent 结论为 NO_ACTION，强制转人工复核")
        conf = min(conf, 0.40)

    # 5. 最终路由决策
    if diagnosis.recommended_action == "MANUAL_INVESTIGATION":
        flags.append("MANUAL_INVESTIGATION_REQUESTED")
        route_status = "NEEDS_HUMAN_REVIEW"
        passed = False
    elif flags or conf < min_confidence:
        if not flags and conf < min_confidence:
            flags.append("LOW_CONFIDENCE")
            notes.append(f"诊断置信度 {conf:.2f} 低于自动推进阈值 {min_confidence:.2f}")
        route_status = "NEEDS_HUMAN_REVIEW"
        passed = False
    else:
        route_status = "WAITING_APPROVAL"
        passed = True

    return AuditResult(
        passed=passed,
        route_status=route_status,
        adjusted_confidence=round(conf, 3),
        audit_flags=flags,
        verified_orders=verified_orders,
        verified_skus=verified_skus,
        hallucinated_entities=hallucinated,
        notes=notes,
    )
