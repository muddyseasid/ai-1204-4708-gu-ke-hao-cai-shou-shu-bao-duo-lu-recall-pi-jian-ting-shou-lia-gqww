# 系统接口契约与持久化状态规范

## 1. 业务主链路

```text
手术室耗材申请单 (ProcedureRequisition)
  -> M1 procedure_tagger   : 解剖部位 / 材质 / 规格抽取与临床向量构造
  -> M2 catalog_recall     : Okapi BM25 倒排 + 8 维临床余弦向量双路召回
  -> M3 license_sentinel   : 药监注册证校验 + 多规则显式优先级仲裁 + 乐观锁版本管理
  -> M4 sterile_stock      : 灭菌效期 / 可用库存 / 批号隔离硬过滤 + Welford 规格归一化
  -> M5 rank_harmonizer    : RRF/分位数异构融合 + 温度缩放 ECE 校准 + OOD 拒识
                             （复合术式时必需组件角色不受 top_k 截断影响）
  -> M6 quota_selector     : 主副厂商最大余额法配额守恒分配 + 策略摘要缓存失效重算
                             （复合术式切换互补组件成套配额：短板制约 / 占住释放 / 停售改判）
  -> M7 compliance_log     : 合规回执归档 + 停售拦截归因 + 防 0/0 安全评测对账
```

## 2. SQLite WAL 持久化模型

核心账本位于 `src/ortho_kit_recall/core/implant_ledger.py`，启用 `journal_mode=WAL`、`synchronous=NORMAL` 与 `foreign_keys=ON`，包含 6 张表：

| 表名 | 主键 | 用途与跨模块传播作用 |
| --- | --- | --- |
| `device_licenses` | `license_id` | 存储器械注册证状态、有效期与乐观锁 `version`；更新时校验 `WHERE license_id=? AND version=?` |
| `suspension_rules` | `rule_id` | 存储国家召回、省局停售、院内冻结、批号隔离、限用与警示规则及显式 `priority` |
| `sterile_lots` | `lot_id` | 存储消毒供应中心灭菌批号、有效期、可用数量、库区与实测规格尺寸 |
| `ledger_state` | `singleton_id` | 维护单调递增 `policy_epoch`、`stock_epoch` 及确定性 SHA-256 摘要 `license_digest`、`stock_digest` |
| `recall_cache` | `cache_key` | 缓存键为 `<fingerprint>:<license_digest>:<stock_digest>`；策略或库存变更时自动标记 `invalidated=1` |
| `compliance_receipts` | `receipt_id` | 持久化每笔手术室申请单的放行配额、停售拦截明细与安全评测指标 |

## 3. 显式业务状态码

| 状态码 | 产生阶段 | 含义 |
| --- | --- | --- |
| `OK` | M5 / M6 | 存在合规可用手术包，且配额总量满足精确守恒 |
| `OOD_REJECTED` | M5 | 非骨科术式、临床向量余弦过低或校准置信度与解剖重合度双低，触发显式拒识 |
| `ALL_SUSPENDED_EMPTY` | M5 | 全部候选手术包命中停售/召回令或注册证失效，无可放行耗材 |
| `ZERO_STOCK_EMPTY` | M5 | 全部候选手术包灭菌批号过期、近效期拦截、隔离或库存耗尽 |
| `EVALUATED` | M7 | 检索集合与相关集均非空，正常输出 P@K / R@K / F1 / MRR / NDCG@K |
| `EMPTY_RELEVANT_SET` | M7 | 相关标注集为空，所有指标安全返回 `0.0`，不发生 0/0 异常 |

### 3.1 复合术式成套状态码（`quota_plan.set_plan.status`）

申请单的 `scheduled_date`（手术排程日，缺省取灭菌校验基准日）决定短缺组件能否在排程内补齐；该字段计入申请单指纹，不同排程各自缓存。

| 成套状态码 | 含义 |
| --- | --- |
| `SET_COMPLETE` | 各互补组件角色齐备，最终配额 = 申领台次，按角色用量配套放行 |
| `SET_PARTIAL_HOLD` | 短板角色在排程内可补齐，互补组件占住待齐套，最终配额计入补齐后台次 |
| `SET_REASSIGNED` | 组件停售/撤回或排程内无法补齐：占住组件释放，成套配额改派可用组合，最终配额 = 短板制约下可完整成台套数 |
| `SET_BLOCKED_SUSPENDED` | 组件停售/撤回且无备选可成套，整套同步改判停放行，`recall_entries` 暴露召回入口 |
| `SET_INCOMPLETE` | 组件短缺且无补货可成套，整套不齐不放行（其余组件不单独放行） |

成套方案关键字段：`complete_sets`（最终可完整成台套数，含排程内补齐）、`complete_sets_now`（现货立即可成台套数）、`held_sets`/`released_sets`（占住/释放台次）、`bottleneck_role`（短板角色）、`roles[].kit_ids`（角色内按融合分降序的合规排序）、`recall_entries`（组件停售/撤回召回入口）。角色与组件级状态分别为 `ROLE_OK / ROLE_SHORT_BOTTLENECK / ROLE_HOLD_PENDING_RESTOCK / ROLE_RELEASED / ROLE_SUSPENDED_BLOCKED / ROLE_UNCOVERED` 与 `KIT_ALLOCATED / KIT_RESTOCK_PENDING / KIT_HELD / KIT_RELEASED / KIT_SUSPENDED / KIT_IDLE`。

## 4. HTTP API 路由

服务端基于标准库 `ThreadingHTTPServer` 实现（`src/ortho_kit_recall/server.py`），容器内端口 `8000`，Compose 映射宿主机 `18208:8000`：

- `GET /healthz`：返回服务状态、当前 `policy_epoch`、`license_digest`、`stock_digest` 及温度参数。
- `GET /routes`：返回已注册路由元数据列表。
- `GET /api/licenses`：返回全部注册证（含乐观锁版本号）与停售规则清单。
- `GET /api/audit?limit=30`：返回合规对账汇总与近期核验回执。
- `POST /api/recall`：接收申请单 JSON，执行完整 7 模块链路并返回配额与合规回执。
- `POST /api/suspensions`：发布新停售/召回规则，返回新 `license_digest` 与被作废的旧缓存数。
- `POST /api/licenses/update`：按 `expected_version` 执行乐观锁更新，版本冲突时返回 HTTP `409 Conflict`。

## 5. 策略配置

默认策略文件为 `configs/implant_policy.json`，涵盖 BM25 参数（`k1=1.5, b=0.75`）、RRF 与分位数权重（`rrf_k=60, 0.6/0.4`）、温度缩放搜索边界与校准参考样本、规则优先级表、灭菌最小剩余效期阈值（14 天）以及默认主副厂商配额比例。

`composite_sets` 节定义复合术式成套配额：按 `procedure_family + anatomy` 匹配术式，`roles[]` 给出互补组件角色（`role_id`、每台用量 `units_per_case`、是否必需 `required`、可履职组件包 `kit_ids`）。组件包的预期补货台账位于目录数据 `kits[].replenishment`（`eta_date` 不晚于 `scheduled_date` 即视为排程内可补齐），`kits[].component_role` 为角色的数据侧标注，成套构成以策略 `composite_sets` 为准。
