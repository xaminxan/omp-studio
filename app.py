"""OMP Studio FastAPI entrypoint ? standalone orchestration console + API."""
from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    """Load simple KEY=VALUE pairs from repo-root .env without overriding process env."""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        k = k.strip()
        if not k or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        os.environ.setdefault(k, v)


_load_dotenv(ROOT / ".env")

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from auth import router as auth_router
from router import router as orchestra_router
from service import engine_home

STATIC_DIR = ROOT / "static"

app = FastAPI(title="OMP Studio", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def frame_friendly_headers(request: Request, call_next):
    response = await call_next(request)
    ancestors = os.environ.get("OMP_STUDIO_FRAME_ANCESTORS", "'self' http://*:* https://*:*")
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        f"font-src 'self' data:; img-src 'self' data: blob:; connect-src 'self'; "
        f"object-src 'none'; base-uri 'self'; frame-ancestors {ancestors}"
    )
    if "x-frame-options" in response.headers:
        del response.headers["x-frame-options"]
    return response


app.include_router(auth_router)
app.include_router(orchestra_router)


@app.get("/healthz")
@app.get("/v1/health")
def health() -> JSONResponse:
    try:
        eng = str(engine_home())
        eng_ok = True
    except Exception as e:
        eng = str(e)
        eng_ok = False
    return JSONResponse({"ok": True, "service": "omp-studio", "engine_ok": eng_ok, "engine": eng})


if (STATIC_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(STATIC_DIR / "assets")), name="assets")


@app.get("/")
@app.get("/{full_path:path}")
def spa_fallback(full_path: str = ""):
    if full_path.startswith("v1/"):
        return JSONResponse({"error": "not found", "error_code": "not_found"}, status_code=404)
    cand = (STATIC_DIR / full_path).resolve()
    if full_path and cand.is_file() and cand.is_relative_to(STATIC_DIR.resolve()):
        return FileResponse(str(cand))
    index = STATIC_DIR / "index.html"
    if index.is_file():
        return FileResponse(str(index))
    return JSONResponse({"ok": True, "service": "omp-studio", "ui": "not_built"})
