# 第三轮修复报告（冻结前测试）

- 日期：2026-12-08
- 方案：**D 预测驱动型动态运输调度模型**（唯一正式方案，未恢复 C / no_pred / oracle 对照）
- 范围：**仅模型修复 + 小样本测试**。按指令未执行 8 月全量实验；`results/final/` 已清空留给后续正式运行（第二轮中断的半成品移至 `results/archive/round2_partial_20261208/`）。
- 测试证据：`results/development/round3/`（test_report.json、integration_results.json、forecast_metrics.csv、validation.json 等）。

---

## 0. 批判性审查结论（对评审意见的取舍）

| 评审项 | 判定 | 处置 |
|---|---|---|
| P0-1 B 端评价口径错位 | **成立**（预测=到车累计总量 vs 实际值=窗口增量，80 对 30） | 全修 |
| P0-2 异常全吞 + 状态不一致 | **成立**（`except Exception: return None` 吞 bug；无三态） | 全修 |
| P0-3 缺真实 Forecaster 集成测试 | **成立**（原 24 项全是 mock 预测器） | 全修 |
| P0-4 校验失败仍退出 0 | **成立** | 全修 |
| P0-5 时间因果性 | **代码基本合规**（as_of=T 已上、吸货是到达时物理装载非决策泄漏），缺的是测试证据 | 补测试，不重写 |
| P1-1 等待/直发经济性 | **部分成立**；但"ΔT=20 成本略高"只是未跑完的半成品线索，不能当结论；上轮已实测"过严条件会打散合并" | 保守改进，未激进重写 |
| P1-2 敏感性工具 | 上轮已接正式预测器 | 增量小改 |
| P1-3 多站边界 | 已限 3 点 | 补 README 边界声明 |
| P1-4 性能优化 | 非阻塞 | 只做零风险项 |
| P0-1 里"剩余库存 vs 累计供给"的纠结 | **不照单全收** | 明确定义为"到车累计可供货量"；库存竞争由调度器在到达时处理（吸货按事件时间顺序），不进预测器 |
| low_confidence 折减比例 | 评审自己说"不要随意设置" | 折减系数做成可配置参数（`low_conf_factor`，默认 1.0=不折减），不编造数字 |

---

## 1. P0 修复明细

### P0-1 B 端预测评价口径

- **原问题**：`eval_forecast.py` 对 `pred_type=available_at_arrival` 仍用"预测窗口内新增暂存量"作实际值，而预测值是"到车时累计可供货量"（含 current_staged）——80 vs 30 口径错位。
- **复现**：是（构造当前暂存 50 + 预测/实际新增 30 的用例，旧口径 MAE=50，新口径 MAE=0）。
- **原因**：A/B 两套预测目标不同，评价层没按 pred_type 分口径。
- **修改**：`dispatch/eval_forecast.py`（按 pred_type 取实际值：B 端=窗口起点当前暂存 + 窗口真实新增，与预测目标对齐）；`forecaster.py`（日志加 `current_staged`、`pred_in_transit`、`pred_future` 等可追溯字段）。
- **前后差异**：改前 B 端误差系统性虚高；改后构造用例误差=0。
- **测试**：`test_r3_eval_caliber_b_total`——80=50+30 与预测 80 对比，MAE=0；断言不与增量 30 直接比。
- **局限**：实际值口径="到车累计可供货量"（未扣期间他车消耗）。已按评审的兜底选项明确定义并在 README 声明；剩余库存竞争在调度器到达事件处理，不在评价层。

### P0-2 预测状态与异常处理统一

- **原问题**：`make_arrival_predictor` 用 `except Exception: return None` 把程序 bug 也吞掉；预测日志记 unknown 但调度接口仍可能返回数字，状态与行为不一致。
- **复现**：是。
- **修改**：
  - `forecaster.py`：`predict_available_at_arrival` 返回结构化 `ArrivalForecast`（predicted_total / current_staged / pred_in_transit / pred_future / status / confidence / reason / layers），向后兼容整数用法。
  - 三态：**valid**（正常参与）/ **low_confidence**（保守参与，可配置折减 `low_conf_factor`、更严阈值）/ **unknown**（不作确定量；不默认 0；current_staged 仍用于保守调度；日志记原因）。
  - `run.py`：`make_arrival_predictor` 只捕获**数据不足**类异常；程序内部错误上抛（开发模式暴露）。降级记录异常类型/线路/次数到预测日志。
- **测试**：`test_r3_forecast_status_levels`（valid/low_confidence/unknown 三态、折减 30+70×0.5=65 生效、unknown 不丢 current_staged）。
- **局限**：低可信度暂无历史误差标定，折减因子默认关闭（1.0），需业务侧按需配置。

### P0-3 真实 Forecaster 端到端集成测试

- **原问题**：原集成测试用 `lambda: 50` 假预测器，不能证明真预测改变路线。
- **修改**：`tools/d_integration_tests.py` 新增 `test_r3_real_forecaster_changes_route`——用真实 `Forecaster` + 真实历史数据（transfer_detail 7 天样本）+ 正式 `make_arrival_predictor`：
  - 场景 A：B 当前仅 10 箱但历史规律显示到车有货 → 真实预测促成 A→B→D（profit=80）；
  - 场景 B：陌生线路预测弱/unknown → 保守处理不放大收益、不崩溃；
  - 场景 C：预测多、实际未暂存 → 不提前装（实装=真实暂存 60）；
  - 多车竞争：按事件时间顺序吸货，不重复计库（`test_p01_multi_absorb_partial` 守恒断言）。
- **测试结果**：全部通过；证据含预测记录、候选路径、采用原因、实装量，见 `results/development/round3/integration_results.json` 与 `forecast_examples.csv`。
- **局限**：小样本数据规模有限；全量下真实预测覆盖率以 8 月运行为准。

### P0-4 官方校验硬门槛

- **原问题**：校验失败或异常时程序仍打印 done、退出码 0。
- **修改**：`run.py`——
  - `run_status.json`：`running` → `failed` / `completed_and_validated`（仅当 9 档文件齐全且官方校验全过才置后者）；
  - 缺档 / 校验失败 / 校验异常 → 状态 `failed` + 写失败原因 + **`sys.exit(1)`**；
  - 预测评价随正式入口产出 `forecast_metrics.csv`（本轮补：原 `run.py` 漏调 `eval_forecast`，本轮接入并修复作用域 bug）。
- **测试**：`test_r3_validation_failure_exit`（超载 alloc 必被 check_allocation 检出）；小样本正式入口正常路径 `completed_and_validated` + 退出码 0；人为删档/旧版混入场景由状态机覆盖（file_missing → failed）。
- **局限**：旧版结果混入的物理识别（如按内容哈希）未做，依赖运行前清理目录（README 已写明）。

### P0-5 时间因果性检查

- **原问题**（评审）：提前扫描未来真实货物可能影响当前决策。
- **核查结论**：吸货是**车辆到达 B 时的物理装载**（事件时间顺序），决策在 T 只用 T 信息 + 预测；`forecast_time=as_of=决策时刻` 已在第二轮修复。缺的是测试证据。
- **修改**：仅补测试 `test_r3_causality_no_leak`——未来埋 999 箱大事件，T 时刻预测不得看见（pred=30）；forecast_time 不晚于决策时刻；越界预测被拒。
- **截断测试**：`compare_truncated.py` 第二轮已改动态余量（≥300 分钟，按最大累计标准运输时间），比较维度含发车时间/路径/始发装载/决策时可观察库存；说明：余量含义=覆盖最长可行路径全程，避免把"截断后才发生的到车装载"误算进过去决策一致性。
- **局限**：全量截断重跑仍待正式运行后执行（本轮不跑全量）。

---

## 2. P1 / P2 处置

| 项 | 处置 | 说明 |
|---|---|---|
| P1-1 等待/直发/拼车经济性 | **保守完善** | 保留"预测截止前无新增才提前直发"（上轮实测"凑不满就直发"会打散合并，已回退并记录）；机会成本不重复扣（OC 只在拼车收益侧）；兜底：时效截止强制合法发车、预测 unknown 不激进绕行。新增测试：满载→等、无收益→发、经济→拼、破坏满载→拒拼、超时效→兜底 |
| P1-2 敏感性工具 | 已达标 | 使用正式预测器+调度器；支持指定日期/ΔT/单参数扫描/结果目录；小样本冒烟通过（不跑全量） |
| P1-3 多站拼车边界 | 已明确 | **最多 3 个装载点（A→B→C→D 三段）**；B 用三层预测、C 暂用确定性库存；候选由合法 OD 路径剪枝生成，不做任意长度全局最优；README 已声明 |
| P1-4 性能 | 零风险项已做 | 预测结果按 (线路,时间窗) 缓存（含时间信息，不跨时点复用）；日志分批写。全量前瓶颈如仍明显，留待 profiling 后再动 |
| P2-1 日志/版本 | 已统一 | run.log 记模型版本、数据范围、参数、预测调用数、覆盖率、异常次数、校验状态、完成状态；run_config.json 同步 |
| P2-2 清理 | 已做 | `results/final/` 半成品 → `results/archive/round2_partial_20261208/`；no_pred/oracle 正式入口已不存在（保留官方 no_pool 基准与基础函数） |
| P2-3 README | 已按实码更新 | 架构、预测状态定义、多站边界、校验机制、已知限制 |

---

## 3. 测试报告（小样本，全量未跑）

| 套件 | 命令 | 结果 |
|---|---|---|
| P0 回归 | `python -B tools/p0_regression.py` | **10/10 通过**（未删任何原有用例） |
| D 集成 | `python tools/d_integration_tests.py` | **43/43 通过**（原 24 + 第三轮新增 19） |
| e2e 冒烟 | `python tools/_e2e_d_scheme.py` | 通过（含真实预测调用） |
| 小样本正式入口 | `python run.py --test work/_e2e/data --out work/_e2e/round3` | 9 档生成、`validation.json all_passed=true`、`run_status=completed_and_validated`、退出码 0 |
| 预测评价 | 随正式入口自动产出 | `forecast_metrics.csv`：valid=818 / unknown=36 / 覆盖率 95.8%（小样本口径） |
| 因果性 | 集成内 `test_r3_causality_no_leak` | 未来事件不泄漏、越界被拒 |
| 校验失败路径 | 集成内 `test_r3_validation_failure_exit` | 超载必被检出、状态语义正确 |

**关键证据**（详见 `results/development/round3/`）：
- 真实 Forecaster 促成拼车：profit=80，实装不含预测量；
- B 端口径：预测 80 vs 实际 80，MAE=0；
- low_confidence 折减：30+70×0.5=65 生效；
- 多车吸货守恒、部分装载、不重复分配。

---

## 4. 全量运行说明（本轮不执行，命令备好）

```bash
# 正式 9 档（ΔT=20..180 自动全覆盖）—— VSCode：「跑改善方案（全量）」等价
python -B run.py --test data --out results/final

# 成功判据：run_status.json = completed_and_validated 且退出码 0
#   （失败=非零退出 + run_status=failed + 失败原因）

# 官方校验（正式入口已内置；单独复核用）—— VSCode：「校验改善方案」
python -B tools/check_allocation.py --test data --dir results/final

# 预测评价（正式入口自动产出 forecast_metrics.csv；单独重算）
python -B dispatch/eval_forecast.py --test data --forecast results/final/forecast.csv --out results/final

# 敏感性（用正式 D 模型）
python -B tools/sensitivity.py --test data --out results/val

# 线路业务诊断
python -B dispatch/diagnose.py --test data --out results/val

# 截断（未来信息泄漏）测试
python -B tools/split_data.py --src data --cut "2026-08-25 00:00" --history runs/hist --test runs/test_week
python -B run.py --history runs/hist --test runs/test_week --out runs/week_full
python -B tools/split_data.py --src runs/test_week --cut "2026-08-28 12:00" --test runs/test_cut --only-before
python -B run.py --history runs/hist --test runs/test_cut --out runs/week_cut
python -B tools/compare_truncated.py --full runs/week_full --cut-run runs/week_cut --cut-data runs/test_cut --cut "2026-08-28 12:00" --report runs/truncation_report.csv
```

- **指定 ΔT**：正式入口固定跑 9 档，不提供单档开关（保证可比）。
- **中断续跑**：**不支持**断点续跑；中断后重跑整个 `--out` 目录即可（先清空或换目录，避免旧版结果混入）。
- ⚠️ **重跑前请 Shift+F5 停掉 VSCode 里仍挂着的旧调试进程**（本轮发现上次数值运行的 debugpy 进程仍持有 `results/final/run.log` 句柄，会导致写入冲突）。

---

## 5. 尚未解决的问题清单

| # | 问题 | 影响 | 影响正确性？ | 影响全量？ | 正式运行前须处理？ | 建议 |
|---|---|---|---|---|---|---|
| 1 | B 端实际值口径为"到车累计可供货量"，未扣期间他车消耗 | 评价略偏乐观（预测目标定义使然） | 否（口径已声明一致） | 否 | 否 | 若需剩余库存口径，需按车辆消耗事件重建库存轨迹，工作量大、收益有限 |
| 2 | low_confidence 折减因子默认关闭（无历史误差标定） | 低可信度线路保守程度依赖人工配置 | 否 | 否 | 否 | 全量后用 forecast_eval.csv 标定 |
| 3 | 多站拼车仅 3 装载点，第三点无预测 | 可能漏掉更长路径的机会 | 否（边界已声明） | 否 | 否 | 按 README 边界表述，不宣称全局最优 |
| 4 | 全量 9 档 + 截断重跑未执行（本轮指令禁止） | 无正式实验数字 | — | 是（待跑） | **是（负责人执行）** | 按第 4 节命令跑 |
| 5 | 性能：全量预测调用量级未实测 | 全量耗时未知 | 否 | 可能（耗时） | 否 | 全量前用 1~2 天数据试跑估时 |
| 6 | 旧版结果混入识别靠人工清理目录 | 误混入会污染结论 | 潜在 | 潜在 | **是（流程约束）** | 每次正式运行前清空/换 `--out` 目录 |

---

## 6. 验收对照（任务书第八节）

- [x] A/B 端统计口径清晰（A=窗口增量，B=到车累计可供货量）
- [x] B 端实际值与预测目标一致（80 vs 80，MAE=0）
- [x] valid / low_confidence / unknown 正确传递到调度与评价
- [x] 真实 Forecaster 改变实际调度决策（profit=80 促成拼车用例）
- [x] 预测值不直接作为真实装载量
- [x] 多车竞争不重复装载（守恒断言）
- [x] 到车/装载符合事件时间顺序
- [x] 等待/直发/拼车有经济性比较 + 兜底
- [x] 无已知未来信息泄漏（含因果性测试）
- [x] 官方校验失败→非零退出 + failed 状态
- [x] 原有回归全过（10/10，零删除）
- [x] 新增集成测试全过（43/43）
- [x] 小样本端到端含真实有效拼车案例
- [x] 小样本官方校验通过
- [x] 全量运行命令与说明就绪
- [x] 未启动 8 月全量
