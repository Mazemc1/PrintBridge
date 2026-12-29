# PrintBridge — управление и отчёт в админке. Самодостаточный модуль.
import os, json, time, csv, io, html, threading
from pathlib import Path
from fastapi import Form, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, Response, JSONResponse

G, APP = {}, None
_LOCK = threading.RLock()
_INSTALLED = False
_DIRTY = False
SEEN = {}
LEDGER = {"events": [], "days": {}}
SET = {}
ORIG = {}

RU = {"awaiting_payment":"Ожидает оплаты","paid":"Оплачено","printing":"Печатается","done":"Напечатано",
      "error":"Ошибка печати","canceled":"Отменено","refunding":"Возврат выполняется",
      "refunded":"Деньги возвращены","refund_failed":"Возврат вручную"}
TONE = {"awaiting_payment":"warn","paid":"info","printing":"info","done":"ok","error":"bad",
        "canceled":"mute","refunding":"warn","refunded":"mute","refund_failed":"bad"}
KIND = {"paid":"paid","done":"printed","refunded":"refunded","canceled":"canceled","error":"error"}

def g(k, d=None): return G.get(k, d)
def esc(s): return html.escape(str(s if s is not None else ""))
def money(v): return f"{int(round(float(v))):,}".replace(",", " ")
def msk(ts, fmt="%d.%m %H:%M"): return time.strftime(fmt, time.gmtime(float(ts)+10800))
def daykey(ts): return time.strftime("%Y-%m-%d", time.gmtime(float(ts)+10800))
def sheets(j): return int(j.get("sheets") or max(1,int(j.get("pages") or 1))*int(j.get("copies") or 1))

def data_dir():
    p = Path(g("DATA") or "/tmp/printbridge"); p.mkdir(parents=True, exist_ok=True); return p
def sfile(): return data_dir()/"admin_settings.json"
def lfile(): return data_dir()/"admin_ledger.json"

def defaults():
    return {"price":int(g("PRICE_PER_SHEET_RUB",15)), "max_sheets":int(g("MAX_SHEETS",200)),
            "alert_min":int(g("ALERT_AFTER_MIN",3)), "watch_sec":int(g("WATCH_EVERY_SEC",60)),
            "office":str(g("OFFICE_ADDRESS","")), "card":True, "sbp":True,
            "maintenance":False, "autorefund":True, "notify":True}

def load_settings():
    global SET
    SET = defaults()
    try: SET.update(json.loads(sfile().read_text("utf-8")))
    except Exception: pass

def save_settings():
    try: sfile().write_text(json.dumps(SET, ensure_ascii=False), "utf-8")
    except Exception as e: print("settings save:", e, flush=True)

def apply_settings():
    G["PRICE_PER_SHEET_RUB"] = int(SET["price"]); G["PRICE_PER_COPY_RUB"] = int(SET["price"])
    G["MAX_SHEETS"] = int(SET["max_sheets"]); G["ALERT_AFTER_MIN"] = int(SET["alert_min"])
    G["WATCH_EVERY_SEC"] = max(15, int(SET["watch_sec"])); G["OFFICE_ADDRESS"] = str(SET["office"])
    def notify_wrapped(text):
        if SET.get("notify", True): ORIG["notify"](text)
        else: print("NOTIFY muted:", text.replace("\n"," | "), flush=True)
    def refund_wrapped(j):
        if not SET.get("autorefund", True):
            j["state"]="refund_failed"; j["refund_msg"]="Автовозврат выключен в панели — верните вручную"
            g("save_history", lambda: None)()
            notify_wrapped("🛑 Автовозврат выключен. "+str(j.get("name",""))+" — "+str(j.get("total",0))+" ₽ ждёт ручного возврата.")
            return
        return ORIG["refund"](j)
    if ORIG.get("notify"): G["notify"] = notify_wrapped
    if ORIG.get("refund"): G["refund_job"] = refund_wrapped

def load_ledger():
    global LEDGER
    try:
        d = json.loads(lfile().read_text("utf-8"))
        if isinstance(d, dict) and "days" in d: LEDGER = d
    except Exception: pass

def flush_ledger():
    global _DIRTY
    try:
        lfile().write_text(json.dumps(LEDGER, ensure_ascii=False), "utf-8"); _DIRTY = False
    except Exception as e: print("ledger save:", e, flush=True)

def blank_day():
    return {"created":0,"paid":0,"printed":0,"refunded":0,"canceled":0,"error":0,
            "revenue":0,"refund_sum":0,"sheets":0,"card":0,"sbp":0}

def event(jid, kind, j, ts=None):
    global _DIRTY
    ts = float(ts or time.time())
    with _LOCK:
        d = LEDGER["days"].setdefault(daykey(ts), blank_day())
        total = int(j.get("total") or 0); sh = sheets(j)
        if kind == "created": d["created"] += 1
        elif kind == "paid":
            d["paid"] += 1; d["revenue"] += total; d["sheets"] += sh
            d["sbp" if (j.get("method") or "card").lower()=="sbp" else "card"] += 1
        elif kind == "printed": d["printed"] += 1
        elif kind == "refunded": d["refunded"] += 1; d["refund_sum"] += total
        elif kind in ("canceled","error"): d[kind] += 1
        LEDGER["events"].append({"jid":jid,"ts":ts,"kind":kind,"total":total,"sheets":sh,
                                 "name":str(j.get("name",""))[:80],"method":(j.get("method") or "").lower()})
        LEDGER["events"] = LEDGER["events"][-6000:]
        _DIRTY = True

def watcher():
    while True:
        try:
            jobs = g("JOBS", {}) or {}; now = time.time(); touched = False
            for jid, j in list(jobs.items()):
                if not isinstance(j, dict): continue
                st = j.get("state","awaiting_payment"); prev = SEEN.get(jid)
                if prev is None:
                    SEEN[jid] = st; event(jid,"created",j,j.get("created") or now); continue
                if prev != st:
                    SEEN[jid] = st
                    k = KIND.get(st)
                    if k: event(jid,k,j,now)
                    if st=="paid" and not j.get("paid_at"): j["paid_at"]=now; touched=True
                    if st=="done" and not j.get("printed_at"): j["printed_at"]=now; touched=True
                    if st=="refunded" and not j.get("refunded_at"): j["refunded_at"]=now; touched=True
            if touched: g("save_history", lambda: None)()
            if _DIRTY: flush_ledger()
        except Exception as e: print("admin watcher:", e, flush=True)
        time.sleep(5)

def guard(request):
    f = g("_auth")
    ok = False
    if callable(f):
        try: ok = bool(f(request))
        except Exception: ok = False
    if not ok: raise HTTPException(401, "Нет доступа")
    return True

def agent_online():
    last = float(g("AGENT_LAST_SEEN",0) or 0)
    return (time.time()-last) < 180, last

def period(days):
    days = int(days or 7)
    if days <= 0: return 0, sorted(LEDGER["days"].keys())[-60:]
    return time.time()-days*86400, [daykey(time.time()-i*86400) for i in range(days-1,-1,-1)]

def metrics(days):
    start, keys = period(days); agg = blank_day(); series=[]
    for k in keys:
        d = LEDGER["days"].get(k, blank_day())
        for f in agg: agg[f] += d.get(f,0)
        series.append({"day":k,"revenue":d.get("revenue",0),"sheets":d.get("sheets",0),
                       "paid":d.get("paid",0),"printed":d.get("printed",0)})
    agg["net"] = agg["revenue"]-agg["refund_sum"]
    agg["avg"] = int(agg["revenue"]/agg["paid"]) if agg["paid"] else 0
    agg["conv_pay"] = int(100*agg["paid"]/agg["created"]) if agg["created"] else 0
    agg["conv_print"] = int(100*agg["printed"]/agg["paid"]) if agg["paid"] else 0
    hours=[0]*24; top={}
    for e in LEDGER["events"]:
        if start and e["ts"] < start: continue
        if e["kind"]=="created": hours[int(time.strftime("%H", time.gmtime(e["ts"]+10800)))] += 1
        if e["kind"]=="paid" and e["name"]:
            t = top.setdefault(e["name"], {"sheets":0,"total":0,"n":0})
            t["sheets"] += e["sheets"]; t["total"] += e["total"]; t["n"] += 1
    return agg, series, hours, sorted(top.items(), key=lambda kv:-kv[1]["sheets"])[:6]

def queue():
    jobs = g("JOBS", {}) or {}
    q = {"awaiting_payment":0,"paid":0,"printing":0}; problems=[]; now=time.time()
    lim = int(SET.get("alert_min",3))*60
    for jid,j in jobs.items():
        if not isinstance(j,dict): continue
        st = j.get("state")
        if st in q: q[st] += 1
        if st in ("paid","printing","refund_failed"):
            age = now-float(j.get("paid_at") or j.get("created") or now)
            if st=="refund_failed" or age >= lim:
                problems.append({"jid":jid,"name":j.get("name",""),"total":j.get("total",0),
                                 "state":st,"min":int(age/60)})
    problems.sort(key=lambda p:-p["min"])
    return q, problems

def rows(days=0,q="",status="all",sort="ts",direction="desc"):
    start,_ = period(days); out=[]
    for jid,j in (g("JOBS",{}) or {}).items():
        if not isinstance(j,dict): continue
        ts = float(j.get("created") or 0)
        if start and ts < start: continue
        if status!="all" and j.get("state")!=status: continue
        if q and q.lower() not in (str(j.get("name",""))+" "+jid).lower(): continue
        out.append({"jid":jid,"ts":ts,"name":j.get("name",""),"sheets":sheets(j),
                    "total":int(j.get("total") or 0),"state":j.get("state",""),
                    "method":(j.get("method") or "").lower(),"j":j})
    key = {"ts":lambda r:r["ts"],"total":lambda r:r["total"],"sheets":lambda r:r["sheets"],
           "name":lambda r:r["name"].lower(),"state":lambda r:r["state"]}.get(sort, lambda r:r["ts"])
    out.sort(key=key, reverse=(direction=="desc"))
    return out

def svg_bars(series):
    w,h,pad = 720,200,26
    n = max(1,len(series)); mx = max([s["revenue"] for s in series]+[1])
    bw = max(6,min(46,(w-pad*2)/n-8)); step=(w-pad*2)/n
    p = ['<svg viewBox="0 0 720 200" class="chart" role="img" aria-label="Выручка по дням">',
         '<defs><linearGradient id="bg1" x1="0" y1="1" x2="0" y2="0">'
         '<stop offset="0" stop-color="#00A3C4"/><stop offset="1" stop-color="#E6007E"/></linearGradient></defs>']
    for i in range(4):
        y = pad+(h-pad*2)*i/3
        p.append(f'<line x1="{pad}" y1="{y:.1f}" x2="{w-pad}" y2="{y:.1f}" class="gl"/>')
    for i,s in enumerate(series):
        bh = (h-pad*2)*(s["revenue"]/mx); x = pad+i*step+(step-bw)/2; y = h-pad-bh
        p.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{max(bh,1):.1f}" rx="4" fill="url(#bg1)" class="bar" style="animation-delay:{i*45}ms"><title>{s["day"]}: {money(s["revenue"])} ₽, напечатано {s["printed"]}</title></rect>')
        if s["revenue"]: p.append(f'<text x="{x+bw/2:.1f}" y="{y-5:.1f}" class="bl">{money(s["revenue"])}</text>')
        if n<=14 or i%max(1,n//10)==0: p.append(f'<text x="{x+bw/2:.1f}" y="{h-8}" class="ax">{s["day"][5:]}</text>')
    p.append("</svg>"); return "".join(p)

def svg_spark(vals, tone="#00A3C4"):
    vals = vals or [0]; mx = max(vals+[1])
    pts = " ".join(f"{i*(100/max(1,len(vals)-1)):.1f},{28-24*(v/mx):.1f}" for i,v in enumerate(vals))
    return (f'<svg viewBox="0 0 100 30" class="spark" preserveAspectRatio="none">'
            f'<polyline points="{pts}" fill="none" stroke="{tone}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/></svg>')

def svg_donut(card, sbp):
    tot=max(1,card+sbp); r=54; c=2*3.14159*54; a=c*card/tot
    return ('<svg viewBox="0 0 140 140" class="donut" role="img" aria-label="Способы оплаты">'
            f'<circle cx="70" cy="70" r="{r}" fill="none" stroke="#232733" stroke-width="16"/>'
            f'<circle cx="70" cy="70" r="{r}" fill="none" stroke="#00A3C4" stroke-width="16" stroke-dasharray="{a:.1f} {c-a:.1f}" transform="rotate(-90 70 70)" stroke-linecap="round"/>'
            f'<circle cx="70" cy="70" r="{r}" fill="none" stroke="#FFC400" stroke-width="16" stroke-dasharray="{c-a:.1f} {a:.1f}" stroke-dashoffset="{-a:.1f}" transform="rotate(-90 70 70)" stroke-linecap="round"/>'
            f'<text x="70" y="66" class="dn">{card+sbp}</text><text x="70" y="84" class="dl">платежей</text></svg>')

def svg_funnel(created, paid, printed):
    mx = max(1,created,paid,printed); out=['<div class="funnel">']
    for label,val,cls in (("Создано",created,"f1"),("Оплачено",paid,"f2"),("Напечатано",printed,"f3")):
        out.append(f'<div class="frow"><span class="fl">{label}</span><span class="ftrack"><i class="{cls}" style="width:{100*val/mx:.1f}%"></i></span><b class="fv">{val}</b></div>')
    out.append("</div>"); return "".join(out)

def svg_hours(hours):
    mx = max(hours+[1])
    return '<div class="hours">'+"".join(
        f'<div class="hc" style="--o:{0.12+0.88*(v/mx):.2f}" title="{i:02d}:00 — {v} заказов"><span>{i:02d}</span></div>'
        for i,v in enumerate(hours))+"</div>"

CSS = """
:root{--cy:#00A3C4;--mg:#E6007E;--yl:#FFC400;--ink:#0E1014;--s1:#171A21;--s2:#1F232C;--line:rgba(255,255,255,.08);
--tx:#E9EDF3;--mu:#98A2B3;--ok:#12B76A;--warn:#F79009;--bad:#F04438;--info:#2E90FA;--h:56px}
*{box-sizing:border-box}
body.adm{margin:0;background:var(--ink);color:var(--tx);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased;overflow-x:hidden}
body.adm:before{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;background:radial-gradient(60vw 40vh at 12% -8%,rgba(0,163,196,.20),transparent 60%),radial-gradient(50vw 40vh at 92% 4%,rgba(230,0,126,.16),transparent 60%),radial-gradient(60vw 50vh at 60% 108%,rgba(255,196,0,.10),transparent 60%)}
body.adm:after{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;opacity:.035;background-image:repeating-linear-gradient(0deg,#fff 0 1px,transparent 1px 3px),repeating-linear-gradient(90deg,#fff 0 1px,transparent 1px 3px)}
.adm-wrap{position:relative;z-index:1;max-width:1240px;margin:0 auto;padding:0 16px 72px}
.adm a{color:var(--cy);text-decoration:none}
.adm-top{position:sticky;top:0;z-index:40;height:var(--h);display:flex;align-items:center;background:rgba(14,16,20,.86);backdrop-filter:blur(14px);border-bottom:1px solid var(--line)}
.adm-top .in{max-width:1240px;margin:0 auto;padding:0 16px;width:100%;display:flex;align-items:center;gap:10px}
.brand{display:flex;align-items:center;gap:9px;font-weight:800;white-space:nowrap}
.dots{display:inline-flex;gap:3px}.dots i{width:7px;height:7px;border-radius:50%;display:block}
.dots i:nth-child(1){background:var(--cy)}.dots i:nth-child(2){background:var(--mg)}.dots i:nth-child(3){background:var(--yl)}.dots i:nth-child(4){background:#fff}
.spacer{flex:1}
.pill{display:inline-flex;align-items:center;gap:7px;padding:6px 11px;border-radius:999px;font-size:12px;font-weight:700;border:1px solid var(--line);background:var(--s1);white-space:nowrap}
.pill i{width:8px;height:8px;border-radius:50%;background:var(--mu);display:block}
.pill.on i{background:var(--ok);animation:pp 2s infinite}.pill.off i{background:var(--bad)}.pill.mute{color:var(--mu)}
@keyframes pp{0%{box-shadow:0 0 0 0 rgba(18,183,106,.6)}70%{box-shadow:0 0 0 8px rgba(18,183,106,0)}100%{box-shadow:0 0 0 0 rgba(18,183,106,0)}}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;padding:9px 14px;border-radius:11px;border:1px solid var(--line);background:var(--s2);color:var(--tx);font-weight:700;font-size:13px;cursor:pointer;transition:transform .12s,border-color .12s}
.btn:hover{transform:translateY(-1px);border-color:rgba(0,163,196,.55)}.btn:active{transform:scale(.99)}
.btn.pri{background:linear-gradient(120deg,var(--cy),var(--mg));border-color:transparent;color:#fff}
.btn.gh{background:transparent}.btn.sm{padding:6px 10px;font-size:12px;border-radius:9px}
.btn.danger{color:#FFD5D0;border-color:rgba(240,68,56,.45);background:rgba(240,68,56,.12)}
.btn:disabled{opacity:.5;cursor:not-allowed}
.rail{position:sticky;top:var(--h);z-index:35;background:rgba(14,16,20,.9);backdrop-filter:blur(14px);border-bottom:1px solid var(--line);padding:10px 0}
.rail .in{max-width:1240px;margin:0 auto;padding:0 16px;display:flex;gap:10px;overflow-x:auto;scroll-snap-type:x proximity}
.ctl{flex:0 0 auto;scroll-snap-align:start;background:var(--s1);border:1px solid var(--line);border-radius:13px;padding:8px 11px;min-width:130px}
.ctl label{display:block;font-size:10px;font-weight:800;letter-spacing:.5px;text-transform:uppercase;color:var(--mu);margin-bottom:5px}
.ctl .val{font-weight:800;font-size:14px}
.step{display:flex;align-items:center;gap:6px}
.step button{width:26px;height:26px;border-radius:8px;border:1px solid var(--line);background:var(--s2);color:var(--tx);font-weight:800;cursor:pointer}
.step input{width:58px;background:transparent;border:0;color:var(--tx);font-weight:800;font-size:15px;text-align:center}
input[type=range]{-webkit-appearance:none;width:112px;height:4px;border-radius:4px;background:linear-gradient(90deg,var(--cy),var(--mg));outline:none}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:16px;height:16px;border-radius:50%;background:#fff;border:3px solid var(--cy);cursor:pointer}
input[type=range]::-moz-range-thumb{width:14px;height:14px;border-radius:50%;background:#fff;border:3px solid var(--cy);cursor:pointer}
.sw{display:inline-flex;align-items:center;gap:8px;cursor:pointer;user-select:none}
.sw input{position:absolute;opacity:0;pointer-events:none}
.sw span.tr{width:38px;height:21px;border-radius:999px;background:#2A2F3A;position:relative;transition:background .18s;flex:0 0 auto}
.sw span.tr:after{content:"";position:absolute;top:3px;left:3px;width:15px;height:15px;border-radius:50%;background:#fff;transition:transform .18s}
.sw input:checked+span.tr{background:linear-gradient(120deg,var(--cy),var(--mg))}
.sw input:checked+span.tr:after{transform:translateX(17px)}
.sw input:focus-visible+span.tr{outline:2px solid var(--cy);outline-offset:2px}
.tabs{position:sticky;top:calc(var(--h) + 74px);z-index:30;display:flex;gap:6px;align-items:center;padding:12px 0;background:linear-gradient(180deg,var(--ink) 72%,transparent)}
.tab{padding:9px 15px;border-radius:11px;border:1px solid var(--line);background:var(--s1);color:var(--mu);font-weight:800;font-size:13px;cursor:pointer}
.tab[aria-selected=true]{color:#fff;background:linear-gradient(120deg,rgba(0,163,196,.28),rgba(230,0,126,.28));border-color:rgba(0,163,196,.5)}
.tab .bdg{display:inline-block;margin-left:6px;padding:1px 7px;border-radius:999px;background:var(--bad);color:#fff;font-size:11px}
section[hidden]{display:none}
h2.sec{font-size:17px;margin:20px 0 10px}
.grid{display:grid;gap:12px}.kpis{grid-template-columns:repeat(auto-fit,minmax(178px,1fr))}.two{grid-template-columns:1.55fr 1fr}
.card{background:linear-gradient(180deg,var(--s1),#14171E);border:1px solid var(--line);border-radius:16px;padding:14px;position:relative;overflow:hidden;animation:rise .5s both}
.card:before{content:"";position:absolute;inset:0 0 auto;height:1px;background:linear-gradient(90deg,transparent,rgba(255,255,255,.18),transparent)}
@keyframes rise{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
.kpi .lb{font-size:11px;font-weight:800;letter-spacing:.5px;text-transform:uppercase;color:var(--mu)}
.kpi .vv{font-size:26px;font-weight:800;margin:4px 0 2px;letter-spacing:-.5px}
.kpi .sub{font-size:12px;color:var(--mu)}
.kpi.c1{border-color:rgba(0,163,196,.35)}.kpi.c2{border-color:rgba(230,0,126,.32)}.kpi.c3{border-color:rgba(255,196,0,.3)}
.kpi.c4{border-color:rgba(18,183,106,.3)}.kpi.c5{border-color:rgba(240,68,56,.3)}.kpi.c6{border-color:rgba(46,144,250,.3)}
.spark{width:100%;height:30px;display:block;margin-top:6px;opacity:.9}
.chart{width:100%;height:auto;display:block}.chart .gl{stroke:rgba(255,255,255,.07)}
.chart .bar{animation:grow .6s both;transform-origin:bottom}
@keyframes grow{from{transform:scaleY(.02);opacity:.3}to{transform:none;opacity:1}}
.chart .bl{fill:#E9EDF3;font-size:11px;font-weight:700;text-anchor:middle}.chart .ax{fill:#98A2B3;font-size:10px;text-anchor:middle}
.donut{width:150px;height:150px;flex:0 0 auto}.donut .dn{fill:#fff;font-size:26px;font-weight:800;text-anchor:middle}.donut .dl{fill:#98A2B3;font-size:10px;text-anchor:middle}
.legend{display:flex;flex-direction:column;gap:8px;font-size:13px}.legend b{font-size:16px}
.lg{display:inline-flex;align-items:center;gap:8px}.lg i{width:10px;height:10px;border-radius:3px;display:block}
.funnel{display:flex;flex-direction:column;gap:10px;margin-top:6px}
.frow{display:grid;grid-template-columns:96px 1fr 46px;align-items:center;gap:10px;font-size:13px}
.fl{color:var(--mu);font-weight:700}.ftrack{height:12px;border-radius:8px;background:#232733;overflow:hidden;display:block}
.ftrack i{display:block;height:100%;border-radius:8px;animation:wide .7s both}
@keyframes wide{from{width:0!important}}
.f1{background:linear-gradient(90deg,#2E90FA,#00A3C4)}.f2{background:linear-gradient(90deg,#00A3C4,#E6007E)}.f3{background:linear-gradient(90deg,#12B76A,#FFC400)}
.fv{text-align:right;font-weight:800}
.hours{display:grid;grid-template-columns:repeat(24,1fr);gap:3px;margin-top:8px}
.hc{height:40px;border-radius:6px;background:rgba(0,163,196,var(--o));display:flex;align-items:flex-end;justify-content:center;border:1px solid rgba(255,255,255,.05)}
.hc span{font-size:9px;color:rgba(255,255,255,.65);padding-bottom:2px}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:10px 0}
.fld{background:var(--s1);border:1px solid var(--line);border-radius:11px;padding:9px 12px;color:var(--tx);font-size:13px;font-weight:600}
.fld:focus{outline:2px solid var(--cy);outline-offset:1px}input.fld{min-width:200px}select.fld{cursor:pointer}
.tw{overflow:auto;border:1px solid var(--line);border-radius:16px;background:var(--s1)}
table{width:100%;border-collapse:collapse;font-size:13px;min-width:760px}
th{position:sticky;top:0;background:#1B1F27;text-align:left;font-size:10px;letter-spacing:.6px;text-transform:uppercase;color:var(--mu);padding:11px 12px;border-bottom:1px solid var(--line);white-space:nowrap;z-index:2}
th a{color:var(--mu)}th a.act{color:var(--cy)}
td{padding:11px 12px;border-bottom:1px solid rgba(255,255,255,.05);vertical-align:middle}
tr:last-child td{border-bottom:0}tbody tr{transition:background .15s}tbody tr:hover{background:rgba(0,163,196,.07)}
tbody tr.sel{background:rgba(230,0,126,.1)}tbody tr.flash{animation:fl 1.1s}
@keyframes fl{0%{background:rgba(18,183,106,.28)}100%{background:transparent}}
.st{display:inline-flex;align-items:center;gap:6px;padding:4px 9px;border-radius:999px;font-size:11px;font-weight:800;white-space:nowrap}
.st:before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.st.ok{color:#6EE7A8;background:rgba(18,183,106,.14)}.st.warn{color:#FDB022;background:rgba(247,144,9,.14)}
.st.bad{color:#FDA29B;background:rgba(240,68,56,.16)}.st.info{color:#84CAFF;background:rgba(46,144,250,.16)}.st.mute{color:#98A2B3;background:rgba(152,162,179,.12)}
.acts{display:flex;gap:6px;flex-wrap:wrap}
.fname{max-width:230px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:block;font-weight:700}
.bulk{display:none;align-items:center;gap:8px;flex-wrap:wrap;padding:10px 12px;border-radius:13px;margin-bottom:10px;background:linear-gradient(120deg,rgba(0,163,196,.18),rgba(230,0,126,.18));border:1px solid rgba(0,163,196,.4)}
.bulk.on{display:flex}
.empty{padding:34px 18px;text-align:center;color:var(--mu)}.empty b{display:block;color:var(--tx);font-size:16px;margin-bottom:6px}
.alert{border:1px solid rgba(240,68,56,.45);background:linear-gradient(120deg,rgba(240,68,56,.16),rgba(247,144,9,.1));border-radius:16px;padding:14px;margin:12px 0}
.alert h3{margin:0 0 8px;font-size:15px}
.prow{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:8px 0;border-top:1px solid rgba(255,255,255,.07)}
.form-grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(230px,1fr))}
.fitem{background:var(--s1);border:1px solid var(--line);border-radius:14px;padding:12px}
.fitem label{display:block;font-size:11px;font-weight:800;letter-spacing:.4px;text-transform:uppercase;color:var(--mu);margin-bottom:7px}
.fitem input[type=text],.fitem input[type=number]{width:100%;background:var(--s2);border:1px solid var(--line);border-radius:10px;padding:9px 11px;color:var(--tx);font-weight:700;font-size:14px}
.fitem .hint{font-size:11px;color:var(--mu);margin-top:6px}
.diag{display:grid;gap:8px;font-size:13px}
.diag div{display:flex;justify-content:space-between;gap:12px;padding:8px 0;border-bottom:1px solid rgba(255,255,255,.05)}
.diag span{color:var(--mu)}
.toasts{position:fixed;right:14px;bottom:14px;z-index:90;display:flex;flex-direction:column;gap:8px;max-width:min(92vw,360px)}
.toast{background:#1B1F27;border:1px solid var(--line);border-left:3px solid var(--cy);border-radius:12px;padding:11px 13px;font-size:13px;font-weight:600;box-shadow:0 12px 30px -12px #000;animation:tin .28s both;display:flex;gap:10px;align-items:center}
.toast.ok{border-left-color:var(--ok)}.toast.bad{border-left-color:var(--bad)}.toast.warn{border-left-color:var(--warn)}
.toast button{margin-left:auto;background:transparent;border:0;color:var(--cy);font-weight:800;cursor:pointer;font-size:12px}
@keyframes tin{from{opacity:0;transform:translateX(20px)}to{opacity:1;transform:none}}
.modal{position:fixed;inset:0;z-index:95;display:none;align-items:center;justify-content:center;padding:18px;background:rgba(6,8,11,.72);backdrop-filter:blur(6px)}
.modal.on{display:flex}
.modal .box{background:var(--s1);border:1px solid var(--line);border-radius:18px;padding:18px;max-width:420px;width:100%;animation:rise .25s both}
.modal h3{margin:0 0 8px;font-size:16px}.modal p{margin:0 0 14px;color:var(--mu);font-size:13px}
.modal .row{display:flex;gap:8px;justify-content:flex-end}
::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-track{background:#12151B;border-radius:8px}
::-webkit-scrollbar-thumb{background:linear-gradient(180deg,var(--cy),var(--mg));border-radius:8px;border:2px solid #12151B}
*{scrollbar-width:thin;scrollbar-color:#00A3C4 #12151B}
:focus-visible{outline:2px solid var(--cy);outline-offset:2px}
@media(max-width:900px){.two{grid-template-columns:1fr}}
@media(max-width:640px){
.tabs{top:calc(var(--h) + 70px)}.kpi .vv{font-size:22px}
table,thead,tbody,tr,td{display:block;width:100%;min-width:0}thead{display:none}
.tw{border:0;background:transparent;overflow:visible}
tbody tr{background:var(--s1);border:1px solid var(--line);border-radius:14px;margin-bottom:10px;padding:6px 4px}
td{border:0;display:flex;justify-content:space-between;gap:12px;padding:7px 12px}
td:before{content:attr(data-l);color:var(--mu);font-size:11px;font-weight:800;text-transform:uppercase}
td.pick{justify-content:flex-start}td.pick:before{content:"Выбрать"}
.fname{max-width:56vw}.hours{grid-template-columns:repeat(12,1fr)}input.fld{min-width:0;flex:1}
}
"""

def kpi_card(cls,label,value,sub,vals,key,tone="#00A3C4"):
    return (f'<div class="card kpi {cls}"><div class="lb">{label}</div>'
            f'<div class="vv" data-kpi="{key}">{value}</div><div class="sub">{sub}</div>{svg_spark(vals,tone)}</div>')

def panel_html(days,q,status,sort,direction):
    agg,series,hours,tops = metrics(days)
    qq,problems = queue()
    online,last = agent_online()
    rs = rows(days,q,status,sort,direction)
    rev=[s["revenue"] for s in series]; sh=[s["sheets"] for s in series]
    pd=[s["paid"] for s in series]; pr=[s["printed"] for s in series]
    per = "".join(f'<a class="btn sm {"pri" if int(days)==d else "gh"}" href="?days={d}&status={esc(status)}&sort={esc(sort)}&dir={esc(direction)}">{lbl}</a>'
                  for d,lbl in ((1,"Сегодня"),(7,"7 дней"),(30,"30 дней"),(0,"Всё время")))
    prob_html = ""
    if problems:
        items = "".join(f'<div class="prow"><b>{esc(p["name"])[:44]}</b>'
                        f'<span class="st {TONE.get(p["state"],"warn")}">{RU.get(p["state"],p["state"])}</span>'
                        f'<span style="color:var(--mu);font-size:12px">{p["min"]} мин · {money(p["total"])} ₽ · {p["jid"][:6]}</span>'
                        f'<span class="spacer"></span>'
                        f'<button class="btn sm" data-act="reprint" data-jid="{p["jid"]}">Повторить печать</button>'
                        f'<button class="btn sm danger" data-act="refund" data-jid="{p["jid"]}">Вернуть</button></div>'
                        for p in problems[:8])
        why = "Агент не выходил на связь — проверьте компьютер у принтера." if not online else "Агент на связи: проверьте бумагу и принтер по умолчанию."
        prob_html = f'<div class="alert"><h3>Требуют внимания: {len(problems)}</h3><div style="color:var(--mu);font-size:12px;margin-bottom:6px">{why}</div>{items}</div>'
    st_opts = "".join(f'<option value="{k}"{" selected" if status==k else ""}>{v}</option>' for k,v in RU.items())
    head = "".join(f'<th><a class="{"act" if sort==k else ""}" href="?days={days}&q={esc(q)}&status={esc(status)}&sort={k}&dir={"asc" if sort==k and direction=="desc" else "desc"}">{lbl}{" ↓" if sort==k and direction=="desc" else (" ↑" if sort==k else "")}</a></th>'
                   for k,lbl in (("ts","Время МСК"),("name","Файл"),("sheets","Листы"),("total","Сумма"),("state","Статус")))
    trs=[]
    for r in rs:
        j=r["j"]; acts=[]
        if r["state"] in ("paid","printing","error"):
            acts.append(f'<button class="btn sm" data-act="reprint" data-jid="{r["jid"]}">Повторить</button>')
        if r["state"] in ("paid","printing","error","done","refund_failed") and j.get("payment_id"):
            acts.append(f'<button class="btn sm danger" data-act="refund" data-jid="{r["jid"]}">Вернуть</button>')
        if r["state"] in ("paid","printing"):
            acts.append(f'<button class="btn sm gh" data-act="done" data-jid="{r["jid"]}">Напечатано</button>')
        if r["state"]=="awaiting_payment":
            acts.append(f'<button class="btn sm gh" data-act="cancel" data-jid="{r["jid"]}">Отменить</button>')
        if r["state"] in ("canceled","awaiting_payment","refunded"):
            acts.append(f'<button class="btn sm gh" data-act="delete" data-jid="{r["jid"]}">Удалить</button>')
        acts.append(f'<a class="btn sm gh" href="/status/{r["jid"]}" target="_blank" rel="noopener">Статус</a>')
        trs.append(f'<tr data-jid="{r["jid"]}" data-s="{esc((r["name"]+" "+r["jid"]).lower())}">'
                   f'<td class="pick" data-l="Выбрать"><input type="checkbox" class="pickbox" data-jid="{r["jid"]}" aria-label="Выбрать заказ"></td>'
                   f'<td data-l="Время МСК">{msk(r["ts"])}</td>'
                   f'<td data-l="Файл"><span class="fname" title="{esc(r["name"])}">{esc(r["name"])}</span>'
                   f'<span style="color:var(--mu);font-size:11px">{r["jid"][:6]} · {esc(j.get("pages","?"))} стр × {esc(j.get("copies","?"))}</span></td>'
                   f'<td data-l="Листы"><b>{r["sheets"]}</b></td><td data-l="Сумма"><b>{money(r["total"])} ₽</b></td>'
                   f'<td data-l="Способ">{"СБП" if r["method"]=="sbp" else ("Карта" if r["method"] else "—")}</td>'
                   f'<td data-l="Статус"><span class="st {TONE.get(r["state"],"mute")}">{RU.get(r["state"],r["state"])}</span></td>'
                   f'<td data-l="Действия"><div class="acts">{"".join(acts)}</div></td></tr>')
    table = (f'<div class="tw"><table id="tbl"><thead><tr><th style="width:34px"><input type="checkbox" id="all" aria-label="Выбрать все"></th>'
             f'{head}<th>Способ</th><th>Действия</th></tr></thead><tbody>{"".join(trs)}</tbody></table></div>'
             if trs else '<div class="card empty"><b>Заказов за период нет</b>Как только клиент загрузит документ, он появится здесь и в отчёте. Проверьте период или сбросьте фильтр.</div>')
    top_rows = "".join(f'<div class="prow"><span class="fname" style="max-width:52%">{esc(n)}</span><span class="spacer"></span>'
                       f'<b>{v["sheets"]} лист.</b><span style="color:var(--mu)">{money(v["total"])} ₽</span></div>' for n,v in tops)
    tg_ok = bool(g("TG_TOKEN") and g("TG_CHAT"))
    fields = "".join(f'<div class="fitem"><label for="f-{k}">{lbl}</label>'
                     f'<input id="f-{k}" type="{t}" data-set="{k}" data-bind="{k}" value="{esc(v)}"{" min=1 max=100000" if t=="number" else ""}>'
                     f'<div class="hint">{hint}</div></div>'
                     for k,lbl,t,v,hint in (("price","Цена за лист, ₽","number",SET["price"],"Применяется к новым заказам сразу"),
                                            ("max_sheets","Максимум листов на заказ","number",SET["max_sheets"],"Защита от неподъёмных заказов"),
                                            ("alert_min","Тревога «оплачено, не напечатано», мин","number",SET["alert_min"],"Порог уведомления владельцу"),
                                            ("watch_sec","Сверка с ЮKassa, сек","number",SET["watch_sec"],"Минимум 15 секунд"),
                                            ("office","Адрес офиса","text",SET["office"],"Показывается клиентам на сайте")))
    switches = "".join(f'<div class="fitem"><label>{lbl}</label><label class="sw">'
                       f'<input type="checkbox" data-set="{k}" data-bind="{k}"{" checked" if SET[k] else ""}>'
                       f'<span class="tr"></span><b>{"Включено" if SET[k] else "Выключено"}</b></label>'
                       f'<div class="hint">{hint}</div></div>'
                       for k,lbl,hint in (("card","Приём банковских карт","Кнопка «Оплатить картой» на подтверждении"),
                                          ("sbp","Приём СБП","Кнопка «Оплатить через СБП»"),
                                          ("autorefund","Автовозврат при ошибке печати","Выключайте, только если возвращаете вручную"),
                                          ("notify","Уведомления владельцу","Telegram об оплатах, печати и сбоях"),
                                          ("maintenance","Режим обслуживания","Сайт показывает заглушку, оплата закрыта")))
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>PrintBridge — управление и отчёт</title>
<style>{CSS}</style></head><body class="adm"><div class="adm">
<div class="adm-top"><div class="in">
<span class="brand"><span class="dots"><i></i><i></i><i></i><i></i></span>PrintBridge<span style="color:var(--mu);font-weight:600">· админка</span></span>
<span class="spacer"></span>
<span class="pill {'on' if online else 'off'}" id="agent"><i></i><span id="agent-t">{'Агент на связи' if online else 'Агент не на связи'}</span></span>
<span class="pill {'on' if tg_ok else 'mute'}"><i></i>{'Telegram' if tg_ok else 'Telegram не настроен'}</span>
<button class="btn sm gh" id="refresh">Обновить</button>
<button class="btn sm gh" id="logout">Выйти</button></div></div>
<div class="rail"><div class="in">
<div class="ctl"><label>Цена за лист</label><div class="step">
<button data-step="price" data-dir="-1" aria-label="Меньше">−</button>
<input type="number" data-set="price" data-bind="price" value="{SET['price']}" min="1" max="10000" aria-label="Цена за лист">
<button data-step="price" data-dir="1" aria-label="Больше">+</button></div></div>
<div class="ctl"><label>Максимум листов</label><div class="step">
<button data-step="max_sheets" data-dir="-10" aria-label="Меньше">−</button>
<input type="number" data-set="max_sheets" data-bind="max_sheets" value="{SET['max_sheets']}" min="1" max="100000" aria-label="Максимум листов">
<button data-step="max_sheets" data-dir="10" aria-label="Больше">+</button></div></div>
<div class="ctl"><label>Тревога, мин</label><input type="range" data-set="alert_min" data-bind="alert_min" value="{SET['alert_min']}" min="1" max="60" aria-label="Порог тревоги"><div class="val"><span data-show="alert_min">{SET['alert_min']}</span> мин</div></div>
<div class="ctl"><label>Сверка, сек</label><input type="range" data-set="watch_sec" data-bind="watch_sec" value="{SET['watch_sec']}" min="15" max="600" step="5" aria-label="Интервал сверки"><div class="val"><span data-show="watch_sec">{SET['watch_sec']}</span> с</div></div>
<div class="ctl"><label>Карты</label><label class="sw"><input type="checkbox" data-set="card" data-bind="card"{' checked' if SET['card'] else ''}><span class="tr"></span></label></div>
<div class="ctl"><label>СБП</label><label class="sw"><input type="checkbox" data-set="sbp" data-bind="sbp"{' checked' if SET['sbp'] else ''}><span class="tr"></span></label></div>
<div class="ctl"><label>Автовозврат</label><label class="sw"><input type="checkbox" data-set="autorefund" data-bind="autorefund"{' checked' if SET['autorefund'] else ''}><span class="tr"></span></label></div>
<div class="ctl"><label>Обслуживание</label><label class="sw"><input type="checkbox" data-set="maintenance" data-bind="maintenance"{' checked' if SET['maintenance'] else ''}><span class="tr"></span></label></div>
<div class="ctl"><label>ЮKassa</label><button class="btn sm" id="reconcile">Сверить оплаты</button></div>
<div class="ctl"><label>Сброс</label><button class="btn sm gh" id="reset-settings">По умолчанию</button></div>
</div></div>
<div class="adm-wrap">
<div class="tabs" role="tablist">
<button class="tab" role="tab" data-tab="report" aria-selected="true">Отчёт<span class="bdg" id="pbad" style="display:none">0</span></button>
<button class="tab" role="tab" data-tab="orders" aria-selected="false">Заказы и управление</button>
<button class="tab" role="tab" data-tab="settings" aria-selected="false">Настройки и диагностика</button>
<span class="spacer"></span><span class="pill mute" id="queue-t">В очереди: {qq['paid']} к печати</span>
<span class="pill mute">обновлено <span id="upd">{msk(time.time(),'%H:%M:%S')}</span></span></div>
<section data-panel="report">
<div class="toolbar">{per}<span class="spacer"></span>
<a class="btn sm" href="/admin/report.csv?days={days}">Отчёт CSV</a>
<a class="btn sm gh" href="/admin/orders.csv?days={days}">Заказы CSV</a></div>
{prob_html}
<div class="grid kpis">
{kpi_card('c1','Выручка',money(agg['revenue'])+' ₽','нетто после возвратов '+money(agg['net'])+' ₽',rev,'revenue','#00A3C4')}
{kpi_card('c2','Напечатано листов',agg['sheets'],'оплаченных листов А4',sh,'sheets','#E6007E')}
{kpi_card('c3','Оплачено заказов',agg['paid'],'создано '+str(agg['created']),pd,'paid','#FFC400')}
{kpi_card('c4','Средний чек',money(agg['avg'])+' ₽','печать закрыта '+str(agg['conv_print'])+'%',pr,'avg','#12B76A')}
{kpi_card('c5','Возвраты',money(agg['refund_sum'])+' ₽',str(agg['refunded'])+' возвратов',[agg['refund_sum']]*max(2,len(series)),'refund_sum','#F04438')}
{kpi_card('c6','Конверсия в оплату',str(agg['conv_pay'])+' %','создано → оплачено',pd,'conv_pay','#2E90FA')}
</div>
<div class="card" style="margin-top:12px"><h2 class="sec" style="margin-top:0">Выручка по дням, ₽</h2>{svg_bars(series)}</div>
<div class="grid two" style="margin-top:12px">
<div class="card"><h2 class="sec" style="margin-top:0">Воронка заказа</h2>{svg_funnel(agg['created'],agg['paid'],agg['printed'])}
<div style="color:var(--mu);font-size:12px;margin-top:10px">Оплата → печать: {agg['conv_print']}%. Ниже 90 — смотрите блок «Требуют внимания».</div></div>
<div class="card"><h2 class="sec" style="margin-top:0">Способы оплаты</h2>
<div style="display:flex;gap:14px;align-items:center;flex-wrap:wrap">{svg_donut(agg['card'],agg['sbp'])}
<div class="legend"><span class="lg"><i style="background:#00A3C4"></i>Карта — <b>{agg['card']}</b></span>
<span class="lg"><i style="background:#FFC400"></i>СБП — <b>{agg['sbp']}</b></span>
<span style="color:var(--mu);font-size:12px">СБП дешевле эквайринга — выгодно предлагать первым.</span></div></div></div></div>
<div class="grid two" style="margin-top:12px">
<div class="card"><h2 class="sec" style="margin-top:0">Часы загрузки, МСК</h2>{svg_hours(hours)}
<div style="color:var(--mu);font-size:12px;margin-top:8px">Когда приходят клиенты — в эти часы держите принтер включённым.</div></div>
<div class="card"><h2 class="sec" style="margin-top:0">Частые документы</h2>{top_rows or '<div class="empty" style="padding:18px 0">Пока нет оплаченных заказов за период.</div>'}</div></div>
</section>
<section data-panel="orders" hidden>
<div class="toolbar">
<input class="fld" id="q" placeholder="Поиск по файлу или ID (клавиша /)" value="{esc(q)}" aria-label="Поиск">
<form method="get" style="display:flex;gap:8px;flex-wrap:wrap">
<input type="hidden" name="days" value="{days}">
<select class="fld" name="status" aria-label="Статус"><option value="all">Все статусы</option>{st_opts}</select>
<select class="fld" name="sort" aria-label="Сортировка">
<option value="ts"{' selected' if sort=='ts' else ''}>По времени</option>
<option value="total"{' selected' if sort=='total' else ''}>По сумме</option>
<option value="sheets"{' selected' if sort=='sheets' else ''}>По листам</option>
<option value="name"{' selected' if sort=='name' else ''}>По имени</option></select>
<select class="fld" name="dir" aria-label="Направление">
<option value="desc"{' selected' if direction=='desc' else ''}>Убыв.</option>
<option value="asc"{' selected' if direction=='asc' else ''}>Возр.</option></select>
<button class="btn sm pri">Применить</button></form>
<span class="spacer"></span><span class="pill mute">{len(rs)} заказов</span></div>
<div class="bulk" id="bulk"><b>Выбрано: <span id="bn">0</span></b>
<button class="btn sm" data-bulk="reprint">Повторить печать</button>
<button class="btn sm gh" data-bulk="cancel">Отменить неоплаченные</button>
<button class="btn sm gh" data-bulk="done">Отметить напечатанными</button>
<button class="btn sm danger" data-bulk="refund">Вернуть деньги</button>
<button class="btn sm danger" data-bulk="delete">Удалить</button></div>
{table}
</section>
<section data-panel="settings" hidden>
<h2 class="sec">Правила сервиса</h2><div class="form-grid">{fields}</div>
<h2 class="sec">Переключатели</h2><div class="form-grid">{switches}</div>
<div class="grid two" style="margin-top:12px">
<div class="card"><h2 class="sec" style="margin-top:0">Уведомления владельцу</h2>
<div class="diag"><div><span>Telegram-бот</span><b>{'настроен' if tg_ok else 'не настроен'}</b></div>
<div><span>Порог тревоги</span><b><span data-show="alert_min">{SET['alert_min']}</span> мин</b></div>
<div><span>Сверка с ЮKassa</span><b>каждые <span data-show="watch_sec">{SET['watch_sec']}</span> с</b></div></div>
<div style="margin-top:12px"><button class="btn pri" id="notify-test">Отправить тестовое уведомление</button></div>
<div style="color:var(--mu);font-size:12px;margin-top:10px">Приходят: оплата, печать, ошибка печати, возврат, «оплачено но не напечатано», «оплата без заказа».</div></div>
<div class="card"><h2 class="sec" style="margin-top:0">Диагностика</h2><div class="diag">
<div><span>Агент печати</span><b>{'на связи' if online else 'нет связи'}</b></div>
<div><span>Последний отклик</span><b>{msk(last) if last else 'не было'}</b></div>
<div><span>Ожидают оплаты</span><b>{qq['awaiting_payment']}</b></div>
<div><span>Оплачено, в очереди</span><b>{qq['paid']}</b></div>
<div><span>Печатается</span><b>{qq['printing']}</b></div>
<div><span>Режим оплаты</span><b>{esc(g('PAYMENT_MODE','—'))}</b></div>
<div><span>Каталог данных</span><b style="font-size:11px">{esc(str(data_dir()))}</b></div>
<div><span>Событий в отчёте</span><b>{len(LEDGER['events'])}</b></div></div>
<div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap">
<button class="btn sm" onclick="document.getElementById('reconcile').click()">Сверить оплаты</button>
<form method="post" action="/admin/pin" style="display:flex;gap:8px;flex-wrap:wrap">
<input class="fld" name="newpin" placeholder="Новый PIN (пусто = выключить)" aria-label="Новый PIN">
<button class="btn sm gh">Сменить PIN</button></form></div>
<div style="color:var(--mu);font-size:12px;margin-top:10px">PIN сейчас: <b>{'включён' if g('PIN') else 'отключён'}</b>. На постоянном хостинге история и настройки перестанут теряться при перезапуске.</div></div></div>
</section></div>
<div class="toasts" id="toasts" aria-live="polite"></div>
<div class="modal" id="modal" role="dialog" aria-modal="true"><div class="box">
<h3 id="mt"></h3><p id="mp"></p><div class="row"><button class="btn gh" id="mno">Отмена</button>
<button class="btn danger" id="mok">Подтвердить</button></div></div></div>
<script>{JS}</script></div></body></html>"""

JS = """
(function(){
var $=function(s,r){return (r||document).querySelector(s)};
var $$=function(s,r){return Array.prototype.slice.call((r||document).querySelectorAll(s))};
function toast(msg,kind,undo){
  var w=$('#toasts'),t=document.createElement('div');t.className='toast '+(kind||'');
  var s=document.createElement('span');s.textContent=msg;t.appendChild(s);
  if(undo){var b=document.createElement('button');b.textContent='Отменить';b.onclick=function(){undo();t.remove()};t.appendChild(b)}
  w.appendChild(t);setTimeout(function(){t.style.opacity='0';setTimeout(function(){t.remove()},300)},undo?7000:4200);
}
function post(url,body){
  return fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})})
   .then(function(r){if(r.status===401){location.href='/admin';throw new Error('auth')}return r.json()});
}
var tabs=$$('.tab');
function pick(id){tabs.forEach(function(t){t.setAttribute('aria-selected',String(t.dataset.tab===id))});
  $$('section[data-panel]').forEach(function(s){s.hidden=s.dataset.panel!==id});
  try{localStorage.setItem('pb_tab',id)}catch(e){}}
tabs.forEach(function(t){t.onclick=function(){pick(t.dataset.tab)}});
var saved=null;try{saved=localStorage.getItem('pb_tab')}catch(e){}
pick((location.hash||'').replace('#','')||saved||'report');
var timer=null;
function push(patch){
  clearTimeout(timer);
  timer=setTimeout(function(){
    post('/admin/settings',patch).then(function(d){
      if(!d.ok){toast('Не сохранено','bad');return}
      toast('Настройки применены','ok');
      $$('[data-bind]').forEach(function(el){var k=el.dataset.bind;if(!(k in d.settings))return;
        if(el.type==='checkbox')el.checked=!!d.settings[k];else if(el.value!=String(d.settings[k]))el.value=d.settings[k]});
      $$('[data-show]').forEach(function(el){var k=el.dataset.show;if(k in d.settings)el.textContent=d.settings[k]});
      $$('.sw b').forEach(function(b){var i=b.parentNode.querySelector('input');if(i)b.textContent=i.checked?'Включено':'Выключено'});
    }).catch(function(){toast('Сервер недоступен','bad')});
  },350);
}
$$('[data-set]').forEach(function(el){
  el.addEventListener(el.type==='checkbox'?'change':'input',function(){
    var v=el.type==='checkbox'?el.checked:el.value;var p={};p[el.dataset.set]=v;push(p);
    $$('[data-set="'+el.dataset.set+'"]').forEach(function(o){if(o!==el){if(o.type==='checkbox')o.checked=!!v;else o.value=v}});
    $$('[data-show="'+el.dataset.set+'"]').forEach(function(o){o.textContent=v});
  });
});
$$('[data-step]').forEach(function(b){b.onclick=function(){
  var el=$('[data-set="'+b.dataset.step+'"]');var d=parseInt(b.dataset.dir,10);
  var mn=parseInt(el.min||1,10),mx=parseInt(el.max||99999,10);
  el.value=Math.max(mn,Math.min(mx,(parseInt(el.value||0,10)||0)+d));el.dispatchEvent(new Event('input'));
}});
$('#reset-settings').onclick=function(){post('/admin/settings/reset',{}).then(function(){toast('Значения по умолчанию','ok');setTimeout(function(){location.reload()},600)})};
$('#reconcile').onclick=function(){var b=this;b.disabled=true;b.textContent='Сверяю…';
  post('/admin/reconcile',{}).then(function(d){toast('Найдено оплат: '+d.found,'ok');refresh()})
   .catch(function(){toast('ЮKassa не ответила','bad')}).then(function(){b.disabled=false;b.textContent='Сверить оплаты'})};
var tn=$('#notify-test');
if(tn)tn.onclick=function(){post('/admin/notify-test',{}).then(function(d){toast(d.ok?'Тестовое уведомление отправлено':('Ошибка: '+d.msg),d.ok?'ok':'bad')})};
var search=$('#q');
if(search){search.addEventListener('input',function(){var v=(search.value||'').toLowerCase();
  $$('#tbl tbody tr').forEach(function(tr){tr.style.display=!v||tr.dataset.s.indexOf(v)>-1?'':'none'})});}
document.addEventListener('keydown',function(e){
  if(e.key==='/'&&search&&document.activeElement!==search){e.preventDefault();search.focus()}
  if(e.key==='Escape')$('#modal').classList.remove('on');});
var sel={};
function ids(){return Object.keys(sel)}
function sync(){var n=ids().length;var b=$('#bulk');if(b){b.classList.toggle('on',n>0);$('#bn').textContent=n}
  $$('#tbl tbody tr').forEach(function(tr){tr.classList.toggle('sel',!!sel[tr.dataset.jid])});
  var all=$('#all'),boxes=$$('.pickbox');if(all)all.checked=boxes.length>0&&boxes.every(function(x){return x.checked})}
var all=$('#all');
if(all)all.onchange=function(){var v=this.checked;$$('.pickbox').forEach(function(b){b.checked=v;if(v)sel[b.dataset.jid]=1;else delete sel[b.dataset.jid]});sync()};
$$('.pickbox').forEach(function(b){b.onchange=function(){if(b.checked)sel[b.dataset.jid]=1;else delete sel[b.dataset.jid];sync()}});
function confirmBox(title,text){return new Promise(function(res){var m=$('#modal');
  $('#mt').textContent=title;$('#mp').textContent=text;m.classList.add('on');
  $('#mok').onclick=function(){m.classList.remove('on');res(true)};
  $('#mno').onclick=function(){m.classList.remove('on');res(false)}})}
function setState(tr,state,label,tone){var c=tr?$('.st',tr):null;if(c){c.className='st '+tone;c.textContent=label}
  if(tr){tr.classList.remove('flash');void tr.offsetWidth;tr.classList.add('flash')}}
function act(jid,action,tr){
  var run=function(){post('/admin/action/'+jid,{action:action}).then(function(d){
    if(!d.ok){toast(d.msg||'Не получилось','bad');return}
    if(tr&&d.state)setState(tr,d.state,d.ru,d.tone);
    if(action==='delete'&&tr)tr.remove();
    toast(d.msg||'Готово','ok',d.undo&&tr?function(){
      post('/admin/action/'+jid,{action:'restore',state:d.undo}).then(function(r){
        if(r.ok){setState(tr,r.state,r.ru,r.tone);toast('Действие отменено','ok')}})}:null);
    refresh();}).catch(function(){toast('Сервер недоступен','bad')})};
  if(action==='refund'||action==='delete'){
    confirmBox(action==='refund'?'Вернуть деньги клиенту?':'Удалить заказ из истории?',
      action==='refund'?'Сумма уйдёт на ту же карту или СБП. Отменить возврат нельзя.':'Запись исчезнет из таблицы. Действие необратимо.')
     .then(function(ok){if(ok)run()});
  } else run();
}
$$('[data-act]').forEach(function(b){b.onclick=function(){act(b.dataset.jid,b.dataset.act,b.closest('tr'))}});
$$('[data-bulk]').forEach(function(b){b.onclick=function(){
  var list=ids();if(!list.length)return;var a=b.dataset.bulk;
  var go=function(){post('/admin/bulk',{ids:list,action:a}).then(function(d){
    toast('Обработано: '+d.done+' из '+list.length,d.done?'ok':'warn');sel={};setTimeout(function(){location.reload()},700)})};
  if(a==='refund'||a==='delete'){confirmBox('Массовое действие','Затронет заказов: '+list.length+'. Продолжить?').then(function(ok){if(ok)go()})}
  else go();}});
function refresh(){fetch('/admin/stats.json').then(function(r){return r.json()}).then(function(d){
  $$('[data-kpi]').forEach(function(el){var k=el.dataset.kpi;if(k in d.kpi)el.textContent=d.kpi[k]});
  var p=$('#agent');if(p){p.className='pill '+(d.agent.online?'on':'off');$('#agent-t').textContent=d.agent.online?'Агент на связи':'Агент не на связи'}
  $('#queue-t').textContent='В очереди: '+d.queue.paid+' к печати';
  var badge=$('#pbad');if(badge){if(d.problems.length){badge.textContent=d.problems.length;badge.style.display=''}else badge.style.display='none'}
  $('#upd').textContent=d.time;}).catch(function(){})}
setInterval(refresh,15000);refresh();
$('#refresh').onclick=function(){location.reload()};
$('#logout').onclick=function(){location.href='/admin/logout'};
})();
"""

def backfill():
    """Первый запуск: переносим уже существующие заказы в отчёт, чтобы он не был пустым."""
    if LEDGER["events"]: return
    for jid, j in (g("JOBS", {}) or {}).items():
        if not isinstance(j, dict): continue
        c = float(j.get("created") or time.time()); st = j.get("state")
        event(jid, "created", j, c)
        if st in ("paid","printing","done","error","refunding","refunded","refund_failed"):
            event(jid, "paid", j, float(j.get("paid_at") or c))
        if st == "done": event(jid, "printed", j, float(j.get("printed_at") or c))
        if st in ("refunded","refunding"): event(jid, "refunded", j, float(j.get("refunded_at") or c))
        if st == "canceled": event(jid, "canceled", j, c)
        if st == "error": event(jid, "error", j, c)
        SEEN[jid] = st
    flush_ledger()

def install(app, globs):
    global APP, G, _INSTALLED
    if _INSTALLED: return
    APP, G = app, globs
    load_settings(); load_ledger(); backfill()
    ORIG["notify"] = g("notify"); ORIG["refund"] = g("refund_job")
    apply_settings()

    def take(path, method):
        keep, found = [], None
        for r in APP.router.routes:
            if getattr(r,"path",None)==path and method in (getattr(r,"methods",set()) or set()) and found is None:
                found = r.endpoint; continue
            keep.append(r)
        APP.router.routes[:] = keep
        return found

    old_home = take("/","GET")
    old_pay = take("/pay/{jid}","POST")
    old_confirm = take("/confirm/{jid}","GET")
    take("/admin/panel","GET")

    def maint_page():
        return HTMLResponse('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Технические работы</title>'
            '<style>'+CSS+'</style></head><body class="adm"><div class="adm-wrap" style="padding-top:14vh">'
            '<div class="card" style="max-width:520px;margin:0 auto;text-align:center">'
            '<span class="brand" style="justify-content:center"><span class="dots"><i></i><i></i><i></i><i></i></span>PrintBridge</span>'
            '<h2 class="sec">Печать временно недоступна</h2>'
            '<p style="color:var(--mu)">Обслуживаем принтер. Уже оплаченные заказы будут напечатаны, либо деньги вернутся автоматически.</p>'
            '<p style="color:var(--mu);font-size:13px">'+esc(SET.get("office") or "")+'</p>'
            '<a class="btn pri" href="/offer">Оферта</a> <a class="btn gh" href="/contacts">Контакты</a>'
            '</div></div></body></html>', status_code=503)

    def home_wrapped(request: Request):
        if SET.get("maintenance"): return maint_page()
        if callable(old_home):
            try: return old_home(request)
            except TypeError: return old_home()
        return HTMLResponse("PrintBridge")

    def pay_wrapped(jid: str, ct: str = Form(...), method: str = Form("card")):
        if SET.get("maintenance"): return maint_page()
        if method=="sbp" and not SET.get("sbp"):
            return HTMLResponse('<div style="font:16px sans-serif;padding:24px">Оплата через СБП временно отключена. Выберите карту. <a href="/">На главную</a></div>')
        if method=="card" and not SET.get("card"):
            return HTMLResponse('<div style="font:16px sans-serif;padding:24px">Оплата картой временно отключена. Выберите СБП. <a href="/">На главную</a></div>')
        jobs = g("JOBS",{}) or {}
        if jid in jobs and isinstance(jobs[jid],dict):
            jobs[jid]["method"]=method; g("save_history",lambda:None)()
        return old_pay(jid, ct, method)

    def confirm_wrapped(jid: str, ct: str = ""):
        r = old_confirm(jid, ct)
        try: t = getattr(r,"body",b"").decode("utf-8")
        except Exception: return r
        if not SET.get("card"):
            t = t.replace('<button class="btn btn-pay" name="method" value="card">💳 Оплатить картой</button>','')
        if not SET.get("sbp"):
            t = t.replace('<button class="btn btn-sbp" name="method" value="sbp">📱 Оплатить через СБП</button>','')
        return HTMLResponse(t, status_code=getattr(r,"status_code",200))

    def panel(request: Request, days: int = 7, q: str = "", status: str = "all", sort: str = "ts", dir: str = "desc"):
        try: guard(request)
        except HTTPException: return RedirectResponse("/admin", status_code=303)
        return HTMLResponse(panel_html(days,q,status,sort,"asc" if dir=="asc" else "desc"))

    async def settings_save(request: Request):
        guard(request)
        try: d = await request.json()
        except Exception: d = {}
        num = {"price":(1,100000),"max_sheets":(1,100000),"alert_min":(1,240),"watch_sec":(15,3600)}
        for k,v in (d or {}).items():
            if k in num:
                try: iv=int(float(v))
                except Exception: continue
                lo,hi=num[k]; SET[k]=max(lo,min(hi,iv))
            elif k in ("card","sbp","maintenance","autorefund","notify"): SET[k]=bool(v)
            elif k=="office": SET[k]=str(v)[:200]
        if not SET["card"] and not SET["sbp"]: SET["card"]=True
        save_settings(); apply_settings()
        return JSONResponse({"ok":True,"settings":SET})

    async def settings_reset(request: Request):
        guard(request)
        global SET
        SET = defaults(); save_settings(); apply_settings()
        return JSONResponse({"ok":True,"settings":SET})

    async def reconcile_now(request: Request):
        guard(request)
        cnt = lambda: sum(1 for j in (g("JOBS",{}) or {}).values() if isinstance(j,dict) and j.get("state")=="paid")
        before = cnt(); f = g("reconcile_yookassa")
        if callable(f):
            try: f()
            except Exception as e: return JSONResponse({"ok":False,"found":0,"msg":str(e)[:120]})
        return JSONResponse({"ok":True,"found":max(0,cnt()-before)})

    async def notify_test(request: Request):
        guard(request)
        if not (g("TG_TOKEN") and g("TG_CHAT")):
            return JSONResponse({"ok":False,"msg":"нужен токен бота и chat_id"})
        try:
            g("notify")("✅ PrintBridge: тестовое уведомление из админки. Связь работает.")
            return JSONResponse({"ok":True})
        except Exception as e: return JSONResponse({"ok":False,"msg":str(e)[:120]})

    def do_action(jid, action, state=None):
        jobs = g("JOBS",{}) or {}; j = jobs.get(jid)
        if not isinstance(j,dict): return {"ok":False,"msg":"Заказ не найден"}
        prev = j.get("state")
        if action=="refund":
            if not j.get("payment_id"): return {"ok":False,"msg":"Нет ID платежа — верните в кабинете ЮKassa"}
            try: g("refund_job")(j)
            except Exception as e: return {"ok":False,"msg":str(e)[:140]}
        elif action=="reprint":
            j["state"]="paid"; j["alerted"]=False; j.pop("printed_at",None); j["paid_at"]=j.get("paid_at") or time.time()
        elif action=="done": j["state"]="done"; j["printed_at"]=time.time()
        elif action=="cancel": j["state"]="canceled"
        elif action=="restore": j["state"]=state or prev
        elif action=="delete":
            if prev not in ("canceled","awaiting_payment","refunded"):
                return {"ok":False,"msg":"Удалять можно только отменённые, неоплаченные или возвращённые"}
            jobs.pop(jid,None); SEEN.pop(jid,None); g("save_history",lambda:None)()
            return {"ok":True,"state":"deleted","ru":"Удалено","tone":"mute","msg":"Заказ удалён"}
        else: return {"ok":False,"msg":"Неизвестное действие"}
        g("save_history",lambda:None)()
        st = j.get("state")
        msgs = {"refund":"Возврат запущен","reprint":"Отправлено на печать заново","done":"Отмечено напечатанным",
                "cancel":"Заказ отменён","restore":"Состояние восстановлено"}
        return {"ok":True,"state":st,"ru":RU.get(st,st),"tone":TONE.get(st,"mute"),
                "undo":prev if action in ("reprint","done","cancel") else None,"msg":msgs.get(action,"Готово")}

    async def action(request: Request, jid: str):
        guard(request)
        try: d = await request.json()
        except Exception: d = {}
        return JSONResponse(do_action(jid,(d or {}).get("action",""),(d or {}).get("state")))

    async def bulk(request: Request):
        guard(request)
        try: d = await request.json()
        except Exception: d = {}
        done = 0
        for jid in ((d or {}).get("ids") or [])[:200]:
            if do_action(str(jid),(d or {}).get("action","")).get("ok"): done += 1
        return JSONResponse({"ok":True,"done":done})

    def stats(request: Request):
        guard(request)
        agg,_,_,_ = metrics(7); qq,problems = queue(); online,last = agent_online()
        return JSONResponse({"kpi":{"revenue":money(agg["revenue"])+" ₽","sheets":agg["sheets"],"paid":agg["paid"],
                                    "avg":money(agg["avg"])+" ₽","refund_sum":money(agg["refund_sum"])+" ₽",
                                    "conv_pay":str(agg["conv_pay"])+" %"},
                             "agent":{"online":online,"last":last},"queue":qq,"problems":problems[:12],
                             "time":msk(time.time(),"%H:%M:%S")})

    def report_csv(request: Request, days: int = 7):
        guard(request)
        _,keys = period(days); buf = io.StringIO(); w = csv.writer(buf, delimiter=";")
        w.writerow(["Дата","Создано","Оплачено","Напечатано","Возвратов","Выручка ₽","Возвращено ₽","Листов","Карта","СБП"])
        for k in keys:
            d = LEDGER["days"].get(k, blank_day())
            w.writerow([k,d["created"],d["paid"],d["printed"],d["refunded"],d["revenue"],d["refund_sum"],d["sheets"],d["card"],d["sbp"]])
        return Response("\ufeff"+buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition":f'attachment; filename="printbridge-report-{days}d.csv"'})

    def orders_csv(request: Request, days: int = 0, q: str = "", status: str = "all"):
        guard(request)
        buf = io.StringIO(); w = csv.writer(buf, delimiter=";")
        w.writerow(["Время МСК","ID","Файл","Страниц","Копий","Листов","Сумма ₽","Способ","Статус"])
        for r in rows(days,q,status):
            j = r["j"]
            w.writerow([msk(r["ts"],"%Y-%m-%d %H:%M"),r["jid"],r["name"],j.get("pages",""),j.get("copies",""),
                        r["sheets"],r["total"],"СБП" if r["method"]=="sbp" else ("Карта" if r["method"] else ""),
                        RU.get(r["state"],r["state"])])
        return Response("\ufeff"+buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition":'attachment; filename="printbridge-orders.csv"'})

    def logout():
        r = RedirectResponse("/admin", status_code=303); r.delete_cookie("pb_sess", path="/"); return r

    APP.add_api_route("/", home_wrapped, methods=["GET"], response_class=HTMLResponse)
    if callable(old_pay): APP.add_api_route("/pay/{jid}", pay_wrapped, methods=["POST"], response_class=HTMLResponse)
    if callable(old_confirm): APP.add_api_route("/confirm/{jid}", confirm_wrapped, methods=["GET"], response_class=HTMLResponse)
    APP.add_api_route("/admin/panel", panel, methods=["GET"], response_class=HTMLResponse)
    APP.add_api_route("/admin/settings", settings_save, methods=["POST"])
    APP.add_api_route("/admin/settings/reset", settings_reset, methods=["POST"])
    APP.add_api_route("/admin/reconcile", reconcile_now, methods=["POST"])
    APP.add_api_route("/admin/notify-test", notify_test, methods=["POST"])
    APP.add_api_route("/admin/action/{jid}", action, methods=["POST"])
    APP.add_api_route("/admin/bulk", bulk, methods=["POST"])
    APP.add_api_route("/admin/stats.json", stats, methods=["GET"])
    APP.add_api_route("/admin/report.csv", report_csv, methods=["GET"])
    APP.add_api_route("/admin/orders.csv", orders_csv, methods=["GET"])
    APP.add_api_route("/admin/logout", logout, methods=["GET"])
    threading.Thread(target=watcher, daemon=True).start()
    _INSTALLED = True
    print("admin_ui installed: report + control", flush=True)
