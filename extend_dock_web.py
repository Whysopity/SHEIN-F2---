"""独立扩展：月台吞吐量真约束 + 网页式输入 → 预测决策。

边界（硬约束）：
- 不修改官方链任何文件（run.py / dispatch / decision / forecaster）。
- 官方成本口径不变：total_cost = Σ trip_cost，本模块结论不得混入官方报表。
- 本模块输出仅作扩展分析 / 演示；页面与 JSON 均带「演示数据」标注。

能力：
1. DockGate   —— 月台占用真约束：冲突不静默，可顺延找空档；尝试/拒绝全记账。
2. Decider    —— 五字段输入（时间/出发园/货类/箱数/目的园）→ 预测 + 等待/直发/拼车
                 + 月台校验；decision_log.jsonl 落盘。
3. serve      —— 本地演示网页（带免责声明 + 月台结果 + 预测告警可见化）。

用法（有需要再跑）：
  python extend_dock_web.py selftest
  python extend_dock_web.py decide --now "2026-08-15 10:00" --park 58 --dest 23 \\
      --cls repl --boxes 300
  python extend_dock_web.py serve --port 8766
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import traceback
from collections import defaultdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

# ---- 只 import，不改写官方模块 ----
from f2common import BASE, load_capacity, load_routes  # noqa: E402
from dispatch.costs import DockScheduler  # noqa: E402
from dispatch.merge import build_shortcut  # noqa: E402
from decision.rules import depart_window  # noqa: E402
from decision.online import fmt_min, parse_min  # noqa: E402

try:
    from forecaster import Forecaster
except Exception:
    Forecaster = None

try:
    from dispatch.params_loader import DEFAULT_PARAMS, load_all
except Exception:
    DEFAULT_PARAMS = {
        "dock_out": 4, "dock_in": 4,
        "service_origin_min": 30, "service_transit_min": 30, "service_dest_min": 30,
    }
    load_all = None

CLS_ALIAS = {
    "补货": "repl", "repl": "repl", "补货 repl": "repl",
    "拣货RBC": "rbc", "rbc": "rbc", "拣货 RBC": "rbc",
    "拣货非RBC": "non", "non": "non", "拣货非 RBC": "non",
    "拣货非RBC": "non",
}

DISCLAIMER = "演示数据，不构成官方测算；月台/等待为扩展假设，不进官方运输成本。"
WORK_DIR = os.path.join(ROOT, "work")
STATE_PATH = os.path.join(WORK_DIR, "extend_online_state.json")
LOG_PATH = os.path.join(WORK_DIR, "extend_decision_log.jsonl")


# ---------------------------------------------------------------------------
# 月台真约束门控（包装官方 DockScheduler，不改它）
# ---------------------------------------------------------------------------
class DockGate:
    """月台吞吐量真约束。

    与官方 online_schedule 的差别：
    - try_add 失败必须可见（attempts 记 ok=False），禁止静默；
    - 可探测空档 find_slot，供「顺延发车」而非盲目放行；
    - peak_report() 分「已登记 / 已尝试」两套峰值，避免低报。
    """

    def __init__(self, params: dict | None = None):
        p = dict(DEFAULT_PARAMS)
        if params:
            p.update({k: v for k, v in params.items() if v is not None})
        self.params = p
        self.sched = DockScheduler(p)
        self.attempts = []  # 含成功与拒绝

    def _dur(self, role, duration=None):
        if duration is not None:
            return int(duration)
        if role in ("origin", "out"):
            return int(self.params.get("service_origin_min", 30))
        if role in ("transit",):
            return int(self.params.get("service_transit_min", 30))
        return int(self.params.get("service_dest_min", 30))

    def can_add(self, park, role, start, duration=None) -> bool:
        """探测能否占用（成功会立刻撤销，不污染账本）。"""
        tag = f"probe-{park}-{role}-{start}-{len(self.attempts)}"
        ok = self.sched.try_add(park, role, start, tag, duration)
        if ok:
            self.sched.remove(tag)
        return ok

    def reserve(self, park, role, start, tag, duration=None) -> bool:
        ok = self.sched.try_add(park, role, start, tag, duration)
        self.attempts.append(dict(
            park=int(park), role=role, start=int(start),
            end=int(start) + self._dur(role, duration),
            tag=tag, ok=bool(ok),
        ))
        return ok

    def find_slot(self, park, role, earliest, duration=None,
                  max_delay=180, step=5):
        """从 earliest 起找最早可占用时刻；找不到返回 None。"""
        dur = self._dur(role, duration)
        t = int(earliest)
        limit = t + int(max_delay)
        while t <= limit:
            if self.can_add(park, role, t, dur):
                return t
            t += max(1, int(step))
        return None

    def reserve_pair(self, o, d, depart, tag, std_od, max_delay=180):
        """为一趟直达车预约「出港装货 + 入港卸货」。

        任一端失败则尝试顺延整趟发车；全失败返回 (False, reason, info)。
        成功返回 (True, '', info)。
        """
        svc_o = self._dur("origin")
        svc_d = self._dur("dest")
        dep = int(depart)
        for shift in range(0, int(max_delay) + 1, 5):
            t0 = dep + shift
            t1 = t0 + int(std_od)
            if self.can_add(o, "origin", t0 - svc_o) and self.can_add(d, "dest", t1):
                ok1 = self.reserve(o, "origin", t0 - svc_o, tag + ":O")
                ok2 = self.reserve(d, "dest", t1, tag + ":D")
                if ok1 and ok2:
                    return True, "", {
                        "depart": t0, "load_window": [t0 - svc_o, t0],
                        "unload_window": [t1, t1 + svc_d], "shift_min": shift,
                    }
                # 半成功则回滚，避免脏账
                if ok1:
                    self.sched.remove(tag + ":O")
                if ok2:
                    self.sched.remove(tag + ":D")
        return False, f"月台吞吐占用失败：园区 {o} 出港或 {d} 入港在 +{max_delay}min 内无空档", {
            "depart": None, "shift_min": None,
        }

    def peak_report(self):
        """已登记峰值（sched） + 已尝试统计（含拒绝，只作风险上界）。"""
        raw = self.sched.peak_usage() or {}
        registered = {f"{k[0]}|{k[1]}": int(v) for k, v in raw.items()}
        return {
            "registered_peak": registered,
            "attempt_count": len(self.attempts),
            "reject_count": sum(1 for a in self.attempts if not a["ok"]),
            "rejects": [a for a in self.attempts if not a["ok"]],
        }

    def dump_log(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for a in self.attempts:
                f.write(json.dumps(a, ensure_ascii=False) + "\n")
        return path


# ---------------------------------------------------------------------------
# 预测包装：区分「无数据」与「调用失败」
# ---------------------------------------------------------------------------
class ForecastView:
    def __init__(self, data_dir, history_dir=None, dT=180, horizon=60):
        self.dT = int(dT)
        self.horizon = int(horizon)
        self.error = None
        self.source = "none"
        self.fc = None
        if Forecaster is None:
            self.error = "forecaster.py 不可用"
            return
        try:
            self.fc = Forecaster(test_dir=data_dir, history_dir=history_dir)
            self.source = "forecaster.py"
        except Exception as e:
            self.error = f"预测模块加载失败: {e}"

    def boxes(self, o, d, cls, now_m):
        """预测 (now, now+h] 新到箱数。返回 (value|None, err|None)。"""
        if self.fc is None:
            return None, self.error or "无预测源"
        try:
            v = self.fc.predict_boxes(
                o, d, cls, fmt_min(now_m), self.dT,
                window_end=fmt_min(now_m + self.horizon))
            return int(v), None
        except Exception as e:
            return None, f"predict_boxes 失败: {e}"

    def fill_prob(self, o, d, cls, now_m, need):
        """装满概率。返回 (prob|None, pred|None, err|None)。"""
        if self.fc is None:
            return None, None, self.error or "无预测源"
        if need <= 0:
            return 1.0, 0, None
        try:
            # 签名显式：(o,d,cls,forecast_time,delta_t,need_boxes,window_end=)
            prob, pred = self.fc.predict_fill_probability(
                o, d, cls, fmt_min(now_m), self.horizon, int(need),
                window_end=fmt_min(now_m + self.horizon))
            return float(prob), int(pred), None
        except Exception as e:
            # 区分：不是「无数据」，是调用失败
            return None, None, f"predict_fill_probability 失败: {e}"

    def flush(self, out_dir=None):
        if self.fc is None:
            return None
        out = out_dir or WORK_DIR
        os.makedirs(out, exist_ok=True)
        path = os.path.join(out, "extend_forecast.csv")
        try:
            self.fc.flush_forecast(out, "extend_forecast.csv")
            return path
        except Exception:
            return None


# ---------------------------------------------------------------------------
# 决策器（网页五字段 → 预测方案 + 月台）
# ---------------------------------------------------------------------------
class Decider:
    def __init__(self, data_dir=None, history_dir=None, params_path=None,
                 dT=180, horizon=60, fill_threshold=0.85,
                 state_path=STATE_PATH, log_path=LOG_PATH):
        self.data_dir = data_dir or os.path.join(ROOT, "data")
        self.std, self.cost = load_routes(self.data_dir)
        self.cap = load_capacity(self.data_dir)
        self.shortcuts = build_shortcut(self.std, self.cost)
        self.dT = int(dT)
        self.horizon = int(horizon)
        self.fill_threshold = float(fill_threshold)
        self.state_path = state_path
        self.log_path = log_path
        params = dict(DEFAULT_PARAMS)
        if load_all and params_path:
            try:
                p, _, _ = load_all(params_path)
                params.update(p or {})
            except Exception:
                pass
        self.params = params
        self.gate = DockGate(params)
        self.fc = ForecastView(self.data_dir, history_dir, dT=self.dT,
                               horizon=self.horizon)
        self.state = self._load_state()
        self.warnings = []

    # ---------- 状态 ----------
    def _load_state(self):
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, encoding="utf-8") as f:
                    s = json.load(f)
                if isinstance(s, dict) and "pool" in s:
                    return s
            except Exception:
                pass
        return {"pool": [], "tasks": [], "seq": 1, "dock_attempts": []}

    def _save_state(self):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        self.state["dock_attempts"] = self.gate.attempts[-200:]
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)

    def _append_log(self, rec):
        os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
        rec = dict(rec, ts=datetime.now().isoformat(timespec="seconds"))
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _new_id(self, prefix):
        i = self.state["seq"]
        self.state["seq"] = i + 1
        return f"{prefix}{i:04d}"

    def reset(self):
        self.state = {"pool": [], "tasks": [], "seq": 1, "dock_attempts": []}
        self.gate = DockGate(self.params)
        self._save_state()
        return {"ok": True}

    # ---------- 输入校验（R2-18 网页侧）----------
    @staticmethod
    def _parse_boxes(boxes):
        if isinstance(boxes, bool):
            return None, "箱数必须为正整数"
        try:
            bf = float(boxes)
        except (TypeError, ValueError):
            return None, "箱数必须为正整数"
        if bf != bf or bf <= 0 or bf != int(bf):
            return None, "箱数必须为正整数"
        return int(bf), None

    @staticmethod
    def _parse_cls(cls_s):
        s = str(cls_s).strip()
        return CLS_ALIAS.get(s, CLS_ALIAS.get(s.replace(" ", ""), s))

    # ---------- 主决策 ----------
    def decide(self, now_s, park, cls_s, dest, boxes):
        self.warnings = []
        try:
            now = parse_min(now_s)
        except Exception as e:
            return {"error": f"时间格式无效: {e}", "disclaimer": DISCLAIMER}

        cls = self._parse_cls(cls_s)
        bx, err = self._parse_boxes(boxes)
        if err:
            return {"error": err, "disclaimer": DISCLAIMER}
        try:
            o, d = int(park), int(dest)
        except (TypeError, ValueError):
            return {"error": "园区编号必须为整数", "disclaimer": DISCLAIMER}

        if cls not in ("repl", "rbc", "non"):
            return {"error": "货类只能是 repl / rbc / non（或中文补货/RBC/非RBC）",
                    "disclaimer": DISCLAIMER}
        if (o, d) not in self.cost:
            return {"error": f"没有 {o}→{d} 的线路，请检查目的地", "disclaimer": DISCLAIMER}

        demand = {"id": self._new_id("D"), "time": now, "park": o,
                  "dest": d, "cls": cls, "boxes": bx}
        self.state["pool"].append(demand)

        # 1) 满载直发（含月台）
        result = self._try_full_direct(o, d, cls, now)
        if result:
            self._finish(result, demand)
            return result

        # 2) 拼车（同目的、同类、不同出发园；含月台）
        result = self._try_pool(o, d, cls, now, demand)
        if result:
            self._finish(result, demand)
            return result

        # 3) 预测：等 vs 直发
        result = self._wait_or_direct(o, d, cls, now, demand)
        self._finish(result, demand)
        return result

    def _finish(self, result, demand):
        result.setdefault("disclaimer", DISCLAIMER)
        if self.warnings:
            result["warning"] = "；".join(self.warnings)
        result["dock"] = self.gate.peak_report()
        result["forecast_source"] = self.fc.source
        if self.fc.error:
            result.setdefault("warning", self.fc.error)
        self._save_state()
        self._append_log({
            "input": {"now_s": result.get("now_str"), "park": demand["park"],
                      "cls": demand["cls"], "dest": demand["dest"],
                      "boxes": demand["boxes"]},
            "decision": result.get("decision"),
            "task_id": result.get("task_id"),
            "reason": result.get("reason"),
            "dock_rejects": result.get("dock", {}).get("reject_count", 0),
            "warning": result.get("warning"),
        })

    # ----- 路径 1：满载直发 -----
    def _try_full_direct(self, o, d, cls, now):
        same = [x for x in self.state["pool"]
                if (x["park"], x["dest"], x["cls"]) == (o, d, cls)]
        boxes = sum(x["boxes"] for x in same)
        c = self.cap(o, cls)
        if boxes < c:
            return None
        # 逐车拆满
        results = []
        while True:
            same = [x for x in self.state["pool"]
                    if (x["park"], x["dest"], x["cls"]) == (o, d, cls)]
            boxes = sum(x["boxes"] for x in same)
            if boxes < c or not same:
                break
            take, left = [], c
            for x in same:
                if left <= 0:
                    break
                t = min(x["boxes"], left)
                take.append(dict(x, boxes=t))
                left -= t
            ok, reason, info = self.gate.reserve_pair(
                o, d, now, f"T{self.state['seq']}", self.std[(o, d)])
            if not ok:
                self.warnings.append(reason)
                # 月台满：不发，留在池里，转等待逻辑
                if not results:
                    return None
                break
            self._consume(take)
            tid = self._new_id("T")
            task = {
                "id": tid, "kind": "直发", "origin": o, "dest": d, "cls": cls,
                "route": f"{o}→{d}",
                "depart_times": f"{o}@{fmt_min(info['depart'])}",
                "depart_min": info["depart"], "boxes": sum(x["boxes"] for x in take),
                "note": "已满载，按首发容量拆车直发；月台占用已登记",
                "dock": info,
            }
            self.state["tasks"].append(task)
            results.append(task)
        if not results:
            return None
        primary = results[0]
        return {
            "decision": "直发", "task_id": primary["id"],
            "task_ids": [t["id"] for t in results],
            "route": primary["route"], "depart_times": primary["depart_times"],
            "boxes": sum(t["boxes"] for t in results),
            "reason": primary["note"],
            "action": "把任务号给司机；月台窗口见 dock 字段。",
            "now_str": fmt_min(now),
        }

    # ----- 路径 2：拼车 -----
    def _try_pool(self, o, d, cls, now, demand):
        same = [x for x in self.state["pool"]
                if (x["park"], x["dest"], x["cls"]) == (o, d, cls)]
        boxes = sum(x["boxes"] for x in same)
        c = self.cap(o, cls)
        if boxes >= c:
            return None
        best = None
        for B, gain, extra in self.shortcuts.get((o, d), []):
            other = [x for x in self.state["pool"]
                     if (x["park"], x["dest"], x["cls"]) == (B, d, cls)]
            if not other:
                continue
            if boxes + sum(x["boxes"] for x in other) > c:
                continue
            mna = min(x["time"] for x in same)
            mxa = max(x["time"] for x in same)
            mnb = min(x["time"] for x in other)
            mxb = max(x["time"] for x in other)
            win = depart_window(mna, mxa, mnb, mxb,
                                self.std[(o, B)], self.dT, extra)
            if win is None:
                continue
            depart = max(win[0], now)
            if depart > win[1]:
                continue
            if best is None or gain > best[0]:
                best = (gain, B, depart, other, extra)
        if not best:
            return None
        gain, B, depart, other, extra = best
        # 月台：A 出港 + B 途经 + D 入港
        tag = f"M{self.state['seq']}"
        svc_o = int(self.params.get("service_origin_min", 30))
        ok_a = self.gate.reserve(o, "origin", depart - svc_o, tag + ":A")
        ok_b = self.gate.reserve(B, "transit", depart + self.std[(o, B)], tag + ":B")
        ok_d = self.gate.reserve(d, "dest",
                                 depart + self.std[(o, B)] + self.std[(B, d)],
                                 tag + ":D")
        if not (ok_a and ok_b and ok_d):
            self.warnings.append("拼车月台占用失败，改走预测直发/等待")
            for t in (tag + ":A", tag + ":B", tag + ":D"):
                self.gate.sched.remove(t)
            return None
        loads = same + other
        self._consume(loads)
        tid = self._new_id("T")
        task = {
            "id": tid, "kind": "拼车", "origin": o, "dest": d, "cls": cls,
            "route": f"{o}→{B}→{d}",
            "depart_times": f"{o}@{fmt_min(depart)} | {B}@{fmt_min(depart + self.std[(o, B)])}",
            "depart_min": depart, "boxes": sum(x["boxes"] for x in loads),
            "note": f"并入 {B} 园区货物，预计省 {gain:,.0f} 元；"
                    f"绕行多花 {extra} 分钟；月台占用已登记",
            "dock": {"depart": depart, "via": B, "extra_min": extra},
        }
        self.state["tasks"].append(task)
        return {
            "decision": "拼车", "task_id": tid,
            "route": task["route"], "depart_times": task["depart_times"],
            "boxes": task["boxes"], "reason": task["note"],
            "action": "把任务号给司机；按途经时刻分段发车。",
            "now_str": fmt_min(now),
        }

    # ----- 路径 3：预测 等 vs 直发 -----
    def _wait_or_direct(self, o, d, cls, now, demand):
        same = [x for x in self.state["pool"]
                if (x["park"], x["dest"], x["cls"]) == (o, d, cls)]
        cur = sum(x["boxes"] for x in same)
        c = self.cap(o, cls)
        need = max(c - cur, 1)

        pred, perr = self.fc.boxes(o, d, cls, now)
        if perr:
            self.warnings.append(perr)
            pred = 0
        expected_fill = (cur + (pred or 0)) / c if c else 0
        deadline = min(x["time"] for x in same) + self.dT + self.std[(o, d)]
        can_wait = now + self.horizon <= deadline

        if expected_fill >= self.fill_threshold and can_wait:
            prob, _pred2, ferr = self.fc.fill_prob(o, d, cls, now, need)
            if ferr:
                self.warnings.append(ferr)
            prob_txt = "" if prob is None else f"装满概率 {prob:.0%}；"
            return {
                "decision": "等待", "task_id": "—",
                "route": f"{o}→{d}",
                "depart_times": f"暂定 {fmt_min(now + self.horizon)} 前重算",
                "boxes": cur,
                "reason": (f"当前 {cur} 箱，容量 {c}；预测未来 {self.horizon} 分钟同线路还有 "
                           f"{(pred or 0):,.0f} 箱，预计装载率 {expected_fill:.0%}。{prob_txt}"
                           f"建议等待（月台暂不占用），新货到达后自动重算。"),
                "action": "保持货物在暂存区；下一箱录入或到时后重新决策。",
                "forecast": {"pred_boxes": pred, "fill_prob": prob,
                             "need": need, "error": perr or ferr},
                "now_str": fmt_min(now),
            }

        # 直发（月台真约束；忙则顺延）
        ok, reason, info = self.gate.reserve_pair(
            o, d, now, f"T{self.state['seq']}", self.std[(o, d)])
        if not ok:
            self.warnings.append(reason)
            return {
                "decision": "月台受限", "task_id": "—",
                "route": f"{o}→{d}",
                "depart_times": f"原拟 {fmt_min(now)}，月台无空档",
                "boxes": cur,
                "reason": reason + "；货仍在暂存池，月台空出后可再发。",
                "action": "等待月台空档后重新提交，或人工协调工位。",
                "forecast": {"pred_boxes": pred, "fill_prob": None, "need": need,
                             "error": perr},
                "now_str": fmt_min(now),
            }

        take = list(same)
        self._consume(take)
        tid = self._new_id("T")
        depart = info["depart"]
        note = (f"当前 {cur} 箱，容量 {c}；预测未来 {self.horizon} 分钟仅 "
                f"{(pred or 0):,.0f} 箱，预计装载率 {expected_fill:.0%}，不值得等。"
                f"月台已锁定（顺延 {info.get('shift_min', 0)} 分钟）。")
        task = {
            "id": tid, "kind": "直发", "origin": o, "dest": d, "cls": cls,
            "route": f"{o}→{d}",
            "depart_times": f"{o}@{fmt_min(depart)}",
            "depart_min": depart, "boxes": cur,
            "note": note, "dock": info,
        }
        self.state["tasks"].append(task)
        return {
            "decision": "直发", "task_id": tid,
            "route": task["route"], "depart_times": task["depart_times"],
            "boxes": cur, "reason": note,
            "action": "立即叫车；月台窗口见 dock 字段。",
            "forecast": {"pred_boxes": pred, "fill_prob": None, "need": need,
                         "error": perr},
            "now_str": fmt_min(now),
        }

    def _consume(self, items):
        taken = {}
        for x in items:
            taken[x["id"]] = taken.get(x["id"], 0) + x["boxes"]
        new_pool = []
        for x in self.state["pool"]:
            b = taken.get(x["id"], 0)
            if b <= 0:
                new_pool.append(x)
            elif b < x["boxes"]:
                y = dict(x)
                y["boxes"] = x["boxes"] - b
                new_pool.append(y)
        self.state["pool"] = new_pool

    def state_view(self):
        pool = [dict(x, time_str=fmt_min(x["time"])) for x in self.state["pool"]]
        return {
            "pool": pool, "tasks": self.state["tasks"],
            "forecast_source": self.fc.source,
            "forecast_error": self.fc.error,
            "dock": self.gate.peak_report(),
            "disclaimer": DISCLAIMER,
        }


# ---------------------------------------------------------------------------
# 演示网页（独立端口，默认 8766；不碰 decision/server.py）
# ---------------------------------------------------------------------------
PAGE = """<!DOCTYPE html><html><head><meta charset='utf-8'><title>扩展·月台+预测决策</title>
<style>
*{box-sizing:border-box}body{margin:0;font-family:'Microsoft YaHei',Arial,sans-serif;
background:#f5f7fa;color:#1f2937}
header{background:#7c2d12;color:#fff;padding:14px 28px;font-size:18px;font-weight:700}
header small{font-weight:400;opacity:.85;margin-left:10px}
.banner{background:#fef3c7;border-bottom:1px solid #f59e0b;color:#92400e;
padding:10px 28px;font-size:13px}
.wrap{max-width:1080px;margin:20px auto;padding:0 20px}
.card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:18px;margin-bottom:14px}
label{display:block;font-size:12px;color:#6b7280;margin:8px 0 4px}
input,select{width:100%;padding:9px;border:1px solid #d1d5db;border-radius:6px;font-size:14px}
.row{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
button{margin-top:14px;background:#c2410c;color:#fff;border:0;border-radius:6px;
padding:10px 18px;font-size:14px;cursor:pointer}
button.gray{background:#6b7280}
.result{margin-top:14px;padding:14px;border-radius:8px;background:#fff7ed;border-left:5px solid #c2410c}
.big{font-size:24px;font-weight:800;color:#9a3412}
.kv{margin-top:8px;font-size:13px;line-height:1.8}
.tag{display:inline-block:#ffedd5;background:#ffedd5;color:#9a3412;border-radius:4px;
padding:2px 8px;font-size:12px;margin-right:6px}
.warn{background:#fee2e2;color:#991b1b;padding:8px 10px;border-radius:6px;margin-top:8px;font-size:12px}
table{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}
th,td{border-bottom:1px solid #e5e7eb;padding:7px;text-align:left}
th{background:#f9fafb;color:#6b7280}
.note{font-size:12px;color:#6b7280;line-height:1.7}
</style></head><body>
<header>扩展演示：月台吞吐 + 预测决策 <small>独立模块 · 不进官方成本</small></header>
<div class='banner'>__DISCLAIMER__</div>
<div class='wrap'>
<div class='card'><h3>录入需求（网页五字段）</h3>
<div class='row'>
<div><label>当前时间</label><input id='now' value='__NOW__'></div>
<div><label>出发园区</label><input id='park' value='58'></div>
<div><label>货类</label><select id='cls'>
<option value='repl'>补货 repl</option>
<option value='rbc'>拣货 RBC</option>
<option value='non'>拣货非 RBC</option></select></div>
<div><label>货物数量（箱）</label><input id='boxes' value='300'></div>
</div>
<div class='row' style='margin-top:8px'><div><label>发往目的地园区</label>
<input id='dest' value='23'></div></div>
<button onclick='go()'>获取预测方案</button>
<button class='gray' onclick='reset()'>清空扩展状态</button>
<div id='out'></div></div>
<div class='card'><h3>暂存池</h3><div id='pool'></div></div>
<div class='card'><h3>已下发任务</h3><div id='tasks'></div></div>
<div class='card'><h3>月台占用</h3><div id='dock'></div></div>
</div>
<script>
async function api(url,opt){let r=await fetch(url,opt);return await r.json()}
function esc(s){return String(s).replace(/[&<>]/g,function(c){var n=c.charCodeAt(0);return String.fromCharCode(n)+(n===38?'amp;':n===60?'lt;':'gt;')})}
async function go(){
 let d={now:now.value,park:park.value,cls:cls.value,dest:dest.value,boxes:boxes.value};
 let r=await api('/api/decide',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify(d)});
 let h='';
 if(r.error){h='<div class="result">'+esc(r.error)+'</div>'}
 else{
  h='<div class="result"><div class="big">'+esc(r.decision)+'</div><div class="kv">'+
  '<span class="tag">任务 '+esc(r.task_id)+'</span><span class="tag">'+esc(r.route)+
  '</span><span class="tag">'+esc(r.depart_times)+'</span><br>箱数：'+esc(r.boxes)+
  '<br>理由：'+esc(r.reason)+'<br>操作：'+esc(r.action)+'</div>';
  if(r.warning) h+='<div class="warn">告警：'+esc(r.warning)+'</div>';
  h+='</div>';
 }
 out.innerHTML=h; refresh()}
async function reset(){await api('/api/reset',{method:'POST'});refresh()}
async function refresh(){
 let s=await api('/api/state');
 pool.innerHTML=s.pool.length?
  '<table><tr><th>需求号</th><th>进暂存</th><th>线路</th><th>货类</th><th>箱数</th></tr>'+
  s.pool.map(x=>'<tr><td>'+x.id+'</td><td>'+x.time_str+'</td><td>'+x.park+'→'+x.dest+
  '</td><td>'+x.cls+'</td><td>'+x.boxes+'</td></tr>').join('')+'</table>':'<div class="note">暂无</div>';
 tasks.innerHTML=s.tasks.length?
  '<table><tr><th>任务号</th><th>类型</th><th>路线</th><th>发车</th><th>箱数</th></tr>'+
  s.tasks.slice().reverse().map(t=>'<tr><td>'+t.id+'</td><td>'+t.kind+'</td><td>'+t.route+
  '</td><td>'+t.depart_times+'</td><td>'+t.boxes+'</td></tr>').join('')+'</table>'
  :'<div class="note">暂无</div>';
 let d=s.dock||{};
 dock.innerHTML='<div class="note">预测源：'+esc(s.forecast_source||'—')+
  (s.forecast_error?' · <b style="color:#b91c1c">'+esc(s.forecast_error)+'</b>':'')+
  '<br>登记峰值：'+esc(JSON.stringify(d.registered_peak||{}))+
  '<br>占用尝试 '+(d.attempt_count||0)+' 次，拒绝 '+(d.reject_count||0)+' 次</div>';
}
refresh();setInterval(refresh,8000);
</script></body></html>"""


def make_handler(decider):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="text/html; charset=utf-8"):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj):
            self._send(200, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _body(self):
            n = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(n) or b"{}"
            try:
                return json.loads(raw)
            except Exception:
                return {}

        def do_GET(self):
            if self.path in ("/", ""):
                html = (PAGE.replace("__DISCLAIMER__", DISCLAIMER)
                        .replace("__NOW__", "2026-08-15 10:00"))
                self._send(200, html)
            elif self.path == "/api/state":
                self._json(decider.state_view())
            else:
                self._send(404, b"not found")

        def do_POST(self):
            try:
                b = self._body()
                if self.path == "/api/decide":
                    self._json(decider.decide(
                        b.get("now"), b.get("park"), b.get("cls"),
                        b.get("dest"), b.get("boxes")))
                elif self.path == "/api/reset":
                    self._json(decider.reset())
                else:
                    self._send(404, b"not found")
            except Exception as e:
                self._json({"error": f"{e}", "trace": traceback.format_exc()[-500:],
                            "disclaimer": DISCLAIMER})
    return H


# ---------------------------------------------------------------------------
# 自检（不依赖全量数据；用合成参数）
# ---------------------------------------------------------------------------
def selftest():
    print("== extend_dock_web selftest ==")
    # 1) 月台区间并发：cap=2 时 [0,10)+[20,30) 下可加 [5,25)
    g = DockGate({"dock_out": 2, "dock_in": 2,
                  "service_origin_min": 10, "service_dest_min": 10})
    assert g.reserve(1, "origin", 0, "a")
    assert g.reserve(1, "origin", 20, "b")
    # [5,15) 与 a 重叠、与 b 不重叠 → 允许（旧误判会拒）
    assert g.can_add(1, "origin", 5), "区间并发判定仍误拒"
    assert g.reserve(1, "origin", 5, "c")
    # 第 3 个并发 [6,16) 应拒（cap=2，[5,15)+[6,16) 并发 2，再加 [0,10) 段？）
    # [0,10) 与 [6,16) 重叠于 [6,10)，三者在 [6,10) 并发=3 → 拒
    assert not g.can_add(1, "origin", 6), "超容量未拒绝"
    print("  [ok] 月台并发判定 / 容量拒绝")

    # 2) find_slot 顺延
    g2 = DockGate({"dock_out": 1, "dock_in": 1,
                   "service_origin_min": 30, "service_dest_min": 30})
    assert g2.reserve(9, "origin", 0, "x")
    slot = g2.find_slot(9, "origin", 0, max_delay=120, step=5)
    assert slot is not None and slot >= 30, f"find_slot 异常: {slot}"
    print(f"  [ok] find_slot 顺延 → {slot}")

    # 3) 箱数校验（R2-18）
    assert Decider._parse_boxes("1.5")[0] is None
    assert Decider._parse_boxes(300)[0] == 300
    assert Decider._parse_boxes(True)[0] is None
    print("  [ok] 箱数拒绝小数/布尔")

    # 4) 决策链（无数据目录时应优雅报错，不崩）
    try:
        d = Decider(data_dir=os.path.join(ROOT, "data"))
        r = d.decide("2026-08-15 10:00", 58, "repl", 23, "300")
        print(f"  [ok] decide 返回: decision={r.get('decision')} "
              f"warning={r.get('warning') or r.get('error')}")
        assert "disclaimer" in r
    except FileNotFoundError as e:
        print(f"  [skip] 无数据目录: {e}")
    print("selftest 通过。")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="扩展：月台吞吐 + 网页预测决策（独立）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("decide", help="网页五字段 → 预测方案")
    p1.add_argument("--now", required=True)
    p1.add_argument("--park", required=True)
    p1.add_argument("--dest", required=True)
    p1.add_argument("--cls", required=True)
    p1.add_argument("--boxes", required=True)
    p1.add_argument("--data", default=None)
    p1.add_argument("--history", default=None)
    p1.add_argument("--dT", type=int, default=180)
    p1.add_argument("--horizon", type=int, default=60)

    p2 = sub.add_parser("serve", help="启动扩展演示网页")
    p2.add_argument("--port", type=int, default=8766)
    p2.add_argument("--data", default=None)
    p2.add_argument("--history", default=None)

    sub.add_parser("selftest", help="不依赖全量数据的自检")

    a = ap.parse_args(argv)
    if a.cmd == "selftest":
        return selftest()
    if a.cmd == "decide":
        d = Decider(data_dir=a.data, history_dir=a.history,
                    dT=a.dT, horizon=a.horizon)
        r = d.decide(a.now, a.park, a.cls, a.dest, a.boxes)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if "error" not in r else 1
    if a.cmd == "serve":
        d = Decider(data_dir=a.data, history_dir=a.history)
        srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(d))
        print(f"扩展演示网页: http://127.0.0.1:{a.port}/")
        print(f"免责声明: {DISCLAIMER}")
        print(f"状态: {d.state_path}")
        print(f"决策日志: {d.log_path}")
        srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
