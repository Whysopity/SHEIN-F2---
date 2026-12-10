"""本地决策网页：园区负责人页 + 司机页。只用 Python 内置库，不装任何包。

启动：python decision/server.py --port 8765
"""
import argparse
import datetime
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from decision.online import Engine, fmt_min  # noqa: E402

CSS = """
*{box-sizing:border-box}body{margin:0;font-family:'Microsoft YaHei',Arial,sans-serif;
background:#f5f7fa;color:#1f2937}header{background:#1e3a5f;color:#fff;padding:14px 28px;
font-size:19px;font-weight:700}header small{font-weight:400;opacity:.75;margin-left:12px}
nav{padding:10px 28px;background:#fff;border-bottom:1px solid #e5e7eb}
nav a{margin-right:18px;color:#1e3a5f;text-decoration:none;font-weight:600}
.wrap{max-width:1080px;margin:22px auto;padding:0 20px}
.card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:20px;margin-bottom:16px}
h2{margin:0 0 14px;font-size:17px}
label{display:block;font-size:13px;color:#6b7280;margin:10px 0 4px}
input,select{width:100%;padding:9px;border:1px solid #d1d5db;border-radius:6px;font-size:14px}
.row{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
button{margin-top:16px;background:#2563eb;color:#fff;border:0;border-radius:6px;
padding:10px 18px;font-size:14px;cursor:pointer}
button.gray{background:#6b7280}button:hover{filter:brightness(1.08)}
.result{margin-top:16px;padding:16px;border-radius:8px;background:#eff6ff;border-left:5px solid #2563eb}
.result .big{font-size:26px;font-weight:800;color:#1e40af}
.result .kv{margin-top:8px;font-size:14px;line-height:1.8}
.tag{display:inline-block;background:#dbeafe;color:#1e40af;border-radius:4px;
padding:2px 8px;font-size:12px;margin-right:8px}
table{width:100%;border-collapse:collapse;font-size:13px;margin-top:10px}
th,td{border-bottom:1px solid #e5e7eb;padding:8px;text-align:left}
th{background:#f9fafb;color:#6b7280}
.note{font-size:13px;color:#6b7280;line-height:1.7}
"""

OPERATOR = """<!DOCTYPE html><html><head><meta charset='utf-8'><title>园区调度决策</title>
<style>__CSS__</style></head><body>
<header>园区调度决策系统 <small>预测只决定等不等 · 真实货才装车</small></header>
<nav><a href='/'>园区负责人</a><a href='/driver'>司机任务</a></nav>
<div class='wrap'>
<div class='card'><h2>录入一个新需求</h2>
<div class='row'>
<div><label>当前时间</label><input id='now' value='__NOW__'></div>
<div><label>出发园区</label><input id='park' value='58'></div>
<div><label>货类</label><select id='cls'><option value='repl'>补货 repl</option>
<option value='rbc'>拣货 RBC</option><option value='non'>拣货非 RBC</option></select></div>
<div><label>货物数量（箱）</label><input id='boxes' value='300'></div>
</div>
<div class='row' style='margin-top:10px'><div><label>发往目的地园区</label>
<input id='dest' value='23'></div></div>
<button onclick='go()'>获取决策</button>
<button class='gray' onclick='recalc()'>按当前时间重新计算</button>
<button class='gray' onclick='reset()'>清空状态</button>
<div id='out'></div></div>
<div class='card'><h2>暂存池（等待中的货）</h2><div id='pool'></div></div>
<div class='card'><h2>已下发任务（已锁定，不再改动）</h2><div id='tasks'></div></div>
</div>
<script>
async function api(url,opt){let r=await fetch(url,opt);return await r.json()}
function esc(s){return String(s).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
async function go(){
 let d={now:document.getElementById('now').value,
  park:document.getElementById('park').value,
  cls:document.getElementById('cls').value,
  dest:document.getElementById('dest').value,
  boxes:document.getElementById('boxes').value};
 let r=await api('/api/decide',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)});
 if(r.error){document.getElementById('out').innerHTML='<div class="result">'+esc(r.error)+'</div>'}
 else{document.getElementById('out').innerHTML='<div class="result"><div class="big">'+esc(r.decision)+
  '</div><div class="kv"><span class="tag">任务 '+esc(r.task_id)+'</span><span class="tag">'+
  esc(r.route)+'</span><span class="tag">'+esc(r.depart_times)+'</span><br>箱数：'+esc(r.boxes)+
  '<br>理由：'+esc(r.reason)+'<br>操作：'+esc(r.action)+'</div></div>'}
 refresh()}
async function recalc(){await api('/api/reevaluate',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({now:document.getElementById('now').value})});refresh()}
async function reset(){await api('/api/reset',{method:'POST'});refresh()}
async function refresh(){
 let s=await api('/api/state');
 document.getElementById('pool').innerHTML=s.pool.length?
  '<table><tr><th>需求号</th><th>进暂存</th><th>园区→目的</th><th>货类</th><th>箱数</th></tr>'+
  s.pool.map(x=>'<tr><td>'+x.id+'</td><td>'+x.time_str+'</td><td>'+x.park+'→'+x.dest+
  '</td><td>'+x.cls+'</td><td>'+x.boxes+'</td></tr>').join('')+'</table>':'<div class="note">暂无</div>';
 document.getElementById('tasks').innerHTML=s.tasks.length?
  '<table><tr><th>任务号</th><th>类型</th><th>路线</th><th>发车时刻</th><th>箱数</th></tr>'+
  s.tasks.slice().reverse().map(t=>'<tr><td>'+t.id+'</td><td>'+t.kind+'</td><td>'+t.route+
  '</td><td>'+t.depart_times+'</td><td>'+t.boxes+'</td></tr>').join('')+'</table>':'<div class="note">暂无</div>';
}
refresh();setInterval(refresh,8000);
</script></body></html>"""

DRIVER = """<!DOCTYPE html><html><head><meta charset='utf-8'><title>司机任务</title>
<style>__CSS__</style></head><body>
<header>司机任务单 <small>路线与发车时刻已锁定</small></header>
<nav><a href='/'>园区负责人</a><a href='/driver'>司机任务</a></nav>
<div class='wrap'><div class='card'><h2>按任务号筛选</h2>
<input id='q' placeholder='例如 T0003，留空看全部' oninput='refresh()'></div>
<div class='card'><h2>我的任务</h2><div id='list'></div>
<p class='note'>读法：从第一个园区按给出的时刻发车；若有途经点，到该园区再按第二个时刻发车，最后到目的地。</p>
</div></div>
<script>
async function refresh(){
 let s=await fetch('/api/state').then(r=>r.json());let q=document.getElementById('q').value.trim();
 let arr=s.tasks.filter(t=>!q||t.id.toLowerCase().includes(q.toLowerCase())).slice().reverse();
 document.getElementById('list').innerHTML=arr.length?arr.map(t=>
  '<div class="result"><div class="big" style="font-size:19px">'+t.id+' · '+t.kind+
  '</div><div class="kv"><span class="tag">'+t.route+'</span><span class="tag">'+t.depart_times+
  '</span><br>箱数：'+t.boxes+'<br>装载明细：'+t.loads.map(x=>x.id+'('+x.boxes+'箱)').join('、')+
  '<br>说明：'+t.note+'</div></div>').join(''):'<div class="note">暂无任务</div>'}
refresh();setInterval(refresh,5000);
</script></body></html>"""


def make_handler(engine):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="text/html; charset=utf-8"):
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
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            if self.path in ("/", ""):
                # 默认时间落在数据范围内（8月），否则预测程序会报"超出数据时间范围"
                self._send(200, OPERATOR.replace("__CSS__", CSS).replace(
                    "__NOW__", "2026-08-15 10:00").encode("utf-8"))
            elif self.path.startswith("/driver"):
                self._send(200, DRIVER.replace("__CSS__", CSS).encode("utf-8"))
            elif self.path == "/api/state":
                if engine.forecaster:
                    src = "C 的预测程序（实时调用，日志写 work/forecast.csv）"
                elif os.path.exists(engine.forecast_csv):
                    src = os.path.basename(engine.forecast_csv)
                else:
                    src = "未接入"
                pool = [dict(x, time_str=fmt_min(x["time"])) for x in engine.state["pool"]]
                self._json({"pool": pool, "tasks": engine.state["tasks"],
                            "forecast_source": src})
            else:
                self._send(404, b"not found")

        def do_POST(self):
            try:
                b = self._body()
                if self.path == "/api/decide":
                    self._json(engine.decide(b["now"], b["park"], b["cls"], b["dest"], b["boxes"]))
                elif self.path == "/api/reevaluate":
                    self._json(engine.reevaluate(b["now"]))
                elif self.path == "/api/reset":
                    engine.reset()
                    engine.flush_forecast()
                    self._json({"ok": True})
                else:
                    self._send(404, b"not found")
            except Exception as e:
                self._json({"error": str(e)})
    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--forecast", default=None)
    ap.add_argument("--history", default=None, help="可选：历史数据目录")
    a = ap.parse_args()
    forecast = a.forecast
    if forecast is None:
        official = os.path.join(ROOT, "work", "v2", "forecast.csv")
        demo = os.path.join(ROOT, "work", "demo_forecast.csv")
        forecast = official if os.path.exists(official) else demo
    engine = Engine(forecast_csv=forecast, history_dir=a.history)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(engine))
    print(f"决策网页已启动: http://127.0.0.1:{a.port}/", flush=True)
    print(f"预测来源: {'C 的 forecaster.py（实时调用）' if engine.forecaster else forecast}", flush=True)
    print(f"状态文件: {engine.state_path}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
