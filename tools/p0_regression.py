"""五项 P0 原生回归入口（面向当前候选代码根目录）。

用法：python -B tools/p0_regression.py
输出：work/p0_regression_results.json（逐例输入/预期/实际/断言/哈希/退出码）
不做 AST 改写、不替换求解器、不固定预测值；单元例用真实模块，内存 Engine 仅隔离 I/O。
"""
import hashlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import pandas as pd  # noqa: E402
from tools.f2common import load_transfer, load_routes, load_capacity  # noqa: E402
from dispatch.online_schedule import online_schedule  # noqa: E402
from dispatch.rolling_match import _unc_q10  # noqa: E402
from dispatch.params_loader import _norm_uncertainty, UNC_REJECTIONS  # noqa: E402
from decision.rules import depart_window  # noqa: E402
from decision.online import Engine  # noqa: E402
import run as candidate_run  # noqa: E402
from forecaster import Forecaster  # noqa: E402

FILES = ["run.py", "dispatch/online_schedule.py", "dispatch/rolling_match.py",
         "dispatch/params_loader.py", "decision/online.py", "forecaster.py",
         "tools/f2common.py", "decision/rules.py"]
HASHES = {f: hashlib.sha256(open(os.path.join(ROOT, f), "rb").read()).hexdigest()
          for f in FILES}

RESULTS = []


def jsonable(o):
    """递归转成可 JSON 序列化（numpy 标量/tuple key/DataFrame 等）。"""
    import numpy as np
    if isinstance(o, dict):
        return {str(k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(x) for x in o]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, (pd.Timestamp,)):
        return str(o)
    if o is None or isinstance(o, (str, int, float, bool)):
        return o
    return str(o)


def rec(case, expected, actual, asserts, kind="unit", substitutions=None):
    RESULTS.append(dict(
        case_id=case,
        candidate_code_sha256=HASHES,
        module_path=ROOT,
        execution_kind=kind,
        substitutions=substitutions or [],
        expected=jsonable(expected),
        actual=jsonable(actual),
        assertions=jsonable(asserts),
        status="pass" if all(asserts.values()) else "fail",
    ))


def sched(name, dT=60):
    p = os.path.join(ROOT, "work", "p0_cases", name)
    T = load_transfer(p).sort_values(["m", "file", "line"], kind="mergesort")
    std, cost = load_routes(p)
    cap = load_capacity(p)
    groups = {k: list(zip(g.m, g.box_qty, g.file, g.line))
              for k, g in T.groupby(["origin_park_id", "dest_park_id", "cls"])}
    return online_schedule(groups, cap, std, cost, dT)


def actions(ext):
    return [(d["decision_time"], d["depart"], d["kind"], int(d["origin"]),
             None if d.get("via") is None else int(d["via"]), d["boxes"],
             d["remain_cap"]) for d in ext["decision_log"]]


def mem_engine():
    e = Engine.__new__(Engine)
    e.std = {(1, 2): 10, (2, 9): 10, (1, 9): 20}
    e.cost = {(1, 2): 20, (2, 9): 100, (1, 9): 100}
    e.cap = lambda o, cls: 720
    e.shortcuts = {(1, 9): [(2, 80, 0)]}
    e.dT = 60
    e.horizon = 60
    e.fill_threshold = 0.85
    e.forecaster = None
    e.forecast = {}
    e.state = {"pool": [], "tasks": [], "seq": 1}
    e.save = lambda: None
    e.flush_forecast = lambda *a, **k: None
    return e


def main():
    # -- R01-01 T19: 19 分及之前两版本动作一致 --
    _, _, _, _, e_full = sched("T19_full")
    _, _, _, _, e_pref = sched("T19_prefix")
    a_full, a_pref = actions(e_full), actions(e_pref)
    pre_f = [a for a in a_full if a[0] <= 19]
    pre_p = [a for a in a_pref if a[0] <= 19]
    rec("R01-01", "19分及之前两版本已承诺动作一致",
        dict(full=a_full, prefix=a_pref, prefix_le19=(pre_f, pre_p)),
        dict(prefix_equal=pre_f == pre_p,
             no_retro_depart=all(a[1] >= a[0] for a in a_full + a_pref)))

    # -- R01-02 T26: 39 分及之前决策一致 --
    _, _, _, _, e_nf = sched("T26_no_future")
    _, _, _, _, e_wf = sched("T26_with_future")
    a_nf, a_wf = actions(e_nf), actions(e_wf)
    pre_nf = [a for a in a_nf if a[0] <= 39]
    pre_wf = [a for a in a_wf if a[0] <= 39]
    rec("R01-02", "39分及之前决策一致；未来满载不改变0分决策",
        dict(no_future=a_nf, with_future=a_wf),
        dict(prefix_equal=pre_nf == pre_wf,
             t0_merge_same=any(a[0] == 0 and a[2] == "拼车" for a in a_nf) ==
                           any(a[0] == 0 and a[2] == "拼车" for a in a_wf)))

    # -- R01-03 回溯边界 --
    w = depart_window(50, 50, 100, 100, 10, 60, 20)
    inter = (max(w[0], 100), w[1]) if w and max(w[0], 100) <= w[1] else None
    rec("R01-03", "数学窗[90,90]与决策100无交集→拒绝，不倒填90",
        dict(math_window=w, intersect=inter),
        dict(rejected=inter is None))

    # -- R01-07 正向功能 --
    a_pos = actions(sched("positive")[4])
    rec("R01-07", "存在净节省为正的真实拼车，改变路线/装载",
        dict(actions=a_pos), dict(has_merge=any(a[2] == "拼车" for a in a_pos)))

    # -- R02-01/Q10 容量：A400+B400 不合车且守恒 --
    trips, _, _, _, e_cap = sched("cap_q10")
    acts_cap = actions(e_cap)
    box_cap = sum(sum(x[2] for x in t["loads"]) for t in trips)
    rec("R02-01", "800箱不生成800单车；全部有去向；不超720",
        dict(actions=acts_cap, total_boxes=box_cap),
        dict(no_overcap=all(a[5] <= 720 for a in acts_cap),
             remain_nonneg=all(a[6] >= 0 for a in acts_cap),
             conservation=box_cap == 800))

    # -- R03-02/03/04 决策时刻过滤 + 多版本 + 错窗 --
    unc = {(2, 9, "repl"): [(30, 10, 70, 100.0, 200.0, 300.0)]}
    unc2 = {(2, 9, "repl"): [(5, 10, 70, 60.0, 0, 0), (8, 10, 70, 80.0, 0, 0),
                              (11, 10, 70, 999.0, 0, 0)]}
    q_future = _unc_q10(unc, 2, 9, "repl", 10, 10, 70)
    q_ok = _unc_q10(unc, 2, 9, "repl", 30, 10, 70)
    q_win = _unc_q10(unc, 2, 9, "repl", 30, 20, 80)
    q_latest = _unc_q10(unc2, 2, 9, "repl", 10, 10, 70)
    rec("R03", "未来预测拒绝/最新可用/错窗不复用",
        dict(future=q_future, ok=q_ok, wrong_window=q_win, latest=q_latest),
        dict(future_rejected=q_future is None, ok_ok=q_ok == 100.0,
             wrong_rejected=q_win is None, latest_ok=q_latest == 80.0))

    # -- R03-01 时间类型归一 --
    outs = []
    for ft in [0, "2026-01-01 00:00", pd.Timestamp("2026-01-01 00:00")]:
        outs.append(_norm_uncertainty([{
            "route": "2>9", "goods_class": "repl", "forecast_time": ft,
            "window_start": 0, "window_end": 10, "q10": 100, "q50": 200, "q90": 300}]))
    rec("R03-01", "int/字符串/Timestamp 三种时间归一等价",
        dict(outs=outs), dict(all_equal=outs[0] == outs[1] == outs[2]))

    # -- R04-01 预测窗末端（真 C） --
    base = pd.Timestamp("2026-01-01 00:00")

    def detail(mins):
        return pd.DataFrame([{
            "staging_time": base + pd.Timedelta(minutes=m), "goods_tp": 1,
            "goods_sub_tp": 3, "rbc_mode": 0, "origin_park_id": 1,
            "dest_park_id": 9, "box_qty": 400 if m in (90, 1500) else 1}
            for m in mins])

    pairs = []
    for mins in ([0, 90, 1500], [0, 90, 1500, 1600]):
        fc = Forecaster(None)
        fc.append_detail(df=detail(mins))
        direct = fc.predict_boxes(1, 9, "repl", base + pd.Timedelta(minutes=1500), 60)
        wrapped = candidate_run.make_predictor(fc, 60, base)(1, 9, "repl", 1500, 60)
        pairs.append((direct, wrapped))
    rec("R04-01", "追加未来末端不改变请求窗[1500,1560)，400/400一致",
        dict(pairs=pairs), dict(no_fork=pairs[0] == pairs[1] and pairs[0][0] == 400),
        kind="native_integration")

    # -- R05-01 ON-01 721→720+1 --
    e = mem_engine()
    r = e.decide(0, 1, "repl", 9, 721)
    tasks = [(t["boxes"], len(t["loads"])) for t in e.state["tasks"]]
    pool_left = sum(x["boxes"] for x in e.state["pool"])
    rec("R05-01", "cap720单次721→至少一车720，余1箱，守恒，无超载",
        dict(decision=r["decision"], tasks=tasks, remain=pool_left,
             returned_ids=r.get("task_ids")),
        dict(no_overcap=all(b <= 720 for b, _ in tasks),
             has_full=any(b == 720 for b, _ in tasks),
             conservation=sum(b for b, _ in tasks) + pool_left == 721),
        kind="unit", substitutions=["Engine.save/flush_forecast=no-op (仅隔离I/O)"])

    # -- R05-07 超载兜底 --
    e2 = mem_engine()
    rejected = False
    try:
        e2._dispatch(1, 9, "repl", [[{"id": "D1", "boxes": 721}]], "直发", 0)
    except ValueError:
        rejected = True
    rec("R05-07", "构造cap+1错误loads→拒绝，不写任务不扣池",
        dict(rejected=rejected, tasks=len(e2.state["tasks"]),
             pool=len(e2.state["pool"])),
        dict(rejected=rejected, no_task=len(e2.state["tasks"]) == 0,
             no_deduct=len(e2.state["pool"]) == 0),
        kind="unit", substitutions=["Engine.save/flush_forecast=no-op"])

    out = os.path.join(ROOT, "work", "p0_regression_results.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(dict(results=RESULTS,
                       summary=dict(total=len(RESULTS),
                                    passed=sum(r["status"] == "pass" for r in RESULTS))),
                  f, ensure_ascii=False, indent=2)
    n_pass = sum(r["status"] == "pass" for r in RESULTS)
    print(f"[P0] {n_pass}/{len(RESULTS)} 通过 -> {out}")
    for r in RESULTS:
        print(f"  {r['case_id']:8s} {r['status']}")
    # R2-15：任一失败返回非零退出码，避免 CI 把失败当成功
    if n_pass < len(RESULTS):
        sys.exit(1)


if __name__ == "__main__":
    main()
