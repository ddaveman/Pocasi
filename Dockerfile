FROM python:3.11-slim

WORKDIR /app

RUN pip install --no-cache-dir fastapi uvicorn python-multipart

COPY <<EOF /app/main.py
from fastapi import FastAPI, Request
from datetime import datetime

app = FastAPI(title="Pocasi Petrovice")

DATA = []

@app.post("/data/report/")
async def ecowitt(request: Request):
    form = await request.form()
    data = dict(form)
    data["_ts"] = datetime.utcnow().isoformat()
    DATA.append(data)
    if len(DATA) > 20000:
        DATA.pop(0)
    return {"ok": True}

@app.get("/")
def root():
    return {
        "app": "Pocasi Petrovice",
        "status": "running",
        "records": len(DATA)
    }

@app.get("/latest")
def latest():
    return DATA[-1] if DATA else {}
EOF

EXPOSE 8080

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]