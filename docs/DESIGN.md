# 帆船港湾航线精排与海域航段打散及阵风窗口时效重排 设计文档

## 1. 项目定位与核心目标
- **应用领域**：AI/ML - 搜索与推荐
- **工程定位**：面向港湾训练航线编排的纯标准库排序与重排引擎，集成 SQLite WAL 持久化策略库、哈希链决策台账及标准库 HTTP JSON 服务。
- **目标场景**：港湾值班调度员与训练船长在出发前提交船长资质、船型吃水与目标训练时间窗，系统对候选海域航段完成适航风险精排、异常气象与未登记船型拒识、大风半开窗安全剔除及海域配额均衡打散，输出可追溯终排航线清单。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `skipper_ctx_prep` | 船长资质别名归一、船型吃水补全与航期 UTC 校验 | `POST /api/skipper/prepare` | `src/sail_regatta_rank/skipper_ctx_prep/service.py` | `tests/test_skipper_ctx_prep.py` |
| `swell_welford_norm` | 涌浪高度、阵风与航程单趟 Welford 在线标准化 | `POST /api/features/normalize` | `src/sail_regatta_rank/swell_welford_norm/service.py` | `tests/test_swell_welford_norm.py` |
| `leg_safety_ranker` | 平移 LogSumExp 适航打分、温度校准、OOD 拒识与批不变推理 | `POST /api/rank/routes` / `POST /api/rank/batch` | `src/sail_regatta_rank/leg_safety_ranker/service.py` | `tests/test_leg_safety_ranker.py` |
| `sector_div_mixer` | 滑动窗海域防连屏打散与 `Decimal` 最大余额法配额分配 | `POST /api/rank/routes` | `src/sail_regatta_rank/sector_div_mixer/service.py` | `tests/test_sector_div_mixer.py` |
| `gust_window_rerank` | 大风预警半开窗 `[gale_start, gale_end)` 剔除与风窗时间衰减加权 | `POST /api/rank/routes` | `src/sail_regatta_rank/gust_window_rerank/service.py` | `tests/test_gust_window_rerank.py` |
| `inner_bay_roster` | 内湾训练名单准入门禁：预警范围 × 测报时效矩阵、受警航段禁止评分、整单拒绝台账排除项、`(request_id, evidence_hash)` 幂等记账、上游预警更新波及内湾时失效已发名单 | `POST /api/inner-bay/roster` / `POST /api/inner-bay/warnings/update` / `CLI bay-roster` | `src/sail_regatta_rank/inner_bay_roster/service.py` | `tests/test_inner_bay_roster.py` |
| `regatta_policy_vault` | 配额/阵风策略版本乐观锁发布回滚与 `config_hash` 广播失效 | `CLI policy` / `POST /api/policy/publish` | `src/sail_regatta_rank/regatta_policy_vault/service.py` | `tests/test_regatta_policy_vault.py` |
| `sail_rank_ledger` | 终排与预警剔除哈希链存证及 `os.replace` 原子 JSON 导出 | `GET /api/ledger/entries` / `POST /api/ledger/export` | `src/sail_regatta_rank/sail_rank_ledger/service.py` | `tests/test_sail_rank_ledger.py` |
| `regatta_eval_suite` | NDCG@K、MRR、多样性熵与空集/无正例安全评测 | `CLI eval` / `POST /api/eval/probe` | `src/sail_regatta_rank/regatta_eval_suite/service.py` | `tests/test_regatta_eval_suite.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 极端适航 Logits（如 `±500`） | 直接求指数导致上溢 `inf` 或全下溢 `0/0` 出现 `NaN` | 先减去温度缩放后最大项再求指数，并与 60 位 `Decimal` 基线对账 | `src/sail_regatta_rank/leg_safety_ranker/service.py` | `tests/test_leg_safety_ranker.py::TestLegSafetyRanker::test_shifted_logsumexp_extreme_logits` |
| 大偏置常数涌浪或零方差平静海况 | 方差计算灾难性抵消为负或零方差除零崩溃 | 单趟 Welford 在线累积 `M2`，`eps` 置于开方内，零方差通道输出 `0.0` 并附诊断码 | `src/sail_regatta_rank/swell_welford_norm/service.py` | `tests/test_swell_welford_norm.py::TestSwellWelfordNorm::test_large_offset_and_zero_variance` |
| 混合长度候选动态拼批推理 | 填充槽参与极值或分母计算污染单条分数 | 推理前按请求独立应用有效位掩码并隔离统计量，保证 `batch=1` 与 `batch=N` 一致 | `src/sail_regatta_rank/leg_safety_ranker/service.py` | `tests/test_leg_safety_ranker.py::TestLegSafetyRanker::test_dynamic_padding_batch_invariance` |
| 未知船型、风暴极端阵风与低证据平分 | 未校准输出给出高置信错误放行 | 温度缩放校准 ECE，叠加 Helmholtz 自由能阈值与船型/风浪门限触发显式拒识 | `src/sail_regatta_rank/leg_safety_ranker/service.py` | `tests/test_leg_safety_ranker.py::TestLegSafetyRanker::test_temperature_calibration_and_ood_rejection` |
| 大风预警窗口与预约时段首尾相接 | 闭区间判定误杀刚解封的航段或未归一时区漏筛 | 统一转换 UTC 后严格按半开区间 `slot_start < gale_end and gale_start < slot_end` 判定 | `src/sail_regatta_rank/gust_window_rerank/service.py` | `tests/test_gust_window_rerank.py::TestGustWindowRerank::test_half_open_gale_window_boundary_and_timezone` |
| 外海阵风预警已发、内湾测报未补齐，等补齐会错过训练、沿用旧测报又可能漏进湾风暴 | 二选一的调度两难被硬编码成“全放行”或“全剔除”，且受警航段仍进入评分 | 预警正式范围与进湾 watch 分离：正式范围命中（含半开窗重叠）的航段硬剔除且不进标准化/评分；进湾 watch 下把测报门槛收紧到新鲜 SLA+完整度，新鲜完整测报仍可出名单，陈旧/残缺测报剔除；无威胁时未超硬时效的老化测报带衰减权重放行 | `src/sail_regatta_rank/inner_bay_roster/service.py` | `tests/test_inner_bay_roster.py::TestInnerBayRosterGate::test_sample_scenario_matrix` |
| 整单（内湾名单）无一段可准入 | 业务拒绝但台账无记录，事后无法审计排除项 | 名单置 `REJECTED` 并仍向哈希链台账追加决策：`selected_leg_ids=[]`，`excluded_legs` 逐条写明原因码、预警 id 与测报年龄 | `src/sail_regatta_rank/rank_orchestrator.py` | `tests/test_inner_bay_roster.py::TestInnerBayRosterOrchestrator::test_whole_order_rejection_still_writes_exclusion_ledger` |
| 同一请求因网络重试/调度重放被重复记账 | 哈希链出现重复决策、台账计数虚高 | 证据规范化 SHA-256 指纹 + `request_id#evidence_hash` 唯一键；名单表与台账 `idempotency_key` 双重唯一约束，事务内先查后插，重试返回原名单与原台账条目 | `src/sail_regatta_rank/inner_bay_roster/service.py`、`src/sail_regatta_rank/sail_rank_ledger/service.py` | `tests/test_inner_bay_roster.py::TestInnerBayRosterOrchestrator::test_ledger_records_all_exclusions_and_retry_does_not_double_book` |
| 上游预警事后修订、范围扩大到内湾 | 训练队仍拿到已失效的旧名单 | 预警按 `(warning_id, revision)` 合并最新版，对所有 `ACTIVE` 名单封存证据重算；原准入航段转为受警即把名单置 `INVALIDATED` 并记录受影响航段/触发预警/公报，可用名单查询不再返回；同一公报重复提交幂等 | `src/sail_regatta_rank/inner_bay_roster/service.py` | `tests/test_inner_bay_roster.py::TestInnerBayRosterGate::test_warning_update_reaching_bay_invalidates_issued_roster` |
| 不可整除海域配额分配（如三海域平分 7 位） | 各自四舍五入后总名额与目标 `top_k` 不等 | 采用 `Decimal` 精确比例配合最大余额法逐位补齐，保证总额严格守恒 | `src/sail_regatta_rank/sector_div_mixer/service.py` | `tests/test_sector_div_mixer.py::TestSectorDivMixer::test_decimal_largest_remainder_conservation` |
| 多调度员并发更新配额策略 | 携带陈旧版本号的提交无条件覆盖最新规则 | SQLite WAL `BEGIN IMMEDIATE` 事务内核对 `expected_version`，不匹配即抛冲突错误 | `src/sail_regatta_rank/regatta_policy_vault/service.py` | `tests/test_regatta_policy_vault.py::TestRegattaPolicyVault::test_optimistic_lock_rejects_stale_version` |
| 策略换版或回滚后下游缓存滞留 | 精排评分、阵风窗口与台账视图仍命中旧策略 | 生成新 `config_hash` 并同步广播失效 `leg_safety_ranker`、`gust_window_rerank`、`sail_rank_ledger` | `src/sail_regatta_rank/regatta_policy_vault/service.py` | `tests/test_end_to_end.py::TestEndToEndSailPipeline::test_policy_mutation_invalidates_downstream_caches` |
| 离线评测遇到空候选集或全零相关性标注 | 计算 `NDCG@K` 时出现 `0/0` 异常或虚高分数 | 显式区分 `EMPTY_CANDIDATES` 与 `ZERO_RELEVANT_DOCS` 状态码，返回 `0.0` 并独立计数 | `src/sail_regatta_rank/regatta_eval_suite/service.py` | `tests/test_regatta_eval_suite.py::TestRegattaEvalSuite::test_empty_and_zero_relevant_safe_handling` |

## 4. 核心一致性与工程不变式
- **数值精度与批不变性**：在 `±500` 极端 Logits 下，平移 LogSumExp 与 60 位 `Decimal` Oracle 绝对误差 `< 1e-6`；`batch=1` 与混合填充 `batch=N` 非掩码位置概率及自由能偏差 `< 1e-6`。
- **配额守恒与半开区间边界**：所有候选足额场景下 `sum(allocated.values()) == top_k` 恒成立；大风预警 `[gale_start, gale_end)` 与航期 `[slot_start, slot_end)` 首尾贴合时不发生误拦截。
- **内湾名单准入与幂等失效**：受警航段（正式范围命中且半开窗重叠）绝不进入 Welford 标准化与适航评分输出；任何名单（含 `REJECTED` 整单拒绝）都在哈希链台账留下覆盖全部候选的排除项；同一 `request_id + evidence_hash` 重试只返回原名单/原台账条目；上游预警修订波及内湾后，受影响 `ACTIVE` 名单单调转为 `INVALIDATED`，不再出现在可用名单中。
- **策略版本单调与台账防篡改**：策略发布与回滚始终推进单调递增版本号并刷新 `config_hash`；台账每条记录通过 SHA-256 前向哈希链串联，导出先写同目录临时文件并 `fsync`，再以 `os.replace` 原子替换目标路径。

## 5. 当前范围与运行边界
- 全部模块基于 Python 3.11 标准库运行，不依赖第三方数值库、Web 框架或外部气象接口，适合容器断网只读执行。
- 当前版本不包含 NMEA 船舶硬件串口采集与电子海图（ENC）矢量渲染界面，气象与航段候选通过结构化 JSON 与 HTTP/CLI 传入。
