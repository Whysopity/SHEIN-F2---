"""F2 统一入口 —— B 维护。

评委/自己都用同一条命令运行：
    python run.py --test <数据目录> --out <输出目录> [--history <历史目录>]
                 [--params P] [--uncertainty U] [--priority R] [--mode official|extended]

正式方案 = 事件驱动在线调度（online_schedule.py，因果可见池）。
1. 官方程序算"全部直发"基准（no_pool）
2. online_schedule：可见池 + 满载直发 + 滚动拼车 + 到期兜底；
   no_pred / pred / oracle 三模式共用同一调度器，只换信息源（R2-01/03）
3. 写出 9 档明细 + summary.csv（仅官方运输成本，不含等待费/月台罚金）

--mode extended 时额外输出 extended_summary.csv / dock_log.csv（现实扩展，不与官方成本混报）。
Default runs all three controls; --compare also runs the hindsight reference.

不写死 8 月、园区号或任何结果，换一批同格式数据也能跑。
任何参数/预测/优先级文件缺失时用默认值，不报错退出。
"""
import argparse
import json
import logging
import os
import sys

import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)
from f2common import (load_capacity, load_routes, load_transfer, to_str)  # noqa: E402
import simulate_no_pool  # noqa: E402

from dispatch import policy  # noqa: E402
from dispatch import a_loader  # noqa: E402
from dispatch.output import write_alloc  # noqa: E402
from dispatch.params_loader import load_all  # noqa: E402
from dispatch.online_schedule import online_schedule  # noqa: E402
from forecaster import Forecaster  # noqa: E402

DTS = list(range(0, 181, 20))  # 0,20,...,180


def make_predictor(fc, dT, base_time):
    """把分钟号包装成 C 的 forecaster 调用。

    ML-05 整改：预测窗只由「当前决策时刻 t + 事先约定的窗口 h」决定，
    绝不读 fc.max_min（测试数据真实末端），也不因未来末端变化而改窗或返回 0。
    窗口超出已观察数据的评价完整性由调用方在评价阶段显式标记，不在这里裁剪。

    as_of：实际发车决策时刻（分钟号）。预测窗起点 t_min 可以是 as_of+1
    （只预测决策后新增，不与可见池双计），但 forecast.csv 的 forecast_time
    必须记 as_of——tools/README「forecast_time 不得晚于用到这次预测的
    发车决策时刻」（验收项，评委会逐条核对）。
    """
    def pred(o, d, cls, t_min, h_min, as_of=None):
        ws = int(t_min)
        ft = int(ws if as_of is None else as_of)
        h = int(h_min)
        we = ws + h
        if we <= ws:
            return 0
        # C 的 v3 签名：(o,d,cls,forecast_time,delta_t,window_end=None,window_start=None)
        val = fc.predict_boxes(
            o, d, cls,
            base_time + pd.Timedelta(minutes=ft),
            dT,
            window_end=base_time + pd.Timedelta(minutes=we),
            window_start=base_time + pd.Timedelta(minutes=ws),
        )
        # 记录实际请求窗（供评价阶段标记完整性），不裁剪预测本身
        if getattr(fc, "_logs", None) is not None and fc._logs:
            fc._logs[-1]["request_window"] = [ws, we]
            # 数据不足（estimator=none）→ 返回 None 表示"未知"，
            # 调度方按保守策略处理（不提前直发、不放大 B 收益），不伪造 0。
            if fc._logs[-1].get("method") == "none":
                return None
        return val
    return pred


def make_arrival_predictor(fc, base_time):
    """B 端到车可用量预测（D 方案正式接口，P0-2 整改）。

    返回 ArrivalForecast（.total 可当数字用；.status ∈ valid/low_confidence/unknown）
    或 None（未知=无可靠依据）。current_staged 由调度器传入真实可见池，
    避免三层重复累计。forecast_time 一律记决策时刻 as_of。
    异常处理：数据不足→unknown；程序错误→记录并计数，不静默吞掉。
    """
    state = {"errors": 0, "last_error": None}

    def pred_arrive(o, d, cls, t_at_b, as_of=None, current_staged=0):
        ft = int(t_at_b if as_of is None else as_of)
        if int(t_at_b) < ft:
            return None
        try:
            result = fc.predict_available_at_arrival(
                o, d, cls,
                arrival_time=base_time + pd.Timedelta(minutes=int(t_at_b)),
                forecast_time=base_time + pd.Timedelta(minutes=ft),
                current_staged=int(current_staged or 0),
            )
        except ValueError:
            # 输入不合法（如 arrival_time < forecast_time）→ 未知，保守处理
            return None
        except Exception as e:
            # 程序内部错误：记录不静默，累计超阈值暴露（P0-2 要求）
            state["errors"] += 1
            state["last_error"] = f"{type(e).__name__}: {e}"
            logging.exception(
                f"arrival_predictor unexpected error on {o}>{d}/{cls} "
                f"t_at_b={t_at_b}: {e}")
            if state["errors"] > 50:
                raise RuntimeError(
                    f"预测模块系统性失效（累计 {state['errors']} 次异常，"
                    f"最近: {state['last_error']}），本次运行不满足 D 方案有效性要求")
            return None
        if getattr(fc, "_logs", None):
            fc._logs[-1]["pred_type"] = "available_at_arrival"
            fc._logs[-1]["request_window"] = [ft, int(t_at_b)]
            fc._logs[-1]["layers"] = result.layers
        return result
    pred_arrive.state = state
    return pred_arrive


def make_oracle_predictor(oracle_series):
    """理想预测（分析参照）：返回 [t, t+h) 真实新增箱量（R2-08：箱量而非行数）。

    oracle_series: {(o,d,cls): (sorted_mins, cum_boxes)}，cum 比 mins 长 1。
    """
    import bisect

    def pred(o, d, cls, t_min, h_min, as_of=None):
        s, cum = oracle_series.get((int(o), int(d), cls)) or ([], [0])
        t0, h = int(t_min), int(h_min)
        if h <= 0:
            return 0
        lo = bisect.bisect_left(s, t0)
        hi = bisect.bisect_left(s, t0 + h)
        return int(cum[hi] - cum[lo])
    return pred


def run_mine(test_dir, out_dir, history_dir=None, mode="pred", base_time=None,
             write_detail=True, params=None, uncertainty=None, priority=None,
             out_mode="official", candidates=None, priorities=None, static_dt=None):
    """跑 D 方案（预测驱动型动态运输调度）。mode="pred" 为唯一正式模式；
    no_pred: formal control; oracle: optional hindsight reference.
    out_mode = "official" / "extended"
    """
    params = params or {}
    uncertainty = uncertainty or {}
    priority = priority or {}
    os.makedirs(out_dir, exist_ok=True)
    if base_time is None:
        # 分钟号基准：与 f2common.to_min 的 BASE 一致，绝不能传数据日期
        base_time = pd.Timestamp("2026-01-01 00:00")
    elif base_time != pd.Timestamp("2026-01-01 00:00"):
        print(f"[warn] base_time={base_time} 与分钟号基准 2026-01-01 不一致，"
              "强制改用基准，否则 forecast.csv 时间戳会漂移", flush=True)
        base_time = pd.Timestamp("2026-01-01 00:00")
    T = load_transfer(test_dir)
    std, cost = load_routes(test_dir)
    cap = load_capacity(test_dir)
    T = T.sort_values(["m", "file", "line"], kind="mergesort")

    groups = {
        k: list(zip(g.m, g.box_qty, g.file, g.line))
        for k, g in T.groupby(["origin_park_id", "dest_park_id", "cls"])
    }
    # T 后续不再使用（check 是独立入口）；尽早释放，避免与 Forecaster 叠峰
    del T

    # 真实未来到货累计（oracle 用）：key -> (排序分钟, 箱量前缀和)
    # R2-08 整改：累计 box_qty 而非明细行数；[ws, we) 口径
    oracle_series = {}
    if mode == "oracle":
        for k, rows in groups.items():
            pairs = sorted((r[0], r[1]) for r in rows)
            mins = [p[0] for p in pairs]
            cum = [0]
            for _, b in pairs:
                cum.append(cum[-1] + b)
            oracle_series[k] = (mins, cum)

    fc = None
    if mode == "pred":
        fc = Forecaster(test_dir, history_dir)
        fc.start_forecast_stream(out_dir)

    summary = []
    ext_rows = []
    ablation_rows = []
    merge_rows = []
    all_dock_logs = []
    for dT in DTS:
        # 关拼车基线（无拼车直发）：simulate_one_group 仅作分析用 off 版，
        # 不作为在线已知尾车集合来源（M5-01）。
        base_trips = []
        for (o, d, cls), rows in groups.items():
            capacity = cap(o, cls)
            for depart_min, loads in policy.simulate_one_group(rows, capacity, dT):
                base_trips.append(dict(origin=o, dest=d, cls=cls,
                                       depart=depart_min, loads=loads))
        off_cost = 0.0
        off_trips_n = 0
        off_tail = 0
        for t in base_trips:
            o, d, cls = t["origin"], t["dest"], t["cls"]
            bx = sum(x[2] for x in t["loads"])
            c = cap(o, cls)
            off_cost += sum(cost[(p, q)] for p, q in zip([o, d][:-1], [o, d][1:]))
            off_trips_n += 1
            off_tail += bx < c

        # 正式调度：ΔT=0 走官方直发保证对齐；ΔT>0 走事件驱动在线调度。
        # 在线调度只用 m<=t 的已发生数据，发车不早于决策时刻（M5-01）。
        if dT == 0:
            all_trips = base_trips
            n_merge, gain, dock_log, ext = 0, 0.0, [], {}
        elif mode == "no_pred":
            all_trips, n_merge, gain, dock_log, ext = online_schedule(
                groups, cap, std, cost, dT, params=params,
                uncertainty=uncertainty, priority=priority,
                whitelist=candidates, static_dt=static_dt,
                use_wait_fee=(out_mode == "extended"),
                record_dock=(out_mode == "extended"))
        else:
            # R2-01/03 整改：pred/oracle 与 no_pred 共用同一在线调度器，
            # 只换信息源。预测仅作“预计能自装满则暂缓提前拼车”防打断保护。
            pred_fn = None
            arr_fn = None
            if mode == "pred":
                pred_fn = make_predictor(fc, dT, base_time)
                arr_fn = make_arrival_predictor(fc, base_time)
            else:
                pred_fn = make_oracle_predictor(oracle_series)
                arr_fn = None  # oracle 仅作 A 端调试参照，不伪造 B 三层
            all_trips, n_merge, gain, dock_log, ext = online_schedule(
                groups, cap, std, cost, dT, params=params,
                uncertainty=uncertainty, priority=priority,
                whitelist=candidates, static_dt=static_dt,
                predictor=pred_fn, arrival_predictor=arr_fn,
                use_wait_fee=(out_mode == "extended"),
                record_dock=(out_mode == "extended"))
        all_dock_logs.extend(dict(r, delta_t=dT) for r in dock_log)

        total_cost = 0.0
        trips = tail = 0
        rate_sum = 0.0
        alloc = []
        for k, t in enumerate(all_trips):
            o, d, cls = t["origin"], t["dest"], t["cls"]
            loads = t["loads"]
            boxes_here = sum(x[2] for x in loads)
            capacity = cap(o, cls)
            route_nodes = t.get("route", [o, d])
            departs = t.get("departs", [t["depart"]])
            seg_cost = sum(cost[(p, q)] for p, q in zip(route_nodes[:-1], route_nodes[1:]))
            total_cost += seg_cost
            trips += 1
            tail += boxes_here < capacity
            rate_sum += boxes_here / capacity

            if dT > 0 and write_detail:
                tid = f"P{dT:03d}-{o}-{d}-{cls}-{k}"
                route = ">".join(str(x) for x in route_nodes)
                depart_times = "|".join(
                    f"{p}@{to_str(pd.Series([tm])).iloc[0]}"
                    for p, tm in zip(route_nodes[:-1], departs)
                )
                for f, line, boxes in loads:
                    alloc.append((tid, route, depart_times, f, line, boxes))

        if dT > 0 and write_detail:
            write_alloc(alloc, dT, "pool", out_dir)

        summary.append(dict(
            delta_t=dT, scheme="pool", total_cost=round(total_cost, 2),
            trips=trips, avg_load_rate=round(rate_sum / trips, 4) if trips else 0,
            tail_trips=tail, wmape="",
        ))
        if out_mode == "extended":
            ablation_rows.append(dict(
                delta_t=dT,
                off_cost=round(off_cost, 2), on_cost=round(total_cost, 2),
                cost_delta=round(total_cost - off_cost, 2),
                off_trips=off_trips_n, on_trips=trips,
                off_tail_trips=off_tail, on_tail_trips=tail,
            ))
            merge_rows.extend(ext.get("merge_log", []))
            ext_rows.append(dict(
                delta_t=dT, scheme="pool",
                official_cost=round(total_cost, 2),
                n_merge=n_merge, merge_gain=round(gain, 2),
                trips=trips, tail_trips=tail,
                dock_peak_out=max((v for (p, k), v in ext.get("dock_peak", {}).items()
                                   if k == "out"), default=0),
                dock_peak_in=max((v for (p, k), v in ext.get("dock_peak", {}).items()
                                  if k == "in"), default=0),
            ))
        msg = (f"[{mode}] ΔT={dT:3d} 成本 {total_cost:,.0f} 车次 {trips:,} "
               f"合并 {n_merge} 趟")
        print(msg, flush=True)
        logging.info(msg)

        if fc is not None:
            fc.flush_forecast(out_dir)
        del alloc, all_trips, base_trips

    # 预测日志：D 方案正式运行必须写 forecast.csv（可追溯到调度决策）
    if fc is not None and mode == "pred":
        fc.flush_forecast(out_dir, "forecast.csv")
        # 预测评价随正式入口一并产出 forecast_metrics.csv（任务书交付清单）
        del pred_fn, arr_fn, fc, groups
        from dispatch.eval_forecast import evaluate as evaluate_forecast
        evaluate_forecast(test_dir, os.path.join(out_dir, "forecast.csv"), out_dir)
        logging.info("forecast metrics written")

    if out_mode == "extended":
        pd.DataFrame(ext_rows).to_csv(os.path.join(out_dir, "extended_summary.csv"), index=False)
        if all_dock_logs:
            pd.DataFrame(all_dock_logs).to_csv(os.path.join(out_dir, "dock_log.csv"), index=False)
        if priorities:
            pd.DataFrame(a_loader.verify_order_rows(priorities)).to_csv(
                os.path.join(out_dir, "verify_order.csv"), index=False)
        if ablation_rows:
            pd.DataFrame(ablation_rows).to_csv(
                os.path.join(out_dir, "replay_ablation.csv"), index=False)
        if merge_rows:
            pd.DataFrame(merge_rows).to_csv(
                os.path.join(out_dir, "replay_merges.csv"), index=False)
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", default=None)
    ap.add_argument("--test", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--params", default=None, help="参数文件 .py 或 .xlsx")
    ap.add_argument("--uncertainty", default=None, help="预测不确定性文件 .py 或 .xlsx")
    ap.add_argument("--priority", default=None, help="优先级文件 .py 或 .xlsx")
    ap.add_argument("--mode", choices=["official", "extended"], default="official")
    ap.add_argument("--candidates", default=None,
                    help="A 的 B_candidate_paths_dt060.csv（静态候选白名单）")
    ap.add_argument("--priority-list", default=None,
                    help="A 的 B_route_class_priorities.csv（验证顺序）")
    ap.add_argument("--static-path", default=None,
                    help="A 的 A_candidate_path_static_dt.csv（逐路径逐档静态时效）")
    ap.add_argument("--static-loading", default=None,
                    help="A 的 A_candidate_loading_static_dt.csv（逐装载点等待预算）")
    ap.add_argument("--compare", action="store_true",
                    help="Include the optional hindsight reference")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    log_path = os.path.join(a.out, "run.log")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(log_path, mode="w", encoding="utf-8"),
                  logging.StreamHandler()])
    logging.info(f"[run_config] test={a.test} out={a.out} history={a.history} "
                 f"mode={a.mode} scheme=D pred-driven  time={pd.Timestamp.now()}")

    params, uncertainty, priority = load_all(a.params, a.uncertainty, a.priority)
    print(f"[params] window={params.get('window_min')} wait_free={params.get('wait_free_min')} "
          f"dock_out={params.get('dock_out')} mode={a.mode}", flush=True)

    # A 的交付物：缺失则不过滤、不排序，不报错
    candidates = a_loader.load_candidates(a.candidates)
    priorities = a_loader.load_priority_list(a.priority_list)
    static_dt = a_loader.load_static_dt(a.static_path, a.static_loading)
    if candidates:
        print(f"[A] 候选白名单 {len(candidates)} 条（全档生效）", flush=True)
    if priorities:
        print(f"[A] 验证优先级 {len(priorities)} 个组合", flush=True)
    if static_dt:
        print(f"[A] 静态时效表 {len(static_dt)} 路径", flush=True)

    base_time = pd.Timestamp("2026-01-01 00:00")

    # 1) 官方基准
    base = simulate_no_pool.run(a.test, a.out, write_alloc=True)

    # 2) D 方案正式运行（预测驱动，唯一正式模式）
    mine = run_mine(a.test, a.out, a.history, mode="pred", base_time=base_time,
                    write_detail=True, params=params, uncertainty=uncertainty,
                    priority=priority, out_mode=a.mode,
                    candidates=candidates, priorities=priorities,
                    static_dt=static_dt)

    # 正式无预测对照
    control_dir = os.path.join(a.out, "no_pred")
    control = run_mine(a.test, control_dir, mode="no_pred", base_time=base_time,
                       params=params, uncertainty=uncertainty, priority=priority,
                       out_mode=a.mode, candidates=candidates, priorities=priorities,
                       static_dt=static_dt)
    base_by_dt = {row["delta_t"]: row for row in base}
    control_by_dt = {row["delta_t"]: row for row in control}
    oracle = {}
    if a.compare:
        oracle = {row["delta_t"]: row["total_cost"] for row in run_mine(
            a.test, a.out, a.history, mode="oracle", base_time=base_time,
            write_detail=False, params=params, uncertainty=uncertainty,
            priority=priority, candidates=candidates, priorities=priorities,
            static_dt=static_dt)}
    comparison = []
    for row in mine:
        dt = row["delta_t"]
        if dt == 0:
            continue
        direct = base_by_dt[dt]
        current = control_by_dt[dt]
        cost = row["total_cost"]
        direct_saving = direct["total_cost"] - cost
        forecast_saving = current["total_cost"] - cost
        result = dict(delta_t=dt, no_pool=direct["total_cost"],
                      no_pred=current["total_cost"], D_pred=cost,
                      saving_vs_no_pool=round(direct_saving, 2),
                      saving_rate_vs_no_pool=direct_saving / direct["total_cost"] if direct["total_cost"] else None,
                      forecast_saving=round(forecast_saving, 2),
                      forecast_saving_rate=forecast_saving / current["total_cost"] if current["total_cost"] else None)
        if oracle:
            result["oracle"] = oracle[dt]
        comparison.append(result)

    # summary.csv：官方成本 + 相对 no_pool 节约额/节约率（任务书口径）
    base_cost = {r["delta_t"]: r["total_cost"] for r in base}
    for r in mine:
        bc = base_cost.get(r["delta_t"])
        if bc:
            r["no_pool_cost"] = round(bc, 2)
            r["saving_abs"] = round(bc - r["total_cost"], 2)
            r["saving_rate"] = round((bc - r["total_cost"]) / bc, 6) if bc else ""
        else:
            r["no_pool_cost"] = r["saving_abs"] = r["saving_rate"] = ""
    pd.DataFrame(base + mine).to_csv(os.path.join(a.out, "summary.csv"), index=False)
    mid = os.path.join(a.out, "summary_no_pool.csv")
    if os.path.exists(mid):
        os.remove(mid)

    # run_config.json：本次运行参数与模型版本
    cfg = dict(scheme="D_pred_driven_dynamic_dispatch",
               model_version="D.round2",
               test_dir=a.test, out_dir=a.out, history_dir=a.history,
               mode=a.mode, deltas=DTS, params={k: v for k, v in params.items()},
               grid_min=params.get("window_min", 20),
               pool_late_frac=params.get("pool_late_frac", 1.0 / 3.0),
               oc_coef=params.get("oc_coef", 1.0),
               min_wait_boxes=params.get("min_wait_boxes", 1),
               min_b_arrival_boxes=params.get("min_b_arrival_boxes", 1),
               forecaster="seasonal_wd3_upstream",
               predictor_iface="predict_boxes(A) + predict_available_at_arrival(B)",
               run_time=str(pd.Timestamp.now()))
    with open(os.path.join(a.out, "run_config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2, default=str)

    # 官方分配校验：check_result.csv（逐档表）+ validation.json（统一摘要）
    # P0-4 硬门槛：校验失败/缺档/异常 → 非零退出，不得标记正式成功
    validation_ok = False
    validation_error = None
    try:
        import check_allocation
        val_rows = []
        for dT in DTS:
            if dT == 0:
                continue
            p = os.path.join(a.out, f"alloc_pool_dt{dT:03d}.csv")
            if not os.path.exists(p):
                val_rows.append(dict(file=os.path.basename(p), delta_t=dT,
                                     passed=False, errors="file_missing"))
                continue
            r = check_allocation.check(a.test, p, verbose=False)
            val_rows.append(r)
        pd.DataFrame(val_rows).to_csv(os.path.join(a.out, "check_result.csv"), index=False)
        control_checks = []
        for row in comparison:
            dt = row["delta_t"]
            path = os.path.join(control_dir, f"alloc_pool_dt{dt:03d}.csv")
            check = check_allocation.check(a.test, path, verbose=False)
            check["cost_matches"] = check.get("total_cost") == row["no_pred"]
            control_checks.append(check)
        pd.DataFrame(control_checks).to_csv(
            os.path.join(control_dir, "check_result.csv"), index=False)
        validation_ok = (
            all(check.get("passed") and check.get("total_cost") == row["D_pred"]
                for check, row in zip(val_rows, comparison))
            and all(check.get("passed") and check["cost_matches"] for check in control_checks)
        )
        table = pd.DataFrame(comparison)
        table["validated"] = validation_ok
        table.to_csv(os.path.join(a.out, "compare.csv"), index=False)
        summary = dict(validated=validation_ok, delta_count=len(table))
        for column in ("saving_rate_vs_no_pool", "forecast_saving_rate"):
            rates = table[column].dropna()
            summary[f"average_{column}"] = float(rates.mean()) if len(rates) == len(table) else None
        with open(os.path.join(a.out, "compare_summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        validation = dict(
            scheme="D_pred", run_time=str(pd.Timestamp.now()),
            all_passed=validation_ok,
            files=val_rows,
            no_pred_files=control_checks,
        )
        with open(os.path.join(a.out, "validation.json"), "w", encoding="utf-8") as f:
            json.dump(validation, f, ensure_ascii=False, indent=2, default=str)
        logging.info(f"validation all_passed={validation_ok}")
    except Exception as e:
        validation_error = f"{type(e).__name__}: {e}"
        logging.exception(f"official validation failed to run: {e}")

    # 运行状态文件（P0-4）：running → completed_and_validated / failed
    run_status = dict(
        status="completed_and_validated" if validation_ok else "failed",
        validation_ok=validation_ok,
        validation_error=validation_error,
        model_version="D.round3",
        summary_rows=len(mine),
        run_time=str(pd.Timestamp.now()),
    )
    with open(os.path.join(a.out, "run_status.json"), "w", encoding="utf-8") as f:
        json.dump(run_status, f, ensure_ascii=False, indent=2, default=str)

    if not validation_ok:
        logging.error(f"[failed] 官方校验未通过 validation_ok={validation_ok} "
                      f"error={validation_error}")
        print("FAILED: official validation not passed ->", a.out, flush=True)
        sys.exit(1)
    logging.info(f"[done] summary_rows={len(mine)} time={pd.Timestamp.now()}")
    print("done ->", a.out, flush=True)


if __name__ == "__main__":
    main()
