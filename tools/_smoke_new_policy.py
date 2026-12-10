import sys
sys.path.insert(0, ".")
from dispatch.online_schedule import online_schedule, _is_condemned_tail, _tail_urgency

std = {(1,2):10,(2,9):10,(1,9):20}
cost = {(1,2):50,(2,9):50,(1,9):120}
cap = lambda o,c: 720

# 1) 关键回归：A 后续能凑满车，不得被提前拼走
# A@0=300 + A@30=420 = 720 整车；B@0=300 死等
# 旧贪心会在 T=0/20 把 A 的 300 与 B 拼走 → 偷走整车货
# 新策略：T=0/20 A 非死尾车不拼；T=30 A 满载直发；B 只能单独或等死尾
groups_fill = {
    (1,9,"repl"): [(0,300,"f",1), (30,420,"f",2)],
    (2,9,"repl"): [(0,300,"f",3)],
}
trips,nm,_,_,ext = online_schedule(groups_fill, cap, std, cost, 60, params={}, grid=20)
print("no-steal merges (expect 0):", nm, "trips:", len(trips))
assert nm == 0, f"stole full-truck cargo: nm={nm}"

# 同场景旧贪心（late_frac=1, oc=0）→ 会拼走（证明对照有效）
_,nm_old,_,_,_ = online_schedule(dict(groups_fill), cap, std, cost, 60,
                                 params={"pool_late_frac":1.0,"oc_coef":0.0}, grid=20)
print("legacy greedy merges (expect >=1):", nm_old)
assert nm_old >= 1, nm_old

# 2) 死尾车应拼：两组都到得很晚，窗口末端
groups2 = {(1,9,"repl"):[(50,300,"f",1)], (2,9,"repl"):[(50,300,"f",2)]}
_,nm2,_,_,ext2 = online_schedule(groups2, cap, std, cost, 20, params={"pool_late_frac":0.5}, grid=20)
print("condemned tail merges (expect 1):", nm2)
assert nm2 == 1, nm2

# 3) 早期货高装载：OC 在早期拦住（T=0/20 profit<0）；即便 late_frac 放开，
#    也不在前 2 个网格点偷货。用高 oc_coef 验证完全阻断。
groups3 = {(1,9,"repl"):[(0,600,"f",1)], (2,9,"repl"):[(0,100,"f",2)]}
_,nm3a,_,_,_ = online_schedule(dict(groups3), cap, std, cost, 60,
                               params={"pool_late_frac":1.0,"oc_coef":3.0}, grid=20)
print("high OC fully blocks (expect 0):", nm3a)
assert nm3a == 0, nm3a

# 默认 OC=1 时若仍拼，决策时刻必须很晚（未在 T=0/20 偷货）
_,nm3b,_,_,ext3 = online_schedule(dict(groups3), cap, std, cost, 60,
                                  params={"pool_late_frac":1.0,"oc_coef":1.0}, grid=20)
merge_times = [d["decision_time"] for d in ext3.get("decision_log",[]) if d.get("kind")=="拼车"]
print("OC=1 merges:", nm3b, "decision_times:", merge_times)
assert all(t >= 40 for t in merge_times), merge_times

# 4) 旧贪心对照：同组应能拼
_,nm4,_,_,_ = online_schedule(dict(groups3), cap, std, cost, 60,
                              params={"pool_late_frac":1.0,"oc_coef":0.0}, grid=20)
print("legacy greedy (expect 1):", nm4)
assert nm4 == 1, nm4

# 5) 死尾 + OC=0 仍拼
_,nm5,_,_,_ = online_schedule(dict(groups2), cap, std, cost, 20,
                              params={"pool_late_frac":0.5,"oc_coef":0.0}, grid=20)
assert nm5 == 1

# 6) 边界函数：remaining = mx+dT-T；remaining <= late_frac*dT 才是死尾车
st = {"mx": 0}
assert _is_condemned_tail(st, 39, 60, 1/3) is False  # remaining 21 > 20
assert _is_condemned_tail(st, 40, 60, 1/3) is True   # remaining 20 <= 20
assert _is_condemned_tail(st, 100, 60, 1/3) is True  # remaining 0
print("urgency@60:", round(_tail_urgency(st, 60, 60), 3))
print("ALL NEW-STRATEGY SMOKE PASS")
