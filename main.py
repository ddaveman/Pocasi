from fastapi import FastAPI, Request
from datetime import datetime

app = FastAPI(title="Pocasi")

DATA = []

def store(d):
    d["_ts"] = datetime.utcnow().isoformat()
    DATA.append(d)
    if len(DATA) > 50000:
        DATA.pop(0)

@app.get("/ping")
def ping():
    return {"ok": True}

# Wunderground endpoint (GET)
@app.get("/weatherstation/updateweatherstation.php")
async def wu_get(request: Request):
    store(dict(request.query_params))
    return {"success": 1}

# Wunderground endpoint (POST) – pro některé FW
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

@app.get("/")
def root():
    return {"app": "Pocasi", "status": "running", "records": len(DATA)}

@app.get("/latest")
def latest():
    return DATA[-1] if DATA else {}
