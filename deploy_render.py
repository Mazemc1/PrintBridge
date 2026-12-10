import os, requests, json, time
H = {"Authorization": f"Bearer {os.environ['RENDER_API_KEY']}", "accept": "application/json", "content-type": "application/json"}
B = "https://api.render.com/v1"
owners = requests.get(f"{B}/owners?limit=1", headers=H, timeout=20).json()
owner = owners[0]["owner"]["id"]
print("ownerId:", owner)
body = {
  "type": "web_service", "name": "printbridge", "ownerId": owner,
  "repo": "https://github.com/Mazemc1/PrintBridge", "branch": "main",
  "autoDeployTrigger": "commit",
  "serviceDetails": {"env": "docker", "dockerfilePath": "./Dockerfile", "dockerContext": ".", "plan": "free"},
  "envVars": [
    {"key": "ADMIN_EMAIL", "value": "mz8787@yandex.ru"},
    {"key": "ADMIN_PASSWORD", "value": os.environ["ADMIN_PASSWORD"]},
    {"key": "UPLOAD_PIN", "value": os.environ["UPLOAD_PIN"]},
    {"key": "AGENT_TOKEN", "value": os.environ["AGENT_TOKEN"]},
  ],
}
lst = requests.get(f"{B}/services?name=printbridge&limit=5", headers=H, timeout=20).json()
sid = None
for item in lst:
    sv = item.get("service", item)
    if sv.get("name") == "printbridge":
        sid = sv["id"]; print("уже существует:", sid); break
if not sid:
    r = requests.post(f"{B}/services", headers=H, json=body, timeout=30)
    if r.status_code not in (200,201):
        print("create err:", r.status_code, r.text[:400]); r.raise_for_status()
    sid = r.json()["service"]["id"]; print("создан сервис:", sid)
d = requests.post(f"{B}/services/{sid}/deploys", headers=H, json={}, timeout=30)
print("deploy:", d.status_code)
for _ in range(40):
    s = requests.get(f"{B}/services/{sid}", headers=H, timeout=20).json()
    s = s.get("service", s)
    url = s.get("serviceDetails", {}).get("url") or s.get("url")
    print("dashboard:", s.get("dashboardUrl"))
    if url:
        print("SERVICE_URL:", url); break
    time.sleep(5)
