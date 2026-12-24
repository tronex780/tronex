import os
import re
import json
import time
import threading
import logging
from typing import Optional
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from flask import Flask, request, jsonify, Response
import telebot
from telebot import types

logging.basicConfig(level=logging.WARNING)

# =========================================================
# একবারে সব কনফিগ এখানে (চাইলে ENV Variable থেকেও নেবে)
# =========================================================
TELEGRAM_BOT_TOKEN = os.environ.get(
    "TELEGRAM_BOT_TOKEN",
    "9249529212:AAGvubFY61S-ePYd8uMr1zDLntVhmRfLrpo",
).strip()

ADMIN_ID = int(os.environ.get("ADMIN_ID", "8523774444"))

WEBAPP_URL = os.environ.get(
    "WEBAPP_URL",
    "",  # Railway/HTTPS লিংক পেলে এখানে বসান, যেমন: "https://your-app.up.railway.app"
).strip()

SMS_API_URL = os.environ.get(
    "SMS_API_URL",
    "http://169.58.233.167/api/v1/sms",
).strip()

SMS_API_KEY = os.environ.get(
    "SMS_API_KEY",
    "pmg_b0b71d33b71076ecb3582e1c8b5bf400f505db6b1c699fd9",
).strip()

PORT = int(os.environ.get("PORT", "8080"))
DATA_FILE = "zenex_data.json"
COUNT = 4

app = Flask(__name__)
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN, parse_mode="HTML", num_threads=16)

_file_lock = threading.Lock()
_store_lock = threading.Lock()
_assigned_store = {}
_otp_inbox = []
_live_traffic = []
_seen_otp_keys = set()


def _make_session() -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32, max_retries=Retry(total=0))
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


_session = _make_session()

RAW_COUNTRY_PREFIXES = {
    "880": ("🇧🇩", "Bangladesh"),
    "852": ("🇭🇰", "Hong Kong"),
    "91": ("🇮🇳", "India"),
    "92": ("🇵🇰", "Pakistan"),
    "62": ("🇮🇩", "Indonesia"),
    "84": ("🇻🇳", "Vietnam"),
    "44": ("🇬🇧", "United Kingdom"),
    "1": ("🇺🇸", "USA / Canada"),
    "7": ("🇷🇺", "Russia / Kazakhstan"),
}
SORTED_CODES = sorted(RAW_COUNTRY_PREFIXES.items(), key=lambda x: len(x[0]), reverse=True)


def clean_num(n) -> str:
    return re.sub(r"[^\d]", "", str(n or ""))


def fmt_disp(c: str) -> str:
    return f"+{c}" if c else ""


def detect_country(c: str):
    d = clean_num(c)
    for p, (flag, name) in SORTED_CODES:
        if d.startswith(p):
            return flag, name
    return "🌐", "International"


def mask_num(c: str) -> str:
    d = clean_num(c)
    if len(d) >= 8:
        return f"+{d[:4]} xxx {d[-4:]}"
    return f"+{d}" if d else ""


def extract_otp(txt) -> str:
    s = str(txt or "").strip()
    m = re.search(r"\b(\d{3}[- ]\d{3})\b", s)
    if m:
        return m.group(1).replace(" ", "-")
    m2 = re.search(r"\b(\d{4,8})\b", s)
    return m2.group(1) if m2 else ""


def load_data() -> dict:
    with _file_lock:
        if not os.path.exists(DATA_FILE):
            return {"stock": {"WhatsApp": [], "Telegram": []}, "groups": []}
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            d.setdefault("stock", {})
            d.setdefault("groups", [])
            return d
        except Exception:
            return {"stock": {"WhatsApp": [], "Telegram": []}, "groups": []}


def save_data(d: dict):
    with _file_lock:
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DATA_FILE)


def valid_nums(lst) -> list:
    if not isinstance(lst, list):
        return []
    return [c for c in (clean_num(x) for x in lst) if 7 <= len(c) <= 15]


def pop_numbers(service: str, count: int, country: str = "", prefix: str = "", exclude=None):
    excl = set(exclude or [])
    d = load_data()
    stock = d.get("stock", {})
    raw = valid_nums(stock.get(service, []))
    picked, remain = [], []
    for c in raw:
        _, cname = detect_country(c)
        ok_c = (not country or country == "__ALL__" or cname == country)
        ok_p = (not prefix or prefix == "__ALL__" or c.startswith(prefix))
        if ok_c and ok_p and c not in excl and len(picked) < count:
            picked.append(c)
            excl.add(c)
        else:
            remain.append(c)
    if remain:
        stock[service] = remain
    else:
        stock.pop(service, None)
    d["stock"] = stock
    save_data(d)
    return picked


def push_numbers(service: str, nums: list):
    if not nums:
        return
    d = load_data()
    stock = d.get("stock", {})
    cur = valid_nums(stock.get(service, []))
    seen = set(cur)
    for n in nums:
        c = clean_num(n)
        if 7 <= len(c) <= 15 and c not in seen:
            cur.append(c)
            seen.add(c)
    stock[service] = cur
    d["stock"] = stock
    save_data(d)


def _extract_rows(resp_json):
    if not isinstance(resp_json, dict):
        return []
    for k in ("data", "sms", "messages", "results", "items", "list"):
        v = resp_json.get(k)
        if isinstance(v, list):
            return [r for r in v if isinstance(r, dict)]
    return []


def poller_loop():
    while True:
        time.sleep(2.0)
        try:
            if not SMS_API_URL:
                continue
            r = _session.get(SMS_API_URL, params={"limit": 15, "api_key": SMS_API_KEY}, timeout=4)
            if r.status_code != 200:
                continue
            rows = _extract_rows(r.json())
            with _store_lock:
                active_map = {}
                for uid, st in _assigned_store.items():
                    for it in st.get("items", []):
                        active_map[it["clean"]] = (uid, st["service"])
                for row in rows:
                    num = clean_num(row.get("number") or row.get("phone") or row.get("to") or row.get("msisdn"))
                    otp = extract_otp(row.get("otp") or row.get("code") or row.get("message") or row.get("sms") or "")
                    if not num or not otp:
                        continue
                    key = f"{num}:{otp}:{row.get('id') or ''}"
                    if key in _seen_otp_keys:
                        continue
                    if num in active_map:
                        _seen_otp_keys.add(key)
                        uid, svc = active_map[num]
                        flag, cname = detect_country(num)
                        entry = {
                            "uid": uid,
                            "service": svc,
                            "country": cname,
                            "flag": flag,
                            "number": num,
                            "disp": fmt_disp(num),
                            "masked": mask_num(num),
                            "otp": otp,
                            "ts": int(time.time()),
                        }
                        _otp_inbox.insert(0, entry)
                        del _otp_inbox[100:]
                        _live_traffic.insert(0, {
                            "service": svc,
                            "flag": flag,
                            "country": cname,
                            "masked": mask_num(num),
                            "ts": int(time.time()),
                        })
                        del _live_traffic[50:]
                        for it in _assigned_store[uid]["items"]:
                            if it["clean"] == num:
                                it["otp"] = otp
        except Exception:
            pass


@app.get("/health")
def health():
    return jsonify({"ok": True})


@app.get("/api/catalog")
def api_catalog():
    d = load_data()
    stock = d.get("stock", {})
    services = []
    for svc, raw in stock.items():
        nums = valid_nums(raw)
        if not nums:
            continue
        cmap = {}
        for c in nums:
            flag, cname = detect_country(c)
            cmap.setdefault(cname, {"name": cname, "flag": flag, "count": 0, "prefixes": {}})
            cmap[cname]["count"] += 1
            p = c[:5]
            cmap[cname]["prefixes"][p] = cmap[cname]["prefixes"].get(p, 0) + 1
        countries = []
        for cname, info in sorted(cmap.items(), key=lambda x: -x[1]["count"]):
            prefs = [{"prefix": k, "count": v} for k, v in sorted(info["prefixes"].items(), key=lambda x: -x[1])[:10]]
            countries.append({"name": cname, "flag": info["flag"], "count": info["count"], "prefixes": prefs})
        services.append({"name": svc, "count": len(nums), "countries": countries})
    return jsonify({"ok": True, "services": services})


@app.post("/api/assign")
def api_assign():
    body = request.get_json(force=True, silent=True) or {}
    uid = str(body.get("uid") or "guest")
    svc = str(body.get("service") or "").strip()
    country = str(body.get("country") or "__ALL__").strip()
    prefix = str(body.get("prefix") or "__ALL__").strip()
    mode = str(body.get("mode") or "get").strip()

    if not svc:
        return jsonify({"ok": False, "error": "Service required"}), 400

    with _store_lock:
        old = _assigned_store.get(uid)
        excl = {it["clean"] for it in (old or {}).get("items", [])} if mode == "change" else set()
        if mode == "release" and old:
            unused = [it["clean"] for it in old.get("items", []) if not it.get("otp")]
            push_numbers(old["service"], unused)
            _assigned_store.pop(uid, None)
            return jsonify({"ok": True, "released": len(unused), "items": []})

    picked = pop_numbers(svc, COUNT, country=country, prefix=prefix, exclude=excl)
    if not picked:
        return jsonify({"ok": False, "error": "No numbers left in stock"}), 404

    items = [{"clean": c, "disp": fmt_disp(c), "otp": ""} for c in picked]
    with _store_lock:
        _assigned_store[uid] = {
            "service": svc,
            "country": country,
            "prefix": prefix,
            "items": items,
            "ts": int(time.time()),
        }
    return jsonify({"ok": True, "service": svc, "country": country, "prefix": prefix, "items": items})


@app.get("/api/state")
def api_state():
    uid = str(request.args.get("uid") or "guest")
    with _store_lock:
        cur = _assigned_store.get(uid)
        user_otps = [x for x in _otp_inbox if x["uid"] == uid][:30]
        live = _live_traffic[:30]
    return jsonify({"ok": True, "current": cur, "otps": user_otps, "live": live})


@app.post("/api/admin/stock")
def api_admin_stock():
    body = request.get_json(force=True, silent=True) or {}
    if int(body.get("admin_id") or 0) != ADMIN_ID:
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    svc = str(body.get("service") or "WhatsApp").strip()
    raw_text = str(body.get("numbers") or "")
    nums = [clean_num(x) for x in re.findall(r"\d{7,15}", raw_text)]
    push_numbers(svc, nums)
    return jsonify({"ok": True, "added": len(nums), "service": svc})


HTML_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no"/>
<title>ZENEX Mini App</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{
  --bg:#0b101b; --card:#131b2e; --card2:#18223a; --text:#eef2ff; --muted:#94a3b8;
  --accent:#3b82f6; --ok:#10b981; --border:rgba(255,255,255,.08);
}
[data-theme="light"]{
  --bg:#f4f7fb; --card:#ffffff; --card2:#eef2f7; --text:#0f172a; --muted:#475569;
  --border:rgba(15,23,42,.1);
}
*{box-sizing:border-box;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
body{margin:0;background:var(--bg);color:var(--text);padding-bottom:84px}
header{position:sticky;top:0;z-index:10;background:var(--card);border-bottom:1px solid var(--border);padding:12px 14px;display:flex;justify-content:space-between;align-items:center}
.brand{font-weight:800;letter-spacing:.5px;font-size:16px}
.pill{background:var(--card2);border:1px solid var(--border);color:var(--text);border-radius:10px;padding:6px 10px;font-size:12px;cursor:pointer}
.wrap{padding:14px;max-width:680px;margin:0 auto}
.card{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:14px;margin-bottom:12px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px}
.btn{background:var(--card2);border:1px solid var(--border);color:var(--text);border-radius:12px;padding:11px 12px;font-size:13px;font-weight:600;cursor:pointer;text-align:left}
.btn.primary{background:var(--accent);border-color:transparent;color:#fff;text-align:center}
.btn.ok{background:var(--ok);border-color:transparent;color:#fff;text-align:center}
.num-row{display:flex;justify-content:space-between;align-items:center;background:var(--card2);border-radius:12px;padding:10px 12px;margin-bottom:8px}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px}
.muted{color:var(--muted);font-size:12px}
.nav{position:fixed;bottom:0;left:0;right:0;background:var(--card);border-top:1px solid var(--border);display:grid;grid-template-columns:repeat(4,1fr);padding:8px 6px;z-index:20}
.nav button{background:none;border:none;color:var(--muted);font-size:11px;font-weight:700;padding:6px;cursor:pointer;border-radius:10px}
.nav button.active{color:var(--accent);background:var(--card2)}
input,textarea{width:100%;background:var(--card2);border:1px solid var(--border);color:var(--text);border-radius:12px;padding:10px;margin-bottom:8px}
</style>
</head>
<body>
<header>
  <div class="brand">⚡ ZENEX PANEL</div>
  <div style="display:flex;gap:6px">
    <button class="pill" onclick="toggleTheme()">Theme</button>
    <button class="pill" onclick="refreshAll()">Sync</button>
  </div>
</header>

<div class="wrap">
  <div id="tab-home">
    <div class="card">
      <div class="muted">1. Select Service</div>
      <div id="services-box" class="grid" style="margin-top:8px"></div>
    </div>
    <div class="card" id="countries-card" style="display:none">
      <div class="muted">2. Select Country</div>
      <div id="countries-box" class="grid" style="margin-top:8px"></div>
    </div>
    <div class="card" id="prefixes-card" style="display:none">
      <div class="muted">3. Select Prefix</div>
      <div id="prefixes-box" class="grid" style="margin-top:8px"></div>
    </div>
    <div class="card" id="current-card" style="display:none">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
        <strong id="cur-title">Assigned Numbers</strong>
        <span class="muted" id="cur-meta"></span>
      </div>
      <div id="numbers-box"></div>
      <div class="grid" style="margin-top:8px">
        <button class="btn primary" onclick="assignAction('change')">🔄 Change</button>
        <button class="btn" style="text-align:center" onclick="assignAction('release')">♻️ Release</button>
      </div>
    </div>
  </div>

  <div id="tab-otp" style="display:none">
    <div class="card">
      <strong>OTP Inbox</strong>
      <input id="otp-search" placeholder="Search number or OTP..." oninput="renderOtps()" style="margin-top:8px"/>
      <div id="otp-box"></div>
    </div>
  </div>

  <div id="tab-live" style="display:none">
    <div class="card">
      <strong>Live Traffic</strong>
      <div id="live-box" style="margin-top:8px"></div>
    </div>
  </div>

  <div id="tab-profile" style="display:none">
    <div class="card">
      <strong>Profile</strong>
      <div class="muted" id="uid-label" style="margin-top:6px"></div>
    </div>
    <div class="card">
      <strong>Admin Stock Push</strong>
      <input id="adm-id" placeholder="Admin ID"/>
      <input id="adm-svc" value="WhatsApp" placeholder="Service"/>
      <textarea id="adm-nums" rows="4" placeholder="Paste numbers (one per line)"></textarea>
      <button class="btn ok" onclick="pushStock()">Upload Stock</button>
    </div>
  </div>
</div>

<nav class="nav">
  <button id="n-home" class="active" onclick="showTab('home')">Home</button>
  <button id="n-otp" onclick="showTab('otp')">OTP</button>
  <button id="n-live" onclick="showTab('live')">Live</button>
  <button id="n-profile" onclick="showTab('profile')">Profile</button>
</nav>

<script>
const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
if (tg) { tg.ready(); tg.expand(); }
const UID = (tg && tg.initDataUnsafe && tg.initDataUnsafe.user && tg.initDataUnsafe.user.id) ? String(tg.initDataUnsafe.user.id) : "guest";
document.getElementById("uid-label").textContent = "Telegram ID: " + UID;

let CATALOG = [], SEL_SVC = "", SEL_COUNTRY = "", SEL_PREFIX = "__ALL__", OTP_LIST = [];

function toggleTheme(){
  const cur = document.documentElement.getAttribute("data-theme");
  document.documentElement.setAttribute("data-theme", cur === "light" ? "" : "light");
}
function showTab(t){
  for (const k of ["home","otp","live","profile"]){
    document.getElementById("tab-"+k).style.display = (k===t) ? "" : "none";
    document.getElementById("n-"+k).classList.toggle("active", k===t);
  }
}
function copyText(v){
  navigator.clipboard?.writeText(v).catch(()=>{});
  if (tg && tg.showPopup) tg.showPopup({title:"Copied",message:v,buttons:[{type:"ok"}]});
}
async function loadCatalog(){
  const r = await fetch("/api/catalog");
  const j = await r.json();
  CATALOG = j.services || [];
  const box = document.getElementById("services-box");
  box.innerHTML = CATALOG.length ? "" : '<div class="muted">No stock yet. Upload in Profile.</div>';
  for (const s of CATALOG){
    const b = document.createElement("button");
    b.className = "btn";
    b.textContent = `${s.name} (${s.count})`;
    b.onclick = () => pickService(s.name);
    box.appendChild(b);
  }
}
function pickService(name){
  SEL_SVC = name; SEL_COUNTRY = ""; SEL_PREFIX = "__ALL__";
  const s = CATALOG.find(x => x.name === name);
  const cCard = document.getElementById("countries-card");
  const cBox = document.getElementById("countries-box");
  cBox.innerHTML = "";
  for (const c of (s?.countries || [])){
    const b = document.createElement("button");
    b.className = "btn";
    b.textContent = `${c.flag} ${c.name} (${c.count})`;
    b.onclick = () => pickCountry(c.name);
    cBox.appendChild(b);
  }
  cCard.style.display = "";
  document.getElementById("prefixes-card").style.display = "none";
}
function pickCountry(cname){
  SEL_COUNTRY = cname;
  const s = CATALOG.find(x => x.name === SEL_SVC);
  const c = (s?.countries || []).find(x => x.name === cname);
  const pCard = document.getElementById("prefixes-card");
  const pBox = document.getElementById("prefixes-box");
  pBox.innerHTML = "";
  const allBtn = document.createElement("button");
  allBtn.className = "btn";
  allBtn.textContent = "🌐 All Prefixes";
  allBtn.onclick = () => assignAction("get", "__ALL__");
  pBox.appendChild(allBtn);
  for (const p of (c?.prefixes || [])){
    const b = document.createElement("button");
    b.className = "btn";
    b.textContent = `${p.prefix}x (${p.count})`;
    b.onclick = () => assignAction("get", p.prefix);
    pBox.appendChild(b);
  }
  pCard.style.display = "";
}
async function assignAction(mode, prefix){
  if (prefix) SEL_PREFIX = prefix;
  const r = await fetch("/api/assign", {
    method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({uid:UID, service:SEL_SVC, country:SEL_COUNTRY, prefix:SEL_PREFIX, mode})
  });
  const j = await r.json();
  if (!j.ok){ alert(j.error || "Failed"); return; }
  await refreshAll();
}
function renderCurrent(cur){
  const card = document.getElementById("current-card");
  if (!cur || !cur.items || !cur.items.length){ card.style.display = "none"; return; }
  card.style.display = "";
  document.getElementById("cur-title").textContent = `${cur.service} · ${cur.country}`;
  document.getElementById("cur-meta").textContent = cur.prefix && cur.prefix !== "__ALL__" ? `${cur.prefix}x` : "All";
  const box = document.getElementById("numbers-box");
  box.innerHTML = "";
  for (const it of cur.items){
    const row = document.createElement("div");
    row.className = "num-row";
    row.innerHTML = `<div><div class="mono">${it.disp}</div><div class="muted">${it.otp ? "OTP: " + it.otp : "Waiting for OTP..."}</div></div><button class="pill" onclick="copyText('${it.clean}')">Copy</button>`;
    box.appendChild(row);
  }
}
function renderOtps(){
  const q = (document.getElementById("otp-search").value || "").toLowerCase();
  const box = document.getElementById("otp-box");
  const list = OTP_LIST.filter(x => !q || x.number.includes(q) || x.otp.toLowerCase().includes(q));
  box.innerHTML = list.length ? "" : '<div class="muted" style="margin-top:8px">No OTPs yet.</div>';
  for (const x of list){
    const row = document.createElement("div");
    row.className = "num-row";
    row.innerHTML = `<div><div class="mono">${x.disp}</div><div class="muted">${x.flag} ${x.service} · OTP: <b>${x.otp}</b></div></div><button class="pill" onclick="copyText('${x.otp}')">Copy OTP</button>`;
    box.appendChild(row);
  }
}
function renderLive(list){
  const box = document.getElementById("live-box");
  box.innerHTML = list.length ? "" : '<div class="muted">No live traffic yet.</div>';
  for (const x of list){
    const row = document.createElement("div");
    row.className = "num-row";
    row.innerHTML = `<div>${x.flag} <b>${x.service}</b> · <span class="mono">${x.masked}</span></div><span class="muted">Live</span>`;
    box.appendChild(row);
  }
}
async function refreshAll(){
  await loadCatalog();
  const r = await fetch("/api/state?uid=" + encodeURIComponent(UID));
  const j = await r.json();
  renderCurrent(j.current);
  OTP_LIST = j.otps || [];
  renderOtps();
  renderLive(j.live || []);
}
async function pushStock(){
  const r = await fetch("/api/admin/stock", {
    method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({
      admin_id: document.getElementById("adm-id").value,
      service: document.getElementById("adm-svc").value,
      numbers: document.getElementById("adm-nums").value
    })
  });
  const j = await r.json();
  alert(j.ok ? `Added ${j.added} numbers` : (j.error || "Error"));
  refreshAll();
}
refreshAll();
setInterval(refreshAll, 5000);
</script>
</body>
</html>
"""


@app.get("/")
def index():
    return Response(HTML_PAGE, mimetype="text/html")


@bot.message_handler(commands=["start"])
def cmd_start(message):
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    if WEBAPP_URL.startswith("https://"):
        kb.add(types.KeyboardButton("🚀 Open ZENEX Mini App", web_app=types.WebAppInfo(url=WEBAPP_URL)))
    else:
        kb.add(types.KeyboardButton("ℹ️ Set WEBAPP_URL first"))
    bot.send_message(message.chat.id, "⚡ <b>ZENEX Mini App</b> ready!", reply_markup=kb)


def bot_loop():
    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=25, long_polling_timeout=20)
        except Exception:
            time.sleep(2)


if __name__ == "__main__":
    threading.Thread(target=poller_loop, daemon=True).start()
    threading.Thread(target=bot_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT)
