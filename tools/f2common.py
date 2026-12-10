"""F2 公共函数：读数据、货物类型、满载、时间换算。只依赖 pandas（读 xlsx 需 openpyxl）。"""
import glob
import os

import pandas as pd

BASE = pd.Timestamp("2026-01-01 00:00")
CLASSES = ("repl", "rbc", "non")  # 补货 / 拣货 RBC / 拣货非 RBC


def to_min(s):
    """'YYYY-MM-DD HH:MM[:SS]' -> 自 2026-01-01 起的分钟数（向下取整）"""
    t = pd.to_datetime(s)
    return ((t - BASE).dt.total_seconds() // 60).astype("int64")


def to_str(m):
    return (BASE + pd.to_timedelta(pd.Series(m, dtype="int64"), unit="min")).dt.strftime("%Y-%m-%d %H:%M")


def goods_class(goods_tp, rbc_mode):
    return pd.Series(["repl" if g == 1 else ("rbc" if r == 1 else "non") for g, r in zip(goods_tp, rbc_mode)],
                     index=getattr(goods_tp, "index", None))


# transfer_detail 只需这些列；goods_sub_tp 全链路未用，不读。
_TRANSFER_USECOLS = [
    "staging_time", "goods_tp", "rbc_mode", "box_qty",
    "origin_park_id", "dest_park_id",
]
_TRANSFER_DTYPE = {
    "goods_tp": "int8",
    "rbc_mode": "int8",
    "box_qty": "int32",
    "origin_park_id": "int32",
    "dest_park_id": "int32",
}


def load_transfer(data_dir):
    """读 transfer_detail/*.csv；line 为文件中的行号（表头为第 1 行，数据从第 2 行开始）。

    降载：usecols+dtype；逐文件把 staging_time 转成 m 后立刻丢掉字符串列，
    避免 149 万行时间字符串与转换中间量同时驻留。
    """
    parts = []
    for f in sorted(glob.glob(os.path.join(data_dir, "transfer_detail", "*.csv"))):
        d = pd.read_csv(f, usecols=_TRANSFER_USECOLS, dtype=_TRANSFER_DTYPE)
        d["file"] = os.path.basename(f)
        d["line"] = range(2, len(d) + 2)
        d["m"] = to_min(d["staging_time"])
        d["cls"] = goods_class(d["goods_tp"], d["rbc_mode"]).values
        d = d.drop(columns=["staging_time", "goods_tp", "rbc_mode"])
        parts.append(d)
    if not parts:
        raise FileNotFoundError(f"{data_dir}/transfer_detail 下没有 csv")
    T = pd.concat(parts, ignore_index=True)
    del parts
    T["m"] = T["m"].astype("int64")
    T["line"] = T["line"].astype("int32")
    return T


def load_routes(data_dir):
    R = pd.read_excel(os.path.join(data_dir, "route.xlsx"))
    std = {(int(o), int(d)): int(v) for o, d, v in zip(R.origin_park_id, R.dest_park_id, R.std_minutes)}
    cost = {(int(o), int(d)): float(v) for o, d, v in zip(R.origin_park_id, R.dest_park_id, R.trip_cost)}
    return std, cost


def load_capacity(data_dir):
    """返回 cap(origin_park, cls)。出发园区为 67 时三类均为 600（见 full_load.xlsx 表头说明）。"""
    raw = pd.read_excel(os.path.join(data_dir, "full_load.xlsx"), header=None)
    hdr = next(i for i in range(len(raw)) if "full_box_qty" in [str(x).strip() for x in raw.iloc[i].tolist()])
    F = raw.iloc[hdr + 1:].copy()
    F.columns = [str(x).strip() for x in raw.iloc[hdr].tolist()]
    F = F.dropna(subset=["goods_tp", "full_box_qty"])
    by = {}
    for g, r, q in zip(F.goods_tp.astype(int), F.rbc_mode.astype(int), F.full_box_qty.astype(int)):
        by["repl" if g == 1 else ("rbc" if r == 1 else "non")] = q

    def cap(origin, cls):
        return 600 if int(origin) == 67 else by[cls]
    return cap


_UPSTREAM_USECOLS = [
    "complete_time", "goods_tp", "rbc_mode", "origin_park_id", "box_qty",
]


def load_upstream(data_dir):
    parts = []
    for f in sorted(glob.glob(os.path.join(data_dir, "upstream_detail", "*.csv"))):
        d = pd.read_csv(f, usecols=_UPSTREAM_USECOLS, dtype=_TRANSFER_DTYPE)
        d["m"] = to_min(d["complete_time"])
        d["cls"] = goods_class(d["goods_tp"], d["rbc_mode"]).values
        parts.append(d.drop(columns=["complete_time", "goods_tp", "rbc_mode"]))
    U = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    if len(U):
        U["m"] = U["m"].astype("int64")
    return U


ALLOC_COLS = ["delta_t", "scheme", "trip_id", "route", "depart_times", "file", "line", "boxes"]


def alloc_name(scheme, dt):
    return f"alloc_{scheme}_dt{dt:03d}.csv"
