import os, sys, time, json, subprocess, tempfile, shutil
from pathlib import Path
import requests

BASE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
CFG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
SERVER = CFG["server"].rstrip("/")
TOKEN = CFG["token"]
PRINTER = CFG.get("printer", "")
POLL = CFG.get("poll", 10)
H = {"X-Agent-Token": TOKEN}

def find_sumatra():
    cands = [BASE / "SumatraPDF.exe",
             Path(os.environ.get("PROGRAMFILES", "C:\\Program Files")) / "SumatraPDF" / "SumatraPDF.exe",
             Path(os.environ.get("LOCALAPPDATA", "")) / "SumatraPDF" / "SumatraPDF.exe"]
    for c in cands:
        if c and c.exists(): return str(c)
    w = shutil.which("SumatraPDF.exe")
    if w: return w
    raise RuntimeError("SumatraPDF.exe не найден. Положите portable SumatraPDF.exe рядом с агентом.")

def report(jid, state, msg=""):
    try: requests.post(f"{SERVER}/agent/status/{jid}", headers=H, json={"state": state, "msg": msg}, timeout=15)
    except Exception: pass

def main():
    sumatra = find_sumatra()
    print("PrintAgent запущен. Сервер:", SERVER, "| Sumatra:", sumatra)
    while True:
        try:
            jobs = requests.get(f"{SERVER}/agent/jobs", headers=H, timeout=20).json()
        except Exception as e:
            print("poll err:", e); time.sleep(POLL); continue
        for j in jobs:
            jid = j["id"]; copies = j.get("copies", 1)
            print("Печатаю:", j.get("name"), "копий:", copies)
            report(jid, "printing")
            try:
                r = requests.get(f"{SERVER}/agent/file/{jid}", headers=H, timeout=60)
                r.raise_for_status()
                tmp = Path(tempfile.gettempdir()) / f"pb_{jid}.pdf"
                tmp.write_bytes(r.content)
                settings = f"{copies}x"
                cmd = [sumatra, "-print-settings", settings, "-exit-when-done"]
                cmd += (["-print-to", PRINTER] if PRINTER else ["-print-to-default"])
                cmd += [str(tmp)]
                p = subprocess.run(cmd, timeout=180, capture_output=True)
                if p.returncode == 0:
                    report(jid, "done", f"{j.get('pages')} стр x {copies} копий отправлено на принтер")
                    print("✅ готово:", jid)
                else:
                    report(jid, "error", f"sumatra rc={p.returncode}")
                    print("❌ sumatra rc:", p.returncode)
                tmp.unlink(missing_ok=True)
            except Exception as e:
                report(jid, "error", str(e)); print("❌", e)
        time.sleep(POLL)

if __name__ == "__main__":
    main()
