"""F2「拼一车，省一程？」—— 预测模块（决策组单文件交付说明 v2）。

=====================================================================
一、这个文件是什么 / 交付边界
=====================================================================
本文件是预测组交付给决策组的唯一文件（依赖资料包原有的 tools/f2common.py，
保持原样即可）。预测组本地的验证脚本、接入示例、验证样例 forecast.csv 均不交付。
决策组把本文件放在 run.py 同目录，按第四节接入即可，不需要理解预测公式。

最终方法：seasonal_wd3 —— 近 3 天同一时段加权（D-1 / D-2 / D-3 = 0.5 / 0.3 / 0.2）。
预测对象：线路 (origin_park_id -> dest_park_id) × 货物类别 cls 在预测时段
          [window_start, window_end) 内进入暂存的箱数（整数）。

=====================================================================
二、本文件读哪些数据（决策组不用传）
=====================================================================
初始化自动读 --test（及可选 --history）目录下 transfer_detail/*.csv，
用到 6 列：staging_time、origin_park_id、dest_park_id、goods_tp、rbc_mode、
box_qty，类别由 f2common 自动合成。不读 upstream_detail / route.xlsx。
若数据目录下存在 full_load.xlsx，会自动读取满载箱数用于计算装满缺口；
读不到也不影响九档箱数预测，只是 fill_prob 需要决策组显式传 capacity。
目录结构保持资料包原样（transfer_detail/ 子目录齐全）。

建议初始化数据覆盖网页可能输入的时点之前至少 3 天。不足 3 天时只用实际存在的
同期参考窗并重新归一化；一个完整同期窗也没有时，用刚过去的同长度窗口或已观察
部分的平均速率兜底，并返回 history_windows / estimator / hint 标注低置信度。
若网页时点不晚于数据起点，预测器标注 no_history_before_t 并返回 0 与处理提示，
不会拿 t 之后的明细倒推（时间合规）。拿到新月份明细后用 append_detail 注入即可。

=====================================================================
三、三个关键能力（本次交付重点）
=====================================================================
【1】任意月份时点
  时间按自 2026-01-01 起的分钟号存储，但不再用作数组下标；内部改为按
  「线路×类别」存稀疏的分钟->箱数累计序列，内存只跟明细条数有关。
  因此 forecast_time 可以是 2026-08-15、2027-03-20 等任意年月，不受 8 月限制。
  不再有「forecast_time 超出数据范围就报错」的检查。
  时点晚于已知明细时，预测自动锚定到最新可用历史的同钟点日（只用 t 之前的
  数据，绝不读取未来），并在返回的 meta.stale_days 里标注参考数据滞后天数。
  数据里只有日周期、没有月度/周季节，因此跨月且未注入新明细时，同一钟点的
  结果会保持为最新已知日周期的水平；注入该月明细后立即随新数据变化。
  时点早于已知明细起点时无法合规预测，返回 0 并在 meta.hint 给出处理提示。

【2】滚动自适应
  (a) 参考窗口随 t 后移：每个时点都取 t 之前最近 3 个同钟点日的同一时段，
      权重固定 0.5/0.3/0.2 但样本不断滚动，所以同钟点不同日期预测不同；
  (b) 数据可增量注入：拿到新的明细后调用 f.refresh() 或
      f.append_detail(data_dir=...) / f.append_detail(df=...)，
      不必重建预测器，后续预测立即以最新数据为准；
  (c) 网页「按当前时间重新计算」只需换一个 forecast_time 重新调用即可。

【3】网页五字段 -> 180 分钟内九档预测
  predict_request() 直接接收网页的五个字段，一次返回九档窗口结果；
  对历史里从未出现的新组合，按「同出发同类别 -> 同目的同类别 -> 同类别 ->
  全局」分层回退给出先验，并在 meta 里标注 fallback，不再一律返回 0。

=====================================================================
四、决策组接入流程（可直接复制）
=====================================================================
  from forecaster import Forecaster, ALL_DELTAS     # 1 顶部导入

  f = Forecaster(test_dir=args.test, history_dir=args.history)   # 2 初始化一次

  # 3 网页「获取决策」/「按当前时间重新计算」按钮的后端：
  #    网页五个字段原样传入，无需决策方计算任何时刻或窗口
  res = f.predict_request(
      current_time   = form["current_time"],       # "2026-08-15 10:00"，任意年月
      origin_park_id = form["origin_park_id"],     # 58
      goods_class    = form["goods_class"],        # "补货 repl" 或 "repl"
      current_qty    = form["qty"],                # 300，本批/当前货物数量
      dest_park_id   = form["dest_park_id"],       # 23
      # capacity=720,       # 可选；不传则尝试从 full_load.xlsx 读
  )
  for w in res["windows"]:                         # 9 行，ΔT=20..180
      dt, pred = w["delta_t"], w["pred_boxes"]     # 交给排车逻辑
      prob = w["fill_prob"]                        # 可能为 None
  print(res["meta"])                              # 回退层级/参考日/滞后天数

  # 4 拿到新增明细时（可选，滚动更新）：
  f.refresh()                                     # 重扫已注册目录，只加载变化的文件
  # 或 f.append_detail(data_dir=".../new_batch")
  # 或 f.append_detail(df=new_rows_df)

  # 5 一次决策任务跑完后写 forecast.csv（必须在所有预测调用之后）
  f.flush_forecast(args.out)

  说明：九档预测时段由预测器选定 window_start=t、window_end=t+ΔT，
  即 [t,t+20) ... [t,t+180)，正是赛题 forecast.csv 的「预测时段」口径，
  评委按同一时段算实际箱数核对 wmape。ΔT=0 为不等待直发，无需预测。

=====================================================================
五、低层接口（需要逐档自己控制时用，行为与上一版一致）
=====================================================================
  pred = f.predict_boxes(o, d, cls, t_str, dt)
      -> [t, t+dt) 内进暂存箱数（整数）
  prob, pred = f.predict_fill_probability(o, d, cls, t_str, dt, need)
      -> (装满概率, 同一个点预测箱数)；need = 满载箱数 - 当前已装
  pred_B = f.predict_boxes(B, d, cls, t_str, dt, window_end=arrive_B_str)
      -> 途经园区到车时刻 s 与 t+dt 不同时，用可选 window_end 覆盖终点
  参数：o/d 整数园区号；cls 只能 "repl"/"rbc"/"non"（也可用 normalize_class
  把网页下拉文本转换）；t_str "YYYY-MM-DD HH:MM"；dt 20/40/.../180。
  每次调用自动记入日志，最终由 flush_forecast 写出。

=====================================================================
六、字段与时间合规 / 输出
=====================================================================
货类统一口径：cls = "repl" / "rbc" / "non"，用 normalize_class() 转换网页的
"补货 repl" 等文本，勿用数字或纯中文直接传低层接口。
网页的「当前货物数量」是本批货量/当前已装，不等于装满缺口 need；
need = max(0, 满载箱数 - 当前已装)，由 capacity 与 current_qty 得到（可显式传
capacity）；need=0 表示已达到满载，fill_prob 返回 1。

时间合法性：所有预测只访问 t 及之前的明细（参考窗口严格早于 t），
不使用 t 之后的真实数据；8.28 12:00 截断实验中截断前 49,572 条预测差异为 0。
时点早于数据起点时无法在不使用未来数据的前提下预测，返回 0 并在 meta 标注。

forecast.csv 字段与 tools/README.md 一致：
  delta_t, forecast_time, route, goods_class, window_start, window_end, pred_boxes
另加 4 个说明列（评审允许附加列）：method、pred_type、need_boxes、fill_prob。
仅调用箱数接口时 fill_prob 为空属正常；调用概率接口后自动写入。
该文件必须由决策实际调用后由 flush_forecast() 生成，不要手写或复制样例。

【累计窗口边界口径】
  所有实际窗口与历史参考窗口统一严格采用 [a, b)：包含起点分钟、不包含终点
  分钟；forecast.csv 写出的 window_start / window_end 与真实取数口径一致。
  原 (a, b] 兼容开关已废止，所有回测数字以本次重跑结果为准。

【另一段同格式数据的验收要求】
  只固定方法、权重和时间坐标，不固定 8 月线路、货量或数据目录。输入目录保持
  transfer_detail/*.csv 与 full_load.xlsx 的同格式结构即可；园区和组合由数据
  动态生成。新数据段开头历史不足时会显式降级，不得把缺失历史当成真实 0。
  决策方仍须用本批数据复跑精度、截断一致性和成本对照，8 月精度不外推为保证值。
"""
import glob
import os
import sys
import time

import numpy as np
import pandas as pd

# 优先使用与本文件同目录或上级目录的 tools/，保证提交包可独立复跑；
# 本机开发资料包路径仅作最后兜底，不是代码中绑定的业务数据。
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_TOOLS = r"D:\桌面\F2_拼一车省一程_资料包\tools"
for _tools in (os.path.join(HERE, "tools"),
               os.path.join(os.path.dirname(HERE), "tools"),
               DEFAULT_TOOLS):
    if os.path.isdir(_tools):
        if _tools not in sys.path:
            sys.path.insert(0, _tools)
        break
from f2common import (  # noqa: E402
    _TRANSFER_DTYPE,
    _TRANSFER_USECOLS,
    goods_class,
    load_capacity,
    to_min,
)

CLASSES = ("repl", "rbc", "non")
METHOD = "seasonal_wd3"
METHOD_UPSTREAM = "seasonal_wd3_upstream"
WEIGHTS = {1: 0.5, 2: 0.3, 3: 0.2}
UP_LAG_MIN = 20
UP_BLEND = 0.5
# 所有实际窗口与历史参考窗口统一采用赛题的左闭右开 [a, b) 口径。
# 不保留 (a, b] 兼容开关，避免 forecast.csv 字段与预测取值口径不一致。
STRICT_HALF_OPEN = True
ALL_DELTAS = (20, 40, 60, 80, 100, 120, 140, 160, 180)
FORECAST_COLS = ["delta_t", "forecast_time", "route", "goods_class",
                 "window_start", "window_end", "pred_boxes", "method",
                 "pred_type", "prediction_status", "current_staged",
                 "need_boxes", "fill_prob", "layers"]
BASE = pd.Timestamp("2026-01-01 00:00")
TRANSFER_REQUIRED = ("staging_time", "goods_tp", "rbc_mode", "box_qty",
                     "origin_park_id", "dest_park_id")
_UPSTREAM_USECOLS = ("complete_time", "goods_tp", "rbc_mode",
                     "origin_park_id", "box_qty")


class ArrivalForecast:
    """B 端到车预测结构化结果（P0-2）。

    当数字用（int/float/比较都透明），另带 status 供调度器分级处理：
      valid          正常参与调度
      low_confidence 依据不足，保守参与（可配置折减未来部分）
      unknown        无可靠依据，不得当确定性货量
    """
    __slots__ = ("total", "status", "reason", "layers")

    def __init__(self, total, status="valid", reason="", layers=None):
        self.total = total
        self.status = status
        self.reason = reason
        self.layers = layers or {}

    def __int__(self):
        return int(self.total)

    def __float__(self):
        return float(self.total)

    def __repr__(self):
        return f"ArrivalForecast(total={self.total}, status={self.status})"

    def __lt__(self, o):
        return float(self.total) < float(o)

    def __le__(self, o):
        return float(self.total) <= float(o)

    def __gt__(self, o):
        return float(self.total) > float(o)

    def __ge__(self, o):
        return float(self.total) >= float(o)

    def __eq__(self, o):
        if isinstance(o, ArrivalForecast):
            return self.total == o.total
        try:
            return float(self.total) == float(o)
        except (TypeError, ValueError):
            return NotImplemented

    def __hash__(self):
        return hash(self.total)


def _check_transfer_schema(df, source):
    missing = [c for c in TRANSFER_REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"{source} 缺少进暂存明细字段: {missing}")


def _as_int(x, name, minimum=0):
    """拒绝静默截断小数、布尔值和非数值，保证网页输入含义明确。"""
    if x is None or isinstance(x, (bool, np.bool_)):
        raise ValueError(f"{name} 必须是整数")
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是整数") from None
    if not np.isfinite(v) or not v.is_integer() or v < minimum:
        raise ValueError(f"{name} 必须是大于等于 {minimum} 的整数")
    return int(v)


def normalize_class(x):
    """把网页下拉文本 / 数字 / 中文统一成 repl / rbc / non。"""
    if x is None:
        raise ValueError("goods_class 不能为空")
    if isinstance(x, (int, float, np.integer, np.floating)) and float(x).is_integer():
        return {1: "repl", 2: "rbc", 3: "non"}.get(int(x), None) or _bad_class(x)
    s = str(x).strip().lower().replace(" ", "").replace("_", "")
    if "repl" in s or "补货" in s or s == "1":
        return "repl"
    if "non" in s or "非rbc" in s or "非补" in s or "拣货非" in s or s == "3":
        return "non"
    if "rbc" in s or s == "2":
        return "rbc"
    return _bad_class(x)


def _bad_class(x):
    raise ValueError(f"无法识别 goods_class={x!r}，应为 repl / rbc / non")


class Forecaster:
    """按线路+类别滚动预测未来进暂存箱数；每次调用自动记入 forecast.csv 日志。"""

    def __init__(self, test_dir, history_dir=None, capacity=None):
        self._dirs = []
        self._file_sig = {}
        self._df_seen = set()
        self._fid_map = {}       # file path -> 小整数 id（压 seen 键）
        self._seen_rows = set()  # 紧凑 int 键：(fid<<32)|line
        # 紧凑行存：key -> np.ndarray[N,2] (minute, box_qty)，不再用 Python tuple 列表
        self._rows = {}
        self._idx = {}           # key -> (sorted minutes, prefix sums)
        self._toc_idx = {}       # (o, cls) -> (sorted minutes, prefix sums)
        self._up_rows = {}       # (o, cls) -> np.ndarray[N,2]
        self._up_idx = {}        # (o, cls) -> (sorted minutes, prefix sums)
        self._up_seen = set()
        self._df_seq = 0
        self._logs = []
        self._forecast_stream_path = None
        self._forecast_stream_fh = None
        self.data_start = None   # 已知明细的最早分钟号
        self.data_end = None     # 已知明细的最晚分钟号
        self.capacity = capacity
        if self.capacity is None and test_dir:
            try:
                self.capacity = load_capacity(test_dir)
            except Exception:
                self.capacity = None
        if history_dir:
            self._dirs.append(history_dir)
        if test_dir:
            self._dirs.append(test_dir)
        # 兼容属性：供预测组本地的验证脚本使用（不再是稠密矩阵）
        self.test_min = None
        self.test_max = None
        self._test_dir = os.path.abspath(test_dir) if test_dir else None
        # 单次扫描入账；此前 init 先 _scan_dir 再 refresh，等于同一份数据读两遍、
        # 峰值上两份 149 万行 DataFrame 叠在一起（Forecaster 峰值 4.5GB 的主因）
        self.refresh()
        self.keys = sorted(self._idx)
        self.pos = {k: i for i, k in enumerate(self.keys)}
        self.max_min = (self.data_end or 0) + 1

    def _row_id(self, file, line):
        """(file, line) -> 紧凑 int，供 _seen_rows 去重。"""
        fid = self._fid_map.get(file)
        if fid is None:
            fid = len(self._fid_map)
            self._fid_map[file] = fid
        return (fid << 32) | (int(line) & 0xFFFFFFFF)

    @staticmethod
    def _pack_rows(ms, qs):
        """[m...], [q...] -> float64 (N,2) 数组。"""
        n = len(ms)
        if n == 0:
            return None
        arr = np.empty((n, 2), dtype=np.float64)
        arr[:, 0] = ms
        arr[:, 1] = qs
        return arr

    @staticmethod
    def _concat_rows(prev, block):
        if block is None:
            return prev
        if prev is None or len(prev) == 0:
            return block
        return np.concatenate((prev, block))

    @staticmethod
    def _prefix_from_rows(arr):
        """(N,2) 行块 -> (sorted minutes, prefix sums)。"""
        if arr is None or len(arr) == 0:
            return None
        if not isinstance(arr, np.ndarray):
            arr = np.asarray(arr, dtype=np.float64)
        arr = arr[np.argsort(arr[:, 0], kind="stable")]
        mins, inv = np.unique(arr[:, 0].astype("int64"), return_inverse=True)
        sums = np.zeros(len(mins) + 1, dtype=np.float64)
        np.add.at(sums, inv + 1, arr[:, 1])
        return mins, np.cumsum(sums)

    # ---------- 数据加载与增量更新 ----------
    def _scan_dir(self, data_dir):
        files = sorted(glob.glob(os.path.join(data_dir, "transfer_detail", "*.csv")))
        if not files:
            raise FileNotFoundError(f"{data_dir}/transfer_detail 下没有 csv")
        out = []
        is_test = self._test_dir is not None and os.path.abspath(data_dir) == self._test_dir
        for path in files:
            st = os.stat(path)
            sig = (st.st_size, st.st_mtime_ns)
            if self._file_sig.get(path) == sig:
                continue
            d = pd.read_csv(path, usecols=list(_TRANSFER_USECOLS), dtype=dict(_TRANSFER_DTYPE))
            _check_transfer_schema(d, path)
            d["file"] = os.path.abspath(path)
            d["line"] = range(2, len(d) + 2)
            d["m"] = to_min(d["staging_time"]).astype("int64")
            d["cls"] = goods_class(d["goods_tp"], d["rbc_mode"]).values
            d = d.drop(columns=["staging_time", "goods_tp", "rbc_mode"])
            if is_test and len(d):
                lo, hi = int(d["m"].min()), int(d["m"].max())
                self.test_min = lo if self.test_min is None else min(self.test_min, lo)
                self.test_max = hi if self.test_max is None else max(self.test_max, hi)
            out.append((path, sig, d))
        return out

    def _scan_upstream_dir(self, data_dir):
        """扫描可选 upstream_detail/*.csv；缺失时不报错，自动回退纯 transfer 模式。"""
        files = sorted(glob.glob(os.path.join(data_dir, "upstream_detail", "*.csv")))
        if not files:
            return []
        req = ("complete_time", "goods_tp", "rbc_mode", "origin_park_id", "box_qty")
        up_dtype = {k: v for k, v in _TRANSFER_DTYPE.items() if k != "dest_park_id"}
        out = []
        for path in files:
            st = os.stat(path)
            sig = ("up", st.st_size, st.st_mtime_ns)
            if self._file_sig.get(path) == sig:
                continue
            d = pd.read_csv(path, usecols=list(_UPSTREAM_USECOLS), dtype=up_dtype)
            if not set(req).issubset(d.columns):
                continue
            d["file"] = os.path.abspath(path)
            d["line"] = range(2, len(d) + 2)
            d["m"] = to_min(d["complete_time"]).astype("int64")
            d["cls"] = goods_class(d["goods_tp"], d["rbc_mode"]).values
            d = d.drop(columns=["complete_time", "goods_tp", "rbc_mode"])
            out.append((path, sig, d))
        return out

    def _norm_df(self, df):
        d = df.copy()
        _check_transfer_schema(d, "append_detail(df)")
        if "m" not in d.columns:
            d["m"] = to_min(d["staging_time"]).astype("int64")
        if "cls" not in d.columns:
            d["cls"] = goods_class(d["goods_tp"], d["rbc_mode"]).values
        drop_cols = [c for c in ("staging_time", "goods_tp", "rbc_mode") if c in d.columns]
        if drop_cols:
            d = d.drop(columns=drop_cols)
        self._df_seq += 1
        tag = f"__df{self._df_seq}__"
        if "file" not in d.columns:
            d["file"] = tag
        if "line" not in d.columns:
            d["line"] = range(2, len(d) + 2)
        return d

    def append_detail(self, df=None, data_dir=None):
        """增量注入新明细；返回本次新增的行数。

        三种用法：
          f.append_detail(data_dir=".../new_batch")  读入新目录并注册，之后 refresh 也会扫它
          f.append_detail(df=rows_df)              直接并入 DataFrame
          f.refresh()                             重扫已注册目录，只加载变化的文件
        重复调用同一文件/同一 DataFrame 不会重复计入。
        """
        if data_dir is not None and df is not None:
            raise ValueError("df 与 data_dir 只能给一个")
        if data_dir is not None:
            if data_dir not in self._dirs:
                self._dirs.append(data_dir)
            found = self._scan_dir(data_dir)
            frames = [(None, None, x[2]) for x in found]
            sigs = [(x[0], x[1]) for x in found]
        elif df is not None:
            fp = int(pd.util.hash_pandas_object(df, index=False).sum())
            if fp in self._df_seen:
                return 0
            self._df_seen.add(fp)
            frames = [(None, None, self._norm_df(df))]
            sigs = []
        else:
            frames, sigs = [], []
            up_frames, up_sigs = [], []
            for d in dict.fromkeys(self._dirs):
                found = self._scan_dir(d)
                frames.extend([(None, None, x[2]) for x in found])
                sigs.extend([(x[0], x[1]) for x in found])
                ufound = self._scan_upstream_dir(d)
                up_frames.extend([(None, None, x[2]) for x in ufound])
                up_sigs.extend([(x[0], x[1]) for x in ufound])
        if data_dir is not None:
            ufound = self._scan_upstream_dir(data_dir)
            up_frames = [(None, None, x[2]) for x in ufound]
            up_sigs = [(x[0], x[1]) for x in ufound]
        elif df is not None:
            up_frames, up_sigs = [], []
        added = 0
        touched = set()
        for fi in range(len(frames)):
            d = frames[fi][2]
            frames[fi] = None  # 尽早释放 DataFrame 引用
            if d is None or d.empty:
                continue
            m_all = d["m"].to_numpy(dtype="int64")
            lo, hi = int(m_all.min()), int(m_all.max())
            self.data_start = lo if self.data_start is None else min(self.data_start, lo)
            self.data_end = hi if self.data_end is None else max(self.data_end, hi)
            grouped = d.groupby(["origin_park_id", "dest_park_id", "cls"], sort=False)
            for tup, sub in grouped:
                key = (int(tup[0]), int(tup[1]), str(tup[2]))
                fids = sub["file"].astype(str).tolist()
                lines = sub["line"].to_numpy(dtype="int64")
                ms = sub["m"].to_numpy(dtype="int64")
                qs = sub["box_qty"].to_numpy(dtype="float64")
                new_ms, new_qs = [], []
                for fid, line, m, q in zip(fids, lines, ms, qs):
                    ident = self._row_id(fid, int(line))
                    if ident in self._seen_rows:
                        continue
                    self._seen_rows.add(ident)
                    new_ms.append(m)
                    new_qs.append(q)
                block = self._pack_rows(new_ms, new_qs)
                if block is not None:
                    self._rows[key] = self._concat_rows(self._rows.get(key), block)
                    added += len(block)
                touched.add(key)
            del d
        up_touched = set()
        for fi in range(len(up_frames)):
            ud = up_frames[fi][2]
            up_frames[fi] = None
            if ud is None or ud.empty:
                continue
            for tup, sub in ud.groupby(["origin_park_id", "cls"], sort=False):
                ukey = (int(tup[0]), str(tup[1]))
                fids = sub["file"].astype(str).tolist()
                lines = sub["line"].to_numpy(dtype="int64")
                ms = sub["m"].to_numpy(dtype="int64")
                qs = sub["box_qty"].to_numpy(dtype="float64")
                new_ms, new_qs = [], []
                for fid, line, m, q in zip(fids, lines, ms, qs):
                    ident = self._row_id(fid, int(line))
                    if ident in self._up_seen:
                        continue
                    self._up_seen.add(ident)
                    new_ms.append(m)
                    new_qs.append(q)
                block = self._pack_rows(new_ms, new_qs)
                if block is not None:
                    self._up_rows[ukey] = self._concat_rows(self._up_rows.get(ukey), block)
                up_touched.add(ukey)
            del ud
        for path, sig in sigs:
            self._file_sig[path] = sig
        for path, sig in up_sigs:
            self._file_sig[path] = sig
        if touched:
            self._rebuild(touched)
            self._rebuild_toc({(k[0], k[2]) for k in touched})
        if up_touched:
            self._rebuild_oc(self._up_rows, self._up_idx, up_touched)
        # 新组合注入后同步更新公开索引，保证另一批数据不必重建预测器。
        self.keys = sorted(self._idx)
        self.pos = {k: i for i, k in enumerate(self.keys)}
        self.max_min = (self.data_end or 0) + 1
        return added

    def refresh(self):
        """重扫已注册目录，只加载新增/变化的文件；返回新增行数。"""
        return self.append_detail()

    def _rebuild(self, keys):
        for key in keys:
            arr = self._rows.get(key)
            packed = self._prefix_from_rows(arr)
            if packed is not None:
                self._idx[key] = packed

    def _rebuild_toc(self, okeys):
        """由 _rows 聚合 (o,cls) 前缀和；不再保留第二份明细行。"""
        for okey in okeys:
            chunks = [arr for k, arr in self._rows.items()
                      if (k[0], k[2]) == okey and arr is not None and len(arr)]
            if not chunks:
                continue
            arr = chunks[0] if len(chunks) == 1 else np.concatenate(chunks)
            packed = self._prefix_from_rows(arr)
            if packed is not None:
                self._toc_idx[okey] = packed

    @staticmethod
    def _rebuild_oc(src_rows, dst_idx, okeys):
        for okey in okeys:
            arr = src_rows.get(okey)
            packed = Forecaster._prefix_from_rows(arr)
            if packed is not None:
                dst_idx[okey] = packed

    @staticmethod
    def _sum_oc(idx, okey, a, b):
        v = idx.get(okey)
        if v is None or b <= a:
            return 0.0
        mins, cum = v
        i = int(np.searchsorted(mins, a, side="left"))
        j = int(np.searchsorted(mins, b, side="left"))
        return float(cum[j] - cum[i])

    # ---------- 内部：时间换算与区间求和 ----------
    @staticmethod
    def _time(m):
        return (BASE + pd.to_timedelta(int(m), unit="min")).strftime("%Y-%m-%d %H:%M")

    @staticmethod
    def _to_m(x):
        t = pd.Timestamp(x)
        return int((t - BASE).total_seconds() // 60)

    def _sum(self, key, a, b):
        """该组合在 [a, b) 分钟内的实际箱数（稀疏累计，不依赖日期跨度）。"""
        v = self._idx.get(key)
        if v is None or b <= a:
            return 0.0
        mins, cum = v
        i = int(np.searchsorted(mins, a, side="left"))
        j = int(np.searchsorted(mins, b, side="left"))
        return float(cum[j] - cum[i])

    def _sum_keys(self, keys, a, b):
        """多个组合在同一窗口的箱数；多组合时取每条线路的平均水平作先验。"""
        if not keys:
            return 0.0
        total = sum(self._sum(k, a, b) for k in keys)
        return total / len(keys) if len(keys) > 1 else total

    # ---------- 内部：滚动参考窗口与分层回退 ----------
    def _ref_base(self, ft, h):
        """返回 (effective_t, stale_days)，保证最近参考日窗口已有完整历史。

        ft 晚于数据末尾时只按整天回移，保持同一钟点；回移所用数据仍早于 ft。
        ft 不晚于数据起点时没有可用过去数据，返回 (None, None)。
        """
        if self.data_end is None or ft <= self.data_start:
            return None, None
        latest_needed = ft - 1440 + h
        if latest_needed <= self.data_end:
            return ft, 0
        shift = int(np.ceil((latest_needed - self.data_end) / 1440.0))
        return ft - shift * 1440, shift

    def _has_rows_before(self, key, before):
        """只按 before 之前的实际明细判断组合是否已出现，防止未来组合影响回退。"""
        v = self._idx.get(key)
        if v is None:
            return False
        mins = v[0]
        lo = int(np.searchsorted(mins, self.data_start, side="left"))
        hi = int(np.searchsorted(mins, before, side="left"))
        return hi > lo

    def _fallback_keys(self, key, before):
        """用 before 之前已出现的组合回退；未来才出现的组合不参与选择。"""
        if self._has_rows_before(key, before):
            return [key], "exact"
        all_keys = list(self._idx)
        o, d, c = key
        for level, pred in (
            ("same_origin_class", lambda k: k[0] == o and k[2] == c),
            ("same_dest_class", lambda k: k[1] == d and k[2] == c),
            ("same_class", lambda k: k[2] == c),
        ):
            cand = [k for k in all_keys if pred(k) and self._has_rows_before(k, before)]
            if cand:
                return cand, level
        cand = [k for k in all_keys if self._has_rows_before(k, before)]
        return cand, ("global" if cand else "none")

    def _point_meta(self, key, ft, h, ws=None):
        """滚动同期预测（融合因果上游完成明细）；历史不足时归一化或用近期速率兜底。"""
        ws = ft if ws is None else ws
        offset = ws - ft
        eff, stale = self._ref_base(ft, h + offset)
        if eff is None:
            return 0, dict(fallback="no_history_before_t", stale_days=None,
                           ref_days=[], level="none", borrowed=0,
                           history_windows=0, estimator="none",
                           hint="该决策时点之前没有已发生明细，无法合规预测；请提供更早历史，"
                                "或在运行中通过 append_detail 注入已发生明细")
        # 回退资格只看真实决策时点 ft 之前的记录，绝不因未来才出现的组合而改变。
        up_cut = min(ws, ft + 1)
        keys, level = self._fallback_keys(key, up_cut)
        if not keys:
            return 0, dict(fallback="no_data", stale_days=stale, ref_days=[],
                           level="none", borrowed=0, history_windows=0,
                           estimator="none", hint="决策时点之前没有可借用的历史组合")
        terms, ref_days = [], []
        avail_kw = []
        for k, w in WEIGHTS.items():
            a, b = eff + offset - k * 1440, eff + offset - k * 1440 + h
            # 数据段开头不把不存在的日期当作 0；只用完整且已结束的参考窗。
            if a < self.data_start or b > self.data_end or b > eff:
                continue
            terms.append((w, self._sum_keys(keys, a, b)))
            avail_kw.append((k, w))
            ref_days.append(self._time(a))
        if terms:
            sw = sum(w for w, _ in terms)
            value = sum(w * v for w, v in terms) / sw
            estimator = METHOD
            # 融合上游完成明细：仅用严格不晚于决策时点的已完成箱量与历史 OD 占比
            o, _, cls = key
            okey = (o, cls)
            if level == "exact" and okey in self._up_idx and up_cut > self.data_start:
                L = UP_LAG_MIN
                h1 = min(h, L)
                u_rec = self._sum_oc(self._up_idx, okey, up_cut - L, up_cut)
                t_tot = self._sum_oc(self._toc_idx, okey, up_cut - 3 * 1440, up_cut)
                if t_tot > 0:
                    share = self._sum(key, up_cut - 3 * 1440, up_cut) / t_tot
                    base1 = sum(
                        w * self._sum(key, eff + offset - k * 1440, eff + offset - k * 1440 + h1)
                        for k, w in avail_kw
                    ) / sw
                    u_hist = sum(
                        w * self._sum_oc(self._up_idx, okey, up_cut - L - k * 1440, up_cut - k * 1440)
                        for k, w in avail_kw
                    ) / sw
                    t_hist_oc1 = sum(
                        w * self._sum_oc(self._toc_idx, okey, eff + offset - k * 1440, eff + offset - k * 1440 + h1)
                        for k, w in avail_kw
                    ) / sw
                    conv = (t_hist_oc1 / u_hist) if u_hist > 50 else 1.0
                    conv = min(max(conv, 0.5), 1.5)
                    up_est1 = u_rec * conv * share * (h1 / L)
                    value = UP_BLEND * up_est1 + (1.0 - UP_BLEND) * base1 + (value - base1)
                    estimator = METHOD_UPSTREAM
        else:
            # 不足一个完整日滞后时，以刚过去的同长度窗口外推；数据刚开始时
            # 用已观察部分的平均速率外推，避免直接返回无依据的 0。
            a = max(self.data_start, eff - h)
            observed = eff - a
            value = self._sum_keys(keys, a, eff) * h / observed if observed > 0 else 0.0
            ref_days = [self._time(a), self._time(eff)]
            estimator = "recent_window" if observed == h else "recent_rate_partial"
        hint = None
        if len(terms) < len(WEIGHTS):
            hint = (f"完整近3日同期参考窗仅有 {len(terms)} 个；"
                    "已按可用历史归一化或采用近期速率，结果置信度较低")
        return int(max(0, round(value))), dict(
            fallback="exact" if level == "exact" else level,
            stale_days=stale, ref_days=ref_days, level=level,
            borrowed=len(keys) if level != "exact" else 0,
            history_windows=len(terms), estimator=estimator, hint=hint)

    def _point(self, key, ft, h, ws=None):
        return self._point_meta(key, ft, h, ws=ws)[0]

    # ---------- 内部：日志 ----------
    def _log(self, route, cls, ft, ws, we, pred, dt, ptype, need=None, prob=None,
             method=None, prediction_status=None, current_staged=None, **extra):
        method = method or METHOD
        if prediction_status is None:
            prediction_status = "unknown" if method == "none" else "valid"
        rec = dict(delta_t=dt, forecast_time=self._time(ft), route=route,
                   goods_class=cls, window_start=self._time(ws),
                   window_end=self._time(we),
                   pred_boxes=("" if prediction_status == "unknown" else int(pred)),
                   method=method, pred_type=ptype,
                   prediction_status=prediction_status,
                   current_staged="" if current_staged is None else int(current_staged),
                   need_boxes="" if need is None else int(need),
                   fill_prob="" if prob is None else round(float(prob), 4))
        rec.update(extra)
        if self._forecast_stream_path is not None and len(self._logs) >= 8192:
            self._write_forecast_batch()
        self._logs.append(rec)

    def _resolve_window(self, forecast_time, delta_t, window_end, window_start=None):
        """预测时段由预测器选定为 [t, t+ΔT)；window_start/window_end 仅在自定义场景覆盖。"""
        ft = self._to_m(forecast_time)
        ws = ft if window_start is None else self._to_m(window_start)
        if ws < ft:
            raise ValueError("window_start 不得早于 forecast_time")
        if window_end is not None:
            we = self._to_m(window_end)
        else:
            if delta_t in (None, "all", "", 0, "0"):
                raise ValueError("未给 window_end 时 delta_t 必须是 20/40/.../180")
            we = ws + int(delta_t)
        if we <= ws:
            raise ValueError("预测时段终点必须晚于起点")
        return ft, ws, we

    # ---------- 低层对外接口（与上一版行为一致） ----------
    def predict_boxes(self, origin_park_id, dest_park_id, goods_class,
                      forecast_time, delta_t, window_end=None, window_start=None):
        """预测 [ws, we) 内该线路该类货进暂存的箱数；自动记入日志。"""
        cls = normalize_class(goods_class)
        ft, ws, we = self._resolve_window(forecast_time, delta_t, window_end, window_start)
        key = (_as_int(origin_park_id, "origin_park_id", 1),
               _as_int(dest_park_id, "dest_park_id", 1), cls)
        pred, meta = self._point_meta(key, ft, we - ws, ws=ws)
        self._log(f"{key[0]}>{key[1]}", cls, ft, ws, we, pred, delta_t, "boxes",
                  method=meta.get("estimator", METHOD))
        return pred

    def _od_share(self, B, D, cls, ft, lookback=3 * 1440):
        """历史 B 出港中流向 D 的占比（同类别），仅用 ft 之前数据。"""
        a = max(self.data_start or 0, ft - lookback)
        tot, hit = 0.0, 0.0
        for k in self._idx:
            if k[0] == B and k[2] == cls:
                v = self._sum(k, a, ft)
                tot += v
                if k[1] == D:
                    hit += v
        return (hit / tot) if tot > 0 else 0.0

    def predict_available_at_arrival(self, transit_park_id, dest_park_id,
                                     goods_class, arrival_time, forecast_time,
                                     current_staged=0):
        """预测车辆 arrival_time 到达中转点 B 时，B 处 (B→D, cls) 可装车总箱数。

        三层分解（不重复计算，任务书要求）：
          1) current_staged：已暂存可装车（调度方提供的真实可见池）
          2) in_transit：已完成上游作业、尚未暂存（complete+LAG ∈ [ft, T_a)）
          3) future_new：尚未完成，按 seasonal×OD份额×转化率 预测
        口径声明：返回「到车时累计可供货量」= 三层之和，不是扣除了
        期间其他车辆消耗后的剩余库存（库存竞争由调度器在到达事件处理）。
        forecast_time 不得晚于 arrival_time。
        返回 ArrivalForecast（可当数字用；.status ∈ valid/low_confidence/unknown）。
        """
        cls = normalize_class(goods_class)
        B = _as_int(transit_park_id, "transit_park_id", 1)
        D = _as_int(dest_park_id, "dest_park_id", 1)
        ft = self._to_m(forecast_time)
        ta = self._to_m(arrival_time)
        if ta < ft:
            raise ValueError("arrival_time 不得早于 forecast_time")
        share = self._od_share(B, D, cls, ft)
        # 转化率 conv = 历史同 (B,cls) 暂存箱量 / 上游完成箱量。
        # 业务含义：上游完成 1 箱，平均有多少箱最终进入月台暂存。
        # 样本不足（u_tot<=50）时保守取 1.0 并显式标记不可靠，不编造比例。
        okey = (B, cls)
        t_tot = self._sum_oc(self._toc_idx, okey, max(self.data_start or 0, ft - 3 * 1440), ft)
        u_tot = self._sum_oc(self._up_idx, okey, max(self.data_start or 0, ft - 3 * 1440), ft)
        conv_reliable = u_tot > 50
        conv = (t_tot / u_tot) if conv_reliable else 1.0
        conv = min(max(conv, 0.5), 1.5)

        # 层2：已完成上游、在 [ft, ta) 内转化进暂存（确定量 × 转化率 × OD 份额）
        lag = UP_LAG_MIN
        lo2 = max(self.data_start or 0, ft - lag)
        hi2 = min(ft, ta - lag)
        up_in_transit = self._sum_oc(self._up_idx, okey, lo2, hi2) if hi2 > lo2 else 0.0
        in_transit = up_in_transit * conv * share

        # 层3：未来未完成部分。seasonal 对 [ft, ta) 的总新增预测已包含层2
        # 即将进暂存的量，必须扣掉层2，避免重复计算。
        seasonal_total, s_meta = (self._point_meta((B, D, cls), ft, ta - ft)
                                  if ta > ft else (0, {"estimator": "none"}))
        future_new = max(0.0, seasonal_total - in_transit)

        # ---- P0-2 预测状态分级 ----
        reason_parts = []
        if s_meta.get("estimator") == "none" and up_in_transit <= 0:
            status = "unknown"
            reason_parts.append(s_meta.get("hint") or "无历史依据且无在途上游")
        else:
            weak = False
            if not conv_reliable:
                weak = True
                reason_parts.append(f"上游转化率样本不足(u={int(u_tot)})，conv 保守取 1.0")
            if s_meta.get("level") not in (None, "exact"):
                weak = True
                reason_parts.append(f"线路历史不足，回退到 {s_meta.get('level')}")
            hw = s_meta.get("history_windows", 0)
            if hw and hw < len(WEIGHTS):
                weak = True
                reason_parts.append(f"完整参考窗仅 {hw}/{len(WEIGHTS)}")
            est = s_meta.get("estimator", "")
            if est in ("recent_window", "recent_rate_partial"):
                weak = True
                reason_parts.append(f"估计器 {est} 为近期外推")
            if s_meta.get("hint"):
                reason_parts.append(str(s_meta["hint"]))
            status = "low_confidence" if weak else "valid"

        layers = dict(current_staged=int(current_staged),
                      in_transit=int(round(in_transit)),
                      future_new=int(round(future_new)),
                      seasonal_total=int(round(seasonal_total)),
                      od_share=round(share, 4), conv=round(conv, 4),
                      conv_reliable=bool(conv_reliable),
                      conv_sample=int(u_tot),
                      status=status)
        total = int(max(0, round(current_staged + in_transit + future_new)))
        self._log(f"{B}>{D}", cls, ft, ft, ta, total, ta - ft,
                  "available_at_arrival", method="layered_upstream_od",
                  prediction_status=status,
                  current_staged=int(current_staged),
                  layers=layers)
        return ArrivalForecast(total, status=status,
                               reason="; ".join(reason_parts), layers=layers)

    def predict_fill_probability(self, origin_park_id, dest_park_id, goods_class,
                                 forecast_time, delta_t, need_boxes, window_end=None,
                                 log=True, window_start=None):
        """过去 14 天同一时段实际箱数 ≥ need 的经验比例（拉普拉斯平滑）。"""
        cls = normalize_class(goods_class)
        ft, ws, we = self._resolve_window(forecast_time, delta_t, window_end, window_start)
        need_boxes = _as_int(need_boxes, "need_boxes", minimum=1)
        key = (_as_int(origin_park_id, "origin_park_id", 1),
               _as_int(dest_park_id, "dest_park_id", 1), cls)
        offset = ws - ft
        h = we - ws
        eff, _ = self._ref_base(ft, h=h + offset)
        hist = []
        if eff is not None:
            up_cut = min(ws, ft + 1)
            keys, _ = self._fallback_keys(key, up_cut)
            for k in range(1, 15):
                a, b = eff + offset - k * 1440, eff + offset - k * 1440 + h
                if a < self.data_start or b > self.data_end or b > eff:
                    continue
                hist.append(self._sum_keys(keys, a, b))
        # 无样本时返回 0.5 并保留样本数元数据；不得把缺失历史当成实际 0 箱。
        prob = (sum(v >= need_boxes for v in hist) + 1) / (len(hist) + 2)
        pred, meta = self._point_meta(key, ft, h, ws=ws)
        if log:
            self._log(f"{key[0]}>{key[1]}", cls, ft, ws, we, pred, delta_t,
                      "fill_prob", need=need_boxes, prob=prob,
                      method=meta.get("estimator", METHOD))
        return float(prob), int(pred)

    # ---------- 高层对外接口：网页五字段 -> 九档 ----------
    def predict_nine_windows(self, origin_park_id, dest_park_id, goods_class,
                             forecast_time, need_boxes=None, deltas=ALL_DELTAS,
                             log=True):
        """一次给出 180 分钟内九档窗口的预测（网页「获取决策」后端用）。

        返回 9 行 dict 的列表，每行含 delta_t / window_start / window_end /
        pred_boxes / fill_prob / fallback / stale_days / ref_days。
        need_boxes 为 None 时不算概率，fill_prob 为 None。
        默认每次调用都写入 forecast.csv 日志（每档一行）。
        """
        cls = normalize_class(goods_class)
        ft = self._to_m(forecast_time)
        key = (_as_int(origin_park_id, "origin_park_id", 1),
               _as_int(dest_park_id, "dest_park_id", 1), cls)
        if need_boxes is not None:
            need_boxes = _as_int(need_boxes, "need_boxes", minimum=0)
        out = []
        for dt in deltas:
            dt = _as_int(dt, "delta_t", 1)
            if dt not in ALL_DELTAS:
                raise ValueError(f"delta_t 必须是 {ALL_DELTAS} 之一")
            we = ft + dt
            pred, meta = self._point_meta(key, ft, dt)
            prob = None
            if need_boxes is not None and need_boxes > 0:
                prob, _ = self.predict_fill_probability(
                    key[0], key[1], cls, forecast_time, dt,
                    need_boxes, log=log)
            elif need_boxes == 0:
                # 当前货量已达到满载，不需要再等到货；概率定义即为 1。
                prob = 1.0
                if log:
                    self._log(f"{key[0]}>{key[1]}", cls, ft, ft, we, pred, dt,
                              "fill_prob", need=0, prob=1.0)
            elif log:
                self._log(f"{key[0]}>{key[1]}", cls, ft, ft, we, pred, dt, "boxes")
            out.append(dict(delta_t=int(dt), forecast_time=self._time(ft),
                            route=f"{key[0]}>{key[1]}", goods_class=cls,
                            window_start=self._time(ft), window_end=self._time(we),
                            pred_boxes=int(pred),
                            fill_prob=None if prob is None else round(float(prob), 4),
                            need_boxes="" if need_boxes is None else int(need_boxes),
                            method=METHOD, **meta))
        return out

    def predict_request(self, current_time, origin_park_id, goods_class,
                        current_qty, dest_park_id, capacity=None,
                        need_boxes=None, deltas=ALL_DELTAS, log=True):
        """网页五字段直接对接：返回 180 分钟内九档窗口数据。

        current_time   网页「当前时间」，任意年月 "YYYY-MM-DD HH:MM"
        origin_park_id 网页「出发园区」
        goods_class   网页「货类」下拉文本，如 "补货 repl"
        current_qty    网页「货物数量（箱）」，本批/当前货量
        dest_park_id   网页「发往目的园区」
        capacity       可选，满载箱数；不给则尝试用 full_load.xlsx 的值
        need_boxes     可选，直接给装满缺口；给了就优先用它
        """
        cls = normalize_class(goods_class)
        o = _as_int(origin_park_id, "origin_park_id", 1)
        d = _as_int(dest_park_id, "dest_park_id", 1)
        qty = _as_int(current_qty, "current_qty", minimum=0)
        cap = capacity if capacity is not None else self.capacity
        need = None if need_boxes is None else _as_int(need_boxes, "need_boxes", 0)
        cap_shown = None
        if cap is not None:
            try:
                cap_shown = cap(o, cls) if callable(cap) else _as_int(cap, "capacity", 1)
                cap_shown = _as_int(cap_shown, "capacity", 1)
            except (KeyError, TypeError, ValueError):
                # 容量表异常时仍给出箱数预测，但不伪造装满概率。
                cap_shown = None
            if cap_shown is not None and need is None:
                need = max(0, cap_shown - qty)
        windows = self.predict_nine_windows(o, d, cls, current_time,
                                            need_boxes=need, deltas=deltas, log=log)
        meta = dict(windows[0]) if windows else {}
        return dict(
            request=dict(current_time=current_time, origin_park_id=o,
                         dest_park_id=d, goods_class=cls,
                         current_qty=qty, capacity=cap_shown,
                         need_boxes=need),
            meta=dict(fallback=meta.get("fallback"), level=meta.get("level"),
                      stale_days=meta.get("stale_days"),
                      ref_days=meta.get("ref_days"),
                      borrowed=meta.get("borrowed"),
                      history_windows=meta.get("history_windows"),
                      estimator=meta.get("estimator"),
                      hint=meta.get("hint"),
                      data_range=[self._time(self.data_start), self._time(self.data_end)]
                      if self.data_start is not None else [],
                      windows=len(windows)),
            windows=windows)

    def start_forecast_stream(self, out_dir):
        os.makedirs(out_dir, exist_ok=True)
        self._forecast_stream_path = os.path.join(out_dir, "forecast.csv")
        self._close_forecast_stream()
        # 常开句柄：反复 open/append/close 2GB 级 CSV 易被杀软/同步盘锁住（Errno 13）
        try:
            fh = open(self._forecast_stream_path, "w", encoding="utf-8", newline="")
        except PermissionError as e:
            raise PermissionError(
                f"无法写预测日志 {self._forecast_stream_path}：文件被占用"
                f"（Excel/另一实例/杀软/网盘）。关掉占用进程后换新 --out 目录重跑。"
            ) from e
        self._forecast_stream_fh = fh
        fh.write(",".join(FORECAST_COLS) + "\n")
        fh.flush()

    def _close_forecast_stream(self):
        fh = self._forecast_stream_fh
        if fh is not None and not fh.closed:
            try:
                fh.close()
            except Exception:
                pass
        self._forecast_stream_fh = None

    def _write_forecast_batch(self):
        if not self._logs:
            return
        text = pd.DataFrame(self._logs, columns=FORECAST_COLS).to_csv(
            header=False, index=False)
        fh = self._forecast_stream_fh
        if fh is None:
            # 退化：无常开句柄（老调用路径）按追加模式写
            pd.DataFrame(self._logs, columns=FORECAST_COLS).to_csv(
                self._forecast_stream_path, mode="a", header=False, index=False)
            self._logs.clear()
            return
        last = None
        for attempt in range(5):
            try:
                fh.write(text)
                fh.flush()
                self._logs.clear()
                return
            except PermissionError as e:
                last = e
                time.sleep(0.5 * (attempt + 1))
        raise PermissionError(
            f"写预测日志失败（已重试）：{self._forecast_stream_path} 被其他进程占用"
        ) from last

    def flush_forecast(self, out_dir, filename="forecast.csv"):
        """把决策期间所有实际调用过的预测写入 --out/forecast.csv。"""
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, filename)
        if self._forecast_stream_path is not None:
            if os.path.abspath(path) != os.path.abspath(self._forecast_stream_path):
                raise ValueError("Forecast output path differs from stream path")
            self._write_forecast_batch()
            self._close_forecast_stream()
            return path
        df = pd.DataFrame(self._logs, columns=FORECAST_COLS)
        path = os.path.join(out_dir, filename)
        df.to_csv(path, index=False)
        return path
