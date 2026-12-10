import os, uuid, shutil, subprocess, secrets
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, Form, Request, Header, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from pypdf import PdfReader
from PIL import Image

DATA = Path(os.getenv("DATA_DIR", "/tmp/printbridge")); DATA.mkdir(parents=True, exist_ok=True)
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "mz8787@yandex.ru")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
AGENT_TOKEN = os.getenv("AGENT_TOKEN", "")
PIN = os.getenv("UPLOAD_PIN", "1234")
JOBS = {}
SESSIONS = set()
IMG = {".png",".jpg",".jpeg",".bmp",".gif",".tif",".tiff",".webp"}
app = FastAPI()

def page(n): return HTMLResponse(f"<html><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>PrintBridge</title><style>body{{font-family:system-ui;max-width:560px;margin:40px auto;padding:0 16px}}input,button,select{{font-size:16px;padding:10px;margin:6px 0;width:100%;box-sizing:border-box}}button{{background:#2563eb;color:#fff;border:0;border-radius:8px}}.card{{border:1px solid #ddd;border-radius:12px;padding:16px}}</style></head><body>{n}</body></html>")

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
    return page("<h2>🖨 PrintBridge</h2><div class=card><form method=post action=/upload enctype=multipart/form-data>"
        "<label>PIN-код</label><input name=pin type=password required>"
        "<label>Документ (PDF/Word/Excel/фото)</label><input name=file type=file required>"
        "<label>Копий</label><input name=copies type=number value=1 min=1 max=20>"
        "<button>Отправить на печать</button></form></div>")

@app.post("/", response_class=HTMLResponse)
@app.post("/upload", response_class=HTMLResponse)
async def upload(pin: str = Form(...), copies: int = Form(1), file: UploadFile = File(...)):
    if pin != PIN: return page("<p>❌ Неверный PIN.</p><a href=/>Назад</a>")
    jid = uuid.uuid4().hex[:10]
    src = DATA / f"{jid}_{file.filename}"
    with open(src,"wb") as f: shutil.copyfileobj(file.file, f)
    dst = DATA / f"{jid}.pdf"
    try:
        to_pdf(src, dst); pages = count_pages(dst)
    except Exception as e:
        return page(f"<p>❌ Не удалось обработать файл: {e}</p><a href=/>Назад</a>")
    copies = max(1, min(20, copies))
    ct = secrets.token_hex(8)
    JOBS[jid] = {"name":file.filename,"copies":copies,"pages":pages,"state":"await_confirm","ct":ct,"pdf":str(dst)}
    return page(f"<div class=card><h3>Подтверждение печати</h3><p>Документ: <b>{file.filename}</b><br>Страниц: <b>{pages}</b> × копий: <b>{copies}</b> = <b>{pages*copies}</b> листов</p>"
        f"<form method=post action=/confirm/{jid}><input type=hidden name=ct value={ct}>"
        "<button name=action value=yes>✅ Печатать</button>"
        "<button name=action value=no style='background:#9ca3af'>Отмена</button></form></div>")

@app.post("/confirm/{jid}", response_class=HTMLResponse)
def confirm(jid: str, ct: str = Form(...), action: str = Form(...)):
    j = JOBS.get(jid)
    if not j or j["ct"]!=ct: return page("<p>❌ Задание не найдено.</p>")
    j["state"] = "queued" if action=="yes" else "cancelled"
    return page(f"<p>{'✅ Отправлено на печать.' if action=='yes' else 'Отменено.'}</p><p>Статус: <a href=/status/{jid}>смотреть</a></p>")

@app.get("/status/{jid}", response_class=HTMLResponse)
def status(jid: str):
    j = JOBS.get(jid)
    if not j: return page("<p>Задание не найдено.</p>")
    return page(f"<div class=card><p>{j['name']}</p><p>Статус: <b>{j['state']}</b></p><p>{j.get('msg','')}</p></div>")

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
    return page(f"<div class=card><p>Текущий PIN: <b>{PIN}</b></p><form method=post action=/admin/pin><input name=newpin placeholder='новый PIN'><button>Сменить PIN</button></form></div>")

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
    return [{"id":k,"copies":v["copies"],"pages":v["pages"],"name":v["name"]} for k,v in JOBS.items() if v["state"]=="queued"]

@app.get("/agent/file/{jid}")
def agent_file(jid: str, x_agent_token: str = Header(None)):
    _agent(x_agent_token)
    j=JOBS.get(jid)
    if not j: raise HTTPException(404)
    j["state"]="printing"
    return FileResponse(j["pdf"], filename=f"{jid}.pdf")

@app.post("/agent/status/{jid}")
async def agent_status(jid: str, request: Request, x_agent_token: str = Header(None)):
    _agent(x_agent_token)
    j=JOBS.get(jid)
    if not j: raise HTTPException(404)
    d=await request.json()
    j["state"]=d.get("state","done"); j["msg"]=d.get("msg","")
    return {"ok":True}
