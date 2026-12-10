"""省钱核心：尾车合并（拼车）。

原理（先看懂这段，代码就简单了）：
- 绕行永远比直达贵，所以不能靠"换路线"省钱。
- 能省的是把两趟尾车合成一趟：A→D 一辆 + B→D 一辆  →  A→B→D 一辆。
  原成本 = cost[A,D] + cost[B,D]；合并后 = cost[A,B] + cost[B,D]。
  净省 = cost[A,D] − cost[A,B]（只要为正）。

合法性（每辆车都必须满足，否则校验不通过）：
- 车上每一箱货：发车时已进暂存；到达 D 不晚于"进暂存 + dT + 该箱原线路直达耗时"。
- 拼车车走 A→B→D：A 货在 A 发车，B 货在 B 发车（A 发车 + std[A,B]）。
- 合并后总箱数 ≤ 容量（按首站 A 定）；同类、同目的地。

性能：B 车按"最晚进暂存时刻"排序 + 二分查找，只扫时间上可能兼容的少数车。
"""
from bisect import bisect_right
from collections import defaultdict

from decision.rules import depart_window  # 与网页决策共用同一套时效公式


_SHORTCUT_CACHE = {}


def build_shortcut(std, cost):
    """预计算：哪些 (A,B,D) 满足 cost[A,D] > cost[A,B]，且绕行不比直达慢太多。"""
    key = id(cost)
    if key in _SHORTCUT_CACHE:
        return _SHORTCUT_CACHE[key]

    parks = set()
    for o, d in cost:
        parks.add(o)
        parks.add(d)
    shortcuts = defaultdict(list)  # (A,D) -> [(B, 净省金额, 绕行多花分钟)]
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
    # 按省钱从多到少排序，只保留收益最大的 8 个候选（计算取舍，避免配对爆炸）
    for k in shortcuts:
        shortcuts[k].sort(key=lambda x: -x[1])
        shortcuts[k] = shortcuts[k][:8]

    _SHORTCUT_CACHE[key] = shortcuts
    return shortcuts


def merge_tails(trips, m_index, cap, std, cost, dT):
    """在直发计划上做保守尾车合并。

    trips: [dict(origin,dest,cls,depart,loads)]，loads=[(file,line,boxes)]
    m_index: {(file,line): 进暂存分钟}，用来判断货是否到、是否超时
    返回: (新trips, 合并次数, 省钱总额)
    """
    shortcuts = build_shortcut(std, cost)

    # ---- 1) 每趟车只算一次汇总值，后面全部复用 ----
    cap_cache = {}
    infos = []                       # [车, 箱数, 最早进暂存, 最晚进暂存, 容量]
    for t in trips:
        o, cls = t["origin"], t["cls"]
        ck = (o, cls)
        if ck not in cap_cache:
            cap_cache[ck] = cap(o, cls)
        boxes = 0
        mn, mx = None, None
        for f, line, b in t["loads"]:
            boxes += b
            m = m_index[(f, line)]
            if mn is None or m < mn:
                mn = m
            if mx is None or m > mx:
                mx = m
        c = cap_cache[ck]
        if boxes >= c:               # 只处理尾车
            continue
        infos.append([t, boxes, mn, mx, c])

    # ---- 2) 按 (目的, 货类) 分组；组内再按出发园区建索引，并按 mx 排序供二分 ----
    by_dest = defaultdict(list)
    by_origin = defaultdict(lambda: defaultdict(list))
    for info in infos:
        t = info[0]
        key = (t["dest"], t["cls"])
        by_dest[key].append(info)
        by_origin[key][t["origin"]].append(info)
    mx_cache = {}                    # (key, origin) -> 已排序的 mx 列表
    for key, origins in by_origin.items():
        for o, lst in origins.items():
            lst.sort(key=lambda x: x[3])
            mx_cache[(key, o)] = [x[3] for x in lst]

    removed = set()                  # 被吞掉的 B 车（最终不输出）
    n_merge = 0
    total_gain = 0.0

    # ---- 3) 逐车尝试合并 ----
    for key, a_infos in by_dest.items():
        D, cls = key
        for a_info in a_infos:
            a, boxes_a, mna, mxa, capv = a_info
            if id(a) in removed or "route" in a:   # 已被合并或自己已改道，不能再当 A
                continue

            for B, gain, extra in shortcuts.get((a["origin"], D), []):
                if extra > dT:        # A 货绕行多花的时间超过等待上限，必超时
                    continue
                lo0 = mxa                  # A 货全部到齐的最早发车时刻
                hi_a = mna + dT - extra    # A 货的最晚发车时刻
                if lo0 > hi_a:
                    continue

                std_ab = std[(a["origin"], B)]
                # B 车须满足 mxb - std_ab <= hi_a，即 mxb <= hi_a + std_ab
                limit = hi_a + std_ab
                blist = by_origin[key].get(B)
                if not blist:
                    continue
                pos = bisect_right(mx_cache[(key, B)], limit)

                # 只扫时间上最接近的 SCAN_CAP 趟：越晚进暂存越可能满足"不能太早发车"
                scan_cap = 40
                for j in range(pos - 1, max(-1, pos - scan_cap - 1), -1):
                    b, boxes_b, mnb, mxb, _ = blist[j]
                    if id(b) in removed or "route" in b:
                        continue
                    if boxes_a + boxes_b > capv:
                        continue

                    win = depart_window(mna, mxa, mnb, mxb, std_ab, dT, extra)
                    if win is None:
                        continue
                    t_dep = win[0]
                    t_at_b = t_dep + std_ab
                    # 合并：B 车货整体挪到 A 车，A 车改走 A>B>D
                    a["route"] = [a["origin"], B, D]
                    a["departs"] = [t_dep, t_at_b]
                    a["loads"] = a["loads"] + b["loads"]
                    removed.add(id(b))
                    total_gain += gain
                    n_merge += 1
                    break
                else:
                    continue
                break    # A 已合并，不再试其他 B

    new_trips = [t for t in trips if id(t) not in removed]
    return new_trips, n_merge, total_gain
