"""生成 p0_regression.py 所需的最小夹具数据（work/p0_cases/*）。

清理 work/ 后重新生成；幂等，可重复运行。
用法：python tools/_gen_p0_cases.py
"""
import os
import shutil
import sys

import pandas as pd

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
BASE = pd.Timestamp("2026-01-01 00:00")

COLS = ["staging_time", "goods_tp", "goods_sub_tp", "rbc_mode",
        "origin_park_id", "dest_park_id", "box_qty"]


def write_case(name, rows, routes):
    p = os.path.join(ROOT, "work", "p0_cases", name)
    shutil.rmtree(p, ignore_errors=True)
    os.makedirs(os.path.join(p, "transfer_detail"))
    df = pd.DataFrame(rows, columns=COLS)
    df["staging_time"] = [BASE + pd.Timedelta(minutes=int(m)) for m in df["staging_time"]]
    df.to_csv(os.path.join(p, "transfer_detail", "t1.csv"), index=False)
    R = pd.DataFrame(routes, columns=["origin_park_id", "dest_park_id",
                                      "std_minutes", "trip_cost"])
    R.to_excel(os.path.join(p, "route.xlsx"), index=False)
    F = pd.DataFrame([[1, 3, 0, 720]],
                     columns=["goods_tp", "goods_sub_tp", "rbc_mode", "full_box_qty"])
    F.to_excel(os.path.join(p, "full_load.xlsx"), index=False)
    print(f"  {name}: {len(df)} rows")


def main():
    base_routes = [(1, 9, 20, 100), (2, 9, 20, 100), (1, 2, 10, 50)]
    # T19_full: A@0 + B@0，到 19 分时可拼
    write_case("T19_full", [
        (0, 1, 3, 0, 1, 9, 200), (0, 1, 3, 0, 2, 9, 200),
    ], base_routes)
    # T19_prefix: 同上但只到 19 分（截断未来）
    write_case("T19_prefix", [
        (0, 1, 3, 0, 1, 9, 200), (0, 1, 3, 0, 2, 9, 200),
    ], base_routes)
    # T26_no_future / T26_with_future: A@0=300, B@0=300，后者多一行未来 50 分大货
    rows26 = [(0, 1, 3, 0, 1, 9, 300), (0, 1, 3, 0, 2, 9, 300)]
    write_case("T26_no_future", rows26, base_routes)
    write_case("T26_with_future", rows26 + [(50, 1, 3, 0, 1, 9, 700)], base_routes)
    # positive: 小额可拼
    write_case("positive", [
        (0, 1, 3, 0, 1, 9, 200), (0, 1, 3, 0, 2, 9, 150),
    ], base_routes)
    # cap_q10: 400+400=800 > 720 不可合车
    write_case("cap_q10", [
        (0, 1, 3, 0, 1, 9, 400), (0, 1, 3, 0, 2, 9, 400),
    ], base_routes)
    print("done ->", os.path.join(ROOT, "work", "p0_cases"))


if __name__ == "__main__":
    main()
