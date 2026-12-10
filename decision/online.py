"""在线决策引擎：接到一个需求 -> 直发 / 等待 / 拼车。

和离线 alloc 共用 decision.rules 的时效公式、dispatch.merge 的候选线路表。
预测只用来判断"值不值得等"，真正装车的永远是当前已进暂存的真实货。
"""
import json
import os
import re
import sys

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from f2common import BASE, load_capacity, load_routes  # noqa: E402
from dispatch.merge import build_shortcut  # noqa: E402
from decision.rules import depart_window  # noqa: E402

try:
    from forecaster import Forecaster  # C 的预测程序（放在项目根目录）
except Exception:                       # 没有预测程序时，退回读 CSV
    Forecaster = None

CLS_ALIAS = {"补货": "repl", "repl": "repl", "拣货RBC": "rbc", "rbc": "rbc",
             "拣货非RBC": "non", "non": "non"}


def parse_min(s):
    """支持 'YYYY-MM-DD HH:MM' / 'HH:MM' / 整数分钟。"""
    if isinstance(s, (int, float)):
        return int(s)
    s = str(s).strip()
    if re.fullmatch(r"\d+", s):
        return int(s)
    if re.fullmatch(r"\d{1,2}:\d{2}", s):
        hh, mm = s.split(":")
        return int(hh) * 60 + int(mm)
    t = pd.to_datetime(s)
    return int((t - BASE).total_seconds() // 60)


def fmt_min(m):
    if m is None:
        return "—"
    return (BASE + pd.to_timedelta(int(m), unit="min")).strftime("%Y-%m-%d %H:%M")


class Engine:
    def __init__(self, data_dir=None, forecast_csv=None, state_path=None,
                 dT=180, horizon=60, fill_threshold=0.85, history_dir=None):
        data_dir = data_dir or os.path.join(ROOT, "data")
        self.std, self.cost = load_routes(data_dir)
        self.cap = load_capacity(data_dir)
        self.shortcuts = build_shortcut(self.std, self.cost)
        self.dT = int(dT)
        self.horizon = int(horizon)
        self.fill_threshold = float(fill_threshold)
        self.forecast_csv = forecast_csv or os.path.join(ROOT, "work", "v2", "forecast.csv")
        self.state_path = state_path or os.path.join(ROOT, "work", "online_state.json")
        self.forecaster = None
        if Forecaster is not None:
            try:
                self.forecaster = Forecaster(test_dir=data_dir, history_dir=history_dir)
            except Exception as e:
                print("预测模块加载失败，改用 CSV：", e)
        self.forecast = self._load_forecast()
        self.state = self._load_state()
        if self.forecaster:
            os.makedirs(os.path.join(ROOT, "work"), exist_ok=True)

    def flush_forecast(self, out_dir=None):
        """把实际用于决策的预测写入 forecast.csv（官方字段）。"""
        if self.forecaster:
            self.forecaster.flush_forecast(out_dir or os.path.join(ROOT, "work"))

    # ---------- 预测（CSV 来自 C）----------
    def _load_forecast(self):
        out = {}
        if not os.path.exists(self.forecast_csv):
            return out
        try:
            F = pd.read_csv(self.forecast_csv)
        except Exception:
            return out
        need = {"route", "goods_class", "forecast_time", "window_start", "pred_boxes"}
        if not need.issubset(set(F.columns)):
            return out
        for _, r in F.iterrows():
            m = re.match(r"\s*(\d+)\s*[>\-~到]\s*(\d+)", str(r["route"]))
            if not m:
                continue
            key = (int(m.group(1)), int(m.group(2)), str(r["goods_class"]).strip())
            out.setdefault(key, []).append((
                parse_min(r["forecast_time"]),
                parse_min(r["window_start"]),
                parse_min(r["window_end"] if "window_end" in r and
                          pd.notna(r["window_end"]) else parse_min(r["window_start"]) + self.horizon),
                float(r["pred_boxes"]),
            ))
        return out

    def forecast_boxes(self, o, d, cls, now):
        # 优先用 C 的预测程序：预测 (now, now+h] 新增入暂存箱数
        if self.forecaster:
            try:
                # C 的 v3 签名：(o,d,cls,forecast_time,delta_t,window_end=None)
                return int(self.forecaster.predict_boxes(
                    o, d, cls, fmt_min(now), self.dT,
                    window_end=fmt_min(now + self.horizon)))
            except Exception:
                return 0
        rows = self.forecast.get((o, d, cls), [])
        return sum(b for as_of, ws, we, b in rows
                   if as_of <= now and ws >= now and ws < now + self.horizon)

    def fill_probability(self, o, d, cls, now, need):
        """调用 C 的装满概率接口；无预测程序时返回 None。"""
        if not self.forecaster or need <= 0:
            return None
        try:
            prob, _ = self.forecaster.predict_fill_probability(
                o, d, cls, fmt_min(now), self.dT, need,
                window_end=fmt_min(now + self.horizon))
            return float(prob)
        except Exception:
            return None

    # ---------- 状态 ----------
    def _load_state(self):
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, encoding="utf-8") as f:
                    s = json.load(f)
                if "pool" in s and "tasks" in s:
                    return s
            except Exception:
                pass
        return {"pool": [], "tasks": [], "seq": 1}

    def save(self):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)

    def reset(self):
        self.state = {"pool": [], "tasks": [], "seq": 1}
        self.save()
        if self.forecaster:
            self.forecaster._logs = []

    def _new_id(self, prefix):
        i = self.state["seq"]
        self.state["seq"] = i + 1
        return f"{prefix}{i:04d}"

    # ---------- 内部工具 ----------
    @staticmethod
    def _span(demands):
        ms = [x["time"] for x in demands]
        return min(ms), max(ms)

    def _group_key(self, x):
        return (x["park"], x["dest"], x["cls"])

    def _dispatch(self, o, d, cls, groups, kind, depart, via=None, extra_note=""):
        """生成一条已锁定任务，按【实际接走箱数】扣减暂存池。

        ON-01 整改：
        - 不按需求 ID 整条删除；部分装走的需求保留余量。
        - 任务落库前复核实装箱数 <= 首发容量，超载直接拒绝（不写任务、不扣池）。
        - 返回 task 附 loads（含 id/boxes）与 remain_by_id（各源需求仍待发量），
          供调用方列出全部相关任务与余量。
        """
        loads = [(x["id"], int(x["boxes"])) for g in groups for x in g]
        loads = [(i, b) for i, b in loads if b > 0]
        total = sum(b for _, b in loads)
        c = self.cap(o, cls)
        if not loads or total <= 0:
            return None
        if total > c:
            raise ValueError(f"拒绝超载任务：实装 {total} > 首发容量 {c}")

        route = [o] + ([via] if via else []) + [d]
        departs = [depart]
        if via:
            departs.append(depart + self.std[(o, via)])
        task = {
            "id": self._new_id("T"),
            "kind": kind,
            "origin": o, "dest": d, "cls": cls,
            "route": "→".join(str(x) for x in route),
            "depart_times": " | ".join(f"{p}@{fmt_min(t)}" for p, t in zip(route[:-1], departs)),
            "depart_min": depart,
            "boxes": total,
            "loads": [{"id": i, "boxes": b} for i, b in loads],
            "note": extra_note,
        }
        # 按实际接走箱数扣减：部分装走留余量，装完才移除
        taken = {}
        for i, b in loads:
            taken[i] = taken.get(i, 0) + b
        new_pool = []
        for x in self.state["pool"]:
            b_taken = taken.get(x["id"], 0)
            if b_taken <= 0:
                new_pool.append(x)
            elif b_taken < x["boxes"]:
                y = dict(x)
                y["boxes"] = x["boxes"] - b_taken
                new_pool.append(y)
            # 否则整条装完，丢弃
        self.state["pool"] = new_pool
        task["remain_by_id"] = {i: sum(x["boxes"] for x in new_pool if x["id"] == i)
                                for i in taken}
        self.state["tasks"].append(task)
        return task

    @staticmethod
    def _slice_by_cap(items, cap):
        """按需求顺序取至多 cap 箱（可拆单条需求），返回 (切片, 是否取满)。"""
        out, left = [], cap
        for x in items:
            if left <= 0:
                break
            take = min(int(x["boxes"]), left)
            if take > 0:
                out.append(dict(x, boxes=take))
                left -= take
        return out, left == 0

    def _reevaluate(self, now):
        """把暂存池里能发的组合发掉：先满载直发（按 cap 拆车），再试拼车。"""
        pool = self.state["pool"]
        groups = {}
        for x in pool:
            groups.setdefault(self._group_key(x), []).append(x)

        consumed = set()   # 已被某次发车用掉的组，避免同一批货被派两次
        # 满载直发：反复按 cap 切片，721 箱 → 720 + 1（余量留池）
        for key in list(groups.keys()):
            o, d, cls = key
            c = self.cap(o, cls)
            while True:
                cur = [x for x in self.state["pool"] if self._group_key(x) == key]
                boxes = sum(x["boxes"] for x in cur)
                if boxes < c or not cur:
                    break
                slice_, _ = self._slice_by_cap(cur, c)
                self._dispatch(o, d, cls, [slice_], "直发", now,
                               extra_note="已凑满容量，按首发容量拆车直发")

        # 更新分组（余量可能变化）
        pool = self.state["pool"]
        groups = {}
        for x in pool:
            groups.setdefault(self._group_key(x), []).append(x)

        for key, temp in list(groups.items()):
            if key in consumed or not temp:
                continue
            o, d, cls = key
            c = self.cap(o, cls)
            boxes = sum(x["boxes"] for x in temp)
            if boxes >= c:
                continue  # 已由上面的拆车逻辑处理

            # 找最省的合法拼车：同目的、同类、不同出发园区
            best = None
            for B, gain, extra in self.shortcuts.get((o, d), []):
                other = groups.get((B, d, cls))
                if not other or (B, d, cls) in consumed:
                    continue
                if boxes + sum(x["boxes"] for x in other) > c:
                    continue
                mna, mxa = self._span(temp)
                mnb, mxb = self._span(other)
                win = depart_window(mna, mxa, mnb, mxb,
                                    self.std[(o, B)], self.dT, extra)
                if win is None:
                    continue
                if best is None or gain > best[0]:
                    best = (gain, B, win[0], other, extra)

            if best:
                gain, B, depart, other, extra = best
                self._dispatch(o, d, cls, [temp, other], "拼车", depart, via=B,
                               extra_note=f"并入 {B} 园区货物，预计省 {gain:,.0f} 元；"
                                          f"绕行多花 {extra} 分钟，时效校验通过")
                consumed.add(key)
                consumed.add((B, d, cls))

    # ---------- 对外主入口 ----------
    def reevaluate(self, now_s):
        """时间推进或情况变化时，把池子重新算一遍（已发任务不动）。"""
        now = parse_min(now_s)
        before = len(self.state["tasks"])
        self._reevaluate(now)
        self.save()
        return {"new_tasks": self.state["tasks"][before:],
                "pool": self.state["pool"]}

    def decide(self, now_s, park, cls_s, dest, boxes):
        now = parse_min(now_s)
        cls = CLS_ALIAS.get(str(cls_s).strip(), str(cls_s).strip())
        o, d = int(park), int(dest)
        if isinstance(boxes, bool):
            return {"error": "箱数必须为正整数"}
        try:
            bf = float(boxes)
        except (TypeError, ValueError):
            return {"error": "箱数必须为正整数"}
        if not pd.notna(bf) or bf <= 0 or not bf.is_integer():
            return {"error": "箱数必须为正整数"}
        boxes = int(bf)

        if cls not in ("repl", "rbc", "non"):
            return {"error": "货类只能是 repl / rbc / non（或中文补货/RBC/非RBC）"}
        if (o, d) not in self.cost:
            return {"error": f"没有 {o}→{d} 的线路，请检查目的地"}
        if boxes <= 0:
            return {"error": "箱数必须为正整数"}

        demand = {"id": self._new_id("D"), "time": now, "park": o,
                  "dest": d, "cls": cls, "boxes": boxes}
        self.state["pool"].append(demand)
        self._reevaluate(now)

        # 已被发走 -> 直发或拼车（ON-01：列出本次需求相关的全部任务与余量）
        related = [t for t in self.state["tasks"]
                   if any(x["id"] == demand["id"] for x in t["loads"])]
        if related:
            self.save()
            primary = related[0]
            remain = sum(x["boxes"] for x in self.state["pool"]
                         if x["id"] == demand["id"])
            return {
                "decision": primary["kind"],
                "task_id": primary["id"],
                "task_ids": [t["id"] for t in related],
                "related_tasks": [{"task_id": t["id"], "boxes": t["boxes"],
                                   "route": t["route"]} for t in related],
                "route": primary["route"], "depart_times": primary["depart_times"],
                "boxes": sum(t["boxes"] for t in related),
                "remain_boxes": remain,
                "reason": primary["note"],
                "action": ("已按首发容量拆分为多车；余量仍暂存。"
                           if len(related) > 1 or remain > 0 else
                           "把任务号给司机；路线与发车时刻已锁定，不再改动。"),
            }

        # 还在池里 -> 用预测判断等待还是立刻直发
        same = [x for x in self.state["pool"]
                if self._group_key(x) == (o, d, cls)]
        cur = sum(x["boxes"] for x in same)
        c = self.cap(o, cls)
        pred = self.forecast_boxes(o, d, cls, now)
        expected_fill = (cur + pred) / c
        deadline = min(x["time"] for x in same) + self.dT + self.std[(o, d)]
        can_wait = now + self.horizon <= deadline

        if expected_fill >= self.fill_threshold and can_wait:
            # 只在真的可能等待时才查装满概率，避免记录没用于决策的预测
            prob = self.fill_probability(o, d, cls, now, max(c - cur, 1))
            self.save()
            self.flush_forecast()
            prob_txt = "" if prob is None else f"装满概率 {prob:.0%}；"
            return {
                "decision": "等待", "task_id": "—",
                "route": f"{o}→{d}", "depart_times": f"暂定 {fmt_min(now + self.horizon)} 前重算",
                "boxes": cur,
                "reason": (f"当前 {cur} 箱，容量 {c}；预测未来 {self.horizon} 分钟同线路还有 "
                           f"{pred:,.0f} 箱，预计装载率 {expected_fill:.0%}。{prob_txt}"
                           f"建议等待，新货到达后会自动重算。"),
                "action": "保持货物在暂存区；下一箱货录入或到时后系统自动重新决策。",
            }

        task = self._dispatch(o, d, cls, [same], "直发", now,
                              extra_note=(f"当前 {cur} 箱，容量 {c}；预测未来 "
                                          f"{self.horizon} 分钟仅 {pred:,.0f} 箱，"
                                          f"预计装载率 {expected_fill:.0%}，不值得等。"))
        self.save()
        self.flush_forecast()
        return {
            "decision": "直发", "task_id": task["id"],
            "route": task["route"], "depart_times": task["depart_times"],
            "boxes": task["boxes"], "reason": task["note"],
            "action": "立即叫车，按上方路线直发。",
        }
