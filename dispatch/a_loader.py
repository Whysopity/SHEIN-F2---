"""A 交付物加载器：候选拼车路径白名单 + OD/货类验证优先级。

数据源（全月事后诊断，只读）：
- B_candidate_paths_dt060.csv：771 条静态候选拼车路径
- B_route_class_priorities.csv：204 个 OD×货类组合的成本/尾车排名

限制：名单与统计均为全观察期事后结果，不能当在线特征。
本模块只用于「缩小动态验证搜索空间」和「决定验证顺序」。
"""
import os

import pandas as pd


def _bool(v):
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "yes", "y")


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def load_candidates(path):
    """→ {(A, via, D, cls): meta}。只收录静态筛过的路径。"""
    if not path or not os.path.exists(path):
        return {}
    df = pd.read_csv(path, encoding="utf-8-sig")
    out = {}
    for _, r in df.iterrows():
        try:
            key = (int(r["first_origin"]), int(r["via_origin"]),
                   int(r["destination"]), str(r["goods_class"]))
        except (TypeError, ValueError):
            continue
        out[key] = {
            "price_gap": _f(r.get("price_gap")),
            "detour": _f(r.get("detour")),
            "min_dt": _f(r.get("min_necessary_delta_t")),
            "u_budget": _f(r.get("u_wait_budget")),
            "v_budget": _f(r.get("v_wait_budget")),
            "accepted_static": _bool(r.get("accepted_static")),
            "priority_candidate": _bool(r.get("round2_priority_candidate")),
            "u_baseline_tail_cost": _f(r.get("u_baseline_tail_cost")),
            "v_baseline_tail_cost": _f(r.get("v_baseline_tail_cost")),
        }
    return out


def load_priority_list(path):
    """→ {(o, d, cls): meta}。204 个组合的事后诊断。"""
    if not path or not os.path.exists(path):
        return {}
    df = pd.read_csv(path, encoding="utf-8-sig")
    out = {}
    for _, r in df.iterrows():
        try:
            key = (int(r["origin_park_id"]), int(r["dest_park_id"]),
                   str(r["goods_class"]))
        except (TypeError, ValueError):
            continue
        out[key] = {
            "b_priority": _bool(r.get("b_priority")),
            "continuity_class": str(r.get("continuity_class") or ""),
            "tail_cost": _f(r.get("tail_cost")),
            "total_cost": _f(r.get("total_cost")),
            "avg_load_rate": _f(r.get("avg_load_rate")),
            "tail_ratio": _f(r.get("tail_ratio")),
            "sample_trips": _f(r.get("sample_trips")),
            "window60_mean_boxes": _f(r.get("window60_mean_boxes")),
            "window60_zero_share": _f(r.get("window60_zero_share")),
            "gap_p90": _f(r.get("gap_p90")),
            "hourly_cv": _f(r.get("hourly_cv")),
            "active_days": _f(r.get("active_days")),
            "priority_reasons": str(r.get("priority_reasons") or ""),
            "insufficient_evidence": _bool(r.get("insufficient_evidence")),
        }
    return out


def cp_id(a, via, dest, cls):
    """candidate_path_id = CP_{首发}_{途经}_{目的}_{goods_class}。"""
    return f"CP_{int(a)}_{int(via)}_{int(dest)}_{cls}"


def load_static_dt(path_table, loading_table):
    """A 的多档静态时效表 → {cp_id: {dT: {...}}}。

    path_table: A_candidate_path_static_dt.csv（逐路径逐档）
    loading_table: A_candidate_loading_static_dt.csv（逐装载点逐档）

    返回 {cp_id: {delta_t: {
        "feasible": bool,                  # all_loading_static_feasible
        "min_wait": float,                 # min_max_wait_minutes
        "budgets": {park_id: max_wait},    # 每装载点总等待预算
        "loading_parks": [park_id, ...],
    }}}
    """
    out = {}
    if path_table and os.path.exists(path_table):
        df = pd.read_csv(path_table, encoding="utf-8-sig")
        for _, r in df.iterrows():
            cp = str(r["candidate_path_id"])
            dt = int(r["delta_t"])
            out.setdefault(cp, {})[dt] = {
                "feasible": _bool(r.get("all_loading_static_feasible")),
                "min_wait": _f(r.get("min_max_wait_minutes")),
                "budgets": {},
                "loading_parks": [int(x) for x in str(r.get("loading_points") or "").split("|")
                                  if str(x).strip()],
            }
    if loading_table and os.path.exists(loading_table):
        df = pd.read_csv(loading_table, encoding="utf-8-sig")
        for _, r in df.iterrows():
            cp = str(r["candidate_path_id"])
            dt = int(r["delta_t"])
            if cp not in out or dt not in out[cp]:
                continue
            out[cp][dt]["budgets"][int(r["loading_park_id"])] = _f(r.get("max_wait_minutes"))
    return out


def static_for(static_dt, a, via, dest, cls, dT):
    """取该路径该档的静态复核结果；无表返回 None（不额外限制）。"""
    if not static_dt:
        return None
    return static_dt.get(cp_id(a, via, dest, cls), {}).get(int(dT))


def verify_order(priorities):
    """验证顺序：b_priority 优先 → 到货连续优先 → 尾车支出降序。"""
    rank = {"relative_high": 0, "relative_low": 1, "low_sample": 2}
    items = sorted(
        priorities.items(),
        key=lambda kv: (not kv[1]["b_priority"],
                        rank.get(kv[1]["continuity_class"], 9),
                        -kv[1]["tail_cost"]),
    )
    return [k for k, _ in items]


def verify_order_rows(priorities, limit=None):
    """给 extended 模式落盘用的明细行。"""
    rows = []
    for no, key in enumerate(verify_order(priorities), 1):
        o, d, cls = key
        m = priorities[key]
        rows.append(dict(
            verify_rank=no, origin=o, dest=d, goods_class=cls,
            b_priority=m["b_priority"], continuity_class=m["continuity_class"],
            tail_cost=m["tail_cost"], total_cost=m["total_cost"],
            avg_load_rate=m["avg_load_rate"], tail_ratio=m["tail_ratio"],
            window60_mean_boxes=m["window60_mean_boxes"],
            window60_zero_share=m["window60_zero_share"],
            gap_p90=m["gap_p90"], hourly_cv=m["hourly_cv"],
            active_days=m["active_days"],
            priority_reasons=m["priority_reasons"],
            insufficient_evidence=m["insufficient_evidence"],
        ))
        if limit and no >= limit:
            break
    return rows
