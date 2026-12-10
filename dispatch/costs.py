"""等待费 + 月台占用。

等待费（默认）：免费 60 分钟，之后每 30 分钟 20 元，不足 30 分钟按 30 分钟计。
车辆到达时刻 = 该车最早一箱货进暂存时刻；不能用 ΔT 代替实际等待。

月台（默认）：每园区出港 4、入港 4；首站/途经装货 30 分钟占出港，目的卸货 30 分钟占入港。
"""
import math
from collections import defaultdict


def wait_fee(wait_min, params):
    """wait_min: 实际等待分钟（≥0）。返回费用（元）。"""
    free = params.get("wait_free_min", 60)
    unit = params.get("wait_charge_min", 30)
    fee = params.get("wait_fee_yuan", 20.0)
    if wait_min <= free:
        return 0.0
    extra = wait_min - free
    n = math.ceil(extra / unit) if unit > 0 else 0
    return n * fee


def trip_wait_fee(depart_min, staging_times, params):
    """一趟车的等待费。staging_times: 该车货物进暂存分钟列表。"""
    if not staging_times:
        return 0.0
    wait = depart_min - min(staging_times)
    return wait_fee(wait, params)


class DockScheduler:
    """月台占用检查。冲突 = 同园区同工位类型、时间重叠、占用数 > 容量。"""

    def __init__(self, params):
        self.cap_out = int(params.get("dock_out", 4))
        self.cap_in = int(params.get("dock_in", 4))
        self.svc_o = int(params.get("service_origin_min", 30))
        self.svc_t = int(params.get("service_transit_min", 30))
        self.svc_d = int(params.get("service_dest_min", 30))
        # (park, 'out'|'in') -> [(start, end, tag)]
        self.slots = defaultdict(list)
        self.log = []

    def _overlaps(self, a0, a1, b0, b1):
        return a0 < b1 and b0 < a1

    def try_add(self, park, role, start, tag, duration=None):
        """尝试占用。role: 'origin'|'transit'|'dest'。成功返回 True。"""
        if role in ("origin", "transit", "out"):
            kind, dur = "out", duration or (self.svc_o if role == "origin" else self.svc_t)
        else:
            kind, dur = "in", duration or self.svc_d
        end = start + dur
        cap = self.cap_out if kind == "out" else self.cap_in
        lst = self.slots[(int(park), kind)]
        # R2-13 修复：按时间线扫描 [start, end) 内的真实最大并发数；
        # 因按发车时间近似单调追加，先快速过滤再扫描，避免全表 O(N^2) 退化。
        overlaps = [(s, e) for s, e, _ in lst if s < end and start < e]
        if len(overlaps) >= cap:
            events = defaultdict(int)
            events[start] += 1
            events[end] -= 1
            for s, e in overlaps:
                events[max(start, s)] += 1
                events[min(end, e)] -= 1
            cur = 0
            for t in sorted(events):
                cur += events[t]
                if cur > cap:
                    return False
        lst.append((start, end, tag))
        self.log.append(dict(park=int(park), role=kind, start=start, end=end, tag=tag))
        return True

    def remove(self, tag):
        """按 tag 撤销占用（冲突回代时用）。"""
        for key in list(self.slots.keys()):
            self.slots[key] = [x for x in self.slots[key] if x[2] != tag]
        self.log = [x for x in self.log if x["tag"] != tag]

    def peak_usage(self):
        """返回 {(park,kind): 峰值占用数}，用于 extended 报告。"""
        events = defaultdict(lambda: defaultdict(int))
        for (park, kind), lst in self.slots.items():
            for s, e, _ in lst:
                events[(park, kind)][s] += 1
                events[(park, kind)][e] -= 1
        out = {}
        for key, ev in events.items():
            cur = peak = 0
            for t in sorted(ev):
                cur += ev[t]
                peak = max(peak, cur)
            out[key] = peak
        return out


def priority_penalty(load_boxes, direct_arrive, merged_arrive, priority):
    """优先级延迟惩罚 = Σ penalty_per_min × 相对直发增加的延误。

    load_boxes: [(file, line, boxes), ...]
    direct_arrive / merged_arrive: 该箱到目的站分钟
    仍以「进暂存+ΔT+直达标准耗时」为硬截止（在匹配合法性里查），此函数只算软惩罚。
    """
    if not priority:
        return 0.0
    pen = 0.0
    for f, line, _b in load_boxes:
        info = priority.get((str(f), int(line)))
        if not info:
            continue
        rate = float(info.get("penalty_per_min") or 0)
        if rate <= 0:
            continue
        delay = max(0, merged_arrive - direct_arrive)
        # target_arrival 可设更早内部截止
        tgt = info.get("target_arrival")
        if tgt is not None:
            try:
                tgt_m = int(tgt)
                delay = max(delay, max(0, merged_arrive - tgt_m))
            except Exception:
                pass
        pen += rate * delay
    return pen
