from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response, JSONResponse
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from collections import defaultdict
import math
import json
import urllib.request
import urllib.parse

app = FastAPI(title="Pocasi")

DATA = []
TZ = ZoneInfo("Europe/Prague")

# Petrovice (okres Ústí nad Labem) – 50°47′21″N, 13°58′35″E (přibližně)
PETROVICE_LAT = 50.78917
PETROVICE_LON = 13.97639

SENSITIVE_KEYS = {"PASSKEY"}  # nikdy nezobrazovat / neukládat klíče

# In-memory cache forecastů + log pro učení (date -> last seen forecast)
_forecast_cache = {"ts": None, "data": None}
_forecast_log_by_date = {}  # {"YYYY-MM-DD": {"tmax_c":..,"tmin_c":..,"rain_mm":..,"rain_prob":..,"seen_at":..}}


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

def _parse_iso(ts: str):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None

def _today_local_date():
    return datetime.now(timezone.utc).astimezone(TZ).date()

def _now_local():
    return datetime.now(timezone.utc).astimezone(TZ)

def _round(x, nd=1):
    try:
        return round(float(x), nd)
    except Exception:
        return None


# ---------- ingest endpoints ----------
@app.get("/ping")
def ping():
    return {"ok": True}

# Wunderground endpoint (GET)
@app.get("/weatherstation/updateweatherstation.php")
async def wu_get(request: Request):
    store(dict(request.query_params))
    return {"success": 1}

# Wunderground endpoint (POST)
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


# ---------- API: station now ----------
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


# ---------- daily averages for pills (station) ----------
def _iter_points_for_field(field: str):
    out = []
    for r in DATA:
        ts = r.get("_ts")
        if not ts:
            continue
        t_utc = _parse_iso(ts)
        if not t_utc:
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

    today_local = _today_local_date()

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


# ---------- forecast (Open-Meteo, no key) ----------
def _fetch_open_meteo_daily():
    # cache 30 minutes
    now = datetime.now(timezone.utc)
    if _forecast_cache["ts"] and _forecast_cache["data"]:
        age = (now - _forecast_cache["ts"]).total_seconds()
        if age < 1800:
            return _forecast_cache["data"]

    params = {
        "latitude": PETROVICE_LAT,
        "longitude": PETROVICE_LON,
        "timezone": "Europe/Prague",
        "forecast_days": 10,
        "daily": ",".join([
            "temperature_2m_max",
            "temperature_2m_min",
            "precipitation_sum",
            "precipitation_probability_max"
        ]),
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)

    req = urllib.request.Request(url, headers={"User-Agent": "pocasi-petrovice/1.0"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        body = resp.read().decode("utf-8")
        j = json.loads(body)

    _forecast_cache["ts"] = now
    _forecast_cache["data"] = j

    # update in-memory forecast log for learning
    try:
        d = j.get("daily", {}) or {}
        times = d.get("time", []) or []
        tmax = d.get("temperature_2m_max", []) or []
        tmin = d.get("temperature_2m_min", []) or []
        psum = d.get("precipitation_sum", []) or []
        pprob = d.get("precipitation_probability_max", []) or []
        seen_at = now.isoformat()
        n = min(len(times), len(tmax), len(tmin), len(psum), len(pprob))
        for i in range(n):
            day = str(times[i])
            _forecast_log_by_date[day] = {
                "tmax_c": float(tmax[i]),
                "tmin_c": float(tmin[i]),
                "rain_mm": float(psum[i]),
                "rain_prob": int(pprob[i]),
                "seen_at": seen_at,
            }
    except Exception:
        pass

    return j

@app.get("/api/forecast")
def api_forecast():
    try:
        j = _fetch_open_meteo_daily()
        d = j.get("daily", {}) or {}
        times = d.get("time", []) or []
        tmax = d.get("temperature_2m_max", []) or []
        tmin = d.get("temperature_2m_min", []) or []
        psum = d.get("precipitation_sum", []) or []
        pprob = d.get("precipitation_probability_max", []) or []

        out = []
        for i in range(min(len(times), len(tmax), len(tmin), len(psum), len(pprob))):
            out.append({
                "date": str(times[i]),
                "tmax_c": round(float(tmax[i]), 1),
                "tmin_c": round(float(tmin[i]), 1),
                "rain_mm": round(float(psum[i]), 1),
                "rain_prob": int(pprob[i]),
            })

        return {
            "place": "Petrovice (Ústecký kraj)",
            "lat": PETROVICE_LAT,
            "lon": PETROVICE_LON,
            "source": "open-meteo",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "days": out,
        }
    except Exception as e:
        return JSONResponse({"error": "forecast_failed", "detail": str(e)}, status_code=503)


# ---------- learning utilities ----------
def _observed_day_stats_temp_c(day_iso: str):
    """
    Return observed min/max/avg for outdoor temp (°C) for a given local date.
    """
    try:
        day = datetime.fromisoformat(day_iso).date()
    except Exception:
        return None

    vals = []
    for r in DATA:
        ts = r.get("_ts")
        if not ts:
            continue
        t_utc = _parse_iso(ts)
        if not t_utc:
            continue
        t_loc = t_utc.astimezone(TZ)
        if t_loc.date() != day:
            continue
        vf = to_float(r.get("tempf"))
        if vf is None:
            continue
        vals.append(f_to_c(vf))

    if not vals:
        return None

    return {
        "date": day_iso,
        "min_c": round(min(vals), 1),
        "max_c": round(max(vals), 1),
        "avg_c": round(sum(vals) / len(vals), 1),
        "n": len(vals),
    }

def _pressure_trend_hpa(hours: int = 3):
    """
    Pressure trend in hPa over last N hours, based on baromrelin (inHg).
    Returns: delta_hpa (recent - older) or None
    """
    if hours < 1:
        hours = 1
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours)

    pts = []
    for r in DATA:
        ts = r.get("_ts")
        if not ts:
            continue
        t = _parse_iso(ts)
        if not t:
            continue
        if t < cutoff:
            continue
        inhg = to_float(r.get("baromrelin"))
        if inhg is None:
            continue
        pts.append((t, inhg_to_hpa(inhg)))

    if len(pts) < 2:
        return None

    pts.sort(key=lambda x: x[0])
    older = pts[0][1]
    recent = pts[-1][1]
    return round(recent - older, 2)

def _learn_bias_from_history(max_days: int = 10):
    """
    Learn simple bias (obs - forecast) for tmax and tmin over recent days
    where we have:
      - observed daily stats from station
      - a saved forecast for that date in _forecast_log_by_date
    """
    today = _today_local_date()
    candidates = []
    for k in _forecast_log_by_date.keys():
        try:
            d = datetime.fromisoformat(k).date()
        except Exception:
            continue
        if d >= today:
            continue  # only past days
        candidates.append(d)

    candidates = sorted(set(candidates), reverse=True)[:max_days]

    bmax = []
    bmin = []
    used = []
    for d in candidates:
        day_iso = d.isoformat()
        obs = _observed_day_stats_temp_c(day_iso)
        fc = _forecast_log_by_date.get(day_iso)
        if not obs or not fc:
            continue
        # use observed min/max vs forecast min/max
        bmax.append(obs["max_c"] - float(fc["tmax_c"]))
        bmin.append(obs["min_c"] - float(fc["tmin_c"]))
        used.append(day_iso)

    bias = {
        "bias_tmax_c": round(sum(bmax) / len(bmax), 2) if bmax else 0.0,
        "bias_tmin_c": round(sum(bmin) / len(bmin), 2) if bmin else 0.0,
        "days_used": used[-5:],  # show up to last 5 used
        "n": len(used),
    }
    return bias


# ---------- my forecast: corrected forecast ----------
@app.get("/api/my_forecast")
def api_my_forecast():
    """
    My forecast = base forecast + learned bias correction + pressure-trend heuristic.
    Returns daily tmin/tmax and rain (prob + mm) with explanations.
    """
    base = api_forecast()
    if isinstance(base, JSONResponse):
        return base

    days = base.get("days", []) or []
    bias = _learn_bias_from_history(max_days=14)

    # Pressure trend heuristic:
    # - falling pressure in last 3h => increase rain_prob, slight cool-down
    # - rising pressure => decrease rain_prob
    dP = _pressure_trend_hpa(hours=3)  # hPa
    rain_adj = 0
    temp_adj = 0.0
    if dP is not None:
        if dP <= -2.0:
            rain_adj = 15
            temp_adj = -0.3
        elif dP <= -1.0:
            rain_adj = 8
            temp_adj = -0.2
        elif dP >= 2.0:
            rain_adj = -10
            temp_adj = +0.2
        elif dP >= 1.0:
            rain_adj = -5
            temp_adj = +0.1

    out = []
    for d in days:
        tmax = float(d["tmax_c"]) + bias["bias_tmax_c"] + temp_adj
        tmin = float(d["tmin_c"]) + bias["bias_tmin_c"] + temp_adj

        rp = int(d["rain_prob"]) + rain_adj
        rp = max(0, min(100, rp))

        out.append({
            "date": d["date"],
            "tmax_c": round(tmax, 1),
            "tmin_c": round(tmin, 1),
            "rain_mm": float(d["rain_mm"]),
            "rain_prob": rp,
            "explain": {
                "learned_bias_tmax_c": bias["bias_tmax_c"],
                "learned_bias_tmin_c": bias["bias_tmin_c"],
                "pressure_trend_hpa_3h": dP,
                "pressure_based_rain_prob_adj": rain_adj,
                "pressure_based_temp_adj_c": round(temp_adj, 2),
                "learn_days_used": bias["days_used"],
                "learn_n": bias["n"],
            }
        })

    return {
        "place": base.get("place"),
        "lat": base.get("lat"),
        "lon": base.get("lon"),
        "source": "open-meteo + local correction",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "days": out,
        "learning": bias,
        "pressure_trend_hpa_3h": dP,
    }


# ---------- PWA ----------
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
  // Minimal SW – keeps PWA installable & robust.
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
      --accent1: rgba(255,106,0,.22);
      --accent2: rgba(0,194,255,.18);
    }
    body{
      margin:0;
      background:
        radial-gradient(1200px 800px at 20% 10%, rgba(0,194,255,.18), transparent 60%),
        radial-gradient(900px 700px at 80% 20%, rgba(255,106,0,.18), transparent 55%),
        var(--bg);
      color:var(--text);
      font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial;
    }
    .wrap{max-width:980px;margin:0 auto;padding:18px 18px 102px;}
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
      background:linear-gradient(135deg, var(--accent1), var(--accent2));
      border-color:rgba(255,255,255,.22);
    }

    canvas{width:100%;height:260px}
    @media (max-width:820px){
      .grid{grid-template-columns:repeat(2,minmax(0,1fr));}
      .temp{font-size:56px;}
    }

    /* Forecast list */
    .forecast{display:grid;gap:10px;margin-top:12px}
    .frow{display:flex;align-items:center;justify-content:space-between;gap:10px}
    .date{font-weight:800}
    .hint{color:var(--muted);font-size:12px;margin-top:10px}

    /* Bottom nav */
    .bottom{
      position:fixed;left:0;right:0;bottom:0;
      background:rgba(10,15,30,.86);
      backdrop-filter: blur(10px);
      border-top:1px solid rgba(255,255,255,.10);
      padding:10px 12px;
      display:flex;justify-content:center;gap:10px;
      z-index:99;
    }
    .tab{
      width:min(760px, 100%);
      display:flex;gap:10px;
      background:rgba(255,255,255,.06);
      border:1px solid rgba(255,255,255,.10);
      border-radius:16px;
      padding:8px;
    }
    .tabbtn{
      flex:1;
      cursor:pointer;
      border:1px solid transparent;
      border-radius:12px;
      padding:10px 12px;
      background:transparent;
      color:var(--muted);
      font-weight:850;
      font-size:13px;
    }
    .tabbtn.active{
      color:var(--text);
      border-color:rgba(255,255,255,.18);
      background:linear-gradient(135deg, rgba(255,106,0,.18), rgba(0,194,255,.14));
    }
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
        <span class="pill">📲 Přidat na plochu: Sdílet → Přidat na plochu</span>
      </div>
    </div>

    <!-- PAGE: STATION -->
    <section id="page-station">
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
    </section>

    <!-- PAGE: FORECAST -->
    <section id="page-forecast" style="display:none">
      <div class="hero">
        <div class="k">Předpověď (teplota + srážky)</div>
        <div class="hint" id="fmeta">—</div>
        <div class="forecast" id="forecastList"></div>
      </div>
    </section>

    <!-- PAGE: MY FORECAST -->
    <section id="page-myforecast" style="display:none">
      <div class="hero">
        <div class="k">Moje předpověď (učená korekce pro Petrovice)</div>
        <div class="hint" id="mfmeta">—</div>
        <div class="forecast" id="myForecastList"></div>
      </div>
    </section>
  </div>

  <!-- Bottom menu -->
  <div class="bottom">
    <div class="tab">
      <button class="tabbtn active" id="btnStation">Meteostanice</button>
      <button class="tabbtn" id="btnForecast">Předpověď</button>
      <button class="tabbtn" id="btnMyForecast">Moje předpověď</button>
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

  function showPage(which){
    const station = $("page-station");
    const forecast = $("page-forecast");
    const myfc = $("page-myforecast");

    const b1 = $("btnStation");
    const b2 = $("btnForecast");
    const b3 = $("btnMyForecast");

    station.style.display = "none";
    forecast.style.display = "none";
    myfc.style.display = "none";

    b1.classList.remove("active");
    b2.classList.remove("active");
    b3.classList.remove("active");

    if(which === "forecast"){
      forecast.style.display = "block";
      b2.classList.add("active");
      loadForecast();
    } else if(which === "myforecast"){
      myfc.style.display = "block";
      b3.classList.add("active");
      loadMyForecast();
    } else {
      station.style.display = "block";
      b1.classList.add("active");
      tick();
    }
  }

  $("btnStation").addEventListener("click", () => showPage("station"));
  $("btnForecast").addEventListener("click", () => showPage("forecast"));
  $("btnMyForecast").addEventListener("click", () => showPage("myforecast"));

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

  async function loadForecast(){
    const list = $("forecastList");
    const meta = $("fmeta");
    list.innerHTML = "";

    const r = await fetch('/api/forecast', {cache:'no-store'});
    const j = await r.json();

    if(j.error){
      meta.textContent = "Předpověď se nepodařila načíst.";
      const div = document.createElement("div");
      div.className = "hint";
      div.textContent = j.detail || "—";
      list.appendChild(div);
      return;
    }

    meta.textContent = `Zdroj: ${j.source} · aktualizace: ${new Date(j.updated_at).toLocaleString('cs-CZ')}`;

    (j.days || []).forEach(d => {
      const row = document.createElement("div");
      row.className = "card";

      const date = new Date(d.date + "T00:00:00");
      const label = date.toLocaleDateString("cs-CZ", { weekday:"long", day:"2-digit", month:"2-digit" });

      const left = document.createElement("div");
      left.innerHTML = `<div class="date">${label}</div><div class="k">min ${round(d.tmin_c,1)} °C · max ${round(d.tmax_c,1)} °C</div>`;

      const right = document.createElement("div");
      const rainTxt = (d.rain_mm > 0) ? `${round(d.rain_mm,1)} mm` : "0 mm";
      right.innerHTML = `<div class="v">${rainTxt}</div><div class="k">pravděp. srážek ${d.rain_prob}%</div>`;

      const line = document.createElement("div");
      line.className = "frow";
      line.appendChild(left);
      line.appendChild(right);

      row.appendChild(line);
      list.appendChild(row);
    });
  }

  async function loadMyForecast(){
    const list = $("myForecastList");
    const meta = $("mfmeta");
    list.innerHTML = "";

    const r = await fetch('/api/my_forecast', {cache:'no-store'});
    const j = await r.json();

    if(j.error){
      meta.textContent = "Moje předpověď se nepodařila načíst.";
      const div = document.createElement("div");
      div.className = "hint";
      div.textContent = j.detail || "—";
      list.appendChild(div);
      return;
    }

    const learn = j.learning || {};
    const dp = j.pressure_trend_hpa_3h;
    const dpTxt = (dp === null || dp === undefined) ? "trend tlaku: —" : `trend tlaku 3h: ${dp} hPa`;

    meta.textContent =
      `Korekce: bias Tmax ${learn.bias_tmax_c ?? 0}°C, Tmin ${learn.bias_tmin_c ?? 0}°C · učeno z ${learn.n ?? 0} dnů · ${dpTxt}`;

    (j.days || []).forEach(d => {
      const row = document.createElement("div");
      row.className = "card";

      const date = new Date(d.date + "T00:00:00");
      const label = date.toLocaleDateString("cs-CZ", { weekday:"long", day:"2-digit", month:"2-digit" });

      const left = document.createElement("div");
      left.innerHTML = `<div class="date">${label}</div><div class="k">min ${round(d.tmin_c,1)} °C · max ${round(d.tmax_c,1)} °C</div>`;

      const right = document.createElement("div");
      const rainTxt = (d.rain_mm > 0) ? `${round(d.rain_mm,1)} mm` : "0 mm";
      right.innerHTML = `<div class="v">${rainTxt}</div><div class="k">pravděp. srážek ${d.rain_prob}%</div>`;

      const line = document.createElement("div");
      line.className = "frow";
      line.appendChild(left);
      line.appendChild(right);

      row.appendChild(line);
      list.appendChild(row);
    });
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

  // initial
  tick();
  setInterval(() => {
    // update only if on station page
    if ($("page-station").style.display !== "none") tick();
  }, 30000);
</script>
</body>
</html>
"""
