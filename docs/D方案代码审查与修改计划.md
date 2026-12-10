# D 方案：代码审查与修改计划（第一阶段产出）

日期：2026-12-08　基线：F2 资料包（死尾车门控+机会成本+upstream 融合版）

## 一、审查结论

C 方案管线已具备：事件驱动在线调度、真实容量检查、绝对网格、预算∩官方窗、
upstream 融合预测、forecast_time 合规（as_of=T）、p0 回归 10/10。
对照 D 任务书，六处不达标 → 本次全部整改。

| # | 缺口 | 级别 | 整改 |
|---|---|---|---|
| 1 | B 中转点到车可用量预测缺失 | 核心 | forecaster.predict_available_at_arrival 三层分解 |
| 2 | 预测未驱动等待/直发决策 | 核心 | 网格点"等 vs 提前发"决策（3.5 步） |
| 3 | 拼车只用当前可见 B 箱数 | 核心 | _edge 收益侧用到车预测；到车吸货物理装载 |
| 4 | run.py 默认 no_pred | 交付 | D 为唯一正式模式；no_pred/oracle 降为调试 |
| 5 | 缺 6 个正式输出 | 交付 | forecast_metrics/route_diagnosis/sensitivity/run_config/run.log |
| 6 | 评价仅 WMAPE | 交付 | 补 MAE/RMSE + 分线路/货类/窗口分组 |

## 二、已实施改动清单

### forecaster.py
- 新增 `_od_share(B,D,cls,ft)`：历史 B 出港流向 D 占比（同类别，仅 ft 前数据）
- 新增 `predict_available_at_arrival(transit, dest, cls, arrival, forecast, current_staged)`：
  层1 已暂存（调用方给）+ 层2 已完成上游未暂存（complete+LAG∈[ft,ta)，OD 份额拆分）
  + 层3 未来预测（seasonal 总量 − 层2，防双计）。返回 (总量, 分层 dict)，记 forecast.csv。

### dispatch/online_schedule.py
- `_edge` 增 `predictor` 参数：boxes_b 收益侧用「当前池+预测增量」（容量硬检查仍真实箱数）
- 到车吸货：合并提交时把 B 端 m≤t_at_b 新到同组装上（物理装载；决策只用 T 信息）
- 3.5 步预测驱动提前直发：匹配后仍无拼车、预测增量 < min_wait_boxes → 及时直发
- 预测返回 None（数据不足）→ 保守跳过，不提前直发
- 合并日志 b_boxes 记真实装车量（含吸货，不含预测虚量）

### run.py
- run_mine 默认 mode="pred"（D 方案）；main 正式链只跑 pred
- summary.csv 增 no_pool_cost / saving_abs / saving_rate（任务书节约率口径）
- 写 run_config.json（参数+模型版本）与 run.log
- make_predictor：预测无历史依据（estimator=none）返回 None（保守）

### dispatch/eval_forecast.py
- 补 MAE/RMSE；分档/分货类/分线路误差表；输出 forecast_metrics.csv

### dispatch/diagnose.py
- 输出 route_diagnosis.csv（量、装载率、尾车率、拼车适合度分级）

### tools/
- `sensitivity.py` 新增：pool_late_frac / oc_coef / min_wait_boxes / window_min 单因素扫描
- `_gen_p0_cases.py` 新增：重建 p0 夹具（清理 work/ 后可再生）
- `_e2e_d_scheme.py` 新增：D 方案端到端冒烟

## 三、验证状态

| 测试 | 结果 |
|---|---|
| p0_regression（10 项因果/守恒/容量） | 10/10 pass |
| 到车吸货（200+100+100=400 一车装走） | pass |
| 预测驱动提前直发（无增量→发，有增量→等） | pass |
| 数据不足保守（None→不提前发） | pass |
| 三层分解不双计（future_new=seasonal−in_transit） | pass |
| e2e pred 模式 mini（forecast.csv 768 行） | pass |

## 四、待全量验证（第五~六阶段）

1. `python run.py --test data --out results/final`（9 档全量）
2. `tools/check_allocation.py` 官方校验全过
3. `dispatch/eval_forecast.py` 出 forecast_metrics.csv
4. `dispatch/diagnose.py` + `tools/sensitivity.py` 出诊断/敏感性
5. 截断重跑 `compare_truncated` 证明未用未来数据
6. 报告区分：已实测 / 代码测试 / 业务推断 / 未验证假设

## 五、不进官方账的（extend.md 保留）

月台工位峰值、等待费、网页系列（R2-07/11/13/16~22）——扩展假设，不混入 trip_cost。
