import os
import re
import json
import time
import threading
import logging
from typing import Optional, Tuple
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from flask import Flask, request, jsonify, Response
import telebot
from telebot import types

logging.basicConfig(level=logging.WARNING)
logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

BOT_TOKEN = os.environ.get(
    "TELEGRAM_BOT_TOKEN",
    "8724403886:AAH5xxC2n3SVG2GvwAXYKzDLcCELsAuoE18",
).strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "8523774444"))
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

DATA_FILE = "bot_data.json"
COUNT = 4  # একবারে ৪টা নাম্বার

app = Flask(__name__)
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", num_threads=24)


def _make_session() -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=20, pool_maxsize=40, max_retries=Retry(total=0))
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


_session = _make_session()
_file_lock = threading.Lock()
_reg_lock = threading.Lock()
_store_lock = threading.Lock()

_num_registry: dict = {}
_batch_store: dict = {}
_user_batches: dict = {}      # uid -> latest batch_key
_range_otp_stats: dict = {}   # (service, country, range_prefix) -> count
_live_events: list = []       # [{ts, service, country, masked_msg}]
_otp_delivered_count: int = 0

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
SORTED_COUNTRY_CODES = sorted(RAW_COUNTRY_PREFIXES.items(), key=lambda x: len(x[0]), reverse=True)


def clean_num(n) -> str:
    return re.sub(r"[^\d]", "", str(n or ""))


def fmt_disp(c: str) -> str:
    d = clean_num(c)
    return f"+{d}" if d else ""


def detect_country(clean_number: str) -> Tuple[str, str]:
    c = clean_num(clean_number)
    for prefix, (flag, name) in SORTED_COUNTRY_CODES:
        if c.startswith(prefix):
            return flag, name
    return "🌐", "International"


def detect_range_key(clean_number: str) -> str:
    c = clean_num(clean_number)
    return c[:6] if len(c) >= 6 else c


def extract_otp(txt) -> str:
    s = str(txt or "").strip()
    if not s:
        return ""
    m = re.search(r"\b(\d{3}[- ]\d{3})\b", s)
    if m:
        return m.group(1).replace(" ", "-")
    m2 = re.search(r"\b(\d{4,8})\b", s)
    return m2.group(1) if m2 else ""


def mask_otp_dots(otp: str) -> str:
    digits = re.sub(r"[^\d]", "", str(otp or ""))
    if not digits:
        return "••••"
    half = max(1, len(digits) // 2)
    return "•" * half + " " + "•" * max(1, len(digits) - half)


def is_admin(user_id) -> bool:
    try:
        return int(user_id) == int(ADMIN_ID)
    except Exception:
        return False


def _default_data() -> dict:
    return {"stock": {}, "groups": []}


def load_data() -> dict:
    with _file_lock:
        if not os.path.exists(DATA_FILE):
            return _default_data()
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                return _default_data()
            d.setdefault("stock", {})
            d.setdefault("groups", [])
            return d
        except Exception:
            return _default_data()


def save_data(data: dict):
    with _file_lock:
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DATA_FILE)


def _heat_label(cnt: int, max_cnt: int) -> str:
    if max_cnt <= 0 or cnt <= 0:
        return "Low"
    ratio = cnt / max_cnt
    if ratio >= 0.67:
        return "Hot"
    if ratio >= 0.34:
        return "Medium"
    return "Low"


def _get_country_ranges(service: str, country: str) -> list:
    data = load_data()
    nums = (data.get("stock") or {}).get(service) or []
    rng_stock = {}
    for n in nums:
        c = clean_num(n)
        if not (7 <= len(c) <= 15):
            continue
        _, cname = detect_country(c)
        if cname != country:
            continue
        rk = detect_range_key(c)
        rng_stock[rk] = rng_stock.get(rk, 0) + 1

    with _store_lock:
        stats = {
            rk: otp_cnt
            for (svc, ctry, rk), otp_cnt in _range_otp_stats.items()
            if svc == service and ctry == country
        }
    all_keys = set(rng_stock.keys()) | set(stats.keys())
    max_otp = max([stats.get(k, 0) for k in all_keys] or [0])
    out = []
    for rk in all_keys:
        otp_cnt = stats.get(rk, 0)
        out.append({
            "range": rk,
            "stock": rng_stock.get(rk, 0),
            "otp_count": otp_cnt,
            "heat": _heat_label(otp_cnt, max_otp),
        })
    out.sort(key=lambda x: (-x["otp_count"], -x["stock"], x["range"]))
    return out


def pop_stock_batch(
    service: str,
    country: Optional[str] = None,
    range_prefix: Optional[str] = None,
    exclude: Optional[set] = None,
    count: int = COUNT,
) -> list:
    excl = exclude or set()
    with _reg_lock:
        taken = excl | set(_num_registry.keys())
    data = load_data()
    stock = data.get("stock") or {}
    raw_list = list(stock.get(service) or [])

    picked, remain = [], []
    rp = clean_num(range_prefix or "")
    for num in raw_list:
        c = clean_num(num)
        if not (7 <= len(c) <= 15):
            continue
        _, cname = detect_country(c)
        ok_c = (not country) or (cname == country)
        ok_r = (not rp) or c.startswith(rp)
        if len(picked) < count and ok_c and ok_r and c not in taken:
            picked.append(c)
            taken.add(c)
        else:
            remain.append(c)

    if remain:
        stock[service] = remain
    else:
        stock.pop(service, None)
    data["stock"] = stock
    save_data(data)
    return picked


def _fetch_sms_feed() -> list:
    try:
        r = _session.get(SMS_API_URL, params={"limit": 25, "api_key": SMS_API_KEY}, timeout=4)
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
    global _otp_delivered_count
    seen_keys = set()
    while True:
        time.sleep(1.5)
        rows = _fetch_sms_feed()
        if not rows:
            continue
        now = time.time()
        for row in rows:
            raw_num = row.get("number") or row.get("phone") or row.get("to") or row.get("msisdn") or ""
            c_num = clean_num(raw_num)
            if not c_num:
                continue
            raw_txt = row.get("otp") or row.get("code") or row.get("message") or row.get("sms") or ""
            otp = extract_otp(raw_txt)
            if not otp:
                continue
            uniq = str(row.get("id") or f"{c_num}:{otp}:{row.get('created_at') or ''}")
            with _store_lock:
                if uniq in seen_keys:
                    continue
                seen_keys.add(uniq)
                if len(seen_keys) > 5000:
                    seen_keys.clear()
                svc = str(row.get("service") or row.get("app") or "WhatsApp").strip() or "WhatsApp"
                _, cname = detect_country(c_num)
                rk = detect_range_key(c_num)
                _range_otp_stats[(svc, cname, rk)] = _range_otp_stats.get((svc, cname, rk), 0) + 1
                _live_events.insert(0, {
                    "ts": now,
                    "service": svc,
                    "country": cname,
                    "masked_msg": mask_otp_dots(otp),
                })
                del _live_events[40:]
                _otp_delivered_count += 1

                for b in _batch_store.values():
                    for it in b["items"]:
                        if it["clean"] == c_num and not it.get("otp"):
                            it["otp"] = otp

            with _reg_lock:
                _num_registry.pop(c_num, None)


MINI_APP_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>ZENEX Mini App</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  body{margin:0;font-family:system-ui,sans-serif;background:#0b0f14;color:#e6edf3;padding:14px 14px 76px}
  .card{background:#141a22;border:1px solid #26303d;border-radius:12px;padding:12px;margin-bottom:10px}
  .row{display:flex;justify-content:space-between;align-items:center;gap:8px}
  .btn{padding:10px 12px;border:0;border-radius:10px;background:#238636;color:#fff;font-weight:600;cursor:pointer}
  .btn.sec{background:#21262d;border:1px solid #30363d}
  .chip{display:inline-block;padding:8px 12px;margin:4px 4px 0 0;border-radius:10px;background:#1d242e;border:1px solid #2e3a4a;cursor:pointer}
  .badge{font-size:11px;padding:2px 7px;border-radius:999px;font-weight:700}
  .Hot{background:#4c1d1d;color:#ff7b72}
  .Medium{background:#3d2f12;color:#e3b341}
  .Low{background:#1b2636;color:#79c0ff}
  .wait{color:#d29922;font-size:13px;margin-top:4px}
  .ok{color:#3fb950;font-weight:700;margin-top:4px}
  .muted{color:#8b949e;font-size:13px}
  .nav{position:fixed;bottom:0;left:0;right:0;display:flex;background:#141a22;border-top:1px solid #26303d}
  .nav button{flex:1;padding:12px;background:none;border:0;color:#8b949e;font-weight:600}
  .nav button.active{color:#58a6ff}
  input,textarea{width:100%;box-sizing:border-box;background:#0b0f14;color:#e6edf3;border:1px solid #26303d;border-radius:8px;padding:9px;margin-top:6px}
</style>
</head>
<body>
  <div class="row" style="margin-bottom:10px">
    <b>⚡ ZENEX</b>
    <button class="btn" style="padding:8px 14px" onclick="showTab('home')">Get Number</button>
  </div>
  <div id="view-home"></div>
  <div id="view-otp" style="display:none"></div>
  <div id="view-live" style="display:none"></div>
  <div id="view-admin" style="display:none"></div>

  <div class="nav">
    <button id="tab-home" class="active" onclick="showTab('home')">Home</button>
    <button id="tab-otp" onclick="showTab('otp')">OTP</button>
    <button id="tab-live" onclick="showTab('live')">Live</button>
    <button id="tab-admin" onclick="showTab('admin')">Admin</button>
  </div>

<script>
const tg = window.Telegram.WebApp;
tg.ready(); tg.expand();
const uid = (tg.initDataUnsafe && tg.initDataUnsafe.user && tg.initDataUnsafe.user.id) || 0;
let curSvc = '', curCountry = '', curRange = '';

function showTab(t){
  for(const k of ['home','otp','live','admin']){
    document.getElementById('view-'+k).style.display = (k===t)?'block':'none';
    document.getElementById('tab-'+k).classList.toggle('active', k===t);
  }
  if(t==='home') loadServices();
  if(t==='otp') loadBatch();
  if(t==='live') loadLive();
  if(t==='admin') loadAdmin();
}

async function loadServices(){
  const r = await fetch('/api/services');
  const d = await r.json();
  const el = document.getElementById('view-home');
  if(!d.services.length){ el.innerHTML = '<div class="card muted">স্টকে কোনো নাম্বার নেই।</div>'; return; }
  el.innerHTML = '<div class="card"><b>সার্ভিস সিলেক্ট করুন</b><br/>' +
    d.services.map(s=>`<span class="chip" onclick="loadCountries('${s.name.replace(/'/g,"\\'")}')">${s.name} (${s.count})</span>`).join('') + '</div><div id="sub"></div>';
}

async function loadCountries(svc){
  curSvc = svc;
  const r = await fetch('/api/countries?service='+encodeURIComponent(svc));
  const d = await r.json();
  document.getElementById('sub').innerHTML = `<div class="card"><b>${svc} — কান্ট্রি</b><br/>` +
    d.countries.map(c=>`<span class="chip" onclick="loadRanges('${c.country.replace(/'/g,"\\'")}')">${c.flag} ${c.country} (${c.count})</span>`).join('') + '</div>';
}

async function loadRanges(country){
  curCountry = country;
  const r = await fetch(`/api/ranges?service=${encodeURIComponent(curSvc)}&country=${encodeURIComponent(country)}`);
  const d = await r.json();
  document.getElementById('sub').innerHTML = `<div class="card">
    <div class="row"><b>${curSvc} · ${country}</b><button class="btn sec" onclick="loadCountries(curSvc)">Change Country</button></div>
    <div style="margin-top:8px">${d.ranges.map(x=>`
      <div class="card" style="margin:6px 0;cursor:pointer" onclick="assignBatch('${x.range}')">
        <div class="row"><b>Range ${x.range}</b><span class="badge ${x.heat}">${x.heat}</span></div>
        <div class="muted">OTP received: ${x.otp_count} · Stock: ${x.stock}</div>
      </div>`).join('')}</div>
  </div>`;
}

async function assignBatch(rng, isChange=false){
  curRange = rng || curRange;
  const r = await fetch('/api/assign',{
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({user_id: uid, service: curSvc, country: curCountry, range: curRange, change: isChange})
  });
  const d = await r.json();
  if(!d.ok){ alert(d.error || 'নাম্বার নেই'); return; }
  showTab('otp');
}

async function loadBatch(){
  const r = await fetch('/api/batch?user_id='+uid);
  const d = await r.json();
  const el = document.getElementById('view-otp');
  if(!d.items.length){ el.innerHTML = '<div class="card muted">এখনো কোনো নাম্বার নেওয়া হয়নি।</div>'; return; }
  el.innerHTML = `<div class="card row">
    <div><b>${d.service}</b> <span class="muted">· ${d.country}</span></div>
    <div style="display:flex;gap:6px">
      <button class="btn sec" onclick="showTab('home')">Change Country</button>
      <button class="btn" onclick="assignBatch(d_range(), true)">Change Number</button>
    </div>
  </div>` + d.items.map(it=>`
    <div class="card" onclick="tg.setClipboard('${it.clean}')">
      <div><b>${it.disp}</b></div>
      ${it.otp ? `<div class="ok">OTP: ${it.otp}</div>` : `<div class="wait">Waiting Code...</div>`}
    </div>`).join('');
  window._lastRange = d.range || '';
}
function d_range(){ return window._lastRange || curRange; }

async function loadLive(){
  const r = await fetch('/api/live');
  const d = await r.json();
  const el = document.getElementById('view-live');
  if(!d.items.length){ el.innerHTML = '<div class="card muted">No live OTP yet.</div>'; return; }
  el.innerHTML = '<div class="card"><b>Live OTP</b></div>' + d.items.map(it=>`
    <div class="card row">
      <div><b>${it.country}</b> <span class="muted">· ${it.service}</span></div>
      <div class="wait" style="letter-spacing:2px">${it.masked_msg}</div>
    </div>`).join('');
}

async function loadAdmin(){
  const r = await fetch('/api/admin/stats?user_id='+uid);
  const d = await r.json();
  const el = document.getElementById('view-admin');
  if(!d.ok){ el.innerHTML = '<div class="card muted">Admin only (Env ADMIN_ID).</div>'; return; }
  el.innerHTML = `<div class="card">
    <div>Total Stock: <b>${d.total_stock}</b> · Total OTPs: <b>${d.total_otps}</b></div>
    <input id="adm_svc" placeholder="Service (e.g. WhatsApp)" value="WhatsApp"/>
    <textarea id="adm_nums" rows="4" placeholder="Numbers (one per line)"></textarea>
    <button class="btn" style="margin-top:8px;width:100%" onclick="addStock()">Add Stock</button>
  </div>`;
}

async function addStock(){
  const r = await fetch('/api/admin/stock',{
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({
      user_id: uid,
      service: document.getElementById('adm_svc').value.trim(),
      numbers: document.getElementById('adm_nums').value
    })
  });
  const d = await r.json();
  alert(d.ok ? `Added ${d.added}` : (d.error || 'Error'));
  loadAdmin();
}

loadServices();
setInterval(()=>{
  if(document.getElementById('view-otp').style.display==='block') loadBatch();
  if(document.getElementById('view-live').style.display==='block') loadLive();
}, 2500);
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return Response(MINI_APP_HTML, mimetype="text/html")


@app.route("/api/services")
def api_services():
    stock = (load_data().get("stock") or {})
    out = [{"name": k, "count": len(v)} for k, v in stock.items() if isinstance(v, list) and v]
    return jsonify({"services": out})


@app.route("/api/countries")
def api_countries():
    svc = (request.args.get("service") or "").strip()
    nums = (load_data().get("stock") or {}).get(svc) or []
    counts = {}
    for n in nums:
        c = clean_num(n)
        if not (7 <= len(c) <= 15):
            continue
        flag, cname = detect_country(c)
        if cname not in counts:
            counts[cname] = {"flag": flag, "country": cname, "count": 0}
        counts[cname]["count"] += 1
    out = sorted(counts.values(), key=lambda x: (-x["count"], x["country"]))
    return jsonify({"countries": out})


@app.route("/api/ranges")
def api_ranges():
    svc = (request.args.get("service") or "").strip()
    country = (request.args.get("country") or "").strip()
    return jsonify({"ranges": _get_country_ranges(svc, country)})


@app.route("/api/assign", methods=["POST"])
def api_assign():
    body = request.get_json(force=True, silent=True) or {}
    uid = int(body.get("user_id") or 0)
    svc = (body.get("service") or "").strip()
    country = (body.get("country") or "").strip()
    rng = (body.get("range") or "").strip()
    is_change = bool(body.get("change"))

    exclude = set()
    with _store_lock:
        old_key = _user_batches.get(uid)
        old = _batch_store.get(old_key) if old_key else None
        if is_change and old:
            svc = svc or old["service"]
            country = country or old["country"]
            rng = rng or old["range"]
            exclude = {it["clean"] for it in old["items"]}
            with _reg_lock:
                for p in exclude:
                    _num_registry.pop(p, None)

    picked = pop_stock_batch(svc, country=country, range_prefix=rng, exclude=exclude, count=COUNT)
    if not picked:
        return jsonify({"ok": False, "error": "এই সিলেকশনে আর নাম্বার নেই"}), 404

    items = [{"clean": c, "disp": fmt_disp(c), "otp": ""} for c in picked]
    b_key = f"{uid}:{int(time.time()*1000)}"
    deadline = time.time() + 900
    with _store_lock:
        _batch_store[b_key] = {"user_id": uid, "service": svc, "country": country, "range": rng, "items": items}
        _user_batches[uid] = b_key
    with _reg_lock:
        for c in picked:
            _num_registry[c] = {"user_id": uid, "service": svc, "deadline": deadline}
    return jsonify({"ok": True, "items": items})


@app.route("/api/batch")
def api_batch():
    uid = int(request.args.get("user_id") or 0)
    with _store_lock:
        b_key = _user_batches.get(uid)
        b = _batch_store.get(b_key) if b_key else None
    if not b:
        return jsonify({"items": []})
    return jsonify(b)


@app.route("/api/live")
def api_live():
    with _store_lock:
        return jsonify({"items": list(_live_events[:30])})


@app.route("/api/admin/stats")
def api_admin_stats():
    uid = request.args.get("user_id")
    if not is_admin(uid):
        return jsonify({"ok": False}), 403
    stock = (load_data().get("stock") or {})
    total_stock = sum(len(v) for v in stock.values() if isinstance(v, list))
    return jsonify({"ok": True, "total_stock": total_stock, "total_otps": _otp_delivered_count})


@app.route("/api/admin/stock", methods=["POST"])
def api_admin_stock():
    body = request.get_json(force=True, silent=True) or {}
    if not is_admin(body.get("user_id")):
        return jsonify({"ok": False, "error": "Unauthorized"}), 403
    svc = (body.get("service") or "General").strip()
    found = [clean_num(x) for x in re.findall(r"\d{7,15}", str(body.get("numbers") or ""))]
    data = load_data()
    stock = data.get("stock") or {}
    cur = list(stock.get(svc) or [])
    seen = set(cur)
    added = 0
    for c in found:
        if c not in seen:
            cur.append(c)
            seen.add(c)
            added += 1
    stock[svc] = cur
    data["stock"] = stock
    save_data(data)
    return jsonify({"ok": True, "added": added})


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
