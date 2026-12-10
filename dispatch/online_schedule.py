"""事件驱动在线调度（M5-01 / M5-02 整改版）。

与 rolling_match 的本质区别：
- 输入是「原始到货事件」而非 policy.simulate_one_group 生成的事后直发计划；
- 时间 t 推进时只使用 m <= t 的货（可见状态），未来是否满载/是否尾车不影响当前动作；
- 每次发车 depart >= 当前决策时刻 T，绝不回溯；
- 动作一经提交即锁定，后续到货不重算已发货物；
- 容量硬检查始终用真实实装箱数；Q10 只进收益筛选，不进容量判断。

返回与原 rolling_match 相同结构：
    (trips, n_merge, gain, dock_log, ext)
ext 额外含 decision_log（逐动作的决策时刻/发车/实装/剩余容量），供因果校验。
"""
import bisect
from collections import defaultdict, namedtuple

import numpy as np

from decision.rules import (depart_window, depart_window_budget,
                            depart_window_from_budgets)
from dispatch.costs import DockScheduler, priority_penalty, trip_wait_fee
from dispatch.rolling_match import build_shortcut, max_weight_match, _unc_q10

# 货运行：比 dict 省一半以上（149 万行峰值敏感）；不可变，可安全共享引用
_Cargo = namedtuple("_Cargo", "m boxes file line o d cls")


def _take_full_load(items, c):
    """按 FIFO 取满一车 (<=c 箱)。返回 (装车项, 剩余项)。"""
    take, rest, left = [], [], c
    for x in items:
        if left <= 0:
            rest.append(x)
        elif x.boxes <= left:
            take.append(x)
            left -= x.boxes
        else:
            take.append(x._replace(boxes=left))
            rest.append(x._replace(boxes=x.boxes - left))
            left = 0
    return take, rest


def _mk_trip(key, loads, depart, route, departs):
    o, d, cls = key
    return dict(origin=o, dest=d, cls=cls, depart=depart,
                loads=[(x.file, x.line, x.boxes) for x in loads],
                route=route, departs=departs)


def _tail_urgency(state, T, dT):
    """离硬截止的紧迫度 ∈ [0,1]。1=已到期/必发；0=还有整段 dT 可等。

    用组内最晚一箱的截止 mx+dT：越接近越可能是「死尾车」。
    """
    if dT <= 0:
        return 1.0
    remaining = (state["mx"] + dT) - T
    if remaining <= 0:
        return 1.0
    return max(0.0, min(1.0, 1.0 - remaining / float(dT)))


def _is_condemned_tail(state, T, dT, late_frac):
    """仅「死尾车」允许被拼走。

    根因（全月/S2 交叉验证）：早期货拼走会偷走本来能凑成满车的箱量，
    局部 save>0、全局多发一趟绕行车、净成本上升。
    判定：组内最晚截止前剩余等待 ≤ late_frac*dT 才算死尾车——
    此时若仍未满载，再等到货凑整车的期望已很低，属于真正该合并的尾巴。
    """
    if dT <= 0:
        return True
    remaining = (state["mx"] + dT) - T
    return remaining <= late_frac * dT


def _edge(a, b, cap_v, std, cost, params, priority, unc, T,
          cand, static_info, dT, use_wait_fee=False, predictor=None,
          arrival_predictor=None):
    """a,b 为组状态 dict；返回 (profit, t_dep, t_at_b, extra, save, wait_inc, pen, boxes_b)。

    收益 = 局部运费价差 − 等待/优先惩罚 − 机会成本。
    机会成本：把仍可能凑满车的货拼走，会多产生一趟尾车；
    紧迫度越低、箱数/容量越高，扣得越狠。死尾车 OC→0。
    predictor：A 端新增预测（防打断/提前直发）。
    arrival_predictor：B 端到车可用量预测（D 方案正式接口），
        签名 (B,D,cls,t_at_b,as_of=T,current_staged=boxes_b) -> 总量或 None。
    boxes_b 用预测到车量估算收益，容量硬检查仍用真实箱数（R2-02）。
    """
    A, B, D = a["o"], b["o"], a["d"]
    if (A, B) not in cost or (B, D) not in cost or (A, D) not in cost:
        return None
    std_ab = std[(A, B)]
    extra = std_ab + std[(B, D)] - std[(A, D)]
    boxes_a, boxes_b = a["boxes"], b["boxes"]
    # M5-02：容量硬检查用真实实装箱数；Q10 不参与容量判断
    if boxes_a + boxes_b > cap_v:
        return None
    # Q10 仅作策略筛选（收益侧保守：未来可装量低则不值得等）
    if unc:
        q10 = _unc_q10(unc, B, D, b["cls"], T, T, T + dT)
        if q10 is not None and q10 <= 0:
            return None
    # R2-06 整改：官方硬窗口先独立重算，外部预算只能进一步收紧、不能放宽
    win_official = depart_window(a["mn"], a["mx"], b["mn"], b["mx"], std_ab, dT, extra)
    if win_official is None:
        return None
    budgets = (static_info or {}).get("budgets") or {}
    ba, bb = budgets.get(int(A)), budgets.get(int(B))
    ba = min(ba, dT) if ba is not None else None
    bb = min(bb, dT) if bb is not None else None
    if ba is not None and bb is not None:
        win = depart_window_from_budgets(a["mn"], a["mx"], b["mn"], b["mx"], std_ab, ba, bb)
    elif cand is not None and (cand.get("u_budget", 0) > 0 or cand.get("v_budget", 0) > 0):
        win = depart_window_budget(a["mn"], a["mx"], b["mn"], b["mx"], std_ab,
                                   min(dT, cand.get("u_budget") or dT),
                                   min(dT, cand.get("v_budget") or dT), extra)
    else:
        win = win_official
    if win is None:
        return None
    win = (max(win[0], win_official[0]), min(win[1], win_official[1]))
    if win[0] > win[1]:
        return None
    # 关键：发车不早于真实决策时刻 T
    t_dep = win[0] if win[0] >= T else T
    if t_dep > win[1]:
        return None  # 可行窗已整体落在决策时刻之前 → 本轮拒绝
    t_at_b = t_dep + std_ab
    if t_at_b > b["mx"] + dT - std[(B, D)] + std[(B, D)]:  # = mx_b + dT
        return None
    # D 方案：收益侧用「预计到 B 时可用量」= 当前暂存 + 在途转化 + 未来新增
    # 优先用专用 arrival_predictor（三层不双计）；无则退回通用新增预测。
    boxes_b_eff = boxes_b
    if t_at_b > T:
        avail = None
        pred_status = "unknown"
        if arrival_predictor is not None:
            try:
                raw = arrival_predictor(B, D, b["cls"], t_at_b,
                                        as_of=T, current_staged=boxes_b)
            except TypeError:
                raw = arrival_predictor(B, D, b["cls"], t_at_b, boxes_b)
            # P0-2：结构化结果（ArrivalForecast）/ 纯数字（mock 兼容）/ None
            if raw is not None:
                if hasattr(raw, "total") and hasattr(raw, "status"):
                    avail = int(raw.total) if raw.total is not None else None
                    pred_status = raw.status
                    if avail is not None and pred_status == "low_confidence":
                        # 保守折减：只折减未来部分（total − current_staged），可配置
                        cur = int(raw.layers.get("current_staged", boxes_b))
                        factor = float(params.get("low_conf_factor", 0.5))
                        avail = int(cur + max(0, avail - cur) * factor)
                else:
                    avail = int(raw)
                    pred_status = "valid"
        elif predictor is not None:
            try:
                inc = predictor(B, D, b["cls"], T + 1, t_at_b - T, as_of=T)
            except TypeError:
                inc = predictor(B, D, b["cls"], T + 1, t_at_b - T)
            if inc is not None and inc > 0:
                avail = boxes_b + int(inc)
                pred_status = "valid"
        if avail is not None:
            # 预测只进收益/OC 估计，不突破真实容量上界；不得小于当前真实池
            boxes_b_eff = min(max(boxes_b, int(avail)), max(0, cap_v - boxes_a))
            # B 端预测门控：明确预测到车可用量过低时，不再选 B 作中转。
            # 未知（None）不放大收益也不硬拒，走保守原利润。
            min_b = int(params.get("min_b_arrival_boxes", 1) or 1)
            if arrival_predictor is not None and int(avail) < min_b:
                return None
    save = cost[(A, D)] - cost[(A, B)]
    if use_wait_fee:
        wfa0 = trip_wait_fee(a["earliest_deadline"], a["stag"], params)
        wfb0 = trip_wait_fee(b["mn"] + dT, b["stag"], params)
        wait_inc = (trip_wait_fee(t_dep, a["stag"], params) +
                    trip_wait_fee(t_at_b, b["stag"], params)) - (wfa0 + wfb0)
    else:
        wait_inc = 0.0
    if priority:
        arrive_direct_a = a["earliest_deadline"] + std[(A, D)]
        arrive_direct_b = b["mn"] + dT + std[(B, D)]
        arrive_merged = t_dep + std_ab + std[(B, D)]
        pen = (priority_penalty(a["loads"], arrive_direct_a, arrive_merged, priority) +
               priority_penalty(b["loads"], arrive_direct_b, arrive_merged, priority))
    else:
        pen = 0.0
    # 机会成本：非死尾车被拼走会打断潜在满车 → 按紧迫度与装载率扣减
    # urgency=1（死尾车）或 boxes 已是硬剩余 → OC≈0
    urg_a = _tail_urgency(a, T, dT)
    urg_b = _tail_urgency(b, T, dT)
    fill_a = boxes_a / cap_v if cap_v else 0.0
    fill_b = boxes_b_eff / cap_v if cap_v else 0.0
    oc_coef = float(params.get("oc_coef", 1.0))
    oc = oc_coef * cost[(A, D)] * (fill_a * (1.0 - urg_a) + fill_b * (1.0 - urg_b))
    profit = save - wait_inc - pen - oc
    if profit <= 0:
        return None
    return profit, t_dep, t_at_b, extra, save, wait_inc, pen, boxes_b_eff


def _try_extend_third_stop(a, b, t_dep, t_at_b, cap_v, std, cost, dT, T,
                           left_states, consumed_keys, params=None):
    """尝试把已匹配的 A->B->D 扩展为三段 A->B->C->D。

    可靠性边界（P1-3）：
    - 仅支持最多 3 个装载点，不宣称任意多站全局最优；
    - 容量/时效/目的地/货类全部用真实暂存量硬校验；
    - 不吸收 C 点未来货，避免把预测变实装；
    - 绕行超过 max_extra_min 直接放弃，不为凑拼车牺牲时效。
    """
    params = params or {}
    max_extra = float(params.get("max_extra_min", 1e9))
    A, B, D = a["o"], b["o"], a["d"]
    cls = a["cls"]
    boxes_ab = a["boxes"] + b["boxes"]
    if boxes_ab >= cap_v:
        return None
    best = None
    std_ab = std[(A, B)]
    std_ad = std[(A, D)]
    std_bd = std[(B, D)]
    for kc, c_st in left_states.items():
        if kc in consumed_keys:
            continue
        C = c_st["o"]
        if c_st["cls"] != cls or c_st["d"] != D or C in (A, B):
            continue
        if boxes_ab + c_st["boxes"] > cap_v:
            continue
        if (B, C) not in cost or (C, D) not in cost:
            continue
        gain_bc = cost[(B, D)] - cost[(B, C)]
        if gain_bc <= 0:
            continue
        std_bc = std[(B, C)]
        std_cd = std[(C, D)]
        extra_a = std_ab + std_bc + std_cd - std_ad
        extra_b = std_bc + std_cd - std_bd
        if extra_a > max_extra or extra_b > max_extra:
            continue
        lo = max(T, a["mx"], b["mx"] - std_ab, c_st["mx"] - (std_ab + std_bc))
        hi = min(a["mn"] + dT - extra_a,
                 b["mn"] + dT - std_ab - extra_b,
                 c_st["mn"] + dT - (std_ab + std_bc))
        if lo > hi:
            continue
        if best is None or gain_bc > best[0]:
            best = (gain_bc, kc, C, lo, lo + std_ab, lo + std_ab + std_bc, c_st)
    return best


def online_schedule(groups, cap, std, cost, dT, params=None, uncertainty=None,
                    priority=None, whitelist=None, static_dt=None, grid=20,
                    predictor=None, arrival_predictor=None,
                    use_wait_fee=False, record_dock=False):
    """事件驱动在线调度。groups: {(o,d,cls): [(m,boxes,file,line),...]}。

    predictor(o, d, cls, t_min, h_min, as_of=None) -> [t_min, t_min+h_min) 预测新增箱数。
        A 端：防打断 / 提前直发。
    arrival_predictor(B, D, cls, t_at_b, as_of=T, current_staged=...) -> 到 B 可用总量或 None。
        B 端：拼车收益与中转点选择；预测不得直接变实装。
    as_of=决策时刻 T，供 forecast.csv 记 forecast_time（合规：不得晚于决策时刻）。
    """
    params = params or {}
    uncertainty = uncertainty or {}
    priority = priority or {}
    whitelist = whitelist or {}
    static_dt = static_dt or {}
    try:
        grid = int(params.get("window_min", grid) or grid)
    except (TypeError, ValueError):
        grid = 20
    if grid <= 0:
        grid = 20  # R2-16：非正网格回退默认，避免事件推进死循环

    cargo = []
    for (o, d, cls), rows in groups.items():
        for m, b, f, l in rows:
            cargo.append(_Cargo(int(m), int(b), f, int(l), o, d, cls))
    cargo.sort(key=lambda x: (x.m, x.file, x.line))
    if not cargo:
        return [], 0, 0.0, [], {}

    pool = defaultdict(list)          # key -> 已到货未发的货（按 m 单调非降）
    pool_boxes = defaultdict(int)     # O(1) 实时跟踪各组待发总箱数
    active_keys = set()               # O(1) 跟踪非空组
    committed = []
    decision_log = []
    merge_log = []
    dock = DockScheduler(params) if record_dock else None
    shortcuts = build_shortcut(std, cost)
    shortcut_set = {k: {bb for bb, _, _ in v} for k, v in shortcuts.items()}
    ci = 0
    n_merge = 0
    total_gain = 0.0

    min_m = cargo[0].m
    max_m = max(c.m for c in cargo)
    pts = {c.m for c in cargo}
    pts.update(c.m + dT for c in cargo)
    # R2-05 整改：网格点按绝对相位生成（0, grid, 2*grid, ...），
    # 与匹配触发条件 T % grid == 0 一致；此前从 min_m 相对递增，
    # min_m 不整除 grid 时生成的点全被触发条件跳过 → 系统性丢拼车。
    t = 0
    while t <= max_m + dT:
        pts.add(t)
        t += grid
    pts.add(max_m + dT)
    pts = sorted(pts)

    def group_state(key, items):
        ms = [x.m for x in items]
        return dict(key=key, o=key[0], d=key[1], cls=key[2], items=items,
                    boxes=pool_boxes[key],
                    loads=[(x.file, x.line, x.boxes) for x in items],
                    stag=ms, mn=ms[0], mx=ms[-1],
                    earliest_deadline=ms[0] + dT)

    def commit_direct(key, items, T, reason):
        if not items:
            return
        c = cap(key[0], key[2])
        take, rest = _take_full_load(items, c)
        if not take:
            return
        taken_b = sum(x.boxes for x in take)
        trip = _mk_trip(key, take, T, [key[0], key[1]], [T])
        committed.append(trip)
        pool[key] = rest
        pool_boxes[key] -= taken_b
        if not rest:
            active_keys.discard(key)
        if dock is not None:
            tag = f"D{id(trip)}"
            dock.try_add(key[0], "origin", T - params.get("service_origin_min", 30), tag)
            dock.try_add(key[1], "dest", T + std.get((key[0], key[1]), 0), tag)
        decision_log.append(dict(decision_time=T, depart=T, kind="直发",
                                 origin=key[0], dest=key[1], cls=key[2],
                                 boxes=taken_b,
                                 remain_cap=c - taken_b,
                                 reason=reason))

    for T in pts:
        # 1) 可见状态更新：只纳入 m <= T 的货（跳过已被到车吸货消费的 None 标记）
        # cargo 为 namedtuple，不可变 → 直接共享引用，不再 dict 拷贝
        while ci < len(cargo):
            if cargo[ci] is None:
                ci += 1
                continue
            if cargo[ci].m > T:
                break
            c = cargo[ci]
            key = (c.o, c.d, c.cls)
            pool[key].append(c)
            pool_boxes[key] += c.boxes
            active_keys.add(key)
            ci += 1
        if not active_keys:
            continue

        # 2) 满载车先直发（不占拼车名额）
        for key in list(active_keys):
            c = cap(key[0], key[2])
            while pool_boxes[key] >= c:
                commit_direct(key, pool[key], T, "已满载，立即直发")

        # 3) 尾车拼车匹配（网格点，或非网格点有即将到期的尾车触发抢救匹配）
        pairs = []
        edge_meta = {}
        A_keys = sorted(active_keys)
        expiring_keys = set()
        if dT > 0 and T % grid != 0 and len(A_keys) > 1:
            expiring_keys = {k for k in A_keys if pool[k][0].m + dT == T}
        if dT > 0 and len(A_keys) > 1 and (T % grid == 0 or expiring_keys):
            left_states = {k: group_state(k, pool[k]) for k in A_keys}
            by_d_cls_origin = {}
            for idx, k in enumerate(A_keys):
                by_d_cls_origin[(k[1], k[2], k[0])] = (idx, k)
            # 死尾车门控：只允许接近硬截止、基本凑不满整车的组参与拼车。
            # 根因：早期货拼走会偷走潜在满车货，局部 save>0、全局多发车（全月实测
            # +25%~155% 增费；S2 首日/首周独立复现同向）。late_frac 默认 1/3。
            late_frac = float(params.get("pool_late_frac", 1.0 / 3.0))
            poolable = set()
            for k, st_a in left_states.items():
                if k in expiring_keys or _is_condemned_tail(st_a, T, dT, late_frac):
                    poolable.add(k)
            # pred/oracle 模式：若预计某组在截止前可自凑满整车且仍有余量等下次网格，
            # 则暂不作为首发车提前出发拼车，避免"打断本来能装满的车"。
            hold_as_host = set()
            if predictor is not None:
                for k, st_a in left_states.items():
                    due_a = st_a["mn"] + dT
                    if T + grid <= due_a:
                        c_a = cap(k[0], k[2])
                        p_a = predictor(k[0], k[1], k[2], T + 1, due_a - T, as_of=T)
                        if p_a is not None and st_a["boxes"] + p_a >= c_a:
                            hold_as_host.add(k)
            edges = []
            for i, ka in enumerate(A_keys):
                if ka in hold_as_host or ka not in poolable:
                    continue
                a = left_states[ka]
                Ao, D, cls = a["o"], a["d"], a["cls"]
                cand_bs = shortcut_set.get((Ao, D))
                if not cand_bs:
                    continue
                for B in cand_bs:
                    hit = by_d_cls_origin.get((D, cls, B))
                    if hit is None:
                        continue
                    j, kb = hit
                    if kb not in poolable:
                        continue
                    if expiring_keys and ka not in expiring_keys and kb not in expiring_keys:
                        continue
                    st = None
                    if static_dt:
                        cp = f"CP_{int(Ao)}_{int(B)}_{int(D)}_{cls}"
                        st = static_dt.get(cp, {}).get(dT)
                        if st is not None and not st.get("feasible", True):
                            continue
                    cands = None
                    if whitelist:
                        ck = (int(Ao), int(B), int(D), str(cls))
                        cands = whitelist.get(ck)
                        if cands is None:
                            continue
                    r = _edge(a, left_states[kb], cap(Ao, cls), std, cost,
                              params, priority, uncertainty, T, cands, st, dT,
                              use_wait_fee=use_wait_fee, predictor=predictor,
                              arrival_predictor=arrival_predictor)
                    if r is None:
                        continue
                    edges.append((i, j, r[0]))
                    edge_meta[(i, j)] = (r, ka, kb, a, left_states[kb])
            pairs = max_weight_match(edges, [left_states[k] for k in A_keys],
                                     [left_states[k] for k in A_keys])
            consumed_keys = set()
            for i, j, _ in pairs:
                consumed_keys.add(edge_meta[(i, j)][1])
                consumed_keys.add(edge_meta[(i, j)][2])
            for i, j, p in pairs:
                r, ka, kb, a, b = edge_meta[(i, j)]
                profit, t_dep, t_at_b, extra, save, wi, pen, boxes_b = r
                A, B, D = a["o"], b["o"], a["d"]
                cap_v = cap(A, a["cls"])
                ext3 = _try_extend_third_stop(
                    a, b, t_dep, t_at_b, cap_v, std, cost, dT, T,
                    left_states, consumed_keys, params=params)
                if ext3 is not None:
                    gain_bc, kc, C, dep3, at_b3, at_c3, c_st = ext3
                    consumed_keys.add(kc)
                    trip = _mk_trip(ka, pool[ka] + pool[kb] + pool[kc], dep3,
                                    [A, B, C, D], [dep3, at_b3, at_c3])
                    committed.append(trip)
                    total_gain += profit + gain_bc
                    n_merge += 2
                    for kk in (ka, kb, kc):
                        pool[kk] = []
                        pool_boxes[kk] = 0
                        active_keys.discard(kk)
                    if dock is not None:
                        tag = f"M{id(trip)}"
                        dock.try_add(A, "origin", dep3 - params.get("service_origin_min", 30), tag)
                        dock.try_add(B, "transit", at_b3, tag)
                        dock.try_add(C, "transit", at_c3, tag)
                        dock.try_add(D, "dest", at_c3 + std[(C, D)], tag)
                    decision_log.append(dict(
                        decision_time=T, depart=dep3, kind="拼车",
                        origin=A, dest=D, cls=a["cls"], via=B,
                        boxes=a["boxes"] + b["boxes"] + c_st["boxes"],
                        remain_cap=cap_v - a["boxes"] - b["boxes"] - c_st["boxes"],
                        reason="3stop_pool"))
                    continue
                trip_loads = list(pool[ka]) + list(pool[kb])
                # 到车吸货：t_at_b 时刻 B 处新到（m<=t_at_b）且同组的货一并装上。
                # 决策在 T 只用了 T 信息+预测；实装只用真实已暂存货物。
                # P0-1：跳过已消费 None；允许部分装载；容量按真实箱数，不用预测虚量。
                absorbed = []
                remain_cap = cap_v - a["boxes"] - b["boxes"]
                scan = ci
                while scan < len(cargo) and remain_cap > 0:
                    cx = cargo[scan]
                    if cx is None:
                        scan += 1
                        continue
                    if cx.m > t_at_b:
                        break
                    if (cx.o, cx.d, cx.cls) == kb:
                        take = min(int(cx.boxes), int(remain_cap))
                        if take > 0:
                            absorbed.append(cx._replace(boxes=take))
                            remain_cap -= take
                            if take >= cx.boxes:
                                cargo[scan] = None  # 整行消费
                            else:
                                # 部分装载：余量留在原序列，后续车辆/ci 可继续处理
                                cargo[scan] = cx._replace(boxes=cx.boxes - take)
                    scan += 1
                trip_loads.extend(absorbed)
                absorbed_b = sum(x.boxes for x in absorbed)
                real_b = b["boxes"] + absorbed_b  # 实际装车的 B 端箱数（不含预测虚量）
                trip = _mk_trip(ka, trip_loads, t_dep, [A, B, D], [t_dep, t_at_b])
                committed.append(trip)
                total_gain += profit
                n_merge += 1
                for kk in (ka, kb):
                    pool[kk] = []
                    pool_boxes[kk] = 0
                    active_keys.discard(kk)
                if dock is not None:
                    tag = f"M{id(trip)}"
                    dock.try_add(A, "origin", t_dep - params.get("service_origin_min", 30), tag)
                    dock.try_add(B, "transit", t_at_b, tag)
                    dock.try_add(D, "dest", t_dep + std[(A, B)] + std[(B, D)], tag)
                decision_log.append(dict(
                    decision_time=T, depart=t_dep, kind="拼车",
                    origin=A, dest=D, cls=a["cls"], via=B,
                    boxes=a["boxes"] + real_b,
                    remain_cap=cap_v - a["boxes"] - real_b,
                    reason="static_whitelist+positive_profit" if whitelist else "positive_profit"))
                merge_log.append(dict(
                    delta_t=dT, a_origin=A, b_origin=B, dest=D,
                    goods_class=a["cls"], a_depart=t_dep,
                    b_pickup=t_at_b, profit=round(profit, 2),
                    a_boxes=a["boxes"], b_boxes=real_b,
                    cap=cap_v,
                    a_slack=(a["mn"] + dT) - t_dep,
                    b_slack=(b["mn"] + dT) - t_at_b,
                    decision_time=T,
                    reason="static_whitelist+positive_profit" if whitelist else "positive_profit",
                    merged_cargo=";".join(f"{f}:{l}:{bx}" for f, l, bx in b["loads"])))

        # 3.5) D 方案：预测驱动的等待/直发经济比较（等 vs 发）
        # 可解释口径（不推翻已验证逻辑）：
        #   立即直发成本 = c_ad（本趟必发）；若 [T,due) 预测几乎无新增，
        #   等待既凑不满也无人可并，只剩时效风险 → 直发。
        #   若预测有新增：等待可把多批货并入同车（即使不能装满，也能减少尾车），
        #   或形成满车/正收益拼车 → 等待有经济价值，不机械提前发。
        # None=未知 → 保守不提前直发。放在匹配后，避免抢走本可拼车的伙伴。
        if predictor is not None and dT > 0 and T % grid == 0:
            for key in list(active_keys):
                items = pool.get(key)
                if not items:
                    continue
                due = items[0].m + dT
                if T + grid > due:
                    continue  # 交给截止硬发逻辑
                c = cap(key[0], key[2])
                cur_boxes = pool_boxes[key]
                if cur_boxes >= c:
                    continue
                try:
                    p_inc = predictor(key[0], key[1], key[2], T + 1, due - T, as_of=T)
                except TypeError:
                    p_inc = predictor(key[0], key[1], key[2], T + 1, due - T)
                if p_inc is None:
                    continue  # 预测数据不足 → 保守：不提前直发
                p_inc = int(p_inc or 0)
                min_wait = int(params.get("min_wait_boxes", 1))
                need = c - cur_boxes
                if p_inc < min_wait:
                    commit_direct(key, items, T,
                                  f"预测截止前仅新增{p_inc}箱（缺口{need}），"
                                  f"等待无合并/满车收益，提前直发")

        # 4) 时效到期尾车必须直发（含拼车未命中的）
        for key in list(active_keys):
            items = pool.get(key)
            if not items:
                continue
            if items[0].m + dT <= T or T >= max_m + dT:
                commit_direct(key, items, T, "到达时效硬截止，立即直发")

    # 4) 兜底清空：任何剩余货按当前时刻（末事件）发走，不回溯
    for key in list(active_keys):
        items = pool.get(key)
        if items:
            commit_direct(key, items, pts[-1], "月末/末事件兜底清空")

    ext = dict(n_merge=n_merge, gain=total_gain,
               dock_peak=dock.peak_usage() if dock is not None else {},
               merge_log=merge_log,
               decision_log=decision_log)
    return committed, n_merge, total_gain, (dock.log if dock is not None else []), ext
