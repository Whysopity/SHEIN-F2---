"""内存峰值探测：按 run_mine 加载阶段分段测进程私有内存。只读，不改数据。"""
import ctypes
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))


class _PMC(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def mem_mb():
    fn = ctypes.windll.psapi.GetProcessMemoryInfo
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PMC), ctypes.c_uint32]
    fn.restype = ctypes.c_int
    c = _PMC()
    c.cb = ctypes.sizeof(c)
    ok = fn(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(c), c.cb)
    if not ok:
        return 0.0, 0.0, 0.0
    return c.WorkingSetSize / 1e6, c.PagefileUsage / 1e6, c.PeakPagefileUsage / 1e6


def snap(label):
    import tracemalloc
    cur, peak = tracemalloc.get_traced_memory()
    ws, pf, ppeak = mem_mb()
    print(f"[{label}] py_alloc={cur/1e6:.0f}MB py_peak={peak/1e6:.0f}MB "
          f"ws={ws:.0f}MB private={pf:.0f}MB peak_private={ppeak:.0f}MB", flush=True)
    tracemalloc.reset_peak()


def main():
    data_dir = sys.argv[1] if len(sys.argv) > 1 else "data"
    import tracemalloc
    tracemalloc.start()
    snap("start")
    t0 = time.time()
    from f2common import load_transfer
    T = load_transfer(data_dir)
    snap(f"after load_transfer ({len(T):,} rows, {time.time()-t0:.1f}s)")
    import pandas as pd
    T = T.sort_values(["m", "file", "line"], kind="mergesort")
    groups = {
        k: list(zip(g.m, g.box_qty, g.file, g.line))
        for k, g in T.groupby(["origin_park_id", "dest_park_id", "cls"])
    }
    snap(f"after groups ({sum(len(v) for v in groups.values()):,} tuples)")
    del T
    import gc
    gc.collect()
    snap("after del T")
    t0 = time.time()
    from forecaster import Forecaster
    fc = Forecaster(data_dir)
    snap(f"after Forecaster init ({time.time()-t0:.1f}s)")
    # 阶段 5：在线调度 cargo/pool 分配（不带预测，测结构内存）
    from dispatch.online_schedule import online_schedule
    from f2common import load_routes, load_capacity
    std, cost = load_routes(data_dir)
    cap = load_capacity(data_dir)
    t0 = time.time()
    trips, *_ = online_schedule(groups, cap, std, cost, 20)
    snap(f"after online_schedule dT=20 ({len(trips):,} trips, {time.time()-t0:.1f}s)")


if __name__ == "__main__":
    main()
