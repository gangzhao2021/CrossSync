"""CrossSync FastAPI application: pages, access control, runtime config and route wiring.

Route modules:
- transfers: chunked and stream uploads
- library: listing, verification, downloads and deletes for the two file areas
- pairing: the QR page's scan notification
"""
import asyncio
import hashlib
import io
import os
import secrets
import shutil
import socket
import uuid
from contextlib import asynccontextmanager
from typing import Optional
from urllib.parse import urlencode

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .config import ensure_dirs, load_env_overrides, set_display_name, set_downloads_dir, settings

load_env_overrides()
ensure_dirs()

from . import devices, events, library, metadb, pairing, texts, transfer_log, transfers  # noqa: E402  (need settings loaded first)
from .common import is_host_request, run_io  # noqa: E402
from .discovery import REFRESH_SECONDS, advertiser, certificate_covers  # noqa: E402
from .utils import folder_picker_available, get_lan_ip, pick_folder  # noqa: E402

static_dir = os.path.join(os.path.dirname(__file__), "static")
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))
FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#247c6d"/><path fill="#fffefa" d="M18 19h12v6h-6v14h6v6H18V19Zm16 0h12v6h-8v5h7v6h-7v9h-6V19Z"/></svg>"""
PUBLIC_PATHS = {"/favicon.ico", "/manifest.webmanifest", "/sw.js", "/ca.crt", "/healthz"}
# A device still waiting for approval may only ask whether it has been allowed,
# and tell the computer's QR page that it scanned the code.
WAITING_PATHS = {"/api/device/status", "/api/scanned"}


def compute_asset_version() -> str:
    """Fingerprint static assets so templates and the service worker bust caches automatically."""
    digest = hashlib.sha256()
    for root, dirs, names in os.walk(static_dir):
        dirs.sort()
        for name in sorted(names):
            full = os.path.join(root, name)
            stat = os.stat(full)
            digest.update(f"{os.path.relpath(full, static_dir)}:{stat.st_size}:{stat.st_mtime_ns}".encode())
    return digest.hexdigest()[:12]


ASSET_VERSION = compute_asset_version()
templates.env.globals["asset_version"] = ASSET_VERSION


@asynccontextmanager
async def lifespan(_: FastAPI):
    async def cleanup_loop():
        while True:
            try:
                await run_io(transfers.upload_store.cleanup_expired)
                await run_io(transfer_log.prune_missing)
            except Exception:
                pass
            await asyncio.sleep(3600)

    async def discovery_loop():
        await advertiser.start()
        while True:
            await asyncio.sleep(REFRESH_SECONDS)
            try:
                await advertiser.refresh()
            except Exception:
                pass

    cleanup_task = asyncio.create_task(cleanup_loop())
    discovery_task = asyncio.create_task(discovery_loop())
    try:
        yield
    finally:
        cleanup_task.cancel()
        discovery_task.cancel()
        await advertiser.stop()


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=static_dir), name="static")
app.include_router(transfers.router)
app.include_router(library.router)
app.include_router(pairing.router)
app.include_router(events.router)
app.include_router(devices.router)
app.include_router(texts.router)


def phone_host(request: Request) -> str:
    """The host name phones should use: the stable .local name when it works, else the LAN IP."""
    if advertiser.active:
        if request.url.scheme != "https" or certificate_covers(server_certificate_path(), advertiser.hostname):
            return advertiser.hostname
    return get_lan_ip()


def app_url_for_request(request: Request, sid: Optional[str] = None, host: Optional[str] = None):
    host = host or phone_host(request)
    scheme = request.url.scheme or "http"
    port = request.url.port or settings.port
    params = {}
    if settings.access_token:
        params["k"] = settings.access_token
    if sid:
        params["sid"] = sid
    query = f"?{urlencode(params)}" if params else ""
    return host, f"{scheme}://{host}:{port}/app{query}"


@app.middleware("http")
async def access_gate(request: Request, call_next):
    path = request.scope.get("path", "")
    if path in PUBLIC_PATHS or path.startswith("/static/") or is_host_request(request):
        return await call_next(request)

    authorization = request.headers.get("authorization", "")
    bearer = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    query_token = request.query_params.get("k", "")
    token = bearer or request.headers.get("x-crosssync-token", "") or request.cookies.get("crosssync_access", "") or query_token
    if token and settings.access_token and secrets.compare_digest(token, settings.access_token):
        device_id, issue_cookie = devices.identify(request)
        if query_token and request.method == "GET" and path == "/app":
            clean_query = urlencode([(key, value) for key, value in request.query_params.multi_items() if key != "k"])
            response = RedirectResponse(str(request.url.replace(query=clean_query)), status_code=303)
        elif not settings.require_device_approval or path in WAITING_PATHS or await run_io(devices.is_approved, device_id):
            if settings.require_device_approval and path not in WAITING_PATHS:
                await run_io(devices.touch, device_id)
            response = await call_next(request)
        else:
            response = waiting_response(request, devices.request_access(
                device_id, request.headers.get("user-agent", ""), request.client.host if request.client else "",
            ))
        secure = request.url.scheme == "https"
        cookie_age = 60 * 60 * 24 * 180
        response.set_cookie("crosssync_access", settings.access_token, httponly=True, secure=secure,
                            samesite="strict", max_age=cookie_age)
        if issue_cookie:
            response.set_cookie(devices.DEVICE_COOKIE, device_id, httponly=True, secure=secure,
                                samesite="strict", max_age=cookie_age * 2)
        return response

    await asyncio.sleep(0.15)
    if path.startswith("/api/") or path.startswith("/dl/"):
        return JSONResponse({"detail": "需要 CrossSync 访问令牌"}, status_code=401)
    return HTMLResponse("<h3>需要 CrossSync 访问令牌</h3><p>请从电脑端二维码重新打开。</p>", status_code=401)


def waiting_response(request: Request, state: str):
    """What a device sees until the computer allows it."""
    if request.url.path.startswith("/api/") or request.url.path.startswith("/dl/"):
        detail = "电脑拒绝了这台设备" if state == "denied" else "等待电脑上允许这台设备"
        return JSONResponse({"detail": detail, "device": state}, status_code=403)
    return templates.TemplateResponse(request, "waiting.html", {
        "computer_name": computer_display_name(),
        "state": state,
    }, status_code=403)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    sid = uuid.uuid4().hex
    host = phone_host(request)
    ip = get_lan_ip()
    port = request.url.port or settings.port
    return templates.TemplateResponse(request, "index.html", {
        # The QR image carries the full link with the token; the page itself
        # only shows the short address, so the token is not on screen.
        "app_address": f"{host}:{port}",
        "ip_address": f"{ip}:{port}",
        "uses_name": host != ip,
        "computer_name": computer_display_name(),
        "access_token": settings.access_token,
        "sid": sid,
        "ca_available": ca_certificate_available(),
        "is_https": request.url.scheme == "https",
    })


@app.get("/favicon.ico")
async def favicon():
    return HTMLResponse(FAVICON_SVG, media_type="image/svg+xml")


@app.get("/manifest.webmanifest")
async def manifest():
    return FileResponse(os.path.join(static_dir, "manifest.webmanifest"), media_type="application/manifest+json")


@app.get("/sw.js")
async def service_worker():
    with open(os.path.join(static_dir, "sw.js"), encoding="utf-8") as f:
        script = f.read().replace("__ASSET_VERSION__", ASSET_VERSION)
    return Response(
        script,
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


def ca_certificate_path() -> str:
    return os.path.join(settings.cert_dir, "ca.crt")


def server_certificate_path() -> str:
    return os.path.join(settings.cert_dir, "cert.pem")


def ca_certificate_available() -> bool:
    return os.path.isfile(ca_certificate_path())


@app.get("/ca.crt")
async def ca_certificate():
    if not ca_certificate_available():
        raise HTTPException(status_code=404, detail="CA certificate has not been generated")
    return FileResponse(ca_certificate_path(), media_type="application/x-x509-ca-cert", filename="CrossSync-Local-CA.crt")


@app.get("/qr.png")
async def qr_png(request: Request):
    import qrcode

    # ?via=ip renders the fallback code for networks where .local names do not resolve.
    host = get_lan_ip() if request.query_params.get("via") == "ip" else None
    _, url = app_url_for_request(request, request.query_params.get("sid"), host=host)
    buf = io.BytesIO()
    qrcode.make(url).save(buf, format="PNG")
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/png")


@app.get("/app", response_class=HTMLResponse)
async def app_page(request: Request):
    return templates.TemplateResponse(request, "app.html", {
        "lan_ip": get_lan_ip(),
        "chunk_size": settings.default_chunk_size,
        "max_concurrency": settings.max_concurrency,
    })


@app.get("/shortcuts", response_class=HTMLResponse)
async def shortcuts_guide(request: Request):
    """How to send from the iPhone share sheet with Shortcuts, with this computer's values filled in."""
    if not is_host_request(request):
        raise HTTPException(status_code=403, detail="只能在运行 CrossSync 的电脑上查看")
    host = phone_host(request)
    port = request.url.port or settings.port
    return templates.TemplateResponse(request, "shortcuts.html", {
        "base_url": f"{request.url.scheme}://{host}:{port}",
        "access_token": settings.access_token or "",
    })


@app.get("/healthz")
async def healthz():
    return JSONResponse({"ok": True})


def computer_display_name() -> str:
    return settings.display_name or socket.gethostname()


def downloads_free_bytes() -> Optional[int]:
    try:
        return shutil.disk_usage(settings.downloads_dir).free
    except OSError:
        return None


@app.get("/api/config")
async def api_config(request: Request):
    host_request = is_host_request(request)
    return JSONResponse({
        "server_id": await run_io(metadb.server_id),
        "downloads_dir": settings.downloads_dir,
        "downloads_free_bytes": downloads_free_bytes(),
        "outbox_dir": settings.outbox_dir,
        "computer_name": computer_display_name(),
        "hostname": socket.gethostname(),
        "has_display_name": bool(settings.display_name),
        "lan_ip": get_lan_ip(),
        "default_chunk_size": settings.default_chunk_size,
        "max_concurrency": settings.max_concurrency,
        "direct_upload_assembly": settings.direct_upload_assembly,
        "record_upload_checksums": settings.record_upload_checksums,
        "is_host_device": host_request,
        "can_choose_downloads_dir": host_request and folder_picker_available(),
        "request_scheme": request.url.scheme,
        "ca_certificate_available": ca_certificate_available(),
    })


@app.post("/api/config/downloads-dir/pick")
def api_pick_downloads_dir(request: Request):
    if not is_host_request(request):
        raise HTTPException(status_code=403, detail="只能在运行 CrossSync 的电脑上选择保存位置")
    if not folder_picker_available():
        raise HTTPException(status_code=501, detail="当前系统没有可用的文件夹选择器")

    try:
        selected = pick_folder(settings.downloads_dir)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"无法打开文件夹选择器：{exc}")
    if not selected:
        return JSONResponse({
            "ok": False,
            "cancelled": True,
            "downloads_dir": settings.downloads_dir,
        })

    try:
        downloads_dir = set_downloads_dir(selected, persist=True)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return JSONResponse({
        "ok": True,
        "cancelled": False,
        "downloads_dir": downloads_dir,
        "downloads_free_bytes": downloads_free_bytes(),
    })


@app.post("/api/config/display-name")
def api_set_display_name(request: Request, payload: dict = Body(...)):
    """Rename the computer as shown to phones; an empty name falls back to the hostname."""
    if not is_host_request(request):
        raise HTTPException(status_code=403, detail="只能在运行 CrossSync 的电脑上修改名称")
    try:
        set_display_name(payload.get("name", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"无法保存名称：{exc}")
    return JSONResponse({"ok": True, "computer_name": computer_display_name(), "has_display_name": bool(settings.display_name)})
