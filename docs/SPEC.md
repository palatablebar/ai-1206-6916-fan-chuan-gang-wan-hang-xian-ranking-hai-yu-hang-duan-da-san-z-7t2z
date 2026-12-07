# `sail_regatta_rank` 技术规范与数据契约

## 1. 领域枚举与海域分类
- **海域分区（`sector`）**：
  - `INNER_BAY`（内湾静水训练区）
  - `OUTER_CHANNEL`（外港主航道区）
  - `HEADLAND_PASS`（岬角风切变区）
  - `REEF_CORRIDOR`（礁盘暗流走廊）
  - `OPEN_SOUND`（开阔海峡长航区）
- **标准船长资质**：`RYA_DAY_SKIPPER`、`RYA_COASTAL`、`ASA_104`、`ASA_106`、`CYA_INTERMEDIATE`、`OFFSHORE_MASTER`
- **标准训练船型**：`J70_KEELBOAT`（吃水 `1.45m`）、`BENETEAU_34`（吃水 `1.95m`）、`FAREAST_28R`（吃水 `1.75m`）、`CATAMARAN_40`（吃水 `1.20m`）、`LASER_DINGHY`（吃水 `0.78m`）、`OPTIMIST_YOUTH`（吃水 `0.62m`）

## 2. 核心数学定义与数值容限
1. **单趟 Welford 在线标准化**：
   - 增量更新：$\delta_1 = x_i - \mu_{i-1}$，$\mu_i = \mu_{i-1} + \delta_1 / i$，$\delta_2 = x_i - \mu_i$，$M_{2,i} = M_{2,i-1} + \delta_1 \delta_2$。
   - 总体方差：$\sigma^2 = \max(0.0, M_{2,n} / n)$。
   - 零方差保护：当 $\sigma^2 \le 10^{-12}$ 时，标准化输出强制置 `0.0` 并记录 `ZERO_VARIANCE_CHANNEL`；否则 $z_i = (x_i - \mu) / \sqrt{\sigma^2 + \epsilon}$，$\epsilon = 10^{-9}$。
2. **平移 LogSumExp 与温度缩放 Softmax**：
   - 令 $z_j = l_j / T$（$T > 0$），$m = \max_{j \in \text{valid}} z_j$。
   - $\text{LogSumExp}(l, T) = T \cdot \left(m + \ln \sum_{j \in \text{valid}} \exp(z_j - m)\right)$。
   - $p_j = \frac{\exp(z_j - m)}{\sum_{k \in \text{valid}} \exp(z_k - m)}$，相对 60 位 `Decimal` Oracle 绝对误差容限 `atol = 1e-6`。
3. **Helmholtz 自由能异常拒识**：
   - $E(x) = -T \cdot \ln \sum_{j \in \text{valid}} \exp(l_j / T)$。
   - 当 $E(x) > \theta_{\text{ood}}$，或船型不在在册船型集，或最大阵风超过安全上限时，置 `ood_rejected = True`。
4. **批不变性约束**：
   - 批处理输入中标记 `is_padding = True` 的槽位在极值归约、指数求和、自由能计算与概率输出前即被隔离，禁止跨请求汇总统计量；`batch=1` 与 `batch=N` 非填充位最大绝对误差 `< 1e-6`。
5. **Decimal 最大余额法配额分配**：
   - 使用 `decimal.Decimal` 计算精确配额 $q_s = K \cdot w_s / \sum_r w_r$，先分配 $\lfloor q_s \rfloor$，剩余名额按小数余数 $q_s - \lfloor q_s \rfloor$ 降序逐一补齐，确保 $\sum_s a_s = K$。
6. **大风预警半开窗口规则**：
   - 全部时间戳转换为 UTC 后判断 $[t_{\text{slot\_start}}, t_{\text{slot\_end}})$ 与 $[t_{\text{gale\_start}}, t_{\text{gale\_end}})$ 是否重叠：$t_{\text{slot\_start}} < t_{\text{gale\_end}} \land t_{\text{gale\_start}} < t_{\text{slot\_end}}$。
   - 时效衰减权重：$w_{\text{decay}} = \exp(-\ln 2 \cdot \Delta h / h_{1/2})$。
7. **内湾名单准入门禁（`inner_bay_roster`）**：
   - 名单请求包含训练时段 `[slot_start, slot_end)`、决策时钟 `as_of`（缺省取服务端 UTC 当前时间，不进入证据指纹）、逐航段内湾测报（`report_updated_at`/`observed_at`/`forecast_updated_at` 等别名、`report_status` 完整度、涌浪/阵风数值）与上游预警集合。
   - 预警正式范围 `scope_sectors` 由 `affected_sectors`/`coverage_sectors`/`scope`（字符串或列表）或标量 `sector` 归一得到；`leg_id` 精确命中优先；`*` 覆盖全部海域。`propagates_to_bay`/`bay_ingress_risk`/`reaches_inner_bay` 等布尔信号表示外海预警的进湾 watch：它不直接扩大正式受警范围，但会把未受警内湾航段的测报时效门槛收紧到新鲜 SLA 且要求完整。
   - 测报年龄统一相对训练时段起点计算：$\Delta h = \max(0,\, t_{\text{slot\_start}} - t_{\text{report}})$（UTC）。默认 `fresh_max_age_hours = 2.0`、`hard_max_age_hours = 6.0`、`half_life_hours = 4.0`，均可由请求或 `InnerBayRosterConfig` 覆盖，且必须满足 `0 < fresh <= hard`、`half_life > 0`。
   - 判定优先级：① 非内湾海域 → `BAY_SECTOR_OUT_OF_SCOPE`；② 预警正式范围命中且半开时间窗重叠 → `BAY_WARNING_SCOPE_HIT`（**受警航段不得参与海况标准化与适航评分**，即使测报新鲜）；③ 无可用测报时间戳/缺失状态 → `BAY_REPORT_MISSING`；④ 无涌浪且无阵风数值 → `BAY_TELEMETRY_MISSING`；⑤ $\Delta h > hard$ → `BAY_REPORT_EXPIRED`；⑥ 存在时间窗重叠的进湾 watch 且（测报不完整或 $\Delta h > fresh$）→ `BAY_STALE_REPORT_UNDER_INGRESS_WARNING`；⑦ 测报不完整但无威胁 → 准入并记 `BAY_REPORT_PARTIAL`；⑧ $fresh < \Delta h \le hard$ 且无威胁 → 准入并记 `BAY_REPORT_AGED`（携带 $w_{\text{decay}}$）；⑨ 其余 → 准入并记 `BAY_REPORT_FRESH`。
   - 名单状态：存在至少一个准入航段为 `ACTIVE`（训练队可用名单）；零准入为 `REJECTED`（整单拒绝），此时仍向 `sail_rank_ledger` 追加一条决策，`selected_leg_ids=[]`，`excluded_legs` 必须覆盖全部候选航段及其原因码。
   - **幂等记账**：证据指纹为规范化 JSON（训练时段、阈值配置、航段测报证据、预警范围/修订）的 SHA-256 前 24 位；幂等键为 `request_id#evidence_hash`，`bay_rosters.idempotency_key` 与台账 `rank_ledger.idempotency_key`（前缀 `inner-bay-roster:`）均有唯一约束。同一请求用同一原证据重试返回原名单与原台账条目，不新增名单行、不新增哈希链记录；证据变化（如测报更新）产生新指纹与新名单。
   - **上游更新失效**：`POST /api/inner-bay/warnings/update` 提交带 `revision` 的预警公报，按 `(warning_id, MAX(revision))` 合并最新版本；对所有 `ACTIVE` 名单用最新有效预警与名单封存的航段证据重算，若任一原准入航段转为排除，则名单置 `INVALIDATED`，记录 `invalidation`（受影响航段、触发预警、公报 id、时间）与更新回执；`GET /api/inner-bay/rosters?status=ACTIVE` 不再返回该名单。同一公报 `update_key` 重复提交返回 `already_applied=true`。

## 3. 退化与异常原因码
| 原因码 | 触发模块 | 含义 |
|---|---|---|
| `ALIAS_MAPPED` | `skipper_ctx_prep` | 资质或船型俗称已归一到标准编码 |
| `NULL_SENTINEL_REPLACED` | `skipper_ctx_prep` | 空值哨兵（如 `-`、`N/A`、`未知`）已触发默认值兜底 |
| `ZERO_VARIANCE_CHANNEL` | `swell_welford_norm` | 特征通道方差近似为零，已短路返回 `0.0` |
| `OOD_FREE_ENERGY_EXCEEDED` | `leg_safety_ranker` | 自由能高于门限，证据平坦或分布异常 |
| `OOD_UNKNOWN_VESSEL` | `leg_safety_ranker` | 船型未在安全策略白名单登记 |
| `OOD_EXTREME_METEO` | `leg_safety_ranker` | 阵风或涌浪超越安全阈值 |
| `GALE_WINDOW_OVERLAP` | `gust_window_rerank` | 航期与大风预警半开窗存在重叠 |
| `DIVERSITY_RELAXED` | `sector_div_mixer` | 候选池单一导致滑动窗不连屏约束触发降级放行 |
| `STALE_VERSION_CONFLICT` | `regatta_policy_vault` | 乐观锁期望版本号与当前生效版本不一致 |
| `EMPTY_CANDIDATES` | `regatta_eval_suite` | 评测请求候选列表为空 |
| `ZERO_RELEVANT_DOCS` | `regatta_eval_suite` | 评测查询无任何正相关性航段（`IDCG = 0`） |
| `BAY_REPORT_FRESH` | `inner_bay_roster` | 内湾测报完整且航段起始时刻年龄不超过新鲜 SLA，无预警范围命中，准入标准化与评分 |
| `BAY_REPORT_AGED` | `inner_bay_roster` | 测报超过新鲜 SLA 但未过硬时效上限且无进湾预警威胁，附衰减权重放行 |
| `BAY_REPORT_PARTIAL` | `inner_bay_roster` | 测报仅部分补齐但海况数值可用、无预警威胁，放行并保留完整度诊断 |
| `BAY_WARNING_SCOPE_HIT` | `inner_bay_roster` | 航段落在预警正式范围（指定 `leg_id` / `sector` / `affected_sectors` / `*`）且半开时间窗与训练时段重叠；受警航段硬剔除，不得参与标准化与评分 |
| `BAY_STALE_REPORT_UNDER_INGRESS_WARNING` | `inner_bay_roster` | 外海预警带 `propagates_to_bay` 进湾 watch 且与训练时段重叠，但内湾测报超新鲜 SLA 或不完整，旧证据不足以排除风暴进湾，剔除 |
| `BAY_REPORT_EXPIRED` | `inner_bay_roster` | 测报年龄超过硬时效上限（默认 6h），证据失效 |
| `BAY_REPORT_MISSING` | `inner_bay_roster` | 缺少可解析测报时间戳或观测状态为缺失，时效无法确立 |
| `BAY_TELEMETRY_MISSING` | `inner_bay_roster` | 测报缺少涌浪/阵风数值通道，无法进行 Welford 标准化与评分 |
| `BAY_SECTOR_OUT_OF_SCOPE` | `inner_bay_roster` | 航段海域不在名单配置的内湾海域集合内 |
| `BAY_ROSTER_INVALIDATED_BY_UPSTREAM_UPDATE` | `inner_bay_roster` | 上游预警修订后正式范围波及内湾，已签发名单中此前准入的航段转为受警，名单整体失效 |
| `BAY_WARNING_MALFORMED` | `inner_bay_roster` | 预警时间戳不可解析或窗口倒置，隔离为冲突诊断，不参与判定 |
