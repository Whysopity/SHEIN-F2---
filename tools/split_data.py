"""把一个数据目录按时间切成「历史 + 测试」两段，用于本地模拟正式测试，或做截断重跑。

用法：
  # 8.1—8.24 作历史、8.25—8.31 作测试
  python tools/split_data.py --src data --cut "2026-08-25 00:00" --history work/hist --test work/test
  # 截断：只保留测试段 cut 之前的货（用于 compare_truncated.py）
  python tools/split_data.py --src work/test --cut "2026-08-28 12:00" --test work/test_cut --only-before

测试目录里的 transfer_detail 按原文件名、原行序保留，行号会重新从 2 开始编号（与正式测试数据一致）。
截断模式（--only-before）会另存 _line_map.csv，记录新行号与原行号的对应关系。
route.xlsx、full_load.xlsx 原样复制到两个目录。
"""
import argparse
import glob
import os
import shutil

import pandas as pd


def _split(src, sub, tcol, cut, out_hist, out_test, only_before, maps=None):
    for f in sorted(glob.glob(os.path.join(src, sub, "*.csv"))):
        d = pd.read_csv(f); t = pd.to_datetime(d[tcol])
        name = os.path.basename(f)
        if only_before:
            kept = d[t < cut]
            parts = [(out_test, kept)]
            if maps is not None and sub == "transfer_detail":
                maps.append(pd.DataFrame({"file": name, "line": range(2, len(kept) + 2), "orig_line": kept.index + 2}))
        else:
            parts = [(out_hist, d[t < cut]), (out_test, d[t >= cut])]
        for out, x in parts:
            if out is None:
                continue
            os.makedirs(os.path.join(out, sub), exist_ok=True)
            x.to_csv(os.path.join(out, sub, name), index=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True); ap.add_argument("--cut", required=True)
    ap.add_argument("--history"); ap.add_argument("--test", required=True)
    ap.add_argument("--only-before", action="store_true", help="只输出 cut 之前的部分到 --test")
    a = ap.parse_args(); cut = pd.Timestamp(a.cut)
    hist = None if a.only_before else a.history
    maps = [] if a.only_before else None
    _split(a.src, "transfer_detail", "staging_time", cut, hist, a.test, a.only_before, maps)
    if maps:
        # 截断后行号会变，记录「新行号 → 原行号」，供 compare_truncated.py 对齐
        pd.concat(maps).to_csv(os.path.join(a.test, "_line_map.csv"), index=False)
    _split(a.src, "upstream_detail", "complete_time", cut, hist, a.test, a.only_before)
    for out in [x for x in (hist, a.test) if x]:
        for p in ("route.xlsx", "full_load.xlsx"):
            shutil.copy(os.path.join(a.src, p), os.path.join(out, p))
    print("done")


if __name__ == "__main__":
    main()
