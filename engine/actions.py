"""可插拔下游动作执行器与 B 端通知钩子（预留 Webhook / 飞书 / 钉钉扩展位）。"""

from __future__ import annotations

import json
import os
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class ActionResult:
    action_type: str
    status: str  # executed | skipped
    external_ref: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


ActionHandler = Callable[[str, dict[str, Any]], ActionResult]


def _handle_reconcile_adjustment(task_id: str, params: dict[str, Any]) -> ActionResult:
    orders = params.get("evidence_orders") or params.get("orders") or []
    amount = float(params.get("estimated_impact_amount") or params.get("amount") or 0.0)
    ref = f"ADJ-{task_id[:8].upper()}"
    return ActionResult(
        action_type="CREATE_RECONCILE_ADJUSTMENT",
        status="executed",
        external_ref=ref,
        message=f"已生成财务调账/申诉草稿单 {ref}（涉及金额 {amount:.2f} 元，关联 {len(orders)} 笔订单）",
        detail={"voucher_id": ref, "amount": amount, "orders": orders},
    )


def _handle_lock_warehouse_sku(task_id: str, params: dict[str, Any]) -> ActionResult:
    warehouse_id = str(params.get("warehouse_id") or "WH-UNKNOWN")
    sku = str(params.get("erp_sku") or (params.get("evidence_skus") or ["SKU-UNKNOWN"])[0])
    ref = f"LOCK-{warehouse_id}-{sku}-{task_id[:6].upper()}"
    return ActionResult(
        action_type="LOCK_WAREHOUSE_SKU",
        status="executed",
        external_ref=ref,
        message=f"已向 WMS 下发锁仓冻结指令 {ref}（仓库 {warehouse_id} / SKU {sku}）",
        detail={"lock_ticket": ref, "warehouse_id": warehouse_id, "erp_sku": sku},
    )


def _handle_pause_ad_campaign(task_id: str, params: dict[str, Any]) -> ActionResult:
    channel = str(params.get("channel") or "douyin")
    campaign_id = str(params.get("campaign_id") or f"CMP-{channel.upper()}-AUTO")
    ref = f"ADPAUSE-{task_id[:8].upper()}"
    return ActionResult(
        action_type="PAUSE_AD_CAMPAIGN",
        status="executed",
        external_ref=ref,
        message=f"已暂停渠道 {channel} 异常投放计划 {campaign_id}（回执 {ref}）",
        detail={"receipt_id": ref, "channel": channel, "campaign_id": campaign_id},
    )


def _handle_flag_fake_orders(task_id: str, params: dict[str, Any]) -> ActionResult:
    orders = params.get("evidence_orders") or []
    ref = f"RISK-{task_id[:8].upper()}"
    return ActionResult(
        action_type="FLAG_FAKE_ORDERS",
        status="executed",
        external_ref=ref,
        message=f"已将 {len(orders)} 笔异常脉冲订单标记为刷单剔除（批次 {ref}）",
        detail={"risk_batch_id": ref, "flagged_orders": orders},
    )


def _handle_noop(action_type: str) -> ActionHandler:
    def _runner(task_id: str, params: dict[str, Any]) -> ActionResult:
        ref = f"ACK-{task_id[:8].upper()}"
        return ActionResult(
            action_type=action_type,
            status="skipped",
            external_ref=ref,
            message=f"动作 {action_type} 无需外部系统写回，已记录确认回执 {ref}",
            detail={"params": params},
        )

    return _runner


_ACTION_HANDLERS: dict[str, ActionHandler] = {
    "CREATE_RECONCILE_ADJUSTMENT": _handle_reconcile_adjustment,
    "LOCK_WAREHOUSE_SKU": _handle_lock_warehouse_sku,
    "PAUSE_AD_CAMPAIGN": _handle_pause_ad_campaign,
    "FLAG_FAKE_ORDERS": _handle_flag_fake_orders,
    "NO_ACTION": _handle_noop("NO_ACTION"),
    "MANUAL_INVESTIGATION": _handle_noop("MANUAL_INVESTIGATION"),
}


def register_action_handler(action_type: str, handler: ActionHandler) -> None:
    """扩展点：注册自定义下游系统动作执行器。"""
    _ACTION_HANDLERS[action_type] = handler


def list_action_handlers() -> list[str]:
    return sorted(_ACTION_HANDLERS.keys())


def execute_downstream_action(action_type: str, task_id: str, params: dict[str, Any]) -> ActionResult:
    handler = _ACTION_HANDLERS.get(action_type)
    if handler is None:
        raise ValueError(f"未注册的下游动作类型：{action_type}")
    return handler(task_id, params)


# ---------------- B 端通知钩子（预留飞书 / 钉钉 Webhook 扩展） ----------------


class BaseNotifier:
    """通知抽象基类。"""

    def notify(self, event_type: str, payload: dict[str, Any]) -> bool:  # pragma: no cover - 接口定义
        raise NotImplementedError


class CompositeNotifier(BaseNotifier):
    """组合通知器：可同时挂接 WebSocket 推送与外部 Webhook。"""

    def __init__(self, notifiers: list[BaseNotifier] | None = None) -> None:
        self.notifiers = list(notifiers or [])

    def notify(self, event_type: str, payload: dict[str, Any]) -> bool:
        ok = True
        for notifier in self.notifiers:
            try:
                notifier.notify(event_type, payload)
            except Exception:
                ok = False
        return ok


class WebhookNotifier(BaseNotifier):
    """预留外部 Webhook 审批卡片通知（配置 HITL_WEBHOOK_URL 即生效）。"""

    def __init__(self, webhook_url: str | None = None, timeout: float = 3.0) -> None:
        self.webhook_url = (webhook_url if webhook_url is not None else os.getenv("HITL_WEBHOOK_URL", "")).strip()
        self.timeout = timeout

    def notify(self, event_type: str, payload: dict[str, Any]) -> bool:
        if not self.webhook_url:
            return False
        body = json.dumps(
            {
                "event": event_type,
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "payload": payload,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            self.webhook_url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return 200 <= int(resp.status) < 300
