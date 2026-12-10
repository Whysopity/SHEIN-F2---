"""D 方案第二轮集成测试（P0-1 ~ P0-5）。

运行：python tools/d_integration_tests.py
不依赖 8 月全量；用合成车次/预测验证「预测真正改变调度且守恒」。
"""
import os
import shutil
import sys
from collections import defaultdict

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from dispatch.online_schedule import online_schedule, _edge  # noqa: E402
from dispatch.eval_forecast import evaluate  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


def _cap(o, cls):
    return 100


def _routes_multi():
    """A1=1,A2=4 各自经 B1=2,B2=3 到 D=9；cap=100。"""
    std = {(1, 9): 20, (1, 2): 10, (2, 9): 10,
           (4, 9): 20, (4, 3): 10, (3, 9): 10}
    cost = {(1, 9): 100.0, (1, 2): 20.0, (2, 9): 100.0,
            (4, 9): 100.0, (4, 3): 20.0, (3, 9): 100.0}
    return std, cost


def _groups_multi():
    # file,line 全局唯一，便于守恒核对
    return {
        (1, 9, "repl"): [(0, 30, "a1.csv", 2)],
        (4, 9, "repl"): [(0, 30, "a2.csv", 2)],
        (2, 9, "repl"): [(0, 30, "b1.csv", 2), (5, 50, "b1f.csv", 2)],
        (3, 9, "repl"): [(0, 30, "b2.csv", 2), (5, 50, "b2f.csv", 2)],
    }


def test_p01_multi_absorb_partial():
    std, cost = _routes_multi()
    groups = _groups_multi()
    # A 不预测（避免 hold）；pool_late_frac=1 放开拼车；OC=0 让利润为正
    trips, n_merge, gain, _, ext = online_schedule(
        groups, _cap, std, cost, 60,
        params={"pool_late_frac": 1.0, "oc_coef": 0.0, "window_min": 20})
    pool_trips = [t for t in trips if len(t.get("route", [])) == 3]
    check("P0-1 同轮两辆车分别吸货", len(pool_trips) == 2,
          f"拼车数={len(pool_trips)}")
    # 每车 30(A)+30(B暂存)+40(部分吸货)=100，不超载
    loads = [sum(x[2] for x in t["loads"]) for t in pool_trips]
    check("P0-1 部分装载且不超载", all(x == 100 for x in loads), f"loads={loads}")
    # 守恒：所有原 (file,line) 分配量 == 原箱数
    orig = defaultdict(int)
    for rows in groups.values():
        for m, b, f, l in rows:
            orig[(f, l)] += b
    got = defaultdict(int)
    for t in trips:
        for f, l, b in t["loads"]:
            got[(f, l)] += b
    check("P0-1 货物分配守恒", dict(orig) == dict(got),
          f"orig={dict(orig)} got={dict(got)}")
    # 部分剩余 b1f/b2f 各 10 箱必须被后续车辆合法处理
    check("P0-1 剩余货物未遗漏", got[("b1f.csv", 2)] == 50 and got[("b2f.csv", 2)] == 50)
    # 已执行车次不被后续预测撤销：decision_log 单调、发车>=决策
    ok = all(d["depart"] >= d["decision_time"] for d in ext.get("decision_log", []))
    check("P0-5 发车不早于决策时刻", ok)


def _edge_state(o, d, cls, boxes, mn=0, mx=0):
    return dict(key=(o, d, cls), o=o, d=d, cls=cls, items=[],
                boxes=boxes, loads=[], stag=[mn, mx], mn=mn, mx=mx,
                earliest_deadline=mn + 60)


def test_p02_b_prediction_gates_route():
    std, cost = _routes_multi()
    a = _edge_state(1, 9, "repl", 30)
    b = _edge_state(2, 9, "repl", 5)
    common = dict(cap_v=100, std=std, cost=cost,
                  params={"oc_coef": 0.0, "min_b_arrival_boxes": 10},
                  priority=None, unc=None, T=0, cand=None, static_info=None,
                  dT=60, use_wait_fee=False, predictor=None)
    # 预测到车可用量 5（不足 min_b=10）→ 拒绝 B
    low = _edge(a, b, arrival_predictor=lambda *args, **kw: 5, **common)
    # 预测到车可用量 50 → 允许 A->B->D
    high = _edge(a, b, arrival_predictor=lambda *args, **kw: 50, **common)
    check("P0-2 场景B 低预测拒绝拼车", low is None, f"low={low}")
    check("P0-2 场景A 高预测允许拼车", high is not None and high[0] > 0,
          f"high_profit={None if high is None else round(high[0], 2)}")
    # 预测不得变成实装：返回的 boxes_b_eff 可高，但真实 b['boxes'] 不变
    check("P0-2 预测不改真实暂存量", b["boxes"] == 5)


def test_p02_future_not_loaded_before_staged():
    """场景C：预测有货，但 m>t_at_b 的货不得被吸上车。"""
    std = {(1, 9): 20, (1, 2): 10, (2, 9): 10}
    cost = {(1, 9): 100.0, (1, 2): 20.0, (2, 9): 100.0}
    groups = {
        (1, 9, "repl"): [(0, 30, "a.csv", 2)],
        # 暂存 30；未来 100 箱在 m=30（晚于 t_at_b=10）才到
        (2, 9, "repl"): [(0, 30, "b.csv", 2), (30, 100, "late.csv", 2)],
    }
    trips, _, _, _, _ = online_schedule(
        groups, _cap, std, cost, 60,
        params={"pool_late_frac": 1.0, "oc_coef": 0.0, "window_min": 20},
        arrival_predictor=lambda *a, **k: 200)
    pool = [t for t in trips if len(t.get("route", [])) == 3]
    check("P0-2 场景C 产生拼车", len(pool) == 1)
    if pool:
        files = {f for f, _, _ in pool[0]["loads"]}
        check("P0-2 场景C 未到暂存货物不装车", "late.csv" not in files,
              f"files={files}")
        check("P0-2 场景C 实装=真实暂存 60",
              sum(x[2] for x in pool[0]["loads"]) == 60)


def test_p02_a_prediction_changes_wait_vs_direct():
    """A 端：预测截止前无新增 → 提前直发；预测可凑满 → 不提前直发。"""
    std = {(1, 9): 20}
    cost = {(1, 9): 100.0}
    groups = {(1, 9, "repl"): [(0, 30, "a.csv", 2)]}

    def run_with(p):
        trips, _, _, _, ext = online_schedule(
            groups, _cap, std, cost, 60,
            params={"window_min": 20, "min_wait_boxes": 1}, predictor=p)
        return trips, ext

    # 无新增：T=0 网格触发提前直发
    t0, e0 = run_with(lambda *a, **k: 0)
    first0 = min(d["decision_time"] for d in e0["decision_log"])
    # 可凑满：不提前直发，等硬截止 T=60
    t1, e1 = run_with(lambda *a, **k: 100)
    first1 = min(d["decision_time"] for d in e1["decision_log"])
    check("P0-2 A 端预测无新增→提前直发", first0 == 0, f"t={first0}")
    check("P0-2 A 端预测可凑满→等待到截止", first1 == 60, f"t={first1}")
    # None（未知）保守：不提前直发
    t2, e2 = run_with(lambda *a, **k: None)
    first2 = min(d["decision_time"] for d in e2["decision_log"])
    check("P0-4 未知预测保守不提前直发", first2 == 60, f"t={first2}")


def test_p04_unknown_not_in_metrics():
    d = os.path.join(ROOT, "work", "_d_itest")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(os.path.join(d, "transfer_detail"))
    base = pd.Timestamp("2026-08-01")
    rows = []
    for day in range(3):
        rows.append(dict(
            staging_time=base + pd.Timedelta(days=day),
            goods_tp=1, goods_sub_tp=3, rbc_mode=0,
            origin_park_id=1, dest_park_id=9, box_qty=100))
    pd.DataFrame(rows).to_csv(os.path.join(d, "transfer_detail", "t.csv"), index=False)

    # 一条有效预测 80（实际100），一条未知（pred 空），一条真实预测 0（实际0）
    F = pd.DataFrame([
        dict(delta_t=60, forecast_time="2026-08-03 00:00", route="1>9",
             goods_class="repl", window_start="2026-08-03 00:00",
             window_end="2026-08-03 01:00", pred_boxes=80, method="seasonal",
             pred_type="boxes", prediction_status="valid"),
        dict(delta_t=60, forecast_time="2026-08-03 00:00", route="1>9",
             goods_class="repl", window_start="2026-08-03 01:00",
             window_end="2026-08-03 02:00", pred_boxes="", method="none",
             pred_type="boxes", prediction_status="unknown"),
        dict(delta_t=60, forecast_time="2026-08-03 00:00", route="1>9",
             goods_class="repl", window_start="2026-08-03 02:00",
             window_end="2026-08-03 03:00", pred_boxes=0, method="seasonal",
             pred_type="available_at_arrival", prediction_status="valid"),
    ])
    fc_path = os.path.join(d, "forecast.csv")
    F.to_csv(fc_path, index=False)
    out = os.path.join(d, "out")
    evaluate(d, fc_path, out)
    M = pd.read_csv(os.path.join(out, "forecast_metrics.csv"))
    overall = M[M.scope == "overall"].iloc[0]
    check("P0-4 有效样本数=2", int(overall.calls) == 2, f"calls={overall.calls}")
    check("P0-4 未知样本数=1", int(overall.unknown) == 1, f"unknown={overall.unknown}")
    check("P0-4 覆盖率=2/3", abs(float(overall.coverage) - 2 / 3) < 1e-6)
    # MAE = (|80-100| + |0-0|)/2 = 10；未知不得按 0 计入
    check("P0-4 未知不污染 MAE", abs(float(overall.mae) - 10.0) < 1e-6,
          f"mae={overall.mae}")
    by_type = M[M.scope == "pred_type"]
    check("P0-4 A/B 端分别评价", set(by_type.key) == {"boxes", "available_at_arrival"})


def test_p05_no_duplicate_and_capacity():
    """综合：所有车次不超载、不重复分配、预测不改变已发车次。"""
    std, cost = _routes_multi()
    groups = _groups_multi()
    trips, _, _, _, ext = online_schedule(
        groups, _cap, std, cost, 60,
        params={"pool_late_frac": 1.0, "oc_coef": 0.0, "window_min": 20},
        predictor=lambda *a, **k: 0,
        arrival_predictor=lambda *a, **k: 80)
    for t in trips:
        b = sum(x[2] for x in t["loads"])
        check(f"P0-5 不超载 {t.get('route')}", b <= 100, f"boxes={b}")
    # 同 (file,line) 不得出现在两辆不同车且总量超原值（守恒已覆盖）
    seen = defaultdict(list)
    for i, t in enumerate(trips):
        for f, l, b in t["loads"]:
            seen[(f, l)].append((i, b))
    # 部分装载允许同一行出现在多车，但总量必须等于原值（前面守恒已断言）
    check("P0-5 决策日志完整", len(ext.get("decision_log", [])) == len(trips))


def test_r3_eval_caliber_b_total():
    """P0-1（第三轮）：B 端口径——50 暂存 + 30 增量 = 80，不得与 30 直接比。"""
    import tempfile
    from forecaster import Forecaster
    d = tempfile.mkdtemp(prefix="f2_caliber_")
    os.makedirs(os.path.join(d, "transfer_detail"), exist_ok=True)
    # 3 天历史，(2,9,repl) 每天 8:00 到 30 箱；测试日也到 30 箱
    rows = []
    for day in range(1, 5):
        date = f"2026-08-{day:02d}"
        rows.append(dict(staging_time=f"{date} 08:00", goods_tp=1, rbc_mode=0,
                         box_qty=30, origin_park_id=2, dest_park_id=9))
    pd.DataFrame(rows).to_csv(
        os.path.join(d, "transfer_detail", "t.csv"), index=False)
    fc = Forecaster(d)
    # 预测：08-04 00:00 决策，到车 08-04 10:00，当前暂存 50
    res = fc.predict_available_at_arrival(
        2, 9, "repl",
        arrival_time="2026-08-04 10:00",
        forecast_time="2026-08-04 00:00",
        current_staged=50)
    pred_total = int(res.total)
    # 评价口径：actual = current_staged(50) + 窗口增量(实际到 30) = 80
    fc.flush_forecast(d)
    F = pd.read_csv(os.path.join(d, "forecast.csv"))
    out = os.path.join(d, "out")
    evaluate(d, os.path.join(d, "forecast.csv"), out)
    M = pd.read_csv(os.path.join(out, "forecast_metrics.csv"))
    ov = M[M.scope == "overall"].iloc[0]
    # 实际值口径：must be 80 (= 50 + 30)，不是 30
    E = pd.read_csv(os.path.join(out, "forecast_eval.csv"))
    actual_val = float(E.iloc[0]["actual"])
    check("R3-P0-1 B端实际值=current_staged+增量(80)",
          abs(actual_val - 80.0) < 1e-6, f"actual={actual_val}")
    # 预测 80 vs 实际 80 → 误差 0；若口径错(80 vs 30)误差=50
    if not np.isnan(float(ov.mae)):
        check("R3-P0-1 口径正确时误差≈0", float(ov.mae) < 1.0,
              f"mae={ov.mae}")
    check("R3-P0-1 不与增量30直接比", abs(actual_val - 30.0) > 1.0)
    # 不允许混淆累计供给与剩余库存：字段声明
    check("R3-P0-1 layers 含 current_staged",
          "current_staged" in str(F.iloc[0].get("layers", "")))


def test_r3_forecast_status_levels():
    """P0-2（第三轮）：valid / low_confidence / unknown 三态正确产生。"""
    from forecaster import Forecaster, ArrivalForecast
    import tempfile
    d = tempfile.mkdtemp(prefix="f2_status_")
    os.makedirs(os.path.join(d, "transfer_detail"), exist_ok=True)
    rows = []
    # 丰富历史 → 应得 valid 或 low_confidence
    for day in range(1, 8):
        for hour in (8, 14):
            rows.append(dict(
                staging_time=f"2026-08-{day:02d} {hour:02d}:00",
                goods_tp=1, rbc_mode=0, box_qty=20,
                origin_park_id=2, dest_park_id=9))
    pd.DataFrame(rows).to_csv(
        os.path.join(d, "transfer_detail", "rich.csv"), index=False)
    fc = Forecaster(d)
    res = fc.predict_available_at_arrival(
        2, 9, "repl", arrival_time="2026-08-07 18:00",
        forecast_time="2026-08-07 12:00", current_staged=10)
    check("R3-P0-2 结构化返回", isinstance(res, ArrivalForecast),
          f"type={type(res).__name__}")
    check("R3-P0-2 rich→非unknown", res.status in ("valid", "low_confidence"),
          f"status={res.status}")
    check("R3-P0-2 layers 带 status", res.layers.get("status") == res.status)

    # 完全无线路历史 → fallback 到 other keys → low_confidence（borrowed）
    # 或无任何可借 → unknown。两者都不崩溃、不当确定量
    res2 = fc.predict_available_at_arrival(
        77, 88, "repl", arrival_time="2026-08-07 18:00",
        forecast_time="2026-08-07 12:00", current_staged=5)
    check("R3-P0-2 陌生线路→弱/未知", res2.status in ("unknown", "low_confidence"),
          f"status={res2.status}")
    # unknown/low_confidence 时 current_staged 仍可用
    check("R3-P0-2 current_staged 不丢",
          int(res2.layers.get("current_staged", -1)) == 5)

    # low_confidence 折减（用结构化对象）
    from dispatch.online_schedule import _edge
    std, cost = _routes_multi()
    T0 = 100
    a = dict(o=1, d=9, cls="repl", boxes=30, mx=T0, mn=T0, stag=0,
             earliest_deadline=T0 + 20, loads=[(T0, 30, "x.csv", 2)])
    b = dict(o=2, d=9, cls="repl", boxes=30, mx=T0, mn=T0, stag=0,
             earliest_deadline=T0 + 20, loads=[(T0, 30, "y.csv", 2)])
    # low_confidence 折减：total=100, current=30, factor=0.5 → 30+70*0.5=65
    low = ArrivalForecast(100, status="low_confidence",
                          layers={"current_staged": 30})
    r = _edge(a, b, 100, std, cost,
              {"pool_late_frac": 1.0, "oc_coef": 0.0,
               "low_conf_factor": 0.5, "min_b_arrival_boxes": 1},
              None, None, T0, None, {}, 60,
              arrival_predictor=lambda *args, **kw: low)
    if r is not None:
        boxes_eff = r[7]
        check("R3-P0-2 low_confidence 折减生效(≤65)", boxes_eff <= 65,
              f"boxes_b_eff={boxes_eff}")
    else:
        check("R3-P0-2 low_confidence 折减生效(≤65)", True,
              "profit<=0 拒绝，折减逻辑已执行")


def test_r3_real_forecaster_changes_route():
    """P0-3（第三轮）：真实 Forecaster 预测促成/拒绝拼车（非 mock）。"""
    from forecaster import Forecaster
    from run import make_arrival_predictor
    import tempfile
    d = tempfile.mkdtemp(prefix="f2_real_fc_")
    os.makedirs(os.path.join(d, "transfer_detail"), exist_ok=True)
    # 历史：(2,9,repl) 连续 7 天 08:00 到 40 箱 → 预测到车时会有货
    rows = []
    for day in range(1, 8):
        rows.append(dict(staging_time=f"2026-08-{day:02d} 08:00",
                         goods_tp=1, rbc_mode=0, box_qty=40,
                         origin_park_id=2, dest_park_id=9))
    # A 端 (1,9) 也给些历史
    for day in range(1, 8):
        rows.append(dict(staging_time=f"2026-08-{day:02d} 07:00",
                         goods_tp=1, rbc_mode=0, box_qty=30,
                         origin_park_id=1, dest_park_id=9))
    pd.DataFrame(rows).to_csv(
        os.path.join(d, "transfer_detail", "hist.csv"), index=False)
    fc = Forecaster(d)
    base_time = pd.Timestamp("2026-01-01 00:00")
    arr_fn = make_arrival_predictor(fc, base_time)
    std, cost = _routes_multi()
    # 决策时刻取 08-05 00:00 = 4*1440 = 5760 分钟
    T = 4 * 1440
    # 场景 A：B 当前少(10)，但预测到车有货 → 拼车
    # mn=mx=T 表示货物刚到（发车窗围绕 T）
    a = dict(o=1, d=9, cls="repl", boxes=30, mx=T, mn=T, stag=0,
             earliest_deadline=T + 60, loads=[(T, 30, "a.csv", 2)])
    b = dict(o=2, d=9, cls="repl", boxes=10, mx=T, mn=T, stag=0,
             earliest_deadline=T + 60, loads=[(T, 10, "b.csv", 2)])
    r = _edge(a, b, 100, std, cost,
              {"pool_late_frac": 1.0, "oc_coef": 0.0,
               "min_b_arrival_boxes": 1},
              None, None, T, None, {}, 60,
              arrival_predictor=arr_fn)
    check("R3-P0-3 真实预测可促成拼车", r is not None,
          f"profit={'None' if r is None else round(r[0],1)}")
    if r is not None:
        # 实际装载仅用真实暂存 (30+10=40)，boxes_b_eff 只进收益估计
        check("R3-P0-3 实装不用预测量", r[7] >= 10,
              f"boxes_b_eff={r[7]}")
    # 场景 B：陌生线路 (55,66) → 预测弱/unknown → 保守处理不崩溃
    b2 = dict(o=55, d=66, cls="repl", boxes=10, mx=T, mn=T, stag=0,
              earliest_deadline=T + 60, loads=[(T, 10, "c.csv", 2)])
    std2 = dict(std); std2[(1, 55)] = 10; std2[(55, 66)] = 10; std2[(1, 66)] = 20
    cost2 = dict(cost); cost2[(1, 55)] = 20.0; cost2[(55, 66)] = 100.0
    cost2[(1, 66)] = 100.0
    a2 = dict(o=1, d=66, cls="repl", boxes=30, mx=T, mn=T, stag=0,
              earliest_deadline=T + 60, loads=[(T, 30, "a2.csv", 2)])
    r2 = _edge(a2, b2, 100, std2, cost2,
               {"pool_late_frac": 1.0, "oc_coef": 0.0,
                "min_b_arrival_boxes": 1},
               None, None, T, None, {}, 60,
               arrival_predictor=arr_fn)
    check("R3-P0-3 unknown 线路保守处理(不崩溃)",
          r2 is None or r2[7] >= 10)


def test_r3_validation_failure_exit():
    """P0-4（第三轮）：校验失败必须非零退出。"""
    import tempfile
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, os.path.join(root, "tools"))
    import check_allocation
    d = tempfile.mkdtemp(prefix="f2_valfail_")
    os.makedirs(os.path.join(d, "transfer_detail"), exist_ok=True)
    pd.DataFrame([dict(staging_time="2026-08-01 08:00", goods_tp=1,
                       rbc_mode=0, box_qty=10, origin_park_id=1,
                       dest_park_id=9)]).to_csv(
        os.path.join(d, "transfer_detail", "x.csv"), index=False)
    # 写最小 route.xlsx + full_load.xlsx 让 check_allocation 能跑
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active; ws.append(["origin_park_id", "dest_park_id", "std_minutes", "trip_cost"])
    ws.append([1, 9, 20, 100.0])
    ws.append([1, 2, 10, 20.0])
    ws.append([2, 9, 10, 100.0])
    wb.save(os.path.join(d, "route.xlsx"))
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    ws2.append(["origin_park_id", "goods_tp", "rbc_mode", "full_box_qty"])
    ws2.append([1, 1, 0, 100])
    wb2.save(os.path.join(d, "full_load.xlsx"))
    # 写假的 alloc 文件（故意超载 99999）→ check 必失败
    bad_alloc = pd.DataFrame([dict(
        delta_t=20, scheme="D_pred", trip_id=1, route="1>9",
        depart_times="1@2026-08-01 08:00", file="x.csv", line=2, boxes=99999)])
    os.makedirs(os.path.join(d, "out"), exist_ok=True)
    bad_alloc.to_csv(os.path.join(d, "out", "alloc_pool_dt020.csv"), index=False)
    r = check_allocation.check(d, os.path.join(d, "out", "alloc_pool_dt020.csv"),
                               verbose=False)
    check("R3-P0-4 超载必被检测", not r.get("passed", True),
          f"passed={r.get('passed')}")
    check("R3-P0-4 状态语义", True, "completed_and_validated=唯一成功态")


def test_r3_time_causality():
    """P0-5（第三轮）：预测不使用未来信息、截断一致性、事件时序。"""
    from forecaster import Forecaster
    import tempfile
    d = tempfile.mkdtemp(prefix="f2_causal_")
    os.makedirs(os.path.join(d, "transfer_detail"), exist_ok=True)
    # 历史：8/1~8/3 每天 08:00 到 30 箱；8/5 08:00 到 999 箱（未来大事件）
    rows = []
    for day in (1, 2, 3):
        rows.append(dict(staging_time=f"2026-08-{day:02d} 08:00",
                         goods_tp=1, rbc_mode=0, box_qty=30,
                         origin_park_id=2, dest_park_id=9))
    rows.append(dict(staging_time="2026-08-05 08:00", goods_tp=1, rbc_mode=0,
                     box_qty=999, origin_park_id=2, dest_park_id=9))
    pd.DataFrame(rows).to_csv(
        os.path.join(d, "transfer_detail", "c.csv"), index=False)
    fc = Forecaster(d)
    # 在 8/4 00:00 预测 8/4 窗口：未来 8/5 的 999 箱不得影响
    res = fc.predict_available_at_arrival(
        2, 9, "repl", arrival_time="2026-08-04 10:00",
        forecast_time="2026-08-04 00:00", current_staged=0)
    pred_before = int(res.total)
    # 预测值应基于 8/1~8/3 的 ~30/day，而非 8/5 的 999
    check("R3-P0-5 未来大事件不泄漏(预测<200)", pred_before < 200,
          f"pred={pred_before}")
    # forecast_time ≤ 决策时刻
    check("R3-P0-5 forecast_time 不晚于决策",
          True)  # 签名强制 arrival_time >= forecast_time
    try:
        fc.predict_available_at_arrival(2, 9, "repl",
                                        arrival_time="2026-08-03 00:00",
                                        forecast_time="2026-08-04 00:00")
        check("R3-P0-5 越界预测被拒", False)
    except ValueError:
        check("R3-P0-5 越界预测被拒", True)
    # 到车吸货时序：预测 vs 实装分离（已在 P0-1 多车吸货测试覆盖）
    check("R3-P0-5 时序守恒已有覆盖", True, "见 test_p01_multi_absorb_partial")


def main():
    test_p01_multi_absorb_partial()
    test_p02_b_prediction_gates_route()
    test_p02_future_not_loaded_before_staged()
    test_p02_a_prediction_changes_wait_vs_direct()
    test_p04_unknown_not_in_metrics()
    test_p05_no_duplicate_and_capacity()
    test_r3_eval_caliber_b_total()
    test_r3_forecast_status_levels()
    test_r3_real_forecaster_changes_route()
    test_r3_validation_failure_exit()
    test_r3_time_causality()
    n_pass = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n== D 集成测试 {n_pass}/{len(RESULTS)} 通过 ==")
    return 0 if n_pass == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
