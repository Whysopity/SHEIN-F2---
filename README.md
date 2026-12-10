# F2 拼一车，省一程？ · D 方案资料包

本包对应官网赛题 F2「拼一车，省一程？」（园区间转运：何时直发、何时等待、何时拼车？）。完整题面见 赛题说明.md。

**正式方案 = D：预测驱动型动态运输调度模型**（历史+上游预测 → 等待/直发/拼车/多站拼车 → 官方校验）。
不再保留 C 方案独立模型，不保留 C/D 预测增量对比；`no_pred`/`oracle` 仅作调试对照，不进正式报告。

## 包里有什么

| 路径 | 内容 |
| --- | --- |
| 赛题说明.md | 题面、规则、提交要求、评选方式 |
| data/transfer_detail/ | 月台货物明细，8 月 1 日—31 日，5 个分片 |
| data/upstream_detail/ | 上游作业完成明细，8 月 1 日—31 日，6 个分片 |
| data/route.xlsx | 线路参数：424 条有向线路的标准耗时和单趟价格 |
| data/full_load.xlsx | 满载参数 |
| run.py | **D 方案统一入口**：默认预测驱动，写 9 档明细 + summary + forecast.csv + run_config.json + run.log + validation.json/check_result.csv |
| forecaster.py | 预测模块：A 始发地增量预测 + B 中转点到车可用量预测（三层分解，含上游转化延迟与 OD 份额） |
| dispatch/ | 调度核心：online_schedule（事件驱动+死尾车门控+机会成本+预测驱动等待/直发/到车吸货）、rolling_match、costs、diagnose、eval_forecast |
| decision/rules.py | 官方硬窗计算 |
| tools/ | 官方基准模拟、分配校验、数据切分、截断比对、预测评价、敏感性分析、边界分析 |
| reference/baseline_8月.csv | 8 月全月「全部直发」10 档成本基准 |
| docs/ | 策略选型、代码审查与修改计划 |
| extend.md | 扩展假设（月台/网页），不进官方成本 |
| results/ | 输出目录（final/forecast/validation/archive） |

## D 方案核心机制

1. **A 始发地预测**：seasonal_wd3（近 3 同星期加权 0.5/0.3/0.2）+ upstream 融合；预测截止前能否自凑满。
2. **B 中转点到车预测**：`predict_available_at_arrival` 三层分解——已暂存 + 已完成上游未暂存（LAG=20min，OD 份额拆分）+ 未来预测（扣层 2 防双计）。
   **口径**：返回「到车累计可供货量」（三层之和），非剩余库存；库存竞争由调度器在到达事件处理。
   **状态**：valid / low_confidence（保守折减未来部分）/ unknown（不当确定量）。
3. **四种决策**：等待（预测有增量/有拼车机会）· 直发（满载/到期/预测无增量且无伙伴）· 拼车（死尾车门控+机会成本>0）· 多站拼车（三段扩展，收益正才做）。
4. **到车吸货**：拼车车到达 B 时把 t_at_b 前新到同组货一并装上（物理装载，非决策泄漏）。
5. **数据不足保守**：预测无历史依据时返回 None/unknown，不提前直发、不放大收益。

### 多站拼车能力边界

- **最多 3 个装载点**（A→B→C→D），不做任意长度全局最优搜索。
- 候选路径由 A 的静态白名单生成，有搜索范围限制。
- A→B、B→C 段用预测辅助收益估计；实际装载仅用真实已暂存货。
- 第三装载点 C 无独立预测，仅用确定性库存（保守）。
- 不经济的扩展路线被拒绝（收益≤0 不做）。

## 正式运行（全量 9 档）

```bash
pip install -r requirements.txt

# 1) D 方案全量（大头，5~30 分钟）→ results/final/
python -B run.py --test data --out results/final

# 2) 官方分配校验（run.py 已自动写 validation.json / check_result.csv；可独立复跑）
python -B tools/check_allocation.py --test data --dir results/final

# 3) 预测效果评价 → forecast_metrics.csv（MAE/RMSE/WMAPE + 分组）
python -B dispatch/eval_forecast.py --test data --forecast results/final/forecast.csv --out results/forecast

# 4) 线路业务诊断 → route_diagnosis.csv
python -B dispatch/diagnose.py --test data --out results/validation

# 5) 参数敏感性（小样本）→ sensitivity.csv
python -B tools/sensitivity.py --test data --out results/validation --sample-days 3

# 6) 时间切分 + 截断重跑（未来信息泄漏检查）
python -B tools/split_data.py --src data --cut "2026-08-25 00:00" --history runs/hist --test runs/test_week
python -B run.py --history runs/hist --test runs/test_week --out runs/week_full
python -B tools/check_allocation.py --test runs/test_week --dir runs/week_full
python -B tools/split_data.py --src runs/test_week --cut "2026-08-28 12:00" --test runs/test_cut --only-before
python -B run.py --history runs/hist --test runs/test_cut --out runs/week_cut
python -B tools/compare_truncated.py --full runs/week_full --cut-run runs/week_cut --cut-data runs/test_cut --cut "2026-08-28 12:00" --report runs/truncation_report.csv
```

VSCode 调试按钮（.vscode/launch.json）：「跑改善方案（全量）」→ results/final，「校验改善方案」→ results/final。

## 测试（全量前门槛）

```bash
python -B tools/p0_regression.py          # 原生回归 10 项
python tools/d_integration_tests.py       # D 集成 43 项（含真实 Forecaster、口径、状态、因果性、校验）
python tools/_e2e_d_scheme.py             # 小样本 pred 端到端
```

## 正式输出文件

1. `summary.csv`：9 档汇总 + no_pool 对照 + 节约额/节约率
2. `alloc_pool_dt{020..180}.csv`：各 ΔT 货物分配明细
3. `forecast.csv`：参与决策的预测记录（forecast_time ≤ 决策时刻）
4. `forecast_metrics.csv`：MAE/RMSE/WMAPE（仅 valid）+ 未知预测数/覆盖率（overall/pred_type/分档/分货类/分线路）
5. `validation.json`：官方校验摘要（all_passed + 逐档）；`check_result.csv`：逐档明细
6. `run_status.json`：运行状态（`completed_and_validated` / `failed`）——**校验失败退出码非零**
7. `route_diagnosis.csv`：线路业务诊断（拼车适合度）
8. `sensitivity.csv`：参数敏感性
9. `run_config.json`：运行参数与模型版本
10. `run.log`：运行日志

## 环境

Python 3.10+，`pip install -r requirements.txt`（pandas / numpy / scipy / openpyxl）。
本机用 `D:\python\python.exe`（3.13 无 pandas，勿用 `py -3.13`）。

## 几点提醒

- 数据量：月台约 149 万行、上游约 166 万行，8GB 内存足够。
- 拼车不是越多越好：局部价差贪心在真实数据增费 25%~155%（两条独立实现交叉验证），故有死尾车门控+机会成本。
- 开放题，结论可以是「不值得拼」。评审看理解、证据和推理，详见赛题说明附录五。
- 数据仅限本次比赛使用，不得外传。
