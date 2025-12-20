from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response, JSONResponse
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from collections import defaultdict
import math

app = FastAPI(title="Pocasi")

DATA = []
TZ = ZoneInfo("Europe/Prague")

SENSITIVE_KEYS = {"PASSKEY"}  # nikdy nezobrazovat / neukládat klíče


# ---------- helpers ----------
def f_to_c(f: float) -> float:
    return (f - 32.0) * 5.0 / 9.0

def inhg_to_hpa(inhg: float) -> float:
    return inhg * 33.8638866667

def mph_to_ms(mph: float) -> float:
    return mph * 0.44704

def inch_to_mm(inch: float) -> float:
    return inch * 25.4

def deg_to_cardinal(deg: float) -> str:
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    ix = int((deg + 22.5) // 45) % 8
    return dirs[ix]

def to_float(x, default=None):
    try:
        return float(x)
    except Exception:
        return default

def store(d: dict):
    # strip sensitive keys
    for k in list(d.keys()):
        if k in SENSITIVE_KEYS:
            d.pop(k, None)

    d["_ts"] = datetime.now(timezone.utc).isoformat()
    DATA.append(d)
    if len(DATA) > 50000:
        DATA.pop(0)

def latest_raw():
    return DATA[-1] if DATA else {}


# ---------- ingest endpoints ----------
@app.get("/ping")
def ping():
    return {"ok": True}

# Wunderground endpoint (GET)
@app.get("/weatherstation/updateweatherstation.php")
async def wu_get(request: Request):
    store(dict(request.query_params))
    return {"success": 1}

# Wunderground endpoint (POST) – některé FW
@app.post("/weatherstation/updateweatherstation.php")
async def wu_post(request: Request):
    try:
        form = await request.form()
        store(dict(form))
    except Exception:
        store({})
    return {"success": 1}

# Ecowitt custom upload (POST)
@app.post("/data/report")
async def ecowitt_a(request: Request):
    store(dict(await request.form()))
    return {"ok": True}

@app.post("/data/report/")
async def ecowitt_b(request: Request):
    store(dict(await request.form()))
    return {"ok": True}


# ---------- API ----------
@app.get("/api/latest")
def api_latest():
    return latest_raw()

@app.get("/api/now")
def api_now():
    r = latest_raw()

    temp_out_c = f_to_c(to_float(r.get("tempf"), math.nan)) if r.get("tempf") is not None else None
    temp_in_c  = f_to_c(to_float(r.get("tempinf"), math.nan)) if r.get("tempinf") is not None else None

    pressure_hpa = inhg_to_hpa(to_float(r.get("baromrelin"), math.nan)) if r.get("baromrelin") is not None else None

    wind_ms = mph_to_ms(to_float(r.get("windspeedmph"), math.nan)) if r.get("windspeedmph") is not None else None
    gust_ms = mph_to_ms(to_float(r.get("windgustmph"), math.nan)) if r.get("windgustmph") is not None else None

    wind_dir_deg = to_float(r.get("winddir"))
    wind_dir = deg_to_cardinal(wind_dir_deg) if wind_dir_deg is not None else None

    rain_today_mm = inch_to_mm(to_float(r.get("dailyrainin"), 0.0)) if r.get("dailyrainin") is not None else None

    return {
        "temp_out_c": None if temp_out_c is None else round(temp_out_c, 1),
        "temp_in_c": None if temp_in_c is None else round(temp_in_c, 1),
        "humidity_out": to_float(r.get("humidity")),
        "humidity_in": to_float(r.get("humidityin")),
        "pressure_hpa": None if pressure_hpa is None else round(pressure_hpa, 1),
        "wind_ms": None if wind_ms is None else round(wind_ms, 2),
        "gust_ms": None if gust_ms is None else round(gust_ms, 2),
        "wind_dir": wind_dir,
        "rain_today_mm": None if rain_today_mm is None else round(rain_today_mm, 2),
        "ts": r.get("_ts"),
        "stationtype": r.get("stationtype"),
        "model": r.get("model"),
        "interval_s": to_float(r.get("interval")),
    }

@app.get("/api/series")
def api_series(field: str = "tempf", hours: int = 24):
    # jednoduchý timeseries z paměti (fallback, kdybys to chtěl někdy použít)
    if hours < 1:
        hours = 1
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

    pts = []
    for r in DATA:
        ts = r.get("_ts")
        if not ts:
            continue
        try:
            t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except Exception:
            continue
        if t < cutoff:
            continue
        v = r.get(field)
        fv = to_float(v)
        if fv is None:
            continue
        pts.append({"t": ts, "v": fv})

    return {"field": field, "hours": hours, "points": pts[-2000:]}


# ---------- daily averages for pills ----------
def _iter_points_for_field(field: str):
    out = []
    for r in DATA:
        ts = r.get("_ts")
        if not ts:
            continue
        try:
            t_utc = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except Exception:
            continue
        t_local = t_utc.astimezone(TZ)
        v = to_float(r.get(field))
        if v is None:
            continue
        out.append((t_local.date(), v))
    return out

def _daily_avg_temp_out_c():
    by_day = defaultdict(list)
    for day, v_f in _iter_points_for_field("tempf"):
        by_day[day].append(f_to_c(v_f))

    series = []
    for day in sorted(by_day.keys()):
        vals = by_day[day]
        if not vals:
            continue
        avg = sum(vals) / len(vals)
        series.append({"date": day.isoformat(), "avg_c": round(avg, 1)})
    return series

@app.get("/api/daily")
def api_daily(period: str = "week"):
    """
    period:
      - yesterday
      - daybefore
      - week  (last 7 days incl. today if present)
      - all   (all days in memory)
    """
    series = _daily_avg_temp_out_c()
    if not series:
        return {"period": period, "points": []}

    today_local = datetime.now(timezone.utc).astimezone(TZ).date()

    if period == "yesterday":
        target = (today_local - timedelta(days=1)).isoformat()
        pts = [p for p in series if p["date"] == target]
        return {"period": period, "points": pts}

    if period == "daybefore":
        target = (today_local - timedelta(days=2)).isoformat()
        pts = [p for p in series if p["date"] == target]
        return {"period": period, "points": pts}

    if period == "week":
        start = today_local - timedelta(days=6)
        pts = [p for p in series if start.isoformat() <= p["date"] <= today_local.isoformat()]
        return {"period": period, "points": pts}

    if period == "all":
        return {"period": period, "points": series}

    return {"period": period, "points": []}


# ---------- PWA files ----------
@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse(
        {
            "name": "Pocasi Petrovice",
            "short_name": "Pocasi",
            "start_url": "/app",
            "display": "standalone",
            "background_color": "#0b1020",
            "theme_color": "#0b1020",
            "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
        },
        media_type="application/manifest+json",
    )

@app.get("/sw.js")
def sw():
    js = r"""
self.addEventListener('install', (e) => { self.skipWaiting(); });
self.addEventListener('activate', (e) => { self.clients.claim(); });
self.addEventListener('fetch', (e) => {
  // Network-first for API, simple SW for installability (keeps it robust).
});
"""
    return Response(content=js, media_type="application/javascript")

@app.get("/icon.svg")
def icon():
    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256">
    <defs>
      <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#ff6a00"/>
        <stop offset="1" stop-color="#00c2ff"/>
      </linearGradient>
    </defs>
    <rect width="256" height="256" rx="56" fill="url(#g)"/>
    <text x="50%" y="54%" dominant-baseline="middle" text-anchor="middle"
      font-family="system-ui, -apple-system, Segoe UI, Roboto, Arial" font-size="86" font-weight="800" fill="white">°C</text>
    </svg>"""
    return Response(content=svg, media_type="image/svg+xml")


# ---------- UI ----------
@app.get("/", response_class=HTMLResponse)
def root():
    return """<html><body>
    <p>App běží. Otevři <a href="/app">/app</a></p>
    </body></html>"""

@app.get("/app", response_class=HTMLResponse)
def app_ui():
    return """
<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Pocasi Petrovice</title>
  <link rel="manifest" href="/manifest.webmanifest" />
  <meta name="theme-color" content="#0b1020" />
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="default">
  <style>
    :root{
      --bg:#0b1020;
      --card:rgba(255,255,255,.07);
      --stroke:rgba(255,255,255,.12);
      --text:#eaf0ff;
      --muted:rgba(234,240,255,.72);
    }
    body{margin:0;background:radial-gradient(1200px 800px at 20% 10%, rgba(0,194,255,.18), transparent 60%),
                     radial-gradient(900px 700px at 80% 20%, rgba(255,106,0,.18), transparent 55%),
                     var(--bg);
         color:var(--text); font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial; }
    .wrap{max-width:980px;margin:0 auto;padding:22px;}
    .top{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;flex-wrap:wrap}
    h1{margin:0;font-size:20px;letter-spacing:.2px}
    .sub{margin-top:6px;color:var(--muted);font-size:12px}
    .hero{margin-top:14px;border:1px solid var(--stroke);border-radius:18px;padding:18px;background:var(--card)}
    .heroRow{display:flex;align-items:baseline;justify-content:space-between;gap:16px;flex-wrap:wrap}
    .temp{font-size:64px;font-weight:850;letter-spacing:-1px}
    .unit{font-size:18px;color:var(--muted);font-weight:700;margin-left:6px}
    .mini{color:var(--muted);font-size:13px;margin-top:8px}
    .grid{margin-top:12px;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
    .card{border:1px solid var(--stroke);border-radius:16px;padding:12px;background:var(--card)}
    .k{font-size:11px;color:var(--muted)}
    .v{margin-top:6px;font-size:18px;font-weight:800}
    .row{display:flex;gap:10px;flex-wrap:wrap}
    .pill{display:inline-flex;align-items:center;gap:8px;border:1px solid var(--stroke);border-radius:999px;padding:8px 10px;background:rgba(255,255,255,.05);color:var(--muted);font-size:12px}
    .pillbtn{
      cursor:pointer;
      border:1px solid var(--stroke);
      border-radius:999px;
      padding:8px 10px;
      background:rgba(255,255,255,.05);
      color:var(--muted);
      font-size:12px;
    }
    .pillbtn.active{
      color:var(--text);
      background:linear-gradient(135deg, rgba(255,106,0,.22), rgba(0,194,255,.18));
      border-color:rgba(255,255,255,.22);
    }
    canvas{width:100%;height:260px}
    @media (max-width:820px){ .grid{grid-template-columns:repeat(2,minmax(0,1fr));} .temp{font-size:56px;} }
  </style>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <div>
        <h1>Pocasi Petrovice</h1>
        <div class="sub" id="ts">—</div>
      </div>
      <div class="row">
        <span class="pill">🌡️ Teplota jako hlavní</span>
        <span class="pill" id="installHint">📲 Přidat na plochu: Sdílet → Přidat na plochu</span>
      </div>
    </div>

    <div class="hero">
      <div class="heroRow">
        <div>
          <div class="temp"><span id="tOut">—</span><span class="unit">°C</span></div>
          <div class="mini">Uvnitř: <b id="tIn">—</b> °C</div>
        </div>
        <div class="grid" style="min-width:320px;flex:1">
          <div class="card"><div class="k">Vlhkost venku</div><div class="v"><span id="hOut">—</span> %</div></div>
          <div class="card"><div class="k">Tlak</div><div class="v"><span id="p">—</span> hPa</div></div>
          <div class="card"><div class="k">Vítr</div><div class="v"><span id="w">—</span> m/s <span style="color:var(--muted);font-weight:700" id="wd">—</span></div></div>
          <div class="card"><div class="k">Srážky dnes</div><div class="v"><span id="r">—</span> mm</div></div>
        </div>
      </div>
    </div>

    <div class="hero" style="margin-top:12px">
      <div class="top" style="padding:0;margin:0;align-items:center">
        <div class="k" style="margin:0">Denní průměr venkovní teploty</div>
        <div class="row" style="gap:8px">
          <button class="pillbtn" data-period="yesterday">Včera</button>
          <button class="pillbtn" data-period="daybefore">Předevčírem</button>
          <button class="pillbtn active" data-period="week">Týden</button>
          <button class="pillbtn" data-period="all">Vše</button>
        </div>
      </div>
      <div style="margin-top:10px"><canvas id="chart"></canvas></div>
    </div>
  </div>

<script>
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(()=>{});
  }

  const $ = (id) => document.getElementById(id);

  function round(n, d=1){
    if(n===null || n===undefined || Number.isNaN(n)) return "—";
    const m = Math.pow(10,d);
    return (Math.round(n*m)/m).toFixed(d).replace(/\\.0$/,'');
  }

  let chart;
  let period = "week";

  async function loadNow(){
    const r = await fetch('/api/now', {cache:'no-store'});
    const j = await r.json();
    $('tOut').textContent = round(j.temp_out_c, 1);
    $('tIn').textContent  = round(j.temp_in_c, 1);
    $('hOut').textContent = round(j.humidity_out, 0);
    $('p').textContent    = round(j.pressure_hpa, 1);
    $('w').textContent    = round(j.wind_ms, 2);
    $('wd').textContent   = j.wind_dir || "—";
    $('r').textContent    = round(j.rain_today_mm, 2);

    const dt = j.ts ? new Date(j.ts) : null;
    $('ts').textContent = dt ? ("Aktualizace: " + dt.toLocaleString('cs-CZ')) : "—";
  }

  async function loadDaily(){
    const r = await fetch(`/api/daily?period=${encodeURIComponent(period)}`, {cache:'no-store'});
    const j = await r.json();
    const pts = j.points || [];

    const labels = pts.map(p => {
      const d = new Date(p.date + "T00:00:00");
      return d.toLocaleDateString("cs-CZ", { weekday: "short", day:"2-digit", month:"2-digit" });
    });
    const data = pts.map(p => p.avg_c);

    if(!chart){
      const ctx = document.getElementById('chart');
      chart = new Chart(ctx, {
        type: 'line',
        data: { labels, datasets: [{ label: '°C', data, tension: 0.25 }] },
        options: { responsive:true, plugins:{legend:{display:false}}, scales:{ x:{ticks:{maxTicksLimit:8}} } }
      });
    } else {
      chart.data.labels = labels;
      chart.data.datasets[0].data = data;
      chart.update();
    }
  }

  async function tick(){
    try{
      await loadNow();
      await loadDaily();
    } catch(e) {}
  }

  document.querySelectorAll(".pillbtn").forEach(btn => {
    btn.addEventListener("click", async () => {
      document.querySelectorAll(".pillbtn").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      period = btn.getAttribute("data-period");
      await loadDaily();
    });
  });

  tick();
  setInterval(tick, 30000);
</script>
</body>
</html>
"""
