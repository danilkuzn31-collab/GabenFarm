import os
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "webapp"

app = FastAPI(title="Пухлый Габен Mini App")
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

@app.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html")

@app.get("/api/health")
async def health():
    return {"ok": True, "app": "Пухлый Габен"}

@app.get("/api/config")
async def config():
    # Demo stage: payment providers and Telegram auth will be connected later.
    return {"app_name": "Пухлый Габен", "currency": "G", "demo_mode": True}
