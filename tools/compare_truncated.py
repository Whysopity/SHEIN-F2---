"""截断重跑比对：检查程序在时刻 t 之前的决策是否用到了 t 之后的数据。

做法：同一份代码跑两次——一次用完整测试数据，一次用截断到 cut 之前的测试数据。
如果程序只用过去的数据，两次在 cut − margin 之前发出的车次应该完全一致。

比对对象是「车次」而不是明细行：先按 trip_id 把每辆车的全部明细行合并（车内相同 (file, 原行号) 的 boxes 先相加），
每辆车规范成 (线路, 发车时刻, 排序后的完整 (file, 原行号, 箱数) 装载清单)，再比较两边规范车次的多重集合。
因此车次编号文字不同、明细行顺序不同都不影响结果，但同一线路同一时刻「两辆车」与「一辆车」会被识别为不同。

用法：
  python tools/compare_truncated.py --full out_full --cut-run out_cut --cut-data work/test_cut --cut "2026-08-28 12:00" --margin 240
  --margin：比对 cut − margin 分钟之前从首发园区发车的车次（留出余量，避免截断边界附近的正常差异）
  --allow-partial：开发自查用，只比较两边都已有的拼车明细档位；正式自查不要加。

退出码：0 = 比对一致；1 = 比对不一致；2 = 无法完成比对（目录/文件缺失、文件为空、数据异常、实际没有比较任何车次）。
"""
import argparse
import os
import re
import sys
from collections import Counter

import pandas as pd

REQUIRED_DT = list(range(20, 181, 20))
NEED_COLS = ["trip_id", "route", "depart_times", "file", "line", "boxes"]


class CannotCompare(Exception):
    pass


def alloc_file(dt):
    return f"alloc_pool_dt{dt:03d}.csv"


def read_alloc(path):
    try:
        A = pd.read_csv(path, dtype={"trip_id": str, "route": str, "depart_times": str, "file": str})
    except pd.errors.EmptyDataError:
        raise CannotCompare(f"{os.path.basename(path)} 是空文件")
    except Exception as e:  # 损坏的 csv 等
        raise CannotCompare(f"{os.path.basename(path)} 无法读取：{e}")
    name = os.path.basename(path)
    if len(A) == 0:
        raise CannotCompare(f"{name} 没有任何明细行")
    miss = [c for c in NEED_COLS if c not in A.columns]
    if miss:
        raise CannotCompare(f"{name} 缺少列 {miss}")
    nulls = {c: int(A[c].isna().sum()) for c in NEED_COLS if A[c].isna().any()}
    if nulls:
        raise CannotCompare(f"{name} 以下列存在空值：{nulls}")
    for c in ("line", "boxes"):
        A[c] = pd.to_numeric(A[c], errors="coerce")
        if A[c].isna().any() or (A[c] % 1 != 0).any():
            raise CannotCompare(f"{name} 的 {c} 列须为整数")
        A[c] = A[c].astype("int64")
    if (A["boxes"] <= 0).any():
        raise CannotCompare(f"{name} 存在 boxes ≤ 0 的记录")
    # 同一 trip_id 的所有明细行必须是同一条线路、同一组发车时刻
    nu = A.groupby("trip_id")[["route", "depart_times"]].nunique()
    bad = nu[(nu.route > 1) | (nu.depart_times > 1)]
    if len(bad):
        raise CannotCompare(f"{name} 有 {len(bad)} 个 trip_id 的各行路线或发车时间不一致，如 {list(bad.index[:3])}")
    return A


def trips(path, limit, line_map=None):
    """返回 (规范车次的 Counter, 未能映射到原行号的行数)。"""
    A = read_alloc(path)
    name = os.path.basename(path)
    try:
        first = pd.to_datetime(A.depart_times.str.split("|").str[0].str.split("@").str[1])
    except Exception as e:
        raise CannotCompare(f"{name} 的 depart_times 无法解析（应为 园区@YYYY-MM-DD HH:MM|…）：{e}")
    if first.isna().any():
        raise CannotCompare(f"{name} 的 depart_times 存在无法解析的时间")
    A = A[first.values < limit.to_datetime64()]
    unmapped = 0
    if line_map is not None:
        A = A.merge(line_map, on=["file", "line"], how="left")
        unmapped = int(A["orig_line"].isna().sum())
        A["line"] = A["orig_line"].fillna(-1).astype("int64")
    # 车内相同 (file, 原行号) 先合计 boxes
    S = A.groupby(["trip_id", "route", "depart_times", "file", "line"], sort=False, as_index=False).boxes.sum()
    cars = {}
    for tid, route, dep, f, ln, bx in zip(S.trip_id, S.route, S.depart_times, S.file, S.line, S.boxes):
        c = cars.get(tid)
        if c is None:
            c = cars[tid] = (route, dep, [])
        c[2].append((f, int(ln), int(bx)))
    return Counter((r, d, tuple(sorted(items))) for r, d, items in cars.values()), unmapped


def resolve_files(full, cut_run, allow_partial):
    """确定要比较的文件名列表；缺失/空文件在这里报告。"""
    def usable(d, n):
        p = os.path.join(d, n)
        return os.path.isfile(p) and os.path.getsize(p) > 0

    problems = []
    if allow_partial:
        pat = re.compile(r"alloc_pool_dt\d{3}\.csv")
        names = sorted({n for d in (full, cut_run) for n in os.listdir(d) if pat.fullmatch(n)})
        use = []
        for n in names:
            u1, u2 = usable(full, n), usable(cut_run, n)
            if u1 and u2:
                use.append(n)
            elif os.path.exists(os.path.join(full, n)) and os.path.exists(os.path.join(cut_run, n)):
                problems.append(f"{n} 在 {'完整运行' if not u1 else '截断运行'} 目录中是空文件")
            else:
                print(f"{n}: 仅一侧存在，--allow-partial 下跳过")
        if not use and not problems:
            problems.append("两个目录下没有任何同时存在的 alloc_pool_dt*.csv，没有可比较的文件")
    else:
        use = [alloc_file(d) for d in REQUIRED_DT]
        for label, d in (("完整运行", full), ("截断运行", cut_run)):
            lack = [n for n in use if not os.path.exists(os.path.join(d, n))]
            empty = [n for n in use if os.path.exists(os.path.join(d, n)) and not usable(d, n)]
            if lack:
                problems.append(f"{label}目录缺少拼车明细：{', '.join(lack)}")
            if empty:
                problems.append(f"{label}目录中的拼车明细为空：{', '.join(empty)}")
    if problems:
        raise CannotCompare("；".join(problems) + ("" if allow_partial else "（开发自查可加 --allow-partial，正式自查须齐全九档）"))
    return use


def load_line_map(cut_data):
    p = os.path.join(cut_data, "_line_map.csv")
    if not os.path.isfile(p):
        raise CannotCompare(f"{cut_data} 下没有 _line_map.csv（须用 split_data.py --only-before 生成）")
    try:
        m = pd.read_csv(p, dtype={"file": str})
    except Exception as e:
        raise CannotCompare(f"_line_map.csv 无法读取：{e}")
    miss = [c for c in ("file", "line", "orig_line") if c not in m.columns]
    if miss:
        raise CannotCompare(f"_line_map.csv 缺少列 {miss}")
    m = m[["file", "line", "orig_line"]]
    if m.isna().any().any():
        raise CannotCompare("_line_map.csv 存在空值")
    m = m.astype({"line": "int64", "orig_line": "int64"})
    if m.duplicated(["file", "line"]).any():
        raise CannotCompare("_line_map.csv 中 (file, line) 有重复")
    return m


def compute_margin(data_dir=None, dT_max=180):
    """按实际可行候选路径计算截断余量。

    余量需覆盖「决策后车辆仍可能吸收的未来货」的时间窗口：
    最长 3 段路径累计标准耗时 + dT_max。无法计算时至少 300 分钟。
    """
    if not data_dir:
        return 300
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
        from f2common import load_routes
        std, cost = load_routes(data_dir)
    except Exception:
        return 300
    parks = set()
    for o, d in std:
        parks.add(o); parks.add(d)
    best = 0
    for A in parks:
        for B in parks:
            if (A, B) not in std:
                continue
            for D in parks:
                if (B, D) not in std:
                    continue
                best = max(best, std[A, B] + std[B, D])
                for C in parks:
                    if (B, C) in std and (C, D) in std:
                        best = max(best, std[A, B] + std[B, C] + std[C, D])
    return max(300, int(best) + int(dT_max))


def write_report(rows, out_path):
    if not out_path:
        return
    pd.DataFrame(rows).to_csv(out_path, index=False)


def run(a):
    for label, d in (("--full", a.full), ("--cut-run", a.cut_run), ("--cut-data", a.cut_data)):
        if not os.path.isdir(d):
            raise CannotCompare(f"{label} 指定的目录不存在或不是目录：{d}")
    if a.margin is None:
        a.margin = compute_margin(a.cut_data)
        print(f"截断余量按可行路径自动计算：{a.margin} 分钟")
    try:
        limit = pd.Timestamp(a.cut) - pd.Timedelta(minutes=a.margin)
    except Exception as e:
        raise CannotCompare(f"--cut 无法解析：{a.cut}（{e}）")
    if pd.isna(limit):
        raise CannotCompare(f"--cut 无法解析：{a.cut}")
    line_map = load_line_map(a.cut_data)
    files = resolve_files(a.full, a.cut_run, a.allow_partial)
    if a.allow_partial:
        print(f"【--allow-partial】只比较两边都有的 {len(files)} 档，不能作为正式自查结论")

    n_full = n_cut = n_diff = n_files = 0
    report_rows = []
    for n in files:
        x, _ = trips(os.path.join(a.full, n), limit)
        y, unmapped = trips(os.path.join(a.cut_run, n), limit, line_map)
        only_x, only_y = x - y, y - x
        diff = sum(only_x.values()) + sum(only_y.values())
        nx, ny = sum(x.values()), sum(y.values())
        n_full += nx; n_cut += ny; n_diff += diff; n_files += 1
        report_rows.append(dict(cut=a.cut, margin=a.margin, compare_before=str(limit),
                                file=n, full_trips=nx, cut_trips=ny,
                                diff_trips=diff, consistent=(diff == 0)))
        print(f"{n}: {'一致' if diff == 0 else '不一致'}（{limit} 之前：完整运行 {nx} 车次、截断运行 {ny} 车次、差异 {diff} 车次"
              f"，其中仅完整运行有 {sum(only_x.values())}、仅截断运行有 {sum(only_y.values())}）")
        if unmapped:
            print(f"  注意：截断运行有 {unmapped} 行明细无法映射回原行号（不在 _line_map.csv 中）")
        for tag, dd in (("仅完整运行有", only_x), ("仅截断运行有", only_y)):
            for (route, dep, items), k in list(dd.items())[:3]:
                print(f"  {tag}: 线路 {route}，发车 {dep}，{len(items)} 行明细共 {sum(b for _, _, b in items)} 箱，×{k}")
    print(f"比较文件数 {n_files}；比较车次数：完整运行 {n_full}、截断运行 {n_cut}；差异车次数 {n_diff}")
    write_report(report_rows, getattr(a, "report", None))
    if n_files == 0 or n_full + n_cut == 0:
        raise CannotCompare(f"没有实际比较到任何车次（{limit} 之前两边都没有车次，请检查 --cut/--margin 与目录）")
    if n_diff:
        print("结论： 截断前的决策发生变化，疑似使用了未来数据")
        return 1
    print("结论： 未发现使用未来数据（仅表示在所比较的截断点和时间范围内未发现决策变化）")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", required=True); ap.add_argument("--cut-run", required=True)
    ap.add_argument("--cut", required=True)
    ap.add_argument("--margin", type=int, default=None,
                    help="不填则按 cut-data 的最长可行路径+180 自动计算，至少 300")
    ap.add_argument("--cut-data", required=True, help="截断后的测试数据目录（含 _line_map.csv）")
    ap.add_argument("--report", default=None, help="逐档比对结果输出 CSV")
    ap.add_argument("--allow-partial", action="store_true", help="开发自查用：只比较两边都有的档位；正式自查须齐全九档")
    a = ap.parse_args()
    try:
        code = run(a)
    except CannotCompare as e:
        print(f"无法完成比对：{e}")
        code = 2
    sys.exit(code)


if __name__ == "__main__":
    main()
