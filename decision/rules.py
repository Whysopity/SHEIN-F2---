"""离线合并与在线决策共用的合法性规则。

一套公式两处用：改这里 = 离线alloc和网页决策同时生效，避免两套逻辑打架。
"""


def depart_window(mn_a, mx_a, mn_b, mx_b, std_ab, dT, extra):
    """A→B→D 拼车的合法发车时间窗。

    mn/mx = 该趟车货物最早/最晚进暂存分钟；std_ab = A到B耗时；
    dT = 允许等待分钟；extra = 绕行比直达多花的分钟。
    返回 (最早发车, 最晚发车)；不合法返回 None。
    """
    lo0 = mx_a                       # A 货全部到齐
    hi_a = mn_a + dT - extra         # A 货最晚发车（保证到 D 不超时）
    if lo0 > hi_a:
        return None

    limit = hi_a + std_ab            # B 货必须在此前到齐
    if mx_b > limit:
        return None

    lo = lo0 if lo0 >= mx_b - std_ab else mx_b - std_ab
    hi = hi_a if hi_a <= mn_b + dT - std_ab else mn_b + dT - std_ab
    if lo > hi:
        return None
    return lo, hi


def depart_window_from_budgets(mn_a, mx_a, mn_b, mx_b, std_ab,
                               budget_a, budget_b):
    """按 A 的 max_wait_minutes 口径求发车窗。

    budget_a/b 是「自货物进暂存起的总等待预算」，A 的预算已扣除绕行
    (ΔT + t(U,D) − remaining(U) = ΔT − extra)，B 的预算 = ΔT，
    因此本函数不再额外减 extra，避免重复扣减。

    A 货装车时刻 = t_dep ≤ mn_a + budget_a；且 t_dep ≥ mx_a（A 货到齐）
    B 货装车时刻 = t_dep + std_ab ≤ mn_b + budget_b；且 ≥ mx_b（B 货到齐）
    """
    lo = mx_a if mx_a >= mx_b - std_ab else mx_b - std_ab
    hi_a = mn_a + budget_a
    hi_b = mn_b + budget_b - std_ab
    hi = hi_a if hi_a <= hi_b else hi_b
    if lo > hi:
        return None
    return lo, hi


def depart_window_budget(mn_a, mx_a, mn_b, mx_b, std_ab, dta, dtb, extra):
    """双端等待预算版：A、B 各自可等 dta / dtb 分钟。

    官方硬截止 mn + ΔT + 直达标准耗时仍不可破：dta/dtb 只会 ≤ 全局 ΔT，
    因此本窗口是官方窗口的子集。内部预算更紧，不会放宽时效。
    """
    lo0 = mx_a
    hi_a = mn_a + dta - extra
    if lo0 > hi_a:
        return None
    limit = hi_a + std_ab
    if mx_b > limit:
        return None
    lo = lo0 if lo0 >= mx_b - std_ab else mx_b - std_ab
    hi = hi_a if hi_a <= mn_b + dtb - std_ab else mn_b + dtb - std_ab
    if lo > hi:
        return None
    return lo, hi
