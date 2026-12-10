"""把调度结果写成官方要求的 CSV 格式。

只需要记住两件事：
1. 每趟车的每一行，都要写清楚"哪个文件、第几行、装了几箱"；
2. 同一趟车的所有行，trip_id / route / depart_times 必须完全一样。
"""
import os

import pandas as pd

# 官方要求的 8 个列，顺序不能变
COLS = ["delta_t", "scheme", "trip_id", "route", "depart_times", "file", "line", "boxes"]


def write_alloc(alloc_rows, dT, scheme, out_dir):
    """写出一份 alloc_{scheme}_dt{三位}.csv。

    alloc_rows 里每一项是：
        (trip_id, route, depart_times, file, line, boxes)
    """
    rows = [(dT, scheme, *one) for one in alloc_rows]
    df = pd.DataFrame(rows, columns=COLS)
    path = os.path.join(out_dir, f"alloc_{scheme}_dt{dT:03d}.csv")
    df.to_csv(path, index=False)
    return path
