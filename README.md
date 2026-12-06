> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# news_ab_sentinel — 资讯快讯推送互斥实验分流与负向投诉熔断

面向资讯快讯推送频道的互斥实验分流、负向投诉实时护栏与自动熔断止损后端服务。全项目基于 Python 3.11 纯标准库实现，无任何第三方依赖，内置 SQLite WAL 乐观锁版本管理、严格实验前协变量 CUPED 评估与不可变审计台账。

## 核心能力

- **确定性分桶与配额守恒（M1 `reader_bucket_assign`）**：加盐 SHA-256 确定性哈希路由、汉密尔顿最大余额法整数槽位守恒分摊、Log-Sum-Exp 数值稳定对数概率归一化及 SRM 卡方检测。
- **互斥槽位零重叠排布（M2 `mutex_slot_allocator`）**：半开时间窗与槽位区间双重冲突检测、扫描线零重叠校验，以及按 `(edition, config_hash)` 绑定的防陈旧路由缓存。
- **WAL 乐观锁升版控制（M3 `campaign_version_ctl`）**：基于 SQLite WAL `BEGIN IMMEDIATE` 实现 CAS 升版，防止并发覆盖；版本摘要变化后主动驱逐下游路由缓存。
- **负向投诉率护栏（M4 `complaint_rate_guard`）**：监测推送关闭、退订与举报率，采用 Welford 单遍稳定方差归约与 Wilson 置信上界；严格区分零曝光分母与健康零投诉，隔离脏帧；投诉率差按**同口径双样本方差**做显著性检验（不混用厌烦度标准误），并剔除晚到、非现版或越窗的投诉帧；触达分流偏斜（SRM）时联动标注并暂缓熔断。
- **抗穿越 CUPED 评估（M5 `cuped_lift_estimator`）**：强制校验协变量窗口截止时间早于实验开始时间，阻断实验期未来特征泄漏，输出方差缩减比与置信区间。
- **自动熔断止损执行（M6 `kill_switch_executor`）**：核验护栏报告与当前 WAL 版本一致性，在严重投诉超限时原子提交全量默认安全策略回切版本并签发止损单。
- **台账复核与原子导出（M7 `push_ab_audit_store`）**：独立复核零重叠与槽位整数守恒、校验版本链与止损单摘要一致，并通过临时文件 + `fsync` + `os.replace` 导出防损坏 JSON 审计包。

## 目录结构

```text
configs/push_mutex_policy.json          策略阈值与默认参数配置
docs/SPEC.md                            数据契约、WAL 表结构与 CLI/HTTP 接口规范
sample_data/                            正常窗口与高危退化/脏数据样本
src/news_ab_sentinel/
  core/push_wal_store.py                SQLite WAL 持久化与原子 JSON 写入
  reader_bucket_assign/                 M1 确定性分桶与最大余额法
  mutex_slot_allocator/                 M2 互斥槽位零重叠分配与缓存
  campaign_version_ctl/                 M3 WAL 乐观锁升版与缓存失效
  complaint_rate_guard/                 M4 负向投诉护栏与 Welford 方差
  cuped_lift_estimator/                 M5 严格实验前协变量 CUPED 评估
  kill_switch_executor/                 M6 自动熔断止损与策略回切
  push_ab_audit_store/                  M7 审计台账与守恒复核
  cli.py                                命令行入口
  server.py                             标准库 ThreadingHTTPServer 诊断 API
tests/                                  7 个独立模块测试 + 端到端集成测试
```

## 快速运行

### 1. 运行完整单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 场景演练

```bash
# 正常实验窗口：零重叠分流 + 健康护栏 + CUPED 方差缩减 + 审计通过
PYTHONPATH=src python3 -m news_ab_sentinel.cli demo

# 退化异常窗口：零曝光保护 + 脏帧隔离 + 严重投诉自动熔断回切 + 未来特征拦截
PYTHONPATH=src python3 -m news_ab_sentinel.cli degraded
```

### 3. 启动本地 HTTP 服务

```bash
PYTHONPATH=src python3 -m news_ab_sentinel.server --host 127.0.0.1 --port 8000
curl http://127.0.0.1:8000/healthz
curl http://127.0.0.1:8000/routes
```

### 4. 容器部署（Compose）

```bash
docker compose up --build
curl http://127.0.0.1:18317/healthz
```

详细架构与契约请查阅 [docs/SPEC.md](docs/SPEC.md)。
