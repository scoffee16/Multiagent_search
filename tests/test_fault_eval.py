"""Phase 4 单测：验证 40 场景离线故障注入评测集与报告生成链路。"""

from __future__ import annotations

import json
from pathlib import Path

from evals.fault_eval import DATASET_PATH, render_markdown_report, run_fault_benchmark


def test_fault_dataset_has_40_valid_cases():
    payload = json.loads(Path(DATASET_PATH).read_text(encoding="utf-8"))
    cases = payload["cases"]
    assert len(cases) == 40
    ids = [c["id"] for c in cases]
    assert len(set(ids)) == 40


def test_offline_fault_benchmark_passes_all_cases():
    report = run_fault_benchmark(mode="offline")
    summary = report["summary"]
    assert report["total_cases"] == 40
    assert summary["hybrid_accuracy_pct"] == 100.0
    assert summary["hybrid_graceful_pct"] == 100.0
    assert summary["idempotency_pass_pct"] == 100.0
    assert summary["idempotency_checks"] > 0
    assert summary["token_saving_pct"] > 0.0

    md = render_markdown_report(report)
    assert "故障注入与消融对比评测报告" in md
    assert "63.5%" in md or "节省" in md
