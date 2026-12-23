import os, uuid, shutil, subprocess, secrets, time, json, urllib.request, urllib.error, base64 as b64
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, Form, Request, Header, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse
from pypdf import PdfReader
from PIL import Image

DATA = Path(os.getenv("DATA_DIR", "/tmp/printbridge")); DATA.mkdir(parents=True, exist_ok=True)
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "mz8787@yandex.ru")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
AGENT_TOKEN = os.getenv("AGENT_TOKEN", "")
PIN = os.getenv("UPLOAD_PIN", "")
PRICE_PER_COPY_RUB = int(os.getenv("PRICE_PER_COPY_RUB", "15"))
PAYMENT_MODE = os.getenv("PAYMENT_MODE", "test")
OFFICE_ADDRESS = os.getenv("OFFICE_ADDRESS", "Московская область, г. Люберцы (адрес офиса)")
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "")
PUBLIC_URL = os.getenv("PUBLIC_URL", "https://printbridge-mn0g.onrender.com")
INN = "344347171324"
OGRNIP = "323508100340794"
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
    "error": "Ошибка",
    "cancelled": "Отменено",
    "expired": "Истекло время оплаты",
}

def save_history():
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(JOBS, f, ensure_ascii=False, indent=2)
    except Exception: pass

def load_history():
    if HISTORY_FILE.exists():
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                JOBS.update(json.load(f))
        except Exception: pass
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

def page(body):
    return HTMLResponse(f"<html><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>PrintBridge</title><style>body{{font-family:system-ui;max-width:700px;margin:40px auto;padding:0 16px}}input,button,select{{font-size:16px;padding:10px;margin:6px 0;width:100%;box-sizing:border-box}}button{{background:#2563eb;color:#fff;border:0;border-radius:8px}}.card{{border:1px solid #ddd;border-radius:12px;padding:16px}}.price{{font-size:20px;font-weight:700;color:#16a34a}}table{{width:100%;border-collapse:collapse}}td,th{{padding:6px;border:1px solid #ddd;font-size:14px}}</style></head><body>{body}<hr style=margin-top:24px><p style=font-size:13px;color:#666><a href=/offer>Оферта</a> · <a href=/contacts>Контакты и реквизиты</a><br>ИП Земцов Михаил Андреевич · ИНН 344347171324 · ОГРНИП 323508100340794</p></body></html>")

def to_pdf(src: Path, dst: Path):
    if src.suffix.lower()==".pdf":
        shutil.copy(src, dst); return
    if src.suffix.lower() in IMG:
        im=Image.open(src); im.convert("RGB").save(dst,"PDF"); return
    env=dict(os.environ, HOME="/tmp")
    subprocess.run(["libreoffice","--headless","--convert-to","pdf","--outdir",str(dst.parent),str(src)],
                   env=env, timeout=180, check=True, capture_output=True)
    made = dst.parent / (src.stem + ".pdf")
    if made.exists() and made!=dst: shutil.move(made, dst)

def count_pages(p):
    try: return len(PdfReader(str(p)).pages)
    except Exception: return 0

@app.get("/", response_class=HTMLResponse)
def home():
    pin_field = "<label>PIN-код</label><input name=pin type=password required>" if PIN else ""
    return page("<h2>🖨 PrintBridge — печать документов</h2>"
        "<div class=card><p><b>Услуга:</b> печать ваших документов на лазерном принтере (ч/б, A4).<br>"
        "<b>Цена:</b> 15 ₽ за одну копию документа (фиксированная). Итоговая сумма = 15 ₽ × число копий, показывается до оплаты.<br>"
        "<b>Как получить:</b> после оплаты документ сразу печатается на принтере в офисе — заберите готовую распечатку у принтера (самовывоз, доставка не требуется).</p>"
        "<form method=post action=/upload enctype=multipart/form-data>"
        + pin_field +
        "<label>Документ (PDF, Word, Excel, фото)</label><input name=file type=file required>"
        "<label>Количество копий</label><input name=copies type=number value=1 min=1 max=20>"
        "<label>Email для чека</label><input name=email type=email required placeholder=you@mail.ru>"
        "<button>Далее — расчёт стоимости</button></form></div>"
        "<p style=color:#666;font-size:14px>Оплачивая, вы принимаете условия <a href=/offer>оферты</a>. Вопросы: <a href=/contacts>контакты</a>.</p>")

@app.post("/", response_class=HTMLResponse)
@app.post("/upload", response_class=HTMLResponse)
async def upload(pin: str = Form(""), copies: int = Form(1), email: str = Form(""), file: UploadFile = File(...)):
    if PIN and pin != PIN: return page("<p>❌ Неверный PIN.</p><a href=/>Назад</a>")
    jid = uuid.uuid4().hex[:10]
    src = DATA / f"{jid}_{file.filename}"
    with open(src,"wb") as f: shutil.copyfileobj(file.file, f)
    dst = DATA / f"{jid}.pdf"
    try:
        to_pdf(src, dst); pages = count_pages(dst)
    except Exception as e:
        return page(f"<p>❌ Не удалось обработать файл: {e}</p><a href=/>Назад</a>")
    copies = max(1, min(20, copies))
    total = copies * PRICE_PER_COPY_RUB
    ct = secrets.token_hex(8)
    JOBS[jid] = {"name":file.filename,"copies":copies,"pages":pages,"state":"awaiting_payment","ct":ct,"pdf":str(dst),"total":total,"created":time.time(),"email":email.strip()}
    save_history()
    return page(f"<div class=card><h3>Подтверждение</h3><p>Документ: <b>{file.filename}</b><br>Страниц: <b>{pages}</b> × копий: <b>{copies}</b> = <b>{pages*copies}</b> листов</p>"
        f"<p class=price>К оплате: {total} ₽</p>"
        f"<form method=post action=/pay/{jid}><input type=hidden name=ct value={ct}>"
        "<button>💳 Оплатить и распечатать</button></form>"
        f"<form method=post action=/cancel/{jid} style=margin-top:8px><input type=hidden name=ct value={ct}>"
        "<button style=background:#9ca3af>Отмена</button></form></div>")

@app.post("/pay/{jid}", response_class=HTMLResponse)
def pay(jid: str, ct: str = Form(...)):
    j = JOBS.get(jid)
    if not j or j["ct"]!=ct:
        print(f"⚠️ pay: jid={jid} not found or ct mismatch")
        return page("<p>❌ Задание не найдено.</p>")
    print(f"✅ pay: jid={jid} ct={ct} mode={PAYMENT_MODE}")
    if PAYMENT_MODE == "yookassa":
        try:
            p = _yk("POST", "/payments", {
                "amount": {"value": f"{j['total']}.00", "currency": "RUB"},
                "capture": True,
                "confirmation": {"type": "redirect", "return_url": f"{PUBLIC_URL}/paid/{jid}"},
                "description": f"Печать документа: {j['copies']} коп.",
                "metadata": {"jid": jid},
                "receipt": {
                    "customer": {"email": j.get("email") or "mz8787@yandex.ru"},
                    "items": [{
                        "description": "Услуга печати документа (копия)",
                        "quantity": str(j["copies"]),
                        "amount": {"value": f"{PRICE_PER_COPY_RUB}.00", "currency": "RUB"},
                        "vat_code": 1,
                        "payment_mode": "full_payment",
                        "payment_subject": "service"
                    }]
                },
            })
            j["payment_id"] = p["id"]; save_history()
            return RedirectResponse(p["confirmation"]["confirmation_url"], status_code=303)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:400]
            print("YK 400 detail:", detail)
            return page(f"<p>❌ Ошибка создания платежа: {detail}</p><a href=/>Назад</a>")
        except Exception as e:
            return page(f"<p>❌ Ошибка создания платежа: {e}</p><a href=/>Назад</a>")
    if PAYMENT_MODE == "test":
        j["state"] = "paid"
        save_history()
        print(f"✅ paid: {jid}")
        return page(f"<p>✅ Тестовая оплата прошла. Статус: <b>{STATUSES_RU['paid']}</b></p>"
                    f"<p>Агент заберёт задание и напечатает. <a href=/status/{jid}>Статус</a></p>"
                    "<p><a href=/requisites>Реквизиты ИП</a></p>")
    order_id = f"pb-{jid}"
    amount_kop = j["total"] * 100
    pay_url = f"/sberpay/{jid}?amount={amount_kop}&order={order_id}"
    return page(f"<div class=card><p>Сумма: <b>{j['total']} ₽</b></p>"
                f"<p>Нажмите кнопку ниже для оплаты через Сбербанк:</p>"
                "<p><a href=/requisites>Реквизиты ИП</a></p>"
                f"<a href={pay_url}><button>💳 Оплатить {j['total']} ₽</button></a>"
                f"<p style=color:#666;font-size:12px>После оплаты агент автоматически напечатает документ.</p></div>")

@app.get("/sberpay/{jid}")
def sberpay(jid: str, amount: int = 0, order: str = ""):
    return page(f"<div class=card><h3>Оплата через Сбербанк</h3>"
                f"<p>Сумма: <b>{amount/100:.2f} ₽</b></p>"
                f"<p>Заказ: {order}</p>"
                f"<p style=color:#666>Здесь будет форма Сбера после подключения API.</p>"
                f"<form method=post action=/webhook/sber><input type=hidden name=order_id value={order}>"
                f"<input type=hidden name=status value=PAID><button>Имитировать оплату</button></form></div>")

@app.post("/webhook/sber", response_class=HTMLResponse)
def sber_webhook(order_id: str = Form(...), status: str = Form(...)):
    jid = order_id.replace("pb-","") if order_id.startswith("pb-") else order_id
    j = JOBS.get(jid)
    if not j: return page("<p>Заказ не найден.</p>")
    if status.upper() == "PAID":
        j["state"] = "paid"
        save_history()
        return page(f"<p>✅ Оплата получена. Статус: <b>{STATUSES_RU['paid']}</b></p>"
                    f"<p><a href=/status/{jid}>Проверить статус печати</a></p>")
    return page("<p>Статус оплаты не подтверждён.</p>")

@app.post("/cancel/{jid}", response_class=HTMLResponse)
def cancel(jid: str, ct: str = Form(...)):
    j = JOBS.get(jid)
    if not j or j["ct"]!=ct: return page("<p>❌ Задание не найдено.</p>")
    j["state"] = "cancelled"
    save_history()
    return page(f"<p>Отменено. <a href=/>Новый документ</a></p>")

@app.get("/status/{jid}", response_class=HTMLResponse)
def status(jid: str):
    j = JOBS.get(jid)
    if not j: return page("<p>Задание не найдено.</p>")
    ru = STATUSES_RU.get(j["state"], j["state"])
    return page(f"<div class=card><p><b>{j['name']}</b></p>"
                f"<p>Статус: <b>{ru}</b></p>"
                f"<p>{j.get('msg','')}</p>"
                f"<p>Страниц: {j['pages']} × Копий: {j['copies']} = {j['pages']*j['copies']} листов</p>"
                f"<p>Сумма: {j['total']} ₽</p></div>")

@app.get("/requisites", response_class=HTMLResponse)
def requisites():
    return page("<h2>Реквизиты ИП</h2><div class=card>"
                "<p>ИНН: <b>" + INN + "</b></p>"
                "<p>ОГРНИП: <b>" + OGRNIP + "</b></p>"
                "<p><a href=/>На главную</a></p></div>")

@app.get("/paid/{jid}", response_class=HTMLResponse)
def paid(jid: str):
    j = JOBS.get(jid)
    if not j: return page("<p>Заказ не найден.</p>")
    if j["state"] in ("paid","printing","done"):
        return page(f"<p>✅ Оплачено. Статус: <b>{STATUSES_RU.get(j['state'])}</b></p><p><a href=/status/{jid}>Статус печати</a></p>")
    pid = j.get("payment_id")
    if not pid: return page("<p>Платёж не найден.</p><a href=/>Назад</a>")
    try:
        p = _yk("GET", f"/payments/{pid}")
    except Exception as e:
        return page(f"<p>Не удалось проверить платёж: {e}</p><p><a href=/paid/{jid}>Обновить</a></p>")
    if p.get("status")=="succeeded" and p.get("paid"):
        j["state"]="paid"; save_history()
        return page("<p>✅ Оплата получена! Документ отправлен на печать.</p><p><a href=/status/"+jid+">Статус печати</a></p>")
    if p.get("status")=="canceled":
        j["state"]="cancelled"; save_history()
        return page("<p>❌ Платёж отменён.</p><a href=/>Новый заказ</a>")
    return HTMLResponse("<html><head><meta charset=utf-8><meta http-equiv=refresh content=5></head><body style='font-family:system-ui;max-width:560px;margin:40px auto'><p>⏳ Ожидаем подтверждение оплаты... страница обновится сама.</p><p><a href=/paid/"+jid+">Обновить сейчас</a></p></body></html>")

@app.post("/webhook/yookassa")
async def yk_webhook(request: Request):
    try:
        d = await request.json()
        pid = (d.get("object") or {}).get("id")
        if pid:
            p = _yk("GET", f"/payments/{pid}")
            jid = (p.get("metadata") or {}).get("jid")
            j = JOBS.get(jid)
            if j and j["state"]=="awaiting_payment":
                if p.get("status")=="succeeded" and p.get("paid"):
                    j["state"]="paid"; save_history()
                elif p.get("status")=="canceled":
                    j["state"]="cancelled"; save_history()
    except Exception as e:
        print("yk webhook err:", e)
    return {"ok": True}

@app.get("/offer", response_class=HTMLResponse)
def offer():
    return page("<h2>Публичная оферта на оказание услуг печати документов</h2><div class=card style='font-size:14px;line-height:1.5'>"
        "<p><b>1. Исполнитель:</b> ИП Земцов Михаил Андреевич, ИНН 344347171324, ОГРНИП 323508100340794 (зарегистрирован 27.06.2023, МИФНС №23 по Московской области). Контакты: <a href=/contacts>см. страницу контактов</a>.</p>"
        "<p><b>2. Предмет.</b> Исполнитель оказывает услугу печати документов Заказчика на лазерном принтере (монохромная печать, формат A4). Заказчик загружает файл (PDF, Word, Excel, изображение) через сайт, указывает количество копий и оплачивает заказ банковской картой.</p>"
        "<p><b>3. Цена.</b> Фиксированная: 15 (пятнадцать) рублей за одну копию документа. Итоговая стоимость = 15 ₽ × количество копий и отображается до оплаты. Дополнительных комиссий нет.</p>"
        "<p><b>4. Оплата.</b> Оплата производится онлайн банковской картой через платёжный сервис банка-эквайера. Заказ считается принятым после подтверждения оплаты.</p>"
        "<p><b>5. Исполнение и получение.</b> После подтверждения оплаты документ автоматически печатается на принтере в офисе Исполнителя. Заказчик забирает распечатку у принтера (самовывоз). Срок исполнения — непосредственно после оплаты, при технической исправности оборудования — не позднее 1 рабочего дня.</p>"
        "<p><b>6. Возврат.</b> Если услуга не оказана (печать не выполнена по технической причине), Исполнитель возвращает 100% оплаченной суммы на ту же карту в течение 3 рабочих дней по заявлению на email из раздела контактов. Если печать выполнена, услуга считается оказанной надлежащим образом.</p>"
        "<p><b>7. Файлы и данные.</b> Загруженные файлы используются исключительно для печати и удаляются с сервера после исполнения заказа. Исполнитель не передаёт их третьим лицам.</p>"
        "<p><b>8. Ответственность.</b> Заказчик гарантирует, что обладает правами на печать загружаемых материалов и что их содержание не нарушает законодательство РФ. Исполнитель вправе отказать в печати материалов, нарушающих закон, с полным возвратом оплаты.</p>"
        "<p><b>9. Акцепт.</b> Нажатие кнопки оплаты означает полное принятие условий настоящей оферты (ст. 438 ГК РФ).</p>"
        "<p>Редакция от 19.12.2026.</p></div>")

@app.get("/contacts", response_class=HTMLResponse)
def contacts():
    return page("<h2>Контакты и реквизиты</h2><div class=card>"
        "<p><b>ИП Земцов Михаил Андреевич</b></p>"
        "<p>ИНН: 344347171324<br>ОГРНИП: 323508100340794 (от 27.06.2023)<br>ОКПО: 2023891450</p>"
        f"<p><b>Адрес оказания услуги (офис):</b> {OFFICE_ADDRESS}</p>"
        "<p><b>Email:</b> mz8787@yandex.ru</p>"
        "<p><b>Услуга:</b> печать документов, 15 ₽ за копию. Получение — самовывоз у принтера в офисе сразу после оплаты.</p>"
        "<p><a href=/offer>Публичная оферта</a></p></div>")

@app.get("/admin", response_class=HTMLResponse)
def admin_login():
    return page("<h2>Админ</h2><form method=post action=/admin/login><input name=email placeholder=email><input name=password type=password placeholder=пароль><button>Войти</button></form>")

@app.post("/admin/login", response_class=HTMLResponse)
def admin_do_login(email: str = Form(...), password: str = Form(...)):
    if email==ADMIN_EMAIL and password==ADMIN_PASSWORD and ADMIN_PASSWORD:
        s=secrets.token_hex(16); SESSIONS.add(s)
        return HTMLResponse(f"<html><body><script>document.cookie='pb_sess={s};path=/';location='/admin/panel'</script></body></html>")
    return page("<p>❌ Неверные данные.</p>")

def _auth(request: Request):
    return request.cookies.get("pb_sess") in SESSIONS

@app.get("/admin/panel", response_class=HTMLResponse)
def panel(request: Request):
    if not _auth(request): return page("<p>Нет доступа.</p><a href=/admin>Войти</a>")
    rows = ""
    total_revenue = 0
    for k,v in sorted(JOBS.items(), key=lambda x: x[1].get("created",0), reverse=True):
        ts = time.strftime("%d.%m %H:%M", time.gmtime(v.get("created",0)+10800)) if v.get("created") else "-"
        ru = STATUSES_RU.get(v["state"], v["state"])
        color = {"done":"#16a34a","paid":"#2563eb","printing":"#f59e0b","error":"#dc2626","cancelled":"#9ca3af","awaiting_payment":"#6b7280"}.get(v["state"],"#000")
        rows += f"<tr><td>{ts}</td><td>{k[:6]}</td><td style=color:{color}>{ru}</td><td>{v.get('total',0)}₽</td><td>{v['name'][:30]}</td><td>{v.get('pages','?')}×{v.get('copies','?')}</td></tr>"
        if v["state"] in ("done","paid"):
            total_revenue += v.get("total",0)
    return page(f"<div class=card><p>Текущий PIN: <b>{PIN}</b></p>"
                f"<form method=post action=/admin/pin><input name=newpin placeholder='новый PIN'><button>Сменить PIN</button></form>"
                f"<p style=color:#16a34a;font-weight:700>Выручка: {total_revenue} ₽</p>"
                f"<h3>История заказов</h3><table border=1 cellpadding=6><tr><th>Время</th><th>ID</th><th>Статус</th><th>Сумма</th><th>Файл</th><th>Стр×Коп</th></tr>{rows}</table></div>")

@app.post("/admin/pin", response_class=HTMLResponse)
def set_pin(request: Request, newpin: str = Form(...)):
    global PIN
    if not _auth(request): return page("<p>Нет доступа.</p>")
    PIN = newpin.strip()
    return page(f"<p>✅ PIN обновлён: {PIN}</p><a href=/admin/panel>Назад</a>")

def _agent(x_agent_token: str = Header(None)):
    if not AGENT_TOKEN or x_agent_token != AGENT_TOKEN: raise HTTPException(401, "bad agent token")

@app.get("/agent/jobs")
def agent_jobs(x_agent_token: str = Header(None)):
    _agent(x_agent_token)
    return [{"id":k,"copies":v["copies"],"pages":v["pages"],"name":v["name"],"total":v["total"]}
            for k,v in JOBS.items() if v["state"]=="paid"]

@app.get("/agent/file/{jid}")
def agent_file(jid: str, x_agent_token: str = Header(None)):
    _agent(x_agent_token)
    j=JOBS.get(jid)
    if not j: raise HTTPException(404)
    if j["state"] not in ("paid", "printing"): raise HTTPException(400, "not paid")
    j["state"]="printing"
    return FileResponse(j["pdf"], filename=f"{jid}.pdf")

@app.post("/agent/status/{jid}")
async def agent_status(jid: str, request: Request, x_agent_token: str = Header(None)):
    _agent(x_agent_token)
    j=JOBS.get(jid)
    if not j: raise HTTPException(404)
    d=await request.json()
    j["state"]=d.get("state","done"); j["msg"]=d.get("msg","")
    save_history()
    if j["state"]=="done":
        try:
            Path(j["pdf"]).unlink(missing_ok=True)
            for f in DATA.glob(jid+"_*"): f.unlink(missing_ok=True)
        except Exception: pass
    return {"ok":True}
