import os, uuid, shutil, subprocess, secrets, time, json, urllib.request, urllib.error, base64 as b64
import threading
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, Form, Request, Header, HTTPException, Body
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse
from urllib.parse import quote
from pypdf import PdfReader
from PIL import Image

DATA = Path(os.getenv("DATA_DIR", "/tmp/printbridge")); DATA.mkdir(parents=True, exist_ok=True)
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "mz8787@yandex.ru")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
AGENT_TOKEN = os.getenv("AGENT_TOKEN", "")
PIN = os.getenv("UPLOAD_PIN", "")
PRICE_PER_SHEET_RUB = int(os.getenv("PRICE_PER_SHEET_RUB", os.getenv("PRICE_PER_COPY_RUB", "15")))
PRICE_PER_COPY_RUB = PRICE_PER_SHEET_RUB  # совместимость со старым именем переменной
MAX_SHEETS = int(os.getenv("MAX_SHEETS", "200"))
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
ALERT_AFTER_MIN = int(os.getenv("ALERT_AFTER_MIN", "3"))
WATCH_EVERY_SEC = int(os.getenv("WATCH_EVERY_SEC", "60"))
AGENT_LAST_SEEN = 0.0
LOST_NOTIFIED = set()
PAYMENT_MODE = os.getenv("PAYMENT_MODE", "test")
OFFICE_ADDRESS = os.getenv("OFFICE_ADDRESS", "Московская область, г. Люберцы (адрес офиса)")
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "")
PUBLIC_URL = os.getenv("PUBLIC_URL", "https://printbridge-mn0g.onrender.com")
JOBS = {}
SESSIONS = set()
HISTORY_FILE = DATA / "history.json"
IMG = {".png",".jpg",".jpeg",".bmp",".gif",".tif",".tiff",".webp"}
app = FastAPI()

STATUSES_RU = {
    "awaiting_payment": "Ожидает оплаты",
    "paid": "Оплачено",
    "printing": "Печатается",
    "done": "Напечатано",
    "error": "Ошибка печати",
    "cancelled": "Отменено",
    "expired": "Истекло время оплаты",
    "refunding": "Возврат выполняется",
    "refunded": "Деньги возвращены",
    "refund_failed": "Возврат вручную",
}
STATUS_COLOR = {
    "awaiting_payment": "var(--muted)", "paid": "var(--cyan)", "printing": "var(--yellow)",
    "done": "var(--green)", "error": "var(--red)", "cancelled": "var(--muted)",
    "expired": "var(--muted)", "refunding": "var(--yellow)", "refunded": "var(--green)",
    "refund_failed": "var(--red)",
}

GH_TOKEN = os.getenv("GH_SYNC_TOKEN", "")
GH_REPO = os.getenv("GH_SYNC_REPO", "Mazemc1/Brand_rnd")
GH_PATH = os.getenv("GH_SYNC_PATH", ".printbridge/history.json")
_gh_sha = None

def _gh_req(method, url, body=None):
    req = urllib.request.Request(url, method=method)
    req.add_header("Authorization", "Bearer " + GH_TOKEN)
    req.add_header("Accept", "application/vnd.github+json")
    data = None
    if body is not None:
        data = json.dumps(body).encode(); req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, data=data, timeout=15) as r:
        return json.loads(r.read().decode())

def gh_load():
    global _gh_sha
    if not GH_TOKEN: return None
    try:
        d = _gh_req("GET", f"https://api.github.com/repos/{GH_REPO}/contents/{GH_PATH}")
        _gh_sha = d.get("sha")
        return json.loads(b64.b64decode(d["content"]).decode())
    except Exception:
        return None

def gh_save():
    global _gh_sha
    if not GH_TOKEN: return
    body = {"message": "printbridge: history sync", "branch": "main",
            "content": b64.b64encode(json.dumps(JOBS, ensure_ascii=False).encode()).decode()}
    if _gh_sha: body["sha"] = _gh_sha
    try:
        d = _gh_req("PUT", f"https://api.github.com/repos/{GH_REPO}/contents/{GH_PATH}", body)
        _gh_sha = d["content"]["sha"]
    except urllib.error.HTTPError:
        try:
            d0 = _gh_req("GET", f"https://api.github.com/repos/{GH_REPO}/contents/{GH_PATH}")
            body["sha"] = d0.get("sha")
            d = _gh_req("PUT", f"https://api.github.com/repos/{GH_REPO}/contents/{GH_PATH}", body)
            _gh_sha = d["content"]["sha"]
        except Exception: pass
    except Exception: pass

def save_history():
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(JOBS, f, ensure_ascii=False, indent=2)
    except Exception: pass
    gh_save()

def load_history():
    if HISTORY_FILE.exists():
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                JOBS.update(json.load(f))
        except Exception: pass
    if not JOBS:
        remote = gh_load()
        if remote: JOBS.update(remote)
load_history()

def _yk(method, path, body=None):
    req = urllib.request.Request("https://api.yookassa.ru/v3"+path, method=method)
    cred = b64.b64encode(f"{YOOKASSA_SHOP_ID}:{YOOKASSA_SECRET_KEY}".encode()).decode()
    req.add_header("Authorization", "Basic "+cred)
    req.add_header("Idempotence-Key", str(uuid.uuid4()))
    data = None
    if body is not None:
        data = json.dumps(body).encode(); req.add_header("Content-Type","application/json")
    with urllib.request.urlopen(req, data=data, timeout=20) as r:
        return json.loads(r.read().decode())

def refund_job(j):
    """Возврат оплаты за неоказанную услугу. Тестовый режим — просто помечаем."""
    if PAYMENT_MODE != "yookassa" or not j.get("payment_id"):
        j["state"] = "refunded"; j["refund_id"] = "test"; save_history(); return
    try:
        r = _yk("POST", "/refunds", {
            "payment_id": j["payment_id"],
            "amount": {"value": f"{j['total']}.00", "currency": "RUB"},
            "receipt": {
                "customer": {"email": j.get("email") or ADMIN_EMAIL},
                "items": [{
                    "description": "Возврат: услуга печати документа (лист A4)",
                    "quantity": str(j.get("sheets", max(1,j.get("pages",1))*j["copies"])),
                    "amount": {"value": f"{PRICE_PER_SHEET_RUB}.00", "currency": "RUB"},
                    "vat_code": 1,
                    "payment_mode": "full_payment",
                    "payment_subject": "service"
                }]
            },
        })
        j["refund_id"] = r.get("id", "")
        j["state"] = "refunded" if r.get("status") == "succeeded" else "refunding"
    except urllib.error.HTTPError as e:
        j["state"] = "refund_failed"; j["refund_msg"] = e.read().decode(errors="replace")[:300]
    except Exception as e:
        j["state"] = "refund_failed"; j["refund_msg"] = str(e)[:300]
    save_history()
    if j["state"] in ("refunded", "refunding"):
        notify(f"↩️ Возврат отправлен: {j['total']} ₽\n{j.get('name','')}")
    else:
        notify(f"🛑 АВТОВОЗВРАТ НЕ ПРОШЁЛ\n{j['total']} ₽\n{j.get('refund_msg','')[:200]}")

def notify(text):
    """Уведомление владельцу в Telegram. Без токена просто пишется в лог."""
    print("NOTIFY:", text.replace("\n", " | "), flush=True)
    if not (TG_TOKEN and TG_CHAT): return
    try:
        req = urllib.request.Request(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            data=json.dumps({"chat_id": TG_CHAT, "text": text, "disable_web_page_preview": True}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        print("notify err:", e, flush=True)

def _sheets(j):
    return j.get("sheets", max(1, j.get("pages", 1)) * j.get("copies", 1))

def reconcile_yookassa():
    """Вебхук может не дойти (Render спит) — добираем факт оплаты опросом API."""
    if PAYMENT_MODE != "yookassa": return
    try:
        r = _yk("GET", "/payments?status=succeeded&limit=20")
    except Exception as e:
        print("reconcile err:", e, flush=True); return
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 48*3600))
    for p in r.get("items", []):
        if (p.get("created_at") or "") < cutoff or not p.get("paid"): continue
        ra = (p.get("refunded_amount") or {}).get("value")
        if ra and float(ra) >= float(p["amount"]["value"]): continue   # уже возвращено — не шумим
        jid = (p.get("metadata") or {}).get("jid")
        if not jid: continue
        j = JOBS.get(jid)
        if j and j["state"] == "awaiting_payment":
            j["state"] = "paid"; j["payment_id"] = p["id"]; j["paid_at"] = time.time(); save_history()
            notify(f"💰 Оплата найдена опросом ЮKassa (вебхук не дошёл)\n{j['name']} — {_sheets(j)} лист. — {j['total']} ₽\nЗаказ {jid} отправлен на печать")
        elif not j and p["id"] not in LOST_NOTIFIED:
            LOST_NOTIFIED.add(p["id"])
            notify(f"❗ ОПЛАЧЕНО, НО ЗАКАЗА НЕТ НА СЕРВЕРЕ\n{p['amount']['value']} ₽, платёж {p['id']}\nЗаказ {jid} потерян при перезапуске. Верните деньги в кабинете ЮKassa.")

def watchdog():
    while True:
        try:
            reconcile_yookassa()
            now = time.time()
            for k, j in list(JOBS.items()):
                if j["state"] in ("paid", "printing"):
                    age = (now - j.get("paid_at", j.get("created", now))) / 60
                    if age >= ALERT_AFTER_MIN and not j.get("alerted"):
                        j["alerted"] = True; save_history()
                        off = (now - AGENT_LAST_SEEN) > 180
                        tail = "Агент/принтер НЕ на связи — проверьте компьютер у принтера." if off else "Агент на связи, печать не завершена — проверьте принтер: бумага, дубликат драйвера."
                        notify(f"⚠️ ОПЛАЧЕНО, НО НЕ НАПЕЧАТАНО {int(age)} мин\n{j['name']} — {j['total']} ₽\nЗаказ {k}\n{tail}")
                if j["state"] == "refund_failed" and not j.get("alerted_refund"):
                    j["alerted_refund"] = True; save_history()
                    notify(f"🛑 АВТОВОЗВРАТ НЕ ПРОШЁЛ\nЗаказ {k}, {j['total']} ₽\n{j.get('refund_msg','')[:200]}\nВерните вручную в кабинете ЮKassa.")
        except Exception as e:
            print("watchdog err:", e, flush=True)
        time.sleep(WATCH_EVERY_SEC)

CSS = """
:root{--paper:#f5f2ea;--surface:#fffdf7;--ink:#191b21;--muted:#6d7078;--line:#e2dccd;
--cyan:#0092b8;--magenta:#d92b74;--yellow:#eab308;--green:#178a51;--red:#c93b3b;--blue:#2563eb}
*{box-sizing:border-box}
html{scrollbar-color:var(--ink) var(--paper);scrollbar-width:thin}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-track{background:var(--paper)}
::-webkit-scrollbar-thumb{background:#c9c2b0;border-radius:6px;border:2px solid var(--paper)}
::-webkit-scrollbar-thumb:hover{background:var(--cyan)}
body{margin:0;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;color:var(--ink);
background:var(--paper);background-image:radial-gradient(600px 300px at 8% -5%,rgba(0,146,184,.10),transparent 60%),
radial-gradient(600px 300px at 95% 0%,rgba(217,43,116,.08),transparent 60%),
radial-gradient(500px 260px at 50% 110%,rgba(234,179,8,.10),transparent 60%);
background-attachment:fixed;padding:76px 16px 40px;line-height:1.5}
.wrap{max-width:680px;margin:0 auto}
header{position:fixed;top:0;left:0;right:0;height:56px;z-index:50;display:flex;align-items:center;gap:12px;
padding:0 14px;background:rgba(245,242,234,.88);backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}
.back{display:inline-flex;align-items:center;gap:6px;text-decoration:none;color:var(--ink);font-weight:600;
font-size:14px;padding:8px 12px;border:1px solid var(--line);border-radius:10px;background:var(--surface);
transition:transform .12s,box-shadow .12s,border-color .12s}
.back:hover{border-color:var(--cyan);box-shadow:0 2px 10px rgba(0,146,184,.18);transform:translateY(-1px)}
.logo{display:flex;align-items:center;gap:8px;font-weight:800;letter-spacing:.2px;font-size:17px}
.dots{display:inline-flex;gap:3px}
.dots i{width:9px;height:9px;border-radius:50%;display:block}
.dots i:nth-child(1){background:var(--cyan)}.dots i:nth-child(2){background:var(--magenta)}
.dots i:nth-child(3){background:var(--yellow)}.dots i:nth-child(4){background:var(--ink)}
.pricechip{margin-left:auto;font-size:12px;font-weight:700;color:var(--ink);background:var(--surface);
border:1px solid var(--line);border-radius:999px;padding:5px 10px;white-space:nowrap}
h1,h2{line-height:1.2;margin:.2em 0 .6em}
h2{font-size:24px}
.card{position:relative;background:var(--surface);border:1px solid var(--line);border-radius:14px;
padding:20px;margin:14px 0;box-shadow:0 1px 0 rgba(25,27,33,.04),0 10px 30px -18px rgba(25,27,33,.25);
animation:rise .45s cubic-bezier(.2,.7,.2,1) both}
.card::before,.card::after{content:"";position:absolute;width:14px;height:14px;pointer-events:none}
.card::before{top:-5px;left:-5px;border-top:2px solid var(--cyan);border-left:2px solid var(--cyan)}
.card::after{bottom:-5px;right:-5px;border-bottom:2px solid var(--magenta);border-right:2px solid var(--magenta)}
@keyframes rise{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
label{display:block;font-size:13px;font-weight:700;color:var(--muted);margin:12px 0 4px;text-transform:uppercase;letter-spacing:.4px}
input,select{width:100%;font-size:16px;padding:12px;border:1px solid var(--line);border-radius:10px;background:#fff;color:var(--ink)}
input:focus,select:focus,button:focus-visible,a:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
.btn{display:block;width:100%;font-size:16px;font-weight:700;padding:14px;margin:10px 0 0;border:0;border-radius:12px;
cursor:pointer;color:#fff;background:var(--ink);transition:transform .12s,box-shadow .12s,filter .12s}
.btn:hover{transform:translateY(-1px);box-shadow:0 8px 20px -10px rgba(25,27,33,.5)}
.btn:active{transform:translateY(0) scale(.99)}
.btn-pay{background:linear-gradient(92deg,var(--cyan),var(--magenta))}
.btn-sbp{background:var(--green)}
.btn-ghost{background:transparent;color:var(--muted);border:1px solid var(--line)}
.btn-ghost:hover{color:var(--ink);border-color:var(--muted);box-shadow:none}
.btn-sm{display:inline-block;width:auto;font-size:13px;padding:7px 12px;margin:0;border-radius:8px}
.price{font-size:26px;font-weight:800;color:var(--green);margin:6px 0}
.chip{display:inline-flex;align-items:center;gap:8px;font-weight:700;font-size:14px;border:1px solid var(--line);
border-radius:999px;padding:6px 14px;background:#fff}
.chip i{width:9px;height:9px;border-radius:50%;background:currentColor;display:block}
.chip.live i{animation:pulse 1.1s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.35;transform:scale(.7)}}
.muted{color:var(--muted);font-size:14px}
.rows{display:grid;gap:6px;font-size:15px}
.rows div{display:flex;justify-content:space-between;gap:12px;border-bottom:1px dashed var(--line);padding:6px 0}
.rows div:last-child{border-bottom:0}
.tablewrap{overflow-x:auto;border:1px solid var(--line);border-radius:12px;background:#fff}
table{width:100%;border-collapse:collapse;font-size:13px;min-width:640px}
th{font-size:11px;text-transform:uppercase;letter-spacing:.5px;color:var(--muted);text-align:left}
th,td{padding:9px 10px;border-bottom:1px solid var(--line)}
tr:last-child td{border-bottom:0}
tbody tr:hover{background:rgba(0,146,184,.05)}
footer{margin-top:28px;border-top:1px solid var(--line);padding-top:14px;font-size:12px;color:var(--muted)}
footer a{color:var(--cyan)}
a{color:var(--cyan)}
.ok{color:var(--green);font-weight:700}.bad{color:var(--red);font-weight:700}.warn{color:var(--yellow);font-weight:700}
@media (max-width:520px){.pricechip{display:none}h2{font-size:21px}}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
"""
BACK = '<a class="back" href="/">← Назад</a>'
LOGO = '<span class="logo"><span class="dots"><i></i><i></i><i></i><i></i></span>PrintBridge</span>'

def esc(s):
    return str(s).replace("&","&amp;").replace("<","&lt;").replace(">","&gt;").replace('"',"&quot;")

def back_link(href=None):
    if href:
        return f'<a class="back" href="{href}">← Назад</a>'
    return BACK

def page(body, refresh=None, title="PrintBridge — печать документов", back=True, back_href=None, ret=None):
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    back_html = back_link(back_href) if back else ""
    q = f"?ret={quote(ret, safe='/?=&')}" if ret else ""
    return HTMLResponse(f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{meta}<title>{title}</title>
<style>{CSS}</style></head><body>
<header>{back_html}{LOGO}<span class="pricechip">{PRICE_PER_SHEET_RUB} ₽ / лист</span></header>
<div class="wrap">{body}
<footer><a href="/offer{q}">Оферта</a> · <a href="/contacts{q}">Контакты и реквизиты</a><br>
ИП Земцов Михаил Андреевич · ИНН 344347171324 · ОГРНИП 323508100340794</footer></div></body></html>""")

def to_pdf(src: Path, dst: Path):
    if src.suffix.lower()==".pdf":
        shutil.copy(src, dst); return
    if src.suffix.lower() in IMG:
        im=Image.open(src); im.convert("RGB").save(dst,"PDF"); return
    env=dict(os.environ, HOME="/tmp")
    prof = f"/tmp/lo_{uuid.uuid4().hex[:8]}"
    subprocess.run(["libreoffice", f"-env:UserInstallation=file://{prof}", "--headless","--convert-to","pdf","--outdir",str(dst.parent),str(src)],
                   env=env, timeout=120, check=True, capture_output=True)
    shutil.rmtree(prof, ignore_errors=True)
    made = dst.parent / (src.stem + ".pdf")
    if made.exists() and made!=dst: shutil.move(made, dst)

def count_pages(p):
    try: return len(PdfReader(str(p)).pages)
    except Exception: return 0

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    pin_field = '<label>PIN-код</label><input name="pin" type="password" required>' if PIN else ""
    c = request.cookies.get("pb_copies", "1")
    copies_val = c if c.isdigit() and 1 <= int(c) <= 20 else "1"
    email_val = esc(request.cookies.get("pb_email", ""))
    return page(f"""
<h2>Печать документов за минуту</h2>
<div class="card"><p class="price">{PRICE_PER_COPY_RUB} ₽ <span class="muted" style="font-size:14px;font-weight:600">за один лист А4</span></p>
<form method="post" action="/upload" enctype="multipart/form-data">
{pin_field}
<label>Документ (PDF, Word, Excel, фото)</label><input name="file" type="file" required>
<label>Количество копий</label><input name="copies" type="number" value="{copies_val}" min="1" max="20">
<p class="muted" style="font-size:12px;margin:6px 0 0">Стоимость = {PRICE_PER_SHEET_RUB} ₽ × страницы в документе × копии. Точную сумму покажем перед оплатой.</p>
<label>Email для чека</label><input name="email" type="email" required placeholder="you@mail.ru" value="{email_val}">
<button class="btn btn-pay">Далее — расчёт стоимости</button></form></div>
<p class="muted">Не напечаталось из-за сбоя? Деньги вернутся автоматически. Условия — в <a href="/offer">оферте</a>.</p>""", back=False)

@app.post("/", response_class=HTMLResponse)
@app.post("/upload", response_class=HTMLResponse)
def upload(pin: str = Form(""), copies: int = Form(1), email: str = Form(""), file: UploadFile = File(...)):
    if PIN and pin != PIN: return page('<div class="card"><p class="bad">Неверный PIN.</p></div>')
    jid = uuid.uuid4().hex[:10]
    src = DATA / f"{jid}_{file.filename}"
    with open(src,"wb") as f: shutil.copyfileobj(file.file, f)
    dst = DATA / f"{jid}.pdf"
    try:
        to_pdf(src, dst); pages = count_pages(dst)
    except Exception as e:
        return page(f'<div class="card"><p class="bad">Не удалось обработать файл: {e}</p><p class="muted">Попробуйте PDF или фото.</p></div>')
    copies = max(1, min(20, copies))
    pages = max(1, pages)                 # если счётчик страниц не сработал — считаем минимум 1 лист
    sheets = pages * copies               # реальное количество листов А4 к печати
    if sheets > MAX_SHEETS:
        return page(f'<div class="card"><p class="bad">Слишком большой заказ: {sheets} листов.</p>'
                    f'<p class="muted">Максимум {MAX_SHEETS} листов за один заказ. Уменьшите число копий или разделите файл на части.</p>'
                    f'<p><a href="/">← Вернуться к загрузке</a></p></div>')
    total = sheets * PRICE_PER_SHEET_RUB
    ct = secrets.token_hex(8)
    JOBS[jid] = {"name":file.filename,"copies":copies,"pages":pages,"sheets":sheets,"state":"awaiting_payment","ct":ct,
                 "pdf":str(dst),"total":total,"created":time.time(),"email":email.strip()}
    save_history()
    resp = RedirectResponse(f"/confirm/{jid}?ct={ct}", status_code=303)
    resp.set_cookie("pb_copies", str(copies), max_age=2592000, samesite="lax")
    resp.set_cookie("pb_email", email.strip(), max_age=2592000, samesite="lax")
    return resp

@app.get("/confirm/{jid}", response_class=HTMLResponse)
def confirm(jid: str, ct: str = ""):
    j = JOBS.get(jid)
    if not j or j["ct"] != ct:
        return page('<div class="card"><p class="bad">Заказ не найден или ссылка устарела.</p>'
                    '<p class="muted">Деньги не списаны. Загрузите документ заново.</p>'
                    '<p><a href="/">← К загрузке</a></p></div>', back_href="/")
    pages, copies, total = j["pages"], j["copies"], j["total"]
    sheets = j.get("sheets", pages * copies)
    st = j["state"]
    ret = quote(f"/confirm/{jid}?ct={ct}", safe="/?=&")
    if st == "awaiting_payment":
        actions = (f'<form method="post" action="/pay/{jid}"><input type="hidden" name="ct" value="{ct}">'
                   '<button class="btn btn-pay" name="method" value="card">💳 Оплатить картой</button>'
                   '<button class="btn btn-sbp" name="method" value="sbp">📱 Оплатить через СБП</button></form>'
                   f'<form method="post" action="/cancel/{jid}"><input type="hidden" name="ct" value="{ct}">'
                   '<button class="btn btn-ghost">Отмена</button></form>')
        hint = '<p class="muted" style="font-size:12px">«Назад» вернёт к загрузке: копии и email сохранятся, файл нужно выбрать заново.</p>'
    else:
        ru = STATUSES_RU.get(st, st); col = STATUS_COLOR.get(st, "var(--ink)")
        actions = (f'<p class="chip" style="color:{col}"><i></i>{ru}</p>'
                   f'<a href="/status/{jid}"><button class="btn btn-pay">Открыть статус заказа</button></a>')
        hint = '<p class="muted" style="font-size:12px">Заказ уже оформлен. «Назад» вернёт к загрузке нового документа.</p>'
    return page(f"""
<h2>Подтверждение заказа</h2>
<div class="card"><div class="rows">
<div><span>Документ</span><b>{esc(j['name'])}</b></div>
<div><span>Страниц в документе</span><b>{pages}</b></div>
<div><span>Копий</span><b>{copies}</b></div>
<div><span>Листов всего</span><b>{sheets}</b></div>
<div><span>Расчёт</span><b>{PRICE_PER_SHEET_RUB} ₽ × {sheets} лист.</b></div>
</div>
<p class="price">К оплате: {total} ₽</p>
{actions}
<p class="muted">Оплата принимается условиями <a href="/offer?ret={ret}">оферты</a>. Чек придёт на {esc(j.get('email') or 'ваш email')}.</p>
{hint}</div>""", back_href="/", ret=f"/confirm/{jid}?ct={ct}")

@app.post("/pay/{jid}", response_class=HTMLResponse)
def pay(jid: str, ct: str = Form(...), method: str = Form("card")):
    j = JOBS.get(jid)
    if not j or j["ct"]!=ct:
        return page('<div class="card"><p class="bad">Задание не найдено.</p></div>')
    if PAYMENT_MODE == "yookassa":
        try:
            payload = {
                "amount": {"value": f"{j['total']}.00", "currency": "RUB"},
                "capture": True,
                "confirmation": {"type": "redirect", "return_url": f"{PUBLIC_URL}/paid/{jid}"},
                "description": f"Печать документа: {j.get('sheets', max(1,j.get('pages',1))*j['copies'])} лист., {j['copies']} коп.",
                "metadata": {"jid": jid},
                "receipt": {
                    "customer": {"email": j.get("email") or ADMIN_EMAIL},
                    "items": [{
                        "description": "Услуга печати документа (лист A4)",
                        "quantity": str(j.get("sheets", max(1,j.get("pages",1))*j["copies"])),
                        "amount": {"value": f"{PRICE_PER_SHEET_RUB}.00", "currency": "RUB"},
                        "vat_code": 1, "payment_mode": "full_payment", "payment_subject": "service"
                    }]
                },
            }
            if method == "sbp":
                payload["payment_method_data"] = {"type": "sbp"}
            p = _yk("POST", "/payments", payload)
            j["payment_id"] = p["id"]; j["method"] = method; save_history()
            return RedirectResponse(p["confirmation"]["confirmation_url"], status_code=303)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:400]
            return page(f'<div class="card"><p class="bad">Ошибка создания платежа:</p><p class="muted">{detail}</p></div>')
        except Exception as e:
            return page(f'<div class="card"><p class="bad">Ошибка создания платежа: {e}</p></div>')
    if PAYMENT_MODE == "test":
        j["state"] = "paid"; save_history()
        return page(f'<div class="card"><p class="ok">✅ Тестовая оплата прошла.</p><p><a href="/status/{jid}">Статус печати</a></p></div>')
    order_id = f"pb-{jid}"
    return page(f'<div class="card"><p>Сумма: <b>{j["total"]} ₽</b></p><a href="/sberpay/{jid}?amount={j["total"]*100}&order={order_id}"><button class="btn btn-pay">Оплатить через Сбербанк</button></a></div>')

@app.get("/sberpay/{jid}")
def sberpay(jid: str, amount: int = 0, order: str = ""):
    return page(f'<div class="card"><h2>Оплата через Сбербанк</h2><p>Сумма: <b>{amount/100:.2f} ₽</b></p><p class="muted">Заказ {order}</p><form method="post" action="/webhook/sber"><input type="hidden" name="order_id" value="{order}"><input type="hidden" name="status" value="PAID"><button class="btn">Имитировать оплату</button></form></div>')

@app.post("/webhook/sber", response_class=HTMLResponse)
def sber_webhook(order_id: str = Form(...), status: str = Form(...)):
    jid = order_id.replace("pb-","") if order_id.startswith("pb-") else order_id
    j = JOBS.get(jid)
    if not j: return page('<div class="card"><p class="bad">Заказ не найден.</p></div>')
    if status.upper() == "PAID":
        j["state"] = "paid"; save_history()
        return page(f'<div class="card"><p class="ok">✅ Оплата получена.</p><p><a href="/status/{jid}">Статус печати</a></p></div>')
    return page('<div class="card"><p class="bad">Оплата не подтверждена.</p></div>')

@app.post("/cancel/{jid}", response_class=HTMLResponse)
def cancel(jid: str, ct: str = Form(...)):
    j = JOBS.get(jid)
    if not j or j["ct"]!=ct: return page('<div class="card"><p class="bad">Задание не найдено.</p></div>')
    j["state"] = "cancelled"; save_history()
    return page('<div class="card"><p>Заказ отменён.</p><a href="/">Новый документ</a></div>', back_href="/")

@app.get("/paid/{jid}", response_class=HTMLResponse)
def paid(jid: str):
    j = JOBS.get(jid)
    if not j: return page('<div class="card"><p class="bad">Заказ не найден.</p></div>')
    if j["state"] in ("paid","printing","done","refunding","refunded"):
        return RedirectResponse(f"/status/{jid}", status_code=303)
    pid = j.get("payment_id")
    if not pid: return page('<div class="card"><p class="bad">Платёж не найден.</p><a href="/">На главную</a></div>')
    try:
        p = _yk("GET", f"/payments/{pid}")
    except Exception as e:
        return page(f'<div class="card"><p class="warn">Проверяем платёж… ({esc(e)})</p></div>', refresh=5, back_href=f"/confirm/{jid}?ct={j['ct']}")
    if p.get("status")=="succeeded" and p.get("paid"):
        j["state"]="paid"; save_history()
        return RedirectResponse(f"/status/{jid}", status_code=303)
    if p.get("status")=="canceled":
        j["state"]="cancelled"; save_history()
        return page('<div class="card"><p class="bad">Платёж отменён.</p><a href="/">Новый заказ</a></div>')
    return page('<div class="card"><p class="chip live" style="color:var(--yellow)"><i></i>Ожидаем подтверждение оплаты…</p><p class="muted">Страница обновится сама. Не закрывайте её.</p></div>', refresh=5, back_href=f"/confirm/{jid}?ct={j['ct']}")

@app.get("/status/{jid}", response_class=HTMLResponse)
def status(jid: str):
    j = JOBS.get(jid)
    if not j: return page('<div class="card"><p class="bad">Заказ не найден.</p></div>')
    st = j["state"]; ru = STATUSES_RU.get(st, st); col = STATUS_COLOR.get(st, "var(--ink)")
    live = " live" if st in ("printing","refunding") else ""
    extra = ""
    if st == "done": extra = '<p class="ok">Готово! Заберите распечатку у принтера.</p>'
    if st == "printing": extra = '<p class="muted">Принтер печатает ваш документ…</p>'
    if st == "error": extra = f'<p class="bad">Принтер сообщил об ошибке.</p><p class="muted">{j.get("msg","")}</p>'
    if st == "refunding": extra = '<p class="warn">Печать не удалась — оформляем возврат денег…</p>'
    if st == "refunded": extra = f'<p class="ok">Печать не удалась, поэтому мы вернули {j["total"]} ₽ на вашу карту. Чек возврата придёт на email.</p>'
    if st == "refund_failed": extra = f'<p class="bad">Печать не удалась; автоматический возврат не прошёл. Администратор вернёт деньги вручную в течение 3 рабочих дней.</p><p class="muted"><a href="/contacts">Контакты</a></p>'
    if st == "awaiting_payment": extra = '<p class="muted">Заказ ещё не оплачен.</p><a href="/">Оформить заново</a>'
    refresh = 5 if st in ("printing","refunding") else None
    return page(f"""
<h2>Статус заказа</h2>
<div class="card"><p class="chip{live}" style="color:{col}"><i></i>{ru}</p>
<div class="rows" style="margin-top:12px">
<div><span>Документ</span><b>{esc(j['name'])}</b></div>
<div><span>Страниц × копий</span><b>{j['pages']} × {j['copies']} = {j['pages']*j['copies']} листов</b></div>
<div><span>Сумма</span><b>{j['total']} ₽</b></div>
</div>{extra}</div>""", refresh=refresh, back_href=f"/confirm/{jid}?ct={j['ct']}", ret=f"/status/{jid}")

@app.get("/offer", response_class=HTMLResponse)
def offer(ret: str = ""):
    b = ret if ret.startswith("/") and not ret.startswith("//") else "/"
    return page(f"""
<h2>Публичная оферта на оказание услуг печати документов</h2>
<div class="card" style="font-size:14px">
<p><b>1. Исполнитель:</b> ИП Земцов Михаил Андреевич, ИНН 344347171324, ОГРНИП 323508100340794 (зарегистрирован 27.06.2023, МИФНС №23 по Московской области). Контакты: <a href="/contacts">страница контактов</a>.</p>
<p><b>2. Предмет.</b> Услуга печати документов Заказчика на лазерном принтере (монохромная печать, A4). Заказчик загружает файл (PDF, Word, Excel, изображение) через сайт, указывает количество копий и оплачивает заказ банковской картой или через СБП.</p>
<p><b>3. Цена.</b> {PRICE_PER_SHEET_RUB} рублей за один напечатанный лист формата А4 (монохромная печать). Итоговая стоимость = {PRICE_PER_SHEET_RUB} ₽ × количество страниц в документе × количество копий и отображается до оплаты. Максимум {MAX_SHEETS} листов на один заказ. Дополнительных комиссий нет.</p>
<p><b>4. Оплата.</b> Онлайн банковской картой или через СБП через платёжный сервис ЮKassa. Заказ принимается после подтверждения оплаты.</p>
<p><b>5. Исполнение и получение.</b> После подтверждения оплаты документ автоматически печатается на принтере в офисе Исполнителя. Заказчик забирает распечатку у принтера (самовывоз). Срок — непосредственно после оплаты, при технической исправности оборудования — не позднее 1 рабочего дня.</p>
<p><b>6. Возврат при неоказании услуги.</b> Если печать не выполнена по технической причине (ошибка принтера, сбой оборудования), Исполнитель <b>автоматически возвращает 100% оплаченной суммы</b> на ту же карту/счёт в течение нескольких минут после фиксации ошибки; при отказе автоматического возврата — вручную в течение 3 рабочих дней по заявлению на email из раздела контактов. Если печать выполнена, услуга считается оказанной надлежащим образом.</p>
<p><b>7. Файлы и данные.</b> Загруженные файлы используются исключительно для печати и удаляются с сервера после исполнения заказа, третьим лицам не передаются.</p>
<p><b>8. Ответственность.</b> Заказчик гарантирует права на печать загружаемых материалов и законность их содержания. Исполнитель вправе отказать в печати материалов, нарушающих закон, с полным возвратом оплаты.</p>
<p><b>9. Акцепт.</b> Нажатие кнопки оплаты означает полное принятие условий настоящей оферты (ст. 438 ГК РФ).</p>
<p>Редакция от 26.12.2026.</p></div>""", back_href=b)

@app.get("/contacts", response_class=HTMLResponse)
def contacts(ret: str = ""):
    b = ret if ret.startswith("/") and not ret.startswith("//") else "/"
    return page(f"""
<h2>Контакты и реквизиты</h2>
<div class="card"><div class="rows">
<div><span>Исполнитель</span><b>ИП Земцов Михаил Андреевич</b></div>
<div><span>ИНН</span><b>344347171324</b></div>
<div><span>ОГРНИП</span><b>323508100340794 (от 27.06.2023)</b></div>
<div><span>ОКПО</span><b>2023891450</b></div>
<div><span>Адрес офиса</span><b>{OFFICE_ADDRESS}</b></div>
<div><span>Email</span><b>mz8787@yandex.ru</b></div>
</div>
<p class="muted" style="margin-top:12px">Услуга: печать документов, {PRICE_PER_SHEET_RUB} ₽ за лист А4. Получение — самовывоз у принтера в офисе сразу после оплаты.</p>
<p><a href="/offer">Публичная оферта</a></p></div>""", back_href=b)

@app.get("/admin", response_class=HTMLResponse)
def admin_login():
    return page('<h2>Вход для администратора</h2><div class="card"><form method="post" action="/admin/login"><label>Email</label><input name="email" type="email"><label>Пароль</label><input name="password" type="password"><button class="btn">Войти</button></form></div>')

@app.post("/admin/login", response_class=HTMLResponse)
def admin_do_login(email: str = Form(...), password: str = Form(...)):
    if email==ADMIN_EMAIL and password==ADMIN_PASSWORD and ADMIN_PASSWORD:
        s=secrets.token_hex(16); SESSIONS.add(s)
        return HTMLResponse(f"<html><body><script>document.cookie='pb_sess={s};path=/';location='/admin/panel'</script></body></html>")
    return page('<div class="card"><p class="bad">Неверные данные.</p></div>')

def _auth(request: Request):
    return request.cookies.get("pb_sess") in SESSIONS

@app.get("/admin/panel", response_class=HTMLResponse)
def panel(request: Request):
    if not _auth(request): return page('<div class="card"><p class="bad">Нет доступа.</p><a href="/admin">Войти</a></div>')
    rows = ""; revenue = 0; refunds = 0
    for k,v in sorted(JOBS.items(), key=lambda x: x[1].get("created",0), reverse=True):
        ts = time.strftime("%d.%m %H:%M", time.gmtime(v.get("created",0)+10800)) if v.get("created") else "-"
        ru = STATUSES_RU.get(v["state"], v["state"]); col = STATUS_COLOR.get(v["state"], "var(--ink)")
        action = ""
        if v.get("payment_id") and v["state"] in ("paid","printing","done","error","refund_failed"):
            action = f'<form method="post" action="/admin/refund/{k}"><button class="btn btn-sm btn-ghost">Вернуть {v["total"]} ₽</button></form>'
        rows += f'<tr><td>{ts}</td><td>{k[:6]}</td><td style="color:{col};font-weight:700">{ru}</td><td>{v.get("total",0)} ₽</td><td>{v["name"][:28]}</td><td>{v.get("pages","?")}×{v.get("copies","?")}</td><td>{action}</td></tr>'
        if v["state"] in ("done","paid"): revenue += v.get("total",0)
        if v["state"] in ("refunded","refunding"): refunds += v.get("total",0)
    return page(f"""
<h2>Панель администратора</h2>
<div class="card"><div class="rows">
<div><span>Текущий PIN</span><b>{PIN or 'отключён'}</b></div>
<div><span>Выручка (оплачено+напечатано)</span><b class="ok">{revenue} ₽</b></div>
<div><span>Возвращено клиентам</span><b class="warn">{refunds} ₽</b></div>
</div>
<form method="post" action="/admin/pin" style="margin-top:12px"><label>Новый PIN (пусто = отключить)</label><input name="newpin" placeholder="например 4821"><button class="btn btn-sm" style="margin-top:8px">Сменить PIN</button></form></div>
<div class="card"><h2 style="font-size:18px">История заказов</h2>
<div class="tablewrap"><table><thead><tr><th>Время (МСК)</th><th>ID</th><th>Статус</th><th>Сумма</th><th>Файл</th><th>Стр×Коп</th><th>Действие</th></tr></thead>
<tbody>{rows or '<tr><td colspan=7 class="muted">Заказов пока нет</td></tr>'}</tbody></table></div></div>""")

@app.post("/admin/refund/{jid}", response_class=HTMLResponse)
def admin_refund(jid: str, request: Request):
    if not _auth(request): return page('<div class="card"><p class="bad">Нет доступа.</p></div>')
    j = JOBS.get(jid)
    if not j: return page('<div class="card"><p class="bad">Заказ не найден.</p></div>')
    refund_job(j)
    return RedirectResponse("/admin/panel", status_code=303)

@app.post("/admin/pin", response_class=HTMLResponse)
def set_pin(request: Request, newpin: str = Form(...)):
    global PIN
    if not _auth(request): return page('<div class="card"><p class="bad">Нет доступа.</p></div>')
    PIN = newpin.strip()
    return page(f'<div class="card"><p class="ok">PIN обновлён: {PIN or "отключён"}</p><a href="/admin/panel">Назад в панель</a></div>')

def _agent(x_agent_token: str = Header(None)):
    global AGENT_LAST_SEEN
    if not AGENT_TOKEN or x_agent_token != AGENT_TOKEN: raise HTTPException(401, "bad agent token")
    AGENT_LAST_SEEN = time.time()

@app.get("/agent/jobs")
def agent_jobs(x_agent_token: str = Header(None)):
    _agent(x_agent_token)
    return [{"id":k,"copies":v["copies"],"pages":v["pages"],"sheets":v.get("sheets", max(1,v.get("pages",1))*v["copies"]),"name":v["name"],"total":v["total"]}
            for k,v in JOBS.items() if v["state"]=="paid"]

@app.get("/agent/file/{jid}")
def agent_file(jid: str, x_agent_token: str = Header(None)):
    _agent(x_agent_token)
    j=JOBS.get(jid)
    if not j: raise HTTPException(404)
    if j["state"] not in ("paid","printing"): raise HTTPException(400, "not paid")
    j["state"]="printing"; save_history()
    return FileResponse(j["pdf"], filename=f"{jid}.pdf")

@app.post("/agent/status/{jid}")
def agent_status(jid: str, d: dict = Body(...), x_agent_token: str = Header(None)):
    _agent(x_agent_token)
    j=JOBS.get(jid)
    if not j: raise HTTPException(404)
    j["state"]=d.get("state","done"); j["msg"]=d.get("msg","")
    save_history()
    if j["state"]=="done":
        notify(f"🖨 НАПЕЧАТАНО\n{j['name']} — {_sheets(j)} лист. — {j['total']} ₽\nЗаказ {jid}")
        try:
            Path(j["pdf"]).unlink(missing_ok=True)
            for f in DATA.glob(jid+"_*"): f.unlink(missing_ok=True)
        except Exception: pass
    if j["state"]=="error":
        notify(f"⚠️ ОШИБКА ПЕЧАТИ\n{j['name']} — {j['total']} ₽\nЗаказ {jid}\n{j.get('msg','')[:200]}\nЗапускаю автовозврат.")
        refund_job(j)
    return {"ok":True}

@app.post("/webhook/yookassa")
def yk_webhook(d: dict = Body(...)):
    try:
        ev = d.get("event",""); obj = d.get("object") or {}
        if ev.startswith("payment."):
            pid = obj.get("id")
            if pid:
                p = _yk("GET", f"/payments/{pid}")
                jid = (p.get("metadata") or {}).get("jid")
                j = JOBS.get(jid)
                if j and j["state"]=="awaiting_payment":
                    if p.get("status")=="succeeded" and p.get("paid"):
                        j["state"]="paid"; j["payment_id"]=pid; j["paid_at"]=time.time(); save_history()
                        notify(f"💰 ОПЛАЧЕНО\n{j['name']} — {_sheets(j)} лист. — {j['total']} ₽\nЗаказ {jid} отправлен на печать")
                    elif p.get("status")=="canceled":
                        j["state"]="cancelled"; save_history()
        elif ev == "refund.succeeded":
            pid = obj.get("payment_id")
            for j in JOBS.values():
                if j.get("payment_id")==pid and j["state"] in ("refunding","error","refund_failed"):
                    j["state"]="refunded"; j["refund_id"]=obj.get("id",""); save_history()
    except Exception as e:
        print("yk webhook err:", e)
    return {"ok": True}


threading.Thread(target=watchdog, daemon=True).start()
print("watchdog started, telegram:", bool(TG_TOKEN and TG_CHAT), flush=True)


# --- Панель управления и отчёт (модуль admin_ui) ---
try:
    from server.admin_ui import install as _install_admin_ui
except ImportError:
    from admin_ui import install as _install_admin_ui
_install_admin_ui(app, globals())
