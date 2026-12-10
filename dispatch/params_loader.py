"""统一参数加载器：.py / .xlsx / 缺省。

文件不存在时用默认值，绝不报错退出。
.py  暴露 PARAMS / UNCERTAINTY / PRIORITY 字典或 DataFrame
.xlsx sheets:
  params      key,value
  dock        park_id,role,capacity
  service     origin/transit/dest,minutes
  wait_fee    free_minutes,fee_yuan,charge_minutes
  uncertainty route,goods_class,forecast_time,window_end,q10,q50,q90
  priority    file,line,level,target_arrival,penalty_per_min
"""
import importlib.util
import math
import os
import re

import pandas as pd

BASE = pd.Timestamp("2026-01-01 00:00")
UNC_REJECTIONS = []  # [(记录序号, 拒绝原因)]，明示非法预测，绝不静默回退成真实货

# ---------- 默认值 ----------
DEFAULT_PARAMS = {
    "window_min": 20,               # 滚动窗口长度（分钟）
    "wait_free_min": 60,            # 等待免费分钟
    "wait_fee_yuan": 20.0,          # 每个计费单元
    "wait_charge_min": 30,          # 计费单元（不足按整单元）
    "dock_out": 4,                  # 每园区出港工位
    "dock_in": 4,                   # 每园区入港工位
    "service_origin_min": 30,       # 首站装货
    "service_transit_min": 30,      # 途经点装货
    "service_dest_min": 30,         # 目的站卸货
    "uncertainty_conf": 0.90,       # 默认置信
    "dock_risk_use_q90": 1,         # 月台容量风险用 Q90
    "merge_qty_use_q10": 1,         # 拼车可装量用 Q10
}


def _load_py(path):
    spec = importlib.util.spec_from_file_location("_f2_params", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return (getattr(mod, "PARAMS", None),
            getattr(mod, "UNCERTAINTY", None),
            getattr(mod, "PRIORITY", None))


def _sheet(df, cols):
    """把 DataFrame 规范成 dict 列表；缺列补 None。"""
    if df is None or len(df) == 0:
        return []
    out = []
    for _, r in df.iterrows():
        out.append({c: r[c] if c in df.columns else None for c in cols})
    return out


def _load_xlsx(path):
    xl = pd.ExcelFile(path)
    params, unc, pri = {}, [], []
    if "params" in xl.sheet_names:
        df = xl.parse("params")
        if {"key", "value"} <= set(df.columns):
            params = {str(r.key): r.value for _, r in df.iterrows()}
    # 可选 sheet 也读进 params 里，便于 costs 层取
    for name, keys in [("dock", ["park_id", "role", "capacity"]),
                       ("service", ["role", "minutes"]),
                       ("wait_fee", ["free_minutes", "fee_yuan", "charge_minutes"])]:
        if name in xl.sheet_names:
            params["_" + name] = _sheet(xl.parse(name), keys)
    if "uncertainty" in xl.sheet_names:
        unc = _sheet(xl.parse("uncertainty"),
                     ["route", "goods_class", "forecast_time", "window_start",
                      "window_end", "q10", "q50", "q90"])
    if "priority" in xl.sheet_names:
        pri = _sheet(xl.parse("priority"),
                     ["file", "line", "level", "target_arrival", "penalty_per_min"])
    return params, unc, pri


def _norm_params(raw):
    p = dict(DEFAULT_PARAMS)
    if not raw:
        return p
    for k, v in raw.items():
        if k.startswith("_"):
            p[k] = v
            continue
        try:
            if isinstance(v, str):
                v = float(v) if "." in v or "e" in str(v).lower() else int(v)
        except Exception:
            pass
        p[k] = v
    # wait_fee sheet 覆盖
    wf = p.get("_wait_fee")
    if wf:
        row = wf[0]
        if row.get("free_minutes") is not None:
            p["wait_free_min"] = int(row["free_minutes"])
        if row.get("fee_yuan") is not None:
            p["wait_fee_yuan"] = float(row["fee_yuan"])
        if row.get("charge_minutes") is not None:
            p["wait_charge_min"] = int(row["charge_minutes"])
    # service sheet
    sv = p.get("_service")
    if sv:
        for row in sv:
            role = str(row.get("role", "")).lower()
            mins = row.get("minutes")
            if mins is None:
                continue
            if role in ("origin", "首站"):
                p["service_origin_min"] = int(mins)
            elif role in ("transit", "途经"):
                p["service_transit_min"] = int(mins)
            elif role in ("dest", "目的"):
                p["service_dest_min"] = int(mins)
    # dock sheet
    dk = p.get("_dock")
    if dk:
        caps_out = [int(r["capacity"]) for r in dk
                    if str(r.get("role", "")).lower() in ("out", "出港", "origin", "transit")
                    and r.get("capacity") is not None]
        caps_in = [int(r["capacity"]) for r in dk
                   if str(r.get("role", "")).lower() in ("in", "入港", "dest")
                   and r.get("capacity") is not None]
        if caps_out:
            p["dock_out"] = caps_out[0]
        if caps_in:
            p["dock_in"] = caps_in[0]
    return p


def to_minute(v):
    """统一时间 → 官方分钟坐标（BASE 起算）。支持 int/Timestamp/日期字符串。
    无法解析返回 None。NaT/空串/非有限同样返回 None。
    """
    if v is None:
        return None
    if isinstance(v, (int,)) and not isinstance(v, bool):
        return int(v)
    if isinstance(v, float):
        return int(v) if math.isfinite(v) else None
    if isinstance(v, pd.Timestamp):
        if pd.isna(v):
            return None
        return int((v - BASE).total_seconds() // 60)
    s = str(v).strip()
    if not s or s.lower() in ("nat", "nan", "none"):
        return None
    if re.fullmatch(r"[+-]?\d+", s):
        return int(s)
    try:
        t = pd.to_datetime(s)
        if pd.isna(t):
            return None
        return int((t - BASE).total_seconds() // 60)
    except Exception:
        return None


def _norm_uncertainty(raw):
    """统一规范化不确定性预测。

    契约字段：origin,dest,goods_class,forecast_time,window_start,window_end,q10,q50,q90。
    返回 {(o,d,cls): [(as_of_min, ws_min, we_min, q10, q50, q90), ...]}。
    dict / DataFrame / 记录列表三种入口走同一套时间与字段校验：
      - 时间统一转官方分钟（int 已是分钟；字符串/Timestamp 按 BASE 换算）；
      - window_start 缺省时按旧格式约定：ws = forecast_time（[ft, we) 左闭右开）；
      - 非法记录（NaT/空/单位不明/q 非有限/负/乱序/窗口倒置）明示拒绝，记录位置与原因。
    """
    UNC_REJECTIONS.clear()
    if raw is None:
        return {}

    # 1) 归一成记录 dict 列表
    records = []
    if isinstance(raw, pd.DataFrame):
        records = _sheet(raw, ["route", "goods_class", "forecast_time", "window_start",
                               "window_end", "q10", "q50", "q90"])
    elif isinstance(raw, dict):
        # 支持 key=(o,d,cls)、value=记录列表；也支持 {'UNCERTAINTY': [...]} 等包装
        for k, v in raw.items():
            if isinstance(k, tuple) and len(k) == 3:
                for rec in (v if isinstance(v, (list, tuple)) else [v]):
                    if isinstance(rec, dict):
                        r = dict(rec)
                    else:  # 旧元组 (as_of, we, q10, q50, q90) 或 (as_of,ws,we,q10,q50,q90)
                        vals = list(rec)
                        if len(vals) == 5:
                            vals = [vals[0], vals[0], vals[1], vals[2], vals[3], vals[4]]
                        r = dict(zip(["forecast_time", "window_start", "window_end",
                                      "q10", "q50", "q90"], vals))
                    r.setdefault("route", f"{k[0]}>{k[1]}")
                    r.setdefault("goods_class", k[2])
                    records.append(r)
            elif isinstance(v, (list, tuple, pd.DataFrame)) and k in (
                    "UNCERTAINTY", "uncertainty"):
                rr = _sheet(v, ["route", "goods_class", "forecast_time", "window_start",
                                "window_end", "q10", "q50", "q90"]) if isinstance(
                    v, pd.DataFrame) else list(v)
                records.extend(rr)
    else:
        records = list(raw)

    # 2) 统一校验
    out = {}
    for idx, r in enumerate(records):
        try:
            if not isinstance(r, dict):
                raise ValueError("记录不是 dict")
            route = str(r.get("route") or "")
            o, d = route.split(">")[:2]
            key = (int(o), int(d), str(r.get("goods_class") or "").strip())
            as_of = to_minute(r.get("forecast_time"))
            we = to_minute(r.get("window_end"))
            ws_raw = r.get("window_start")
            try:
                ws_missing = ws_raw is None or bool(pd.isna(ws_raw))
            except (TypeError, ValueError):
                ws_missing = ws_raw is None
            if ws_missing:
                ws = as_of  # 旧格式缺省约定：[forecast_time, window_end)
            else:
                # R2-04：显式非法起点必须拒绝，不得静默回退 as_of
                ws = to_minute(ws_raw)
                if ws is None:
                    raise ValueError(f"window_start 非法: {ws_raw!r}")
            qs = [float(r.get(q)) for q in ("q10", "q50", "q90")]
            if as_of is None or we is None or ws is None:
                raise ValueError("时间缺失或单位不明")
            if any(not math.isfinite(x) or x < 0 for x in qs):
                raise ValueError("分位数非有限或为负")
            if not (qs[0] <= qs[1] <= qs[2]):
                raise ValueError("分位数乱序 q10<=q50<=q90")
            if we <= ws:
                raise ValueError("window_end<=window_start")
            out.setdefault(key, []).append((as_of, ws, we, qs[0], qs[1], qs[2]))
        except Exception as e:
            UNC_REJECTIONS.append((idx, str(e)))
    if UNC_REJECTIONS:
        print(f"[uncertainty] 拒绝 {len(UNC_REJECTIONS)} 条非法记录: "
              f"{UNC_REJECTIONS[:5]}", flush=True)
    return out


def _norm_priority(raw):
    """返回 {(file, line): dict(level, target_arrival, penalty_per_min)}。"""
    if raw is None:
        return {}
    if isinstance(raw, pd.DataFrame):
        rows = _sheet(raw, ["file", "line", "level", "target_arrival", "penalty_per_min"])
    elif isinstance(raw, dict):
        out = {}
        for k, v in raw.items():
            if isinstance(k, tuple) and len(k) == 2:
                out[(str(k[0]), int(k[1]))] = v if isinstance(v, dict) else {
                    "penalty_per_min": float(v or 0), "level": 0, "target_arrival": None}
        return out
    else:
        rows = list(raw)
    out = {}
    for r in rows:
        try:
            key = (str(r["file"]), int(r["line"]))
            out[key] = {
                "level": r.get("level") or 0,
                "target_arrival": r.get("target_arrival"),
                "penalty_per_min": float(r.get("penalty_per_min") or 0),
            }
        except Exception:
            continue
    return out


def load_all(params_path=None, uncertainty_path=None, priority_path=None):
    """主入口。任何文件缺失/格式不对 → 回退默认，不抛异常。"""
    params_raw = unc_raw = pri_raw = None
    for path, which in ((params_path, "p"), (uncertainty_path, "u"), (priority_path, "r")):
        if not path or not os.path.isfile(path):
            continue
        try:
            if path.endswith((".py", ".pyw")):
                p, u, r = _load_py(path)
            else:
                p, u, r = _load_xlsx(path)
            if which == "p":
                params_raw = p
            elif which == "u":
                unc_raw = u
            else:
                pri_raw = r
        except Exception as e:
            print(f"[params] 忽略 {path}: {e}", flush=True)

    params = _norm_params(params_raw)
    unc = _norm_uncertainty(unc_raw)
    pri = _norm_priority(pri_raw)
    return params, unc, pri
