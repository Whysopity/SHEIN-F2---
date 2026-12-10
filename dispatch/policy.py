"""调度决策引擎 —— V3：预测驱动的等待 / 提前发车。

保留 simulate_one_group（V2 傻等版）作为无预测对照。
新增 simulate_one_group_pred（V3）：在 ΔT 上限内，用预测决定
  - 预计能装满 → 继续等
  - 预计凑不满且已有半车以上 → 提前发车（题目明确允许）
  - 货太少 → 继续等（提前发一趟极小车更亏）
  - 到 ΔT 时限 → 必须发（尾车）

关键：预测只回答"要不要等"，真正装车的永远是当时已进暂存的真实货。
"""
from collections import deque


def take_from_queue(q, need):
    """从队首拿走正好 need 箱；同一行可拆，但每次都是正整数箱。"""
    load = []
    while need > 0:
        head = q[0]
        take = min(need, head[1])
        load.append((head[2], head[3], take))
        head[1] -= take
        need -= take
        if head[1] == 0:
            q.popleft()
    return load


def simulate_one_group(rows, cap, dT):
    """【无预测对照】官方傻等逻辑：攒满发、最早一箱等满 dT 发。"""
    q, trips = deque(), []
    i, n = 0, len(rows)
    total = 0
    t = rows[0][0] if rows else 0
    while i < n or q:
        if not q:
            t = rows[i][0]
        while i < n and rows[i][0] <= t:
            minute, boxes, f, line = rows[i]
            q.append([minute, boxes, f, line])
            total += boxes
            i += 1
        while total >= cap:
            trips.append((t, take_from_queue(q, cap)))
            total -= cap
        if q and t >= q[0][0] + dT:
            trips.append((t, take_from_queue(q, total)))
            total = 0
            continue
        if not q:
            continue
        next_arrival = rows[i][0] if i < n else None
        due = q[0][0] + dT
        t = due if next_arrival is None or due < next_arrival else next_arrival
    return trips


def simulate_one_group_pred(rows, cap, dT, predictor, o, d, cls,
                            early_ratio=0.5, horizon=None):
    """【V3 预测驱动】在 dT 上限内决定等 / 提前发。

    predictor(o, d, cls, t_min, h_min, as_of=None) -> 预测 [t, t+h) 新增箱数
      t_min 是自 2026-01-01 起的分钟号；由 run.py 包装后传入。
      as_of=决策时刻，供 forecast.csv 记 forecast_time（不得晚于决策时刻）。

    early_ratio: 提前发车的最小装载率门槛（默认 0.5）
    horizon    : 预测窗口上限；None=看到 dT 截止（关键：不能写死 60，
                 否则 ΔT=180 时只预测 60 分钟，会误判"凑不满"而提前发车）
    """
    q, trips = deque(), []
    i, n = 0, len(rows)
    total = 0
    t = rows[0][0] if rows else 0

    while i < n or q:
        if not q:
            t = rows[i][0]

        while i < n and rows[i][0] <= t:
            minute, boxes, f, line = rows[i]
            q.append([minute, boxes, f, line])
            total += boxes
            i += 1

        # 1) 装满立刻发（和官方一致，不需要预测）
        while total >= cap:
            trips.append((t, take_from_queue(q, cap)))
            total -= cap

        if not q:
            continue

        due = q[0][0] + dT      # 这批货最晚发车时刻（时效硬上限）

        # 2) 到时限，必须发尾车
        if t >= due:
            trips.append((t, take_from_queue(q, total)))
            total = 0
            continue

        # 3) 没装满且未到时限：调用预测决定等还是提前发
        if total < cap:
            # 预测窗口 = 剩余等待时间（受可选上限约束）。必须看到 ΔT 截止，
            # 否则会把"60 分钟内不满"误当成"整个过程都不满"。
            h = due - t if horizon is None else min(horizon, due - t)
            if h > 0:
                # R2-10：可见集已含 m<=t 的货，预测只算决策后新增 (t, due]，
                # 半开区间 [t+1, t+1+h)，与 C/forecast.csv 的 [ws, we) 口径一致
                pred = predictor(o, d, cls, t + 1, h, as_of=t)
                if pred is None:
                    pred = 0
                # 预计能装满 → 继续等；新货到达或到时限后会重新预测
                if total + pred >= cap:
                    next_arrival = rows[i][0] if i < n else None
                    t = due if next_arrival is None or due < next_arrival else next_arrival
                    continue
                # 预计凑不满，但已有半车以上 → 提前发，让后面货能凑满下一车
                if total >= cap * early_ratio:
                    trips.append((t, take_from_queue(q, total)))
                    total = 0
                    continue
                # 货太少 → 继续等，提前发一趟极小车更亏

        # 4) 默认：等到下一箱到达或到时限
        next_arrival = rows[i][0] if i < n else None
        t = due if next_arrival is None or due < next_arrival else next_arrival

    return trips
