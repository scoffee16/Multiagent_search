"""YAML 语义层与巡检规则加载器（带 Pydantic 结构校验）。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[1]
METRICS_CONFIG_PATH = PROJECT_ROOT / "config" / "metrics.yaml"
PATROL_RULES_PATH = PROJECT_ROOT / "config" / "patrol_rules.yaml"


class MetricDefinition(BaseModel):
    zh_name: str
    unit: str = ""
    description: str
    tables: list[str]
    time_column: str = ""
    join_keys: list[str] = Field(default_factory=list)
    formula_sql: str
    filters: list[str] = Field(default_factory=list)
    min_samples: int = 1
    forbidden_when: str = ""


class MetricsRegistry(BaseModel):
    version: str = "1.0"
    default_tenant_id: str = "default"
    metrics: dict[str, MetricDefinition]


class HealthCheckConfig(BaseModel):
    max_etl_lag_minutes: int = 30
    watermark_tables: list[str] = Field(default_factory=lambda: ["orders", "settlements"])
    required_columns: dict[str, list[str]] = Field(default_factory=dict)


class CleaningConfig(BaseModel):
    dedup_key: str = "order_no"
    exclude_is_test: bool = True
    reject_negative_amount: bool = True
    require_non_null_category: bool = True


class AnomalyThresholdsConfig(BaseModel):
    min_baseline_orders: int = 5
    min_window_orders_for_rate: int = 5
    gmv_drop_pct: float = -0.35
    return_rate_spike: float = 0.25
    reconcile_diff_rate: float = 0.03
    sku_mapping_missing_count: int = 1
    wms_abnormal_ship_rate: float = 0.15
    fake_order_volume_multiplier: float = 2.5
    fake_order_low_paid_ratio: float = 0.40
    fake_order_no_logistics_ratio: float = 0.40
    low_paid_discount_threshold: float = 0.20


class PatrolRulesConfig(BaseModel):
    version: str = "1.0"
    health_check: HealthCheckConfig = Field(default_factory=HealthCheckConfig)
    cleaning: CleaningConfig = Field(default_factory=CleaningConfig)
    anomaly_thresholds: AnomalyThresholdsConfig = Field(default_factory=AnomalyThresholdsConfig)


@lru_cache(maxsize=4)
def load_metrics_registry(path: str | Path | None = None) -> MetricsRegistry:
    target = Path(path) if path else METRICS_CONFIG_PATH
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    return MetricsRegistry.model_validate(raw)


@lru_cache(maxsize=4)
def load_patrol_rules(path: str | Path | None = None) -> PatrolRulesConfig:
    target = Path(path) if path else PATROL_RULES_PATH
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    return PatrolRulesConfig.model_validate(raw)


def render_metrics_summary(registry: MetricsRegistry | None = None) -> str:
    """将指标字典渲染成可供 Agent 提示词或工具返回的结构化摘要。"""
    reg = registry or load_metrics_registry()
    lines = ["【标准指标语义层（禁止脱离此口径猜字段计算）】"]
    for name, m in reg.metrics.items():
        filters = " AND ".join(m.filters) if m.filters else "无"
        joins = ", ".join(m.join_keys) if m.join_keys else "单表"
        lines.append(
            f"- {name}（{m.zh_name}，单位：{m.unit}）：公式 `{m.formula_sql}` | 表 `{','.join(m.tables)}` "
            f"| 关联 `{joins}` | 过滤 `{filters}` | 最小样本 {m.min_samples}"
        )
    return "\n".join(lines)
