# 系统设计文档 · 资讯快讯推送互斥实验分流与负向投诉熔断（`news_ab_sentinel`）

## 1. 系统定位与架构概览

- 项目包名：`news_ab_sentinel`
- 领域：`AI/ML - 搜索与推荐`
- 交付形态：`CLI/API`（纯 Python 3.11 标准库后端，零第三方依赖）
- 规模档位：精简（7 个物理独立领域子包 + SQLite WAL 持久化存储）
- 核心业务流：资讯快讯频道互斥流量槽位与实时关闭举报护栏流 → 零重叠互斥槽位快照与负面投诉超限熔断止损单
- **业务对象与输出**：对象：资讯快讯频道互斥流量槽位与实时关闭举报护栏流；结果：零重叠互斥槽位快照与负面投诉超限熔断止损单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `reader_bucket_assign` | 读者确定性 SHA-256 分桶路由、最大余额法整数槽位精确守恒分摊、Log-Sum-Exp 数值稳定对数概率权重归一化与 SRM 检验 | 模块门面 `service.py` | `src/news_ab_sentinel/reader_bucket_assign/contracts.py` `src/news_ab_sentinel/reader_bucket_assign/hash_router.py` `src/news_ab_sentinel/reader_bucket_assign/service.py` | `tests/test_reader_bucket_assign.py` |
| `mutex_slot_allocator` | 频道全域互斥流量槽位零重叠扫描线校验、半开生效时间窗冲突拦截、固定/权重混合排布与 `(edition, config_hash)` 路由缓存 | 模块门面 `service.py` | `src/news_ab_sentinel/mutex_slot_allocator/contracts.py` `src/news_ab_sentinel/mutex_slot_allocator/slot_engine.py` `src/news_ab_sentinel/mutex_slot_allocator/service.py` | `tests/test_mutex_slot_allocator.py` |
| `campaign_version_ctl` | SQLite WAL 推送实验配置乐观锁 CAS 升版、规范化 SHA-256 配置摘要计算、版本差异审计与下游路由缓存主动失效传播 | 模块门面 `service.py` | `src/news_ab_sentinel/campaign_version_ctl/contracts.py` `src/news_ab_sentinel/campaign_version_ctl/edition_ledger.py` `src/news_ab_sentinel/campaign_version_ctl/service.py` | `tests/test_campaign_version_ctl.py` |
| `complaint_rate_guard` | 实时关闭/退订/举报率护栏监测、零曝光与脏帧隔离安全语义、Wilson 置信上界与 Welford 数值稳定方差归约、同口径双样本投诉率显著性检验、帧级版本/窗口/晚到入组严筛与触达偏斜 SRM 联动暂缓 | 模块门面 `service.py` | `src/news_ab_sentinel/complaint_rate_guard/contracts.py` `src/news_ab_sentinel/complaint_rate_guard/guardrail_calc.py` `src/news_ab_sentinel/complaint_rate_guard/service.py` | `tests/test_complaint_rate_guard.py` |
| `cuped_lift_estimator` | 严格实验前历史协变量 CUPED 方差缩减评估、时间窗边界防未来特征穿越过滤、双变量 Welford 协方差与偏差诊断 | 模块门面 `service.py` | `src/news_ab_sentinel/cuped_lift_estimator/contracts.py` `src/news_ab_sentinel/cuped_lift_estimator/covariate_math.py` `src/news_ab_sentinel/cuped_lift_estimator/service.py` | `tests/test_cuped_lift_estimator.py` |
| `kill_switch_executor` | 投诉率超限自动熔断决策、陈旧版本告警拒收、冷却期控制与高危覆写、原子提交默认安全推送策略回切版本并签发止损单 | 模块门面 `service.py` | `src/news_ab_sentinel/kill_switch_executor/contracts.py` `src/news_ab_sentinel/kill_switch_executor/circuit_breaker.py` `src/news_ab_sentinel/kill_switch_executor/service.py` | `tests/test_kill_switch_executor.py` |
| `push_ab_audit_store` | 互斥槽位零重叠与整数守恒独立复核、WAL 版本链与熔断止损单摘要一致性校验、台账持久化与原子 JSON 导出完整性核验 | 模块门面 `service.py` | `src/news_ab_sentinel/push_ab_audit_store/contracts.py` `src/news_ab_sentinel/push_ab_audit_store/reconciler.py` `src/news_ab_sentinel/push_ab_audit_store/service.py` | `tests/test_push_ab_audit_store.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 离散配额舍入守恒分配 | 整数槽位配额分摊漂移（朴素取整或四舍五入导致总槽位不守恒） | 采用汉密尔顿最大余额法：先按向下取整分配基准槽位，再按小数余数降序与确定性键名顺序分配残余槽位，严格保证 `sum(slots) == total_slots` | `src/news_ab_sentinel/reader_bucket_assign/hash_router.py:81` | `tests/test_reader_bucket_assign.py::TestReaderBucketAssign::test_largest_remainder_exact_slot_conservation` |
| 版本生效时间窗重叠控制 | 互斥流量槽位与生效时间窗双重重叠 | 对所有实验槽位带执行半开区间 `[start_ts, end_ts)` 与 `[slot_start, slot_end)` 双重相交检测及扫描线验证，任一时刻每槽位占用不超过 1，贴边相接合法放行 | `src/news_ab_sentinel/mutex_slot_allocator/slot_engine.py:44` `src/news_ab_sentinel/mutex_slot_allocator/slot_engine.py:91` | `tests/test_mutex_slot_allocator.py::TestMutexSlotAllocator::test_mutex_slot_and_window_conflict_rejection` |
| 并发更新乐观锁冲突拦截 | 并发修改推送配置静默覆盖（丢失更新） | 在 SQLite WAL `BEGIN IMMEDIATE` 事务内执行 `UPDATE ... WHERE channel_id=? AND edition=?` 乐观锁 CAS，过期 `expected_edition` 立即抛出 `StaleEditionConflictError` | `src/news_ab_sentinel/core/push_wal_store.py:201` `src/news_ab_sentinel/campaign_version_ctl/edition_ledger.py:104` | `tests/test_campaign_version_ctl.py::TestCampaignVersionCtl::test_optimistic_lock_rejects_stale_edition` |
| 极端得分数值溢出稳定性 | 极端路由优先级 Logit 指数上溢/下溢 | 通过 `max-shift` 稳定版 `log_sum_exp` 归一化路由权重与对数概率，在 `[1200.0, ...]` 与 `[-1200.0, ...]` 极端量级下保持有限数值与概率和为 1 | `src/news_ab_sentinel/reader_bucket_assign/hash_router.py:40` `src/news_ab_sentinel/reader_bucket_assign/hash_router.py:50` | `tests/test_reader_bucket_assign.py::TestReaderBucketAssign::test_log_sum_exp_extreme_logits_stable` |
| 单趟方差归约与零方差保护 | 高基线偏移指标单遍方差灾难性相消 | 使用 Welford 单遍递推及 Chan 并行合并公式计算均值、样本方差与标准误，避免 `E[X^2] - E[X]^2` 在 `1e9 + delta` 偏移下产生精度坍塌或负方差 | `src/news_ab_sentinel/complaint_rate_guard/guardrail_calc.py:17` | `tests/test_complaint_rate_guard.py::TestComplaintRateGuard::test_welford_variance_avoids_catastrophic_cancellation` |
| 投诉率显著性同口径与入组严筛 | 以厌烦度标准误直除投诉率差（异口径混用）漏算基线方差；晚到/非现版/越窗投诉帧误触发熔断 | 以逐帧综合投诉率 Welford 方差做 Welch 双样本 z 检验，基线方差缺失不出具 z；帧级校验 `edition`/`config_hash`/活动窗/晚到宽限，隔离越界帧 | `src/news_ab_sentinel/complaint_rate_guard/guardrail_calc.py:195` `src/news_ab_sentinel/complaint_rate_guard/guardrail_calc.py:120` | `tests/test_complaint_rate_guard.py::TestComplaintRateGuard::test_z_score_is_same_caliber_two_sample_rate_not_annoyance_se` `tests/test_complaint_rate_guard.py::TestComplaintRateGuard::test_out_of_edition_out_of_window_and_late_frames_cannot_trip` |
| 触达偏斜 SRM 联动暂缓 | 推送触达分流偏斜导致投诉率失真时仍误熔断 | 按槽位权重对实际触达臂做 Pearson 卡方 SRM，偏斜时标注 `traffic_skew_annotations` 并置 `kill_switch_suspended`，M6 返回 `TRAFFIC_SKEW_SUSPENDED` 暂缓（保留 force 人工通道） | `src/news_ab_sentinel/complaint_rate_guard/guardrail_calc.py:205` `src/news_ab_sentinel/kill_switch_executor/circuit_breaker.py:63` | `tests/test_complaint_rate_guard.py::TestComplaintRateGuard::test_traffic_skew_suspends_and_annotates_kill_switch` `tests/test_kill_switch_executor.py::TestKillSwitchExecutor::test_traffic_skew_suspends_automatic_trip_but_force_still_works` |
| 时序防穿越与折外隔离 | CUPED 混入实验期未来特征导致处理效应穿越偏置 | 强制校验每条样本满足 `covariate_window_end_ts <= experiment_start_ts` 且不晚于结果窗口起点，拦截/隔离未来穿越样本并提供严格拒收模式与偏差诊断 | `src/news_ab_sentinel/cuped_lift_estimator/covariate_math.py:17` `src/news_ab_sentinel/cuped_lift_estimator/covariate_math.py:107` | `tests/test_cuped_lift_estimator.py::TestCupedLiftEstimator::test_strict_pre_period_covariate_blocks_future_leakage` |
| 空集与零正样本安全评测 | 零曝光分母静默归零伪装为“零投诉健康”或除零崩溃 | 当 `delivered_count == 0` 时返回 `None` 指标并显式标记 `INSUFFICIENT_EXPOSURE`，负曝光或投诉数超曝光帧归入隔离计数并标记 `ANOMALOUS_DENOMINATOR` | `src/news_ab_sentinel/complaint_rate_guard/guardrail_calc.py:85` `src/news_ab_sentinel/complaint_rate_guard/guardrail_calc.py:130` | `tests/test_complaint_rate_guard.py::TestComplaintRateGuard::test_zero_exposure_safe_semantics_not_healthy_zero` |
| 版本与参数变更缓存自动失效 | 配置升级或熔断回切后路由缓存残留陈旧槽位映射 | 路由缓存以 `(edition, config_hash)` 强绑定；M3 每次升版或回切强制驱逐旧摘要并记录驱逐日志，携带过期 `config_hash` 的路由调用立即抛出 `StaleRoutingCacheError` | `src/news_ab_sentinel/mutex_slot_allocator/service.py:129` `src/news_ab_sentinel/mutex_slot_allocator/service.py:215` | `tests/test_campaign_version_ctl.py::TestCampaignVersionCtl::test_config_hash_change_evicts_stale_cache` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
