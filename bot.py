import os
import re
import time
import threading
import logging
from typing import Optional, Tuple, List
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from flask import Flask, request, jsonify, Response
import telebot
from telebot import types

logging.basicConfig(level=logging.INFO)
logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

BOT_TOKEN = os.environ.get(
    "TELEGRAM_BOT_TOKEN",
    "8724403886:AAH5xxC2n3SVG2GvwAXYKzDLcCELsAuoE18",
).strip()

def _parse_admin_ids() -> set:
    raw = os.environ.get("ADMIN_IDS") or os.environ.get("ADMIN_ID") or "8523774444"
    ids = set()
    for part in str(raw).split(","):
        p = re.sub(r"[^\d]", "", part.strip())
        if p:
            ids.add(int(p))
    return ids or {8523774444}

ADMIN_IDS = _parse_admin_ids()
WEBAPP_URL = os.environ.get(
    "WEBAPP_URL", "https://tronex-production.up.railway.app"
).strip().rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))

SMS_API_URL = os.environ.get(
    "SMS_API_URL", "http://169.58.233.167/api/v1/sms"
).strip()
SMS_API_KEY = os.environ.get(
    "SMS_API_KEY", "pmg_b0b71d33b71076ecb3582e1c8b5bf400f505db6b1c699fd9"
).strip()

ACTIVE_WINDOW_SEC = 20 * 60
COUNT = 4

app = Flask(__name__)
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", num_threads=24)

def _make_session() -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=20, pool_maxsize=40, max_retries=Retry(total=0))
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s

_session = _make_session()
_state_lock = threading.Lock()

RAW_COUNTRY_PREFIXES = {
    "225": ("🇨🇮", "Côte d'Ivoire"),
    "880": ("🇧🇩", "Bangladesh"),
    "964": ("🇮🇶", "Iraq"),
    "91": ("🇮🇳", "India"),
    "92": ("🇵🇰", "Pakistan"),
    "20": ("🇪🇬", "Egypt"),
    "234": ("🇳🇬", "Nigeria"),
    "254": ("🇰🇪", "Kenya"),
    "62": ("🇮🇩", "Indonesia"),
    "84": ("🇻🇳", "Vietnam"),
    "66": ("🇹🇭", "Thailand"),
    "1": ("🇺🇸", "USA / Canada"),
    "7": ("🇷🇺", "Russia / Kazakhstan"),
    "44": ("🇬🇧", "United Kingdom"),
}
SORTED_PREFIXES = sorted(RAW_COUNTRY_PREFIXES.items(), key=lambda x: len(x[0]), reverse=True)

def clean_num(n) -> str:
    return re.sub(r"[^\d]", "", str(n or ""))

def detect_country(num: str) -> Tuple[str, str]:
    c = clean_num(num)
    for prefix, (flag, cname) in SORTED_PREFIXES:
        if c.startswith(prefix):
            return flag, cname
    return "🌐", "International"

def extract_otp(txt) -> str:
    s = str(txt or "").strip()
    if not s:
        return ""
    m = re.search(r"\b(\d{3}[- ]\d{3})\b", s)
    if m:
        return m.group(1).replace(" ", "-")
    m2 = re.search(r"\b(\d{4,8})\b", s)
    return m2.group(1) if m2 else ""

def is_admin_id(uid) -> bool:
    try:
        return int(uid) in ADMIN_IDS
    except Exception:
        return False

# Runtime pool (panel feed থেকে আসা নম্বর—কোনো ম্যানুয়াল নম্বর অ্যাড নেই)
_panel_pool: List[dict] = []       # [{num, service, country, ts}]
_assigned_numbers: dict = {}      # num -> {user_id, service, country, otp, updated_at}
_recent_events: list = []         # [{ts, service, country, num, otp, uniq}]
_user_inbox: dict = {}            # uid -> [{num, service, country, otp, prefix, ts}]
_seen_keys = set()

def _fetch_sms_feed() -> list:
    try:
        r = _session.get(SMS_API_URL, params={"limit": 50, "api_key": SMS_API_KEY}, timeout=4)
        if r.status_code != 200:
            return []
        j = r.json()
        for k in ("data", "sms", "messages", "results", "items", "list"):
            if isinstance(j.get(k), list):
                return [x for x in j[k] if isinstance(x, dict)]
        return []
    except Exception:
        return []

def _otp_poller_loop():
    while True:
        time.sleep(2.0)
        rows = _fetch_sms_feed()
        if not rows:
            continue
        now = time.time()
        for row in rows:
            raw_num = row.get("number") or row.get("phone") or row.get("to") or row.get("msisdn") or ""
            c_num = clean_num(raw_num)
            if not (7 <= len(c_num) <= 15):
                continue
            raw_txt = row.get("otp") or row.get("code") or row.get("message") or row.get("sms") or ""
            otp = extract_otp(raw_txt)
            svc = str(row.get("service") or row.get("app") or "WhatsApp").strip() or "WhatsApp"
            _, cname = detect_country(c_num)
            uniq = str(row.get("id") or f"{c_num}:{otp}:{row.get('created_at') or ''}")

            with _state_lock:
                if uniq in _seen_keys:
                    continue
                _seen_keys.add(uniq)
                if len(_seen_keys) > 5000:
                    _seen_keys.clear()

                if c_num not in _assigned_numbers and all(p["num"] != c_num for p in _panel_pool):
                    _panel_pool.append({"num": c_num, "service": svc, "country": cname, "ts": now})

                if otp:
                    _recent_events.append({"ts": now, "service": svc, "country": cname, "num": c_num, "otp": otp})
                    cutoff = now - ACTIVE_WINDOW_SEC
                    _recent_events[:] = [ev for ev in _recent_events if ev["ts"] >= cutoff]

                    if c_num in _assigned_numbers:
                        _assigned_numbers[c_num]["otp"] = otp
                        _assigned_numbers[c_num]["updated_at"] = now
                    for items in _user_inbox.values():
                        for it in items:
                            if it["num"] == c_num and not it.get("otp"):
                                it["otp"] = otp

def _get_20m_countries(service: str) -> list:
    now = time.time()
    cutoff = now - ACTIVE_WINDOW_SEC
    counts = {}
    with _state_lock:
        for ev in _recent_events:
            if ev["ts"] >= cutoff and ev["service"].lower() == service.lower():
                c = ev["country"]
                counts[c] = counts.get(c, 0) + 1
        for p in _panel_pool:
            if p["service"].lower() == service.lower():
                c = p["country"]
                counts.setdefault(c, 0)
    if not counts:
        counts = {"Côte d'Ivoire": 0, "Bangladesh": 0, "Iraq": 0, "India": 0}
    return sorted(
        [{"country": k, "active_20m": v} for k, v in counts.items()],
        key=lambda x: (-x["active_20m"], x["country"]),
    )

def _pick_from_panel(service: str, country: str, prefix: str, count: int) -> list:
    p_clean = clean_num(prefix)
    picked = []
    with _state_lock:
        # 1) prefix মিললে আগে নেওয়া হবে
        if p_clean:
            remaining = []
            for item in _panel_pool:
                ok_svc = item["service"].lower() == service.lower()
                ok_cntry = (not country) or (item["country"] == country)
                if len(picked) < count and ok_svc and ok_cntry and item["num"].startswith(p_clean):
                    picked.append(item)
                else:
                    remaining.append(item)
            _panel_pool[:] = remaining

        # 2) prefix না দিলে বা কম পড়লে ধারাবাহিকভাবে নেওয়া হবে
        if len(picked) < count:
            remaining = []
            for item in _panel_pool:
                ok_svc = item["service"].lower() == service.lower()
                ok_cntry = (not country) or (item["country"] == country)
                if len(picked) < count and ok_svc and ok_cntry:
                    picked.append(item)
                else:
                    remaining.append(item)
            _panel_pool[:] = remaining
    return picked

MINI_APP_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>ZENEX PANEL</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  body{margin:0;font-family:system-ui,sans-serif;background:#0d1117;color:#e6edf3;padding:14px 14px 76px}
  .card{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:12px;margin-bottom:10px}
  .btn{width:100%;padding:11px;border:0;border-radius:10px;background:#238636;color:#fff;font-weight:600;margin-top:8px;cursor:pointer}
  .chip{display:inline-block;padding:8px 12px;margin:4px;border-radius:10px;background:#21262d;border:1px solid #30363d;cursor:pointer}
  .chip.active{border-color:#58a6ff;color:#58a6ff}
  .muted{color:#8b949e;font-size:13px}
  .otp-wait{color:#d29922;font-size:13px;margin-top:4px}
  .otp-ok{color:#3fb950;font-weight:700;margin-top:4px}
  input{width:100%;box-sizing:border-box;background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:8px;padding:9px;margin-top:6px}
  .nav{position:fixed;bottom:0;left:0;right:0;display:flex;background:#161b22;border-top:1px solid #30363d}
  .nav button{flex:1;padding:12px;background:none;border:0;color:#8b949e;font-weight:600}
  .nav button.active{color:#58a6ff}
</style>
</head>
<body>
  <h3>⚡ ZENEX PANEL</h3>
  <div id="view-home"></div>
  <div id="view-otp" style="display:none"></div>
  <div id="view-live" style="display:none"></div>
  <div id="view-profile" style="display:none"></div>

  <div class="nav">
    <button id="tab-home" class="active" onclick="showTab('home')">Home</button>
    <button id="tab-otp" onclick="showTab('otp')">OTP</button>
    <button id="tab-live" onclick="showTab('live')">Live</button>
    <button id="tab-profile" onclick="showTab('profile')">Profile</button>
  </div>

<script>
const tg = window.Telegram.WebApp;
tg.ready(); tg.expand();
const uid = (tg.initDataUnsafe && tg.initDataUnsafe.user && tg.initDataUnsafe.user.id) || 0;
let svc = 'WhatsApp', country = '', prefix = '';

function showTab(t){
  for(const k of ['home','otp','live','profile']){
    document.getElementById('view-'+k).style.display = (k===t)?'block':'none';
    document.getElementById('tab-'+k).classList.toggle('active', k===t);
  }
  if(t==='home') renderHome();
  if(t==='otp') loadInbox();
  if(t==='live') loadLive();
  if(t==='profile') loadProfile();
}

async function renderHome(){
  const el = document.getElementById('view-home');
  const services = ['WhatsApp','Facebook','Telegram','TikTok'];
  el.innerHTML = `<div class="card">
    <b>Service</b><br/>
    ${services.map(s=>`<span class="chip ${svc===s?'active':''}" onclick="pickSvc('${s}')">${s}</span>`).join('')}
    <div id="countries" style="margin-top:8px"></div>
    <label class="muted" style="display:block;margin-top:8px">Prefix (optional — ফাঁকা রাখলে ধারাবাহিক)</label>
    <input id="pfx_inp" placeholder="e.g. 225 or 880" value="${prefix}" oninput="prefix=this.value.trim()"/>
    <button class="btn" onclick="getNumber()">Get Number</button>
  </div>`;
  loadCountries();
}

function pickSvc(s){ svc = s; renderHome(); }

async function loadCountries(){
  const r = await fetch('/api/countries?service='+encodeURIComponent(svc));
  const d = await r.json();
  const box = document.getElementById('countries');
  box.innerHTML = '<div class="muted">Active Countries (last 20m):</div>' +
    d.countries.map(c=>`<span class="chip ${country===c.country?'active':''}" onclick="pickCountry('${c.country.replace(/'/g,"\\'")}')">${c.country}</span>`).join('');
}

function pickCountry(c){ country = c; loadCountries(); }

async function getNumber(){
  const r = await fetch('/api/get-number',{
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({user_id: uid, service: svc, country: country, prefix: prefix})
  });
  const d = await r.json();
  if(!d.ok){ alert(d.error || 'No number available'); return; }
  showTab('otp');
}

async function loadInbox(){
  const r = await fetch('/api/inbox?user_id='+uid);
  const d = await r.json();
  const el = document.getElementById('view-otp');
  if(!d.items.length){ el.innerHTML = '<div class="card muted">No numbers yet.</div>'; return; }
  el.innerHTML = d.items.map(it=>`
    <div class="card">
      <div><b>+${it.num}</b> <span class="muted">(${it.service} · ${it.country})</span></div>
      ${it.otp ? `<div class="otp-ok">OTP: ${it.otp}</div>` : `<div class="otp-wait">Waiting Code...</div>`}
    </div>`).join('');
}

async function loadLive(){
  const r = await fetch('/api/live');
  const d = await r.json();
  const el = document.getElementById('view-live');
  if(!d.items.length){ el.innerHTML = '<div class="card muted">No live OTP in last 20m.</div>'; return; }
  el.innerHTML = d.items.map(it=>`<div class="card"><b>${it.country}</b> — ••••</div>`).join('');
}

async function loadProfile(){
  const r = await fetch('/api/admin/check?user_id='+uid);
  const d = await r.json();
  const el = document.getElementById('view-profile');
  el.innerHTML = `<div class="card">
    <div>Telegram ID: <b>${uid}</b></div>
    <div>Role: <b>${d.is_admin ? 'Admin (Env Verified)' : 'User'}</b></div>
    <div class="muted" style="margin-top:6px">Number upload disabled. Numbers come strictly from panel feed.</div>
  </div>`;
}

renderHome();
setInterval(()=>{
  if(document.getElementById('view-otp').style.display==='block') loadInbox();
  if(document.getElementById('view-live').style.display==='block') loadLive();
}, 3000);
</script>
</body>
</html>
"""

@app.route("/")
def index():
    return Response(MINI_APP_HTML, mimetype="text/html")

@app.route("/api/countries")
def api_countries():
    svc = (request.args.get("service") or "WhatsApp").strip()
    return jsonify({"countries": _get_20m_countries(svc)})

@app.route("/api/get-number", methods=["POST"])
def api_get_number():
    body = request.get_json(force=True, silent=True) or {}
    uid = int(body.get("user_id") or 0)
    svc = (body.get("service") or "WhatsApp").strip()
    country = (body.get("country") or "").strip()
    prefix = (body.get("prefix") or "").strip()

    picked = _pick_from_panel(svc, country, prefix, COUNT)
    if not picked:
        return jsonify({"ok": False, "error": "Panel feed-এ এখনো নম্বর আসেনি"}), 404

    now = time.time()
    created = []
    with _state_lock:
        lst = _user_inbox.setdefault(uid, [])
        for p in picked:
            c = p["num"]
            item = {"num": c, "service": svc, "country": p["country"], "otp": "", "prefix": prefix, "ts": now}
            _assigned_numbers[c] = {"user_id": uid, "service": svc, "country": p["country"], "otp": "", "updated_at": now}
            lst.insert(0, item)
            created.append(item)
    return jsonify({"ok": True, "items": created})

@app.route("/api/inbox")
def api_inbox():
    uid = int(request.args.get("user_id") or 0)
    with _state_lock:
        items = list(_user_inbox.get(uid, []))
    return jsonify({"items": items})

@app.route("/api/live")
def api_live():
    cutoff = time.time() - ACTIVE_WINDOW_SEC
    with _state_lock:
        items = [{"country": ev["country"]} for ev in reversed(_recent_events) if ev["ts"] >= cutoff]
    return jsonify({"items": items[:30]})

@app.route("/api/admin/check")
def api_admin_check():
    uid = request.args.get("user_id")
    return jsonify({"is_admin": is_admin_id(uid)})

@app.route("/api/admin/stock", methods=["POST"])
def api_admin_stock_disabled():
    return jsonify({"ok": False, "error": "Manual number upload is disabled"}), 403

@bot.message_handler(commands=["start"])
def handle_start(message):
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("📲 Get Number", web_app=types.WebAppInfo(url=WEBAPP_URL)))
    bot.send_message(message.chat.id, "⚡ ZENEX Mini App প্রস্তুত:", reply_markup=kb)

def _run_bot():
    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=25, long_polling_timeout=20)
        except Exception as e:
            print(f"[POLL-RETRY] {e}")
            time.sleep(2)

if __name__ == "__main__":
    threading.Thread(target=_otp_poller_loop, daemon=True).start()
    threading.Thread(target=_run_bot, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT)
