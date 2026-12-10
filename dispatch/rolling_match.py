"""滚动时域最小费用匹配 + 月台冲突回代重算。

替换旧的全月贪心合并（merge.py）。核心差异：
- 每 20 分钟一个窗口，窗口内用二分图最大权匹配，禁止先到先占；
- 边收益 = 运输净省 − 等待费增量 − 优先级延迟惩罚；
- 匹配后查月台，冲突则删收益最低的冲突边并重新匹配；
- 只提交本窗口可执行结果，其余下一轮重算；
- 决策只用当前时刻及之前的已发生数据。

不确定性接口：有文件时拼车可装量参考 Q10、月台风险参考 Q90；
无文件只用已进暂存真实货。真实装货永远不包含预测量。
"""
import bisect
from collections import defaultdict

import numpy as np
from scipy.optimize import linear_sum_assignment

from decision.rules import (depart_window, depart_window_budget,
                            depart_window_from_budgets)
from dispatch.costs import DockScheduler, priority_penalty, trip_wait_fee


# ---------- 线路预计算（与旧 merge 相同的合法性前提） ----------
_SHORTCUT_CACHE = {}


def build_shortcut(std, cost):
    key = id(cost)
    if key in _SHORTCUT_CACHE:
        return _SHORTCUT_CACHE[key]
    parks = set()
    for o, d in cost:
        parks.add(o)
        parks.add(d)
    shortcuts = defaultdict(list)
    for A in parks:
        for B in parks:
            if A == B or (A, B) not in cost:
                continue
            for D in parks:
                if D in (A, B) or (B, D) not in cost or (A, D) not in cost:
                    continue
                gain = cost[A, D] - cost[A, B]
                if gain > 0:
                    extra = std[A, B] + std[B, D] - std[A, D]
                    shortcuts[(A, D)].append((B, gain, extra))
    for k in shortcuts:
        shortcuts[k].sort(key=lambda x: -x[1])
        shortcuts[k] = shortcuts[k][:12]
    _SHORTCUT_CACHE[key] = shortcuts
    return shortcuts


# ---------- 二分图最大权匹配 ----------
def max_weight_match(edges, left_trips, right_trips):
    """edges: [(i, j, profit)]，仅含正收益边（稀疏）。空则 []。
    在出现过的节点上建最小方阵做精确最大权匹配，避免 L+R 全量稠密分配。
    返回 [(i, j, profit)]，每趟车至多作一次 A 或一次 B。
    """
    if not edges:
        return []
    li = sorted({i for i, _, _ in edges})
    rj = sorted({j for _, j, _ in edges})
    lix = {v: k for k, v in enumerate(li)}
    rix = {v: k for k, v in enumerate(rj)}
    n, m = len(li), len(rj)
    # R2-12 整改：补零价虚拟行/列允许节点"不匹配"。原 1e9 哨兵强制满配
    # min(n,m) 条边，会用多条小边压过一条大边（例：a1b1=5 与 a1b2=1、a2b1=1
    # 被迫选后者共 2 而丢掉 5）。虚拟槽代价 0、真实边代价 -profit<0 必然优先，
    # linear_sum_assignment 结果即真实最大权匹配（可含未匹配节点）。
    N = n + m
    cost = np.zeros((N, N), dtype=float)
    for i, j, p in edges:
        cost[lix[i], rix[j]] = -p
    r, c = linear_sum_assignment(cost)
    raw = []
    for a, b in zip(r, c):
        p = cost[a, b]
        if p < 0:
            raw.append((li[a], rj[b], -float(p)))
    # 修复双重占用：同一趟车既当 A 又当 B → 留收益高的那条
    by_obj = defaultdict(list)
    for idx, (i, j, p) in enumerate(raw):
        by_obj[id(left_trips[i])].append((idx, p))
        by_obj[id(right_trips[j])].append((idx, p))
    drop = set()
    for node, lst in by_obj.items():
        if len(lst) > 1:
            lst.sort(key=lambda x: -x[1])
            for idx, _ in lst[1:]:
                drop.add(idx)
    return [x for k, x in enumerate(raw) if k not in drop]


# ---------- 边收益 ----------
def edge_profit(a, b, std, cost, params, m_index, priority, unc,
                cand=None, static_info=None, decision_time=None):
    """A 尾车试吞 B 尾车的净收益。≤0 表示不该连边。

    a,b: dict(origin,dest,cls,depart,loads,boxes,mn,mx)
    cand: A 静态候选 meta；给定时用 min_necessary_delta_t。
    static_info: A 多档静态复核 {(park: max_wait)}；优先于 cand 的旧预算。
    """
    A, B, D = a["origin"], b["origin"], a["dest"]
    if (A, B) not in cost or (B, D) not in cost or (A, D) not in cost:
        return None
    if cand is not None and a["dT"] < cand.get("min_dt", 0):
        return None  # 静态上不够本路径的最小必要等待，动态不做
    std_ab = std[(A, B)]
    extra = std_ab + std[(B, D)] - std[(A, D)]
    if extra > params.get("wait_free_min", 60) + params.get("window_min", 20) * 10:
        # 绕行太久基本不可行，快速过滤（硬截止仍在 depart_window 查）
        pass

    cap_v = a["cap"]
    # R2-02 整改：容量硬检查用真实箱数；Q10 只作收益筛选，不参与容量判断
    # （原实现用截断后的 Q10 估计过容量、真实 loads 装车 → 可超载）。
    boxes_a, boxes_b = a["boxes"], b["boxes"]
    if boxes_a + boxes_b > cap_v:
        return None
    dt0 = decision_time if decision_time is not None else a["depart"]
    if unc:
        q10 = _unc_q10(unc, B, D, b["cls"], dt0, dt0, dt0 + a["dT"])
        if q10 is not None and q10 <= 0:
            return None

    budgets = (static_info or {}).get("budgets") or {}
    ba, bb = budgets.get(int(A)), budgets.get(int(B))
    if ba is not None and bb is not None:
        # A 的新口径：budget 已含绕行扣除，不再减 extra；且不得超官方硬截止
        ba = min(ba, a["dT"])
        bb = min(bb, a["dT"])
        win = depart_window_from_budgets(a["mn"], a["mx"], b["mn"], b["mx"],
                                         std_ab, ba, bb)
    elif cand is not None and (cand.get("u_budget", 0) > 0 or cand.get("v_budget", 0) > 0):
        dta = min(a["dT"], cand.get("u_budget") or a["dT"])
        dtb = min(a["dT"], cand.get("v_budget") or a["dT"])
        win = depart_window_budget(a["mn"], a["mx"], b["mn"], b["mx"],
                                   std_ab, dta, dtb, extra)
    else:
        win = depart_window(a["mn"], a["mx"], b["mn"], b["mx"], std_ab, a["dT"], extra)
    if win is None:
        return None
    t_dep = win[0]
    t_at_b = t_dep + std_ab

    # ---- 运输净省 ----
    save = cost[(A, D)] - cost[(A, B)]

    # ---- 等待费增量 ----
    # 直发：A 按原 depart，B 按原 depart
    wf_a0 = trip_wait_fee(a["depart"], a["stag"], params)
    wf_b0 = trip_wait_fee(b["depart"], b["stag"], params)
    # 合并：A 在 t_dep 发；B 货在 t_at_b 装上
    wf_a1 = trip_wait_fee(t_dep, a["stag"], params)
    wf_b1 = trip_wait_fee(t_at_b, b["stag"], params)
    wait_inc = (wf_a1 + wf_b1) - (wf_a0 + wf_b0)

    # ---- 优先级延迟惩罚 ----
    arrive_direct_a = a["depart"] + std[(A, D)]
    arrive_direct_b = b["depart"] + std[(B, D)]
    arrive_merged = t_dep + std_ab + std[(B, D)]
    # A 货到 D：arrive_merged；B 货到 D：arrive_merged
    pen_a = priority_penalty(a["loads"], arrive_direct_a, arrive_merged, priority)
    pen_b = priority_penalty(b["loads"], arrive_direct_b, arrive_merged, priority)

    profit = save - wait_inc - pen_a - pen_b
    return profit, t_dep, t_at_b, extra, save, wait_inc, pen_a + pen_b


def _unc_q10(unc, o, d, cls, decision_time, ws=None, we=None):
    """ML-04 整改：按真实决策时刻与请求窗口选可用预测。

    unc: {(o,d,cls): [(as_of_min, ws_min, we_min, q10, q50, q90)]}（已由
    params_loader 统一规范化并拒绝非法记录）。
      - forecast_time(as_of) <= decision_time 才可用（未来发布一律拒绝）；
      - 请求窗口给定时必须完全匹配 (ws,we)，不跨窗复用、不按比例缩放；
      - 多版本取「发布时间不晚于当前时刻的最新版本」；同发布时间冲突取 q10 最小
        （事先固定规则，不随哪个更有利而改变）。
    返回 q10 或 None（明示无可用预测回退）。
    """
    key = (int(o), int(d), str(cls))
    rows = unc.get(key) or []
    usable = []
    for as_of, rws, rwe, q10, _q50, _q90 in rows:
        if as_of is None or as_of > decision_time:
            continue
        if ws is not None and we is not None and (rws != ws or rwe != we):
            continue
        usable.append((as_of, q10))
    if not usable:
        return None
    latest = max(a for a, _ in usable)
    same = [q for a, q in usable if a == latest]
    return min(same)


# ---------- 主流程 ----------
def rolling_match(trips, m_index, cap, std, cost, dT,
                  params=None, uncertainty=None, priority=None,
                  whitelist=None, static_dt=None):
    """trips: policy.simulate_one_group 产出的直发车次
    [dict(origin,dest,cls,depart,loads)]；返回 (new_trips, n_merge, gain, dock_log, ext_stats)

    whitelist: A 交付的静态候选白名单 {(A,via,D,cls): meta}；给定时只连名单内的边。
    static_dt: A 的多档静态时效 {cp_id: {dT: {...}}}；按档过滤可行性并提供等待预算。
    名单是全月事后诊断，只用于缩小验证空间；实际能否拼仍由实时容量/时限判定。
    """
    params = params or {}
    uncertainty = uncertainty or {}
    priority = priority or {}
    whitelist = whitelist or None
    static_dt = static_dt or None
    win_len = int(params.get("window_min", 20))
    if win_len <= 0:
        win_len = 20  # R2-16：非正窗口长度回退默认，避免 T 不推进

    # ---- 1) 汇总每趟车 ----
    infos = []
    for t in trips:
        o, cls = t["origin"], t["cls"]
        c = cap(o, cls)
        boxes = 0
        mn = mx = None
        stag = []
        for f, line, b in t["loads"]:
            boxes += b
            m = m_index[(f, line)]
            stag.append(m)
            if mn is None or m < mn:
                mn = m
            if mx is None or m > mx:
                mx = m
        is_tail = boxes < c
        infos.append({
            "t": t, "origin": o, "dest": t["dest"], "cls": cls,
            "depart": t["depart"], "loads": t["loads"],
            "boxes": boxes, "mn": mn, "mx": mx, "stag": stag,
            "cap": c, "dT": dT, "tail": is_tail,
        })

    # ---- 2) 滚动窗口 ----
    tails = [x for x in infos if x["tail"] and x["boxes"] > 0]
    committed = set()          # id(info) 已定案
    merged_into = {}           # id(b_info) -> id(a_info)
    host_route = {}            # id(a_info) -> (route, departs, profit, meta)
    pending = sorted(tails, key=lambda x: x["depart"])
    if not pending:
        return trips, 0, 0.0, [], {}
    dep_sorted = [x["depart"] for x in pending]

    dep_min = dep_sorted[0]
    dep_max = dep_sorted[-1]
    dock = DockScheduler(params)
    # 预登记所有直发占用（合并后会调整）
    for x in infos:
        t = x["t"]
        tag = f"D{id(x)}"
        o, d = x["origin"], x["dest"]
        dep = x["depart"]
        dock.try_add(o, "origin", dep - params.get("service_origin_min", 30), tag)
        dock.try_add(d, "dest", dep + std.get((o, d), 0), tag)

    total_gain = 0.0
    n_merge = 0
    merge_log = []
    T = dep_min
    while T <= dep_max + win_len:
        # 冻结：计划出发在 [T, T+win_len) 且未定案的尾车（bisect 定位区间）
        lo_i = bisect.bisect_left(dep_sorted, T)
        hi_i = bisect.bisect_left(dep_sorted, T + win_len)
        freeze = [x for x in pending[lo_i:hi_i]
                  if id(x) not in committed and id(x) not in merged_into]
        if not freeze:
            T += win_len
            continue

        # 候选 B：发车在 [T, T + dT + 最大绕行) 的未定案尾车。
        #  spoof 未来远端的车不可能在当前窗口拼（边界由各边硬截止再校验）。
        cand_hi = T + dT + max(60, int(dT * 0.5))
        hi_j = bisect.bisect_left(dep_sorted, cand_hi)
        candidates = [x for x in pending[lo_i:hi_j]
                      if id(x) not in committed and id(x) not in merged_into]

        # ---- 3) 二分图：freeze(A) × candidates(B) ----
        shortcuts = build_shortcut(std, cost)
        left = freeze
        right = candidates
        edges = []
        edge_meta = {}
        for i, a in enumerate(left):
            for j, b in enumerate(right):
                if a is b or a["cls"] != b["cls"] or a["dest"] != b["dest"]:
                    continue
                if a["origin"] == b["origin"]:
                    continue
                B = b["origin"]
                # A 的静态候选白名单：只验证名单内的绕行组合
                cand = None
                if whitelist is not None:
                    ck = (int(a["origin"]), int(B), int(a["dest"]), str(a["cls"]))
                    cand = whitelist.get(ck)
                    if cand is None:
                        continue
                # A 的多档静态时效：本档该路径必须全部装载点通过
                st = None
                if static_dt is not None:
                    cp = f"CP_{int(a['origin'])}_{int(B)}_{int(a['dest'])}_{a['cls']}"
                    st = static_dt.get(cp, {}).get(a["dT"])
                    if st is not None and not st.get("feasible", True):
                        continue
                # 必须存在绕行省价
                ok = any(bb == B for bb, _, _ in shortcuts.get((a["origin"], a["dest"]), []))
                if not ok:
                    continue
                r = edge_profit(a, b, std, cost, params, m_index, priority, uncertainty,
                                cand=cand, static_info=st, decision_time=T)
                if r is None or r[0] <= 0:
                    continue
                edges.append((i, j, r[0]))
                edge_meta[(i, j)] = r + (st,)  # (..., pen, static_info)

        pairs = max_weight_match(edges, left, right)
        if not pairs:
            for x in freeze:
                committed.add(id(x))
            T += win_len
            continue

        # ---- 4) 月台冲突回代 ----
        pairs = _resolve_dock(pairs, left, right, edge_meta, dock, std, params)

        for i, j, p in pairs:
            a, b = left[i], right[j]
            meta = edge_meta[(i, j)]
            t_dep, t_at_b, extra = meta[1], meta[2], meta[3]
            A, B, D = a["origin"], b["origin"], a["dest"]
            # 改道
            a["t"]["route"] = [A, B, D]
            a["t"]["departs"] = [t_dep, t_at_b]
            a["t"]["loads"] = a["t"]["loads"] + b["t"]["loads"]
            merged_into[id(b)] = id(a)
            host_route[id(a)] = (t_dep, t_at_b, p, extra)
            total_gain += p
            n_merge += 1
            # 月台占用已由 _resolve_dock 写回，此处只标记定案
            committed.add(id(a))
            committed.add(id(b))
            # 返还用：决策时刻状态 + 被接走货物明细
            _st = meta[7] if len(meta) > 7 else None
            _budgets = (_st or {}).get("budgets") or {}
            _ba, _bb = _budgets.get(int(A)), _budgets.get(int(B))
            merge_log.append(dict(
                delta_t=dT, a_origin=A, b_origin=B, dest=D,
                goods_class=a["cls"], a_depart=t_dep,
                b_original_depart=b["depart"], b_pickup=t_at_b,
                profit=round(p, 2), transport_save=round(meta[4], 2),
                wait_fee_inc=round(meta[5], 2), penalty=round(meta[6], 2),
                a_boxes=a["boxes"], b_boxes=b["boxes"], cap=a["cap"],
                remain_cap=a["cap"] - a["boxes"] - b["boxes"],
                a_oldest_wait=t_dep - a["mn"],
                a_slack=(a["mn"] + (_ba if _ba is not None else a["dT"] - extra)) - t_dep,
                b_slack=(b["mn"] + (_bb if _bb is not None else a["dT"])) - t_at_b,
                queue_est=sum(1 for x in pending if x["mn"] <= t_dep),
                reason="static_whitelist+positive_profit" if whitelist else "positive_profit",
                merged_cargo=";".join(f"{f}:{line}:{bx}" for f, line, bx in b["loads"]),
            ))

        # 窗口内未匹配的 freeze 直接定案
        matched_l = {i for i, _, _ in pairs}
        for i, x in enumerate(left):
            if i not in matched_l:
                committed.add(id(x))

        T += win_len

    # ---- 5) 收尾：去掉被吞的 B 车 ----
    new_trips = []
    for x in infos:
        if id(x) in merged_into:
            continue
        new_trips.append(x["t"])

    ext = {
        "n_merge": n_merge,
        "gain": total_gain,
        "dock_peak": dock.peak_usage(),
        "merge_log": merge_log,
    }
    return new_trips, n_merge, total_gain, dock.log, ext


def _resolve_dock(pairs, left, right, edge_meta, dock, std, params):
    """匹配结果做月台占用检查；冲突时删收益最低的冲突边并重新匹配。

    增量版：只统计「当前匹配涉及的 (园区,工位,时段)」，与 dock 中同园区同类型
    且时间重叠的占用比较，不再每轮复制全量 dock.log（全量下会是 O(窗口×N)）。
    """
    if not pairs:
        return pairs
    tags_rm = {f"D{id(left[i])}" for i, _j, _p in pairs}
    tags_rm.update(f"D{id(right[j])}" for _i, j, _p in pairs)
    cap_out = int(params.get("dock_out", 4))
    cap_in = int(params.get("dock_in", 4))
    svc_o = int(params.get("service_origin_min", 30))
    svc_d = int(params.get("service_dest_min", 30))

    # 预建占用索引： (park,kind) -> [(start,end,tag)]，排除将被合并撤销的车
    occ = defaultdict(list)
    for (park, kind), lst in dock.slots.items():
        for s, e, tag in lst:
            if tag not in tags_rm:
                occ[(park, kind)].append((s, e))
    for key in occ:
        occ[key].sort()

    def over_cap(park, kind, s, e, extra=0):
        cap = cap_out if kind == "out" else cap_in
        n = extra
        for os_, oe_ in occ.get((park, kind), []):
            if os_ >= e:
                break
            if os_ < e and s < oe_:
                n += 1
                if n > cap:
                    return True
        return False

    keep = list(pairs)
    for _round in range(len(pairs) + 2):
        conflict = []
        trial = defaultdict(list)  # (park,kind) -> [(s,e)]，当前 keep 的新占用
        for k, (i, j, p) in enumerate(keep):
            a, b = left[i], right[j]
            meta = edge_meta[(i, j)]
            t_dep, t_at_b = meta[1], meta[2]
            A, B, D = a["origin"], b["origin"], a["dest"]
            arrive = t_dep + std[(A, B)] + std[(B, D)]
            seg = [(A, "out", t_dep - svc_o, t_dep),
                   (B, "out", t_at_b, t_at_b + svc_o),
                   (D, "in", arrive, arrive + svc_d)]
            bad = False
            for park, kind, s, e in seg:
                key = (int(park), kind)
                same = [x for x in trial[key] if x[0] < e and s < x[1]]
                if over_cap(park, kind, s, e, extra=len(same)):
                    bad = True
                    break
            if bad:
                conflict.append(k)
            else:
                for park, kind, s, e in seg:
                    trial[(int(park), kind)].append((s, e))
        if not conflict:
            # 写回：撤销被合并车的旧占用，登记合并车新占用
            for tag in tags_rm:
                dock.remove(tag)
            for k, (i, j, p) in enumerate(keep):
                a, b = left[i], right[j]
                meta = edge_meta[(i, j)]
                t_dep, t_at_b = meta[1], meta[2]
                A, B, D = a["origin"], b["origin"], a["dest"]
                arrive = t_dep + std[(A, B)] + std[(B, D)]
                tag = f"M{id(a)}"
                dock.try_add(A, "origin", t_dep - svc_o, tag)
                dock.try_add(B, "transit", t_at_b, tag)
                dock.try_add(D, "dest", arrive, tag)
            return keep
        conflict.sort(key=lambda k: keep[k][2])
        keep = [x for k, x in enumerate(keep) if k != conflict[0]]
    return keep
