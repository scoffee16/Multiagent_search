# 故障注入与消融对比评测报告

- 评测模式：`offline` | 用例总数：**40**

## 核心量化对比（改造前 Baseline vs 改造后 Full Hybrid）

| 评测维度 | 改造前（无前置/无护栏） | 改造后（混合架构+容错闭环） | 提升幅度 |
| --- | --- | --- | --- |
| 估算总 Token 消耗 | 74000 | **27000** | 节省 **63.5%**（前置拦截 20/40） |
| 异常判定与路由准确率 | 55.0% | **100.0%** | +45.0% |
| 故障场景无崩溃降级率 | 92.5% | **100.0%** | +7.5% |
| 并发审批幂等零重放率 | - | **100.0%**（17 组并发3次重试） | 零重复执行 |
| 离线平均单窗排查耗时 | - | **28.25 ms** | 确定性规则毫秒级拦截 |

## 逐场景明细

| ID | 注入剧本 | 故障模式 | 期望状态 | 实际状态 | 唤醒 LLM | 耗时(ms) | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| norm-01 | normal | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 14.79 | PASS |
| norm-02 | normal | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 12.24 | PASS |
| norm-03 | normal | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 11.73 | PASS |
| norm-04 | normal | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 12.69 | PASS |
| norm-05 | normal | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 12.61 | PASS |
| zero-01 | true_zero | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 10.8 | PASS |
| zero-02 | true_zero | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 8.67 | PASS |
| zero-03 | true_zero | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 8.86 | PASS |
| zero-04 | true_zero | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 8.99 | PASS |
| zero-05 | true_zero | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 8.44 | PASS |
| dirty-01 | dirty_records | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 11.54 | PASS |
| dirty-02 | dirty_records | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 11.91 | PASS |
| dirty-03 | dirty_records | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 12.37 | PASS |
| dirty-04 | dirty_records | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 12.07 | PASS |
| dirty-05 | dirty_records | none | NORMAL_SKIPPED | NORMAL_SKIPPED | 否 | 11.63 | PASS |
| health-01 | etl_delay | none | PRECHECK_FAILED | PRECHECK_FAILED | 否 | 17.79 | PASS |
| health-02 | etl_delay | none | PRECHECK_FAILED | PRECHECK_FAILED | 否 | 17.1 | PASS |
| health-03 | etl_delay | none | PRECHECK_FAILED | PRECHECK_FAILED | 否 | 16.79 | PASS |
| health-04 | schema_drift | schema_drift | PRECHECK_FAILED | PRECHECK_FAILED | 否 | 10.74 | PASS |
| health-05 | schema_drift | schema_drift | PRECHECK_FAILED | PRECHECK_FAILED | 否 | 11.39 | PASS |
| map-01 | sku_mapping_gap | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 36.41 | PASS |
| map-02 | sku_mapping_gap | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 37.74 | PASS |
| map-03 | sku_mapping_gap | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 41.84 | PASS |
| map-04 | sku_mapping_gap | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 36.94 | PASS |
| map-05 | sku_mapping_gap | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 37.06 | PASS |
| ship-01 | warehouse_wrong_ship | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 44.22 | PASS |
| ship-02 | warehouse_wrong_ship | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 44.79 | PASS |
| ship-03 | warehouse_wrong_ship | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 44.33 | PASS |
| ship-04 | warehouse_wrong_ship | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 45.06 | PASS |
| ship-05 | warehouse_wrong_ship | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 50.54 | PASS |
| fake-01 | fake_order_spike | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 37.95 | PASS |
| fake-02 | fake_order_spike | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 37.51 | PASS |
| fake-03 | fake_order_spike | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 38.06 | PASS |
| fake-04 | fake_order_spike | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 44.49 | PASS |
| fake-05 | fake_order_spike | clean_diag | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 37.45 | PASS |
| guard-01 | warehouse_wrong_ship | sql_self_heal_recover | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 59.16 | PASS |
| guard-02 | sku_mapping_gap | sql_self_heal_recover | WAITING_APPROVAL | WAITING_APPROVAL | 是 | 54.26 | PASS |
| guard-03 | warehouse_wrong_ship | sql_retry_exceeded | FALLBACK_MANUAL | FALLBACK_MANUAL | 是 | 80.62 | PASS |
| guard-04 | sku_mapping_gap | hallucinated_order | NEEDS_HUMAN_REVIEW | NEEDS_HUMAN_REVIEW | 是 | 40.47 | PASS |
| guard-05 | fake_order_spike | conflicting_subagents | NEEDS_HUMAN_REVIEW | NEEDS_HUMAN_REVIEW | 是 | 37.89 | PASS |
