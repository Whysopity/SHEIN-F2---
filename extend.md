# extend —— 扩展模块方案与状态（与官方交付分离）

本文件收纳**不属于赛题官方交付范围**的扩展功能。
官方交付 = 9 档逐车次明细（alloc_pool_dtXXX.csv）+ summary.csv + forecast.csv + 可运行代码 + 官方校验通过。

**定性原则（官方规则原文）**："等待费、工位数和 30 分钟服务等是扩展假设，不是官方硬规则，
也不能混入官方运输成本。" 官方运输成本 = 各趟车各路线段 trip_cost 之和，仅此而已。

**处置决定（2026-12-08）**：
1. 官方链（run.py / dispatch / decision / forecaster）**零改动**。
2. 扩展方案落在本文件 + 独立入口 `extend_dock_web.py`（有需要再运行）。
3. 报告正文不得引用未修复的扩展结论；可用扩展结论须标注"扩展假设，非官方规则"。

---

## 0. 独立扩展入口（已可用）

| 项 | 内容 |
| --- | --- |
| 文件 | `extend_dock_web.py`（只 import 官方模块，不改写它们） |
| 自检 | `python extend_dock_web.py selftest` |
| 单笔决策 | `python extend_dock_web.py decide --now "2026-08-15 10:00" --park 58 --dest 23 --cls repl --boxes 300` |
| 演示网页 | `python extend_dock_web.py serve --port 8766` |
| 状态/日志 | `work/extend_online_state.json`、`work/extend_decision_log.jsonl`、`work/extend_forecast.csv` |

**功能（网页五字段 → 预测方案 + 月台）**：

1. 输入校验：箱数必须正整数（拒小数/布尔）；货类/线路校验。
2. 预测：`forecaster.predict_boxes` + `predict_fill_probability`（签名显式；失败与无数据分开报）。
3. 四态决策：满载直发 / 拼车（共用 `decision.rules.depart_window`）/ 等待 / 直发；
   月台无空档时返回「月台受限」，不静默放行。
4. 月台真约束 `DockGate`：
   - `try_add` 失败记入 attempts（`ok=false`），禁止静默；
   - `find_slot` / `reserve_pair` 支持顺延发车（默认 +180min 内、步长 5min）；
   - `peak_report` 同时给「已登记峰值」与「尝试/拒绝计数」。
5. 输出带 `disclaimer`、`warning`（预测失败可见）、`dock` 明细。

**实测样本（2026-08-15 10:00 / 58→23 / repl）**：

| 输入箱数 | 决策 | 要点 |
| --- | --- | --- |
| 300 | 直发 | 预测 60min +134 箱，装载率 60% 不值得等；月台 58\|out、23\|in 已登记 |
| 650 | 等待 | 装载率 109%，装满概率 94%；暂不占月台 |
| 1.5 | 报错 | 箱数必须为正整数 |

---

## A. 月台工位 / 吞吐量（R2-13）

| 点 | 官方链现状 | 扩展侧（extend_dock_web） |
| --- | --- | --- |
| 区间重叠判定 | **已修**（`costs.py` 事件扫描真实最大并发） | 复用同一 `DockScheduler`，自检覆盖 cap=2 误拒场景 |
| `try_add` 失败静默 | **仍开放**（`online_schedule` 丢弃返回值） | **已修**：DockGate 全记账 + 顺延/拒绝可见 |
| 吞吐是否约束发车 | **否**（`record_dock` 仅诊断） | **真约束**：无空档 → 顺延或「月台受限」 |
| 峰值可信度 | 低（失败趟缺账） | 分「已登记 / 已尝试」两套口径 |

**结论**：
- 官方 9 档 **不受影响**（工位不进 trip_cost，checker 不查）。
- 「月台资源是否够用」只能引用扩展侧数字，且必须标注扩展假设。
- 官方 `extended_summary.csv` / `dock_log.csv` 仍不可直接当吞吐结论。

### 吞吐量模型（扩展口径）

- 每园区出港工位 `dock_out=4`、入港 `dock_in=4`（可 params 覆盖）。
- 首站/途经装货 30min 占出港，目的卸货 30min 占入港。
- 冲突定义：同园区同工位类型、时间重叠、瞬时并发 > 容量。
- 能力上界（参考）：单工位约 2 趟/小时 × 4 工位 = 8 趟/小时/方向（服务 30min）。

---

## B. 网页（decision/ 目录）状态

官方 `decision/` **保留不修**（不在交付清单）。可用能力已迁到 `extend_dock_web.py serve`。

| 编号 | 现象 | 官方 decision/ | extend_dock_web |
| --- | --- | --- | --- |
| R2-07 | 时间轴/真实时钟混用 | 未修 | 演示时间轴独立；输出 `now_str` 显式 |
| R2-11 | fill_probability 签名/吞异常 | 半修 | **已修**：显式签名 + 区分无数据/失败 |
| R2-16 | 网页网格参数非法 | 未修 | 扩展入口不暴露网格；决策参数固定 dT/horizon |
| R2-18 | boxes 静默截断 | **已修** | **已修**（自检覆盖） |
| R2-19 | decision_log 不落盘 | 未修 | **已修**：`extend_decision_log.jsonl` |
| R2-22 | 预测失败静默回退 demo | 未修 | **已修**：`forecast_error`/`warning` 可见；无 demo CSV 回退 |
| 页面免责 | 无 | 未修 | **已修**：页头横幅 + JSON `disclaimer` |

---

## C. 相关联但已随官方链整改的项

- R2-16 网格参数死循环：官方入口 `online_schedule` 已加正整数校验（回退 20）。
- R2-02 Q10 窗口/超载：官方调度用真实箱数判容量；Q10 仅收益筛选。
- R2-17 A 白名单全月污染：风险未证实；若用 A 候选表须在报告注明构建期间/来源。

---

## D. 交付边界提醒

1. 报告/总结 CSV 只引用官方口径：total_cost = Σ trip_cost（不含等待费/工位/惩罚）。
2. `extended_summary.csv`、`dock_log.csv`、`replay_*.csv`、`extend_decision_log.jsonl`
   仅作附录分析，结论须标注"扩展假设，非官方规则"。
3. 扩展网页/CLI 输出一律带"演示数据，不构成官方测算"。
4. **禁止**把 `extend_dock_web` 的月台受限/顺延结论写进官方可行性论证。

---

## E. 有需要时的推荐跑法

```bash
# 1) 自检（不依赖全量）
python extend_dock_web.py selftest

# 2) 单笔网页式输入 → 预测方案（含月台）
python extend_dock_web.py decide --now "2026-08-15 10:00" \
    --park 58 --dest 23 --cls repl --boxes 300

# 3) 本地演示页（8766，独立于官方 8765）
python extend_dock_web.py serve --port 8766
```

状态清空：删除 `work/extend_online_state.json`，或网页点「清空扩展状态」。
