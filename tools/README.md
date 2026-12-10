# tools 使用说明

只依赖 Python 3.10+、pandas、openpyxl。所有工具在 8 月全月数据上验证过：simulate_no_pool.py 的 10 档成本与 reference/baseline_8月.csv 完全一致；check_allocation.py 能识别漏分、超载、混装、超时、无效线路等错误。

| 工具                   | 作用                                   | 用时参考（8 月全月，普通笔记本）           |
| -------------------- | ------------------------------------ | --------------------------- |
| simulate_no_pool.py  | “全部直发”参考实现，输出 10 档汇总和 9 档逐车次明细       | 约 1.5 分钟                    |
| chec档k_allocation.py | 校验逐车次分配明细并按 route 表重算成本；评委复跑用的是同一套规则 | 单约 1—4 分钟（ΔT 越小越慢），九档合计十几分钟 |
| split_data.py        | 把数据切成「历史 + 测试」，或把测试数据截断到某个时点         | 几十秒                         |
| compare_truncated.py | 比对完整运行与截断运行，检查是否用到了未来数据              | 几秒                          |
| ../run_template.py   | 提交入口模板，演示统一命令和全部输出文件                 | 约 2 分钟                      |

校验程序的几条硬要求（不满足即“不通过”或退出码非 0）：

- 文件名须为 `alloc_{scheme}_dt{ΔT 三位}.csv`，文件内的 `delta_t`、`scheme` 须与文件名一致，ΔT 只能取 0、20、……、180。
- `trip_id`、`route`、`depart_times` 等列不得为空；`boxes` 须为正整数。
- 明细文件为空，或 `--dir` 目录下缺少 9 档拼车明细（alloc_pool_dt020—dt180），均视为不通过。开发时只想校验已有的几档，可加 `--allow-partial`。
- `no_pool` 明细只供你自查；评委计算节约率时，“全部直发”成本由 `simulate_no_pool.py` 重新计算，不采用提交的 no_pool 明细。

## 评委怎么复跑（在 8 月全月数据上）

```bash
python run.py --test data --out work/full
python tools/check_allocation.py --test data --dir work/full
```

上面的评委命令不带 `--history`。为保险起见，请让你的代码在没有 `--history` 时也能正常运行；需要历史统计的，只用 `--test` 数据中决策时点及之前的部分。

## 检验方案换一周是否稳定（例如用前 24 天定参数、最后一周验证）

```bash
python tools/split_data.py --src data --cut "2026-08-25 00:00" --history work/hist --test work/test
python run.py --history work/hist --test work/test --out work/out
python tools/check_allocation.py --test work/test --dir work/out
```

## 自查有没有用到未来数据

```bash
python tools/split_data.py --src work/test --cut "2026-08-28 12:00" --test work/test_cut --only-before
python run.py --history work/hist --test work/test_cut --out work/out_cut
python tools/compare_truncated.py --full work/out --cut-run work/out_cut --cut-data work/test_cut --cut "2026-08-28 12:00" --margin 240
```

截断比对会按车次核对线路、发车时刻和完整装载清单，不要求两次运行的车次编号文字相同。正式自查须提供齐全的九档文件；缺少文件或没有完成实际比对时，工具将报告无法完成并以非零状态退出。开发时只想比对已有的几档，可加 `--allow-partial`（空文件仍不放行，结果不能作为正式自查结论）。比对一致仅表示在所比较的截断点和时间范围内未发现决策变化。该工具只比较首发园区在 cut − margin 之前发出的车次，向前看的时间不超过 margin（默认 240 分钟）的决策不一定能被发现，因此它只是自查工具，是否使用了未来数据由评委结合代码审阅判断。

## 输出文件格式

**summary.csv**：每行一个「方案 × ΔT」，共 20 行。

| 字段 | 说明 |
| --- | --- |
| delta_t | 0、20……180 |
| scheme | no_pool / pool |
| total_cost | 总成本 |
| trips | 总车次 |
| avg_load_rate | 平均满载率（各车装载箱数 ÷ 满载箱数的平均） |
| tail_trips | 尾车数（未装满的车） |
| wmape | 仅 pool 行填写，货量预测 WMAPE；没做预测留空 |

**alloc_{scheme}_dt{ΔT 三位}.csv**（如 alloc_pool_dt060.csv）：每行 = 某趟车装了某一行明细的若干箱。

| 字段 | 说明 | 示例 |
| --- | --- | --- |
| delta_t | ΔT 档位 | 60 |
| scheme | no_pool / pool | pool |
| trip_id | 车次编号，同一趟车各行相同 | P060-12 |
| route | 途经园区，用 > 连接，最后一个是目的园区 | 3>28>23 |
| depart_times | 各园区发车时间，用 \| 连接，不含目的园区 | 3@2026-08-01 08:00\|28@2026-08-01 09:00 |
| file | transfer_detail 文件名 | transfer_detail_1.csv |
| line | 文件中的行号（表头为第 1 行，数据从第 2 行开始） | 25738 |
| boxes | 这趟车装了该行多少箱 | 34 |

途经园区的发车时间必须等于上一园区发车时间 + 该段标准耗时；同一行明细可以拆到多趟车，各趟箱数之和须等于该行原始箱数。

发车时间不要求等满 ΔT：只要车上每箱货在各自装车园区的发车时刻之前已进入暂存、并能在截止时刻前送达，提前直发、提前出发拼车都能通过校验。

**forecast.csv**（或每档一份 forecast_dtXXX.csv）：方案用到预测时输出，记录决策实际用到的每一次预测。

| 字段 | 说明 |
| --- | --- |
| delta_t | ΔT 档位（各档共用一套预测时可填 all） |
| forecast_time | 预测时点 |
| route | 线路，如 58>23 |
| goods_class | repl / rbc / non |
| window_start, window_end | 预测时段 |
| pred_boxes | 预测箱数 |

- forecast_time 不得晚于用到这次预测的发车决策时刻，预测只能用 forecast_time 及之前的数据。校验程序不检查 forecast.csv 和 summary.csv，这两个文件由评委核对。
- 预测的对象可以是某线路一段时间内进入暂存的箱数，也可以是途经园区到车时的待装箱数；如果你的预测不是箱数（例如“这车能否在时限前装满”的概率），可以在上表之外增加列，并在代码说明里写明含义。
- summary.csv 的 wmape = Σ|预测箱数 − 实际箱数| ÷ Σ实际箱数，按预测明细逐条与该时段实际进入暂存的箱数对比计算，仅作参考，不直接计分。
