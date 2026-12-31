"""Local web server for the SamWhispers config UI.

Runs inside the supervisor (not the worker) so it survives worker restarts.
Bound to loopback only; there is no authentication, so it must never be
exposed beyond ``127.0.0.1``.
"""

from __future__ import annotations

import logging
import secrets
import socket
import sys
import threading
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from samwhispers import __version__, launch
from samwhispers.gpu import GpuSupport
from samwhispers.history import HistoryStore, default_db_path, resolve_data_dir
from samwhispers.setup import FirstSetup
from samwhispers.webconfig import (
    current_app_config,
    list_whisper_models,
    list_whisper_servers,
    load_config_dict,
    requires_restart,
    resolve_config_path,
    sanitize_secret_values,
    save_config_dict,
)

if TYPE_CHECKING:
    from samwhispers.supervisor import WorkerSupervisor
    from samwhispers.updates import Updater

log = logging.getLogger("samwhispers.web")

_WEB_DIR = Path(__file__).parent / "web"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7891
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
CSRF_HEADER = "x-samwhispers-csrf"


def expected_origins(host: str, port: int) -> set[str]:
    """Same-origin browser origins that may talk to the local web UI."""
    origins = {
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"http://[::1]:{port}",
    }
    normalized_host = host.strip().lower().strip("[]")
    if _is_loopback_host(normalized_host):
        display_host = f"[{normalized_host}]" if ":" in normalized_host else normalized_host
        origins.add(f"http://{display_host}:{port}")
    return origins


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _split_host_header(host_header: str) -> tuple[str, int | None]:
    host = host_header.strip()
    if not host or any(ch in host for ch in "/\\@"):
        return "", None
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return "", None
        hostname = host[1:end]
        rest = host[end + 1 :]
        if not rest:
            return hostname.lower(), None
        if not rest.startswith(":"):
            return "", None
        port_text = rest[1:]
    elif host.count(":") == 1:
        hostname, port_text = host.rsplit(":", 1)
    elif ":" in host:
        return host.lower(), None
    else:
        return host.lower(), None
    try:
        port = int(port_text)
    except ValueError:
        return "", None
    return hostname.lower().rstrip("."), port


def _host_is_trusted(host_header: str | None, port: int) -> bool:
    if not host_header:
        return False
    host, host_port = _split_host_header(host_header)
    return host_port == port and _is_loopback_host(host)


def _origin_from_referer(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or port is None:
        return None
    hostname = parsed.hostname.lower()
    display_host = f"[{hostname}]" if ":" in hostname else hostname
    return f"{parsed.scheme}://{display_host}:{port}"


def _origin_or_referer_error(request: Request, port: int) -> str | None:
    expected = expected_origins(str(request.app.state.web_host), port)
    origin = request.headers.get("origin")
    if origin is not None:
        if origin == "null" or origin.rstrip("/") not in expected:
            return "Untrusted browser origin"
        return None
    referer = request.headers.get("referer")
    if referer:
        referer_origin = _origin_from_referer(referer)
        if referer_origin not in expected:
            return "Untrusted browser referer"
    return None


def _apply_cors_headers(request: Request, response: Response, port: int) -> None:
    origin = request.headers.get("origin")
    if origin is None or origin.rstrip("/") not in expected_origins(
        str(request.app.state.web_host), port
    ):
        return
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Allow-Methods"] = "GET, HEAD, OPTIONS, POST, PUT, DELETE"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-SamWhispers-CSRF"
    response.headers["Vary"] = "Origin"


def _config_redaction_context(config_path: str | Path | None) -> dict[str, Any]:
    try:
        return load_config_dict(config_path, redact=False)
    except Exception:
        pass
    if config_path is None:
        return {}
    context: dict[str, Any] = {"cleanup": {"openai": {}, "anthropic": {}}}
    section: tuple[str, str] | None = None
    try:
        for line in Path(config_path).read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped == "[cleanup.openai]":
                section = ("cleanup", "openai")
                continue
            if stripped == "[cleanup.anthropic]":
                section = ("cleanup", "anthropic")
                continue
            if stripped.startswith("["):
                section = None
                continue
            if section is None or not stripped.startswith("api_key"):
                continue
            _, _, raw_value = stripped.partition("=")
            value = raw_value.strip().strip("\"'")
            if value:
                context[section[0]][section[1]]["api_key"] = value
    except OSError:
        return {}
    return context


def _safe_config_error(message: str, config_path: str | Path | None, *posted: dict[str, Any]) -> str:
    return sanitize_secret_values(message, _config_redaction_context(config_path), *posted)


def _whisper_server_changed(old: Any, new: Any) -> bool:
    """True if a whisper setting baked into the server process changed.

    Languages and accent are sent with each request, so they don't need the
    slow model reload.
    """
    fields = ("server_url", "managed", "server_bin", "model_path")
    return any(getattr(old, f) != getattr(new, f) for f in fields)


def create_app(
    supervisor: WorkerSupervisor | None = None,
    config_path: str | Path | None = None,
    history_store: HistoryStore | None = None,
    stop_callback: Any | None = None,
    web_host: str = DEFAULT_HOST,
    web_port: int = DEFAULT_PORT,
    updater: Updater | None = None,
    restart_args: list[str] | None = None,
) -> FastAPI:
    """Build the FastAPI app. ``supervisor`` may be None for API-only testing."""
    app = FastAPI(title="SamWhispers", docs_url=None, redoc_url=None)
    app.state.csrf_token = secrets.token_urlsafe(32)
    app.state.web_host = web_host
    app.state.web_port = web_port

    @app.middleware("http")
    async def local_web_guard(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        port = int(request.app.state.web_port)
        if not _host_is_trusted(request.headers.get("host"), port):
            return JSONResponse({"detail": "Untrusted Host header"}, status_code=403)

        is_api = request.url.path.startswith("/api/")
        if is_api:
            origin_error = _origin_or_referer_error(request, port)
            if origin_error:
                return JSONResponse({"detail": origin_error}, status_code=403)

        if is_api and request.method == "OPTIONS":
            response = Response(status_code=204)
            _apply_cors_headers(request, response, port)
            return response

        if (
            is_api
            and request.method not in SAFE_METHODS
            and request.headers.get(CSRF_HEADER) != request.app.state.csrf_token
        ):
            return JSONResponse({"detail": "Missing or invalid CSRF token"}, status_code=403)

        response = await call_next(request)
        _apply_cors_headers(request, response, port)
        return response

    store = history_store if history_store is not None else HistoryStore(default_db_path())

    # Serve bundled brand assets (favicon, logo, PWA icons) under /static.
    app.mount("/static", StaticFiles(directory=_WEB_DIR), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index() -> Response:
        html = (_WEB_DIR / "index.html").read_text(encoding="utf-8")
        content = html.replace("__SAMWHISPERS_CSRF_TOKEN__", app.state.csrf_token)
        return HTMLResponse(content, headers={"Cache-Control": "no-store, private"})

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(_WEB_DIR / "favicon" / "favicon.ico")

    @app.get("/apple-touch-icon.png", include_in_schema=False)
    def apple_touch_icon() -> FileResponse:
        return FileResponse(_WEB_DIR / "pwa" / "apple-touch-icon.png")

    @app.get("/site.webmanifest", include_in_schema=False)
    def webmanifest() -> FileResponse:
        return FileResponse(
            _WEB_DIR / "site.webmanifest", media_type="application/manifest+json"
        )

    @app.get("/api/meta")
    def meta() -> dict[str, Any]:
        from samwhispers.config import (
            _VALID_MODES,
            _VALID_PROVIDERS,
            _VALID_TRAILING,
            ACCENT_PROMPTS,
            LANGUAGE_NAMES,
            WHISPER_LANGUAGES,
        )

        languages = sorted(WHISPER_LANGUAGES, key=lambda c: (c != "auto", c))
        return {
            "accent_prompts": ACCENT_PROMPTS,
            "languages": [{"code": c, "name": LANGUAGE_NAMES.get(c, c)} for c in languages],
            "modes": list(_VALID_MODES),
            "providers": list(_VALID_PROVIDERS),
            "trailing": list(_VALID_TRAILING),
        }

    @app.get("/api/models")
    def models() -> dict[str, Any]:
        from samwhispers.model_manifest import load_custom_models
        from samwhispers.models import WHISPER_CPP_MODELS

        whisper_list = list_whisper_models(config_path)
        # Derive which known models are already on disk
        downloaded_names: list[str] = []
        for m in WHISPER_CPP_MODELS:
            filename = f"ggml-{m}.bin"
            if any(item["label"] == filename for item in whisper_list):
                downloaded_names.append(m)
        # Custom pinned models
        custom = load_custom_models()
        dest_dir = Path(current_app_config(config_path).whisper.model_path).parent
        custom_list: dict[str, dict[str, Any]] = {}
        for filename, art in custom.items():
            custom_list[filename] = {
                "name": art.name,
                "sha256": art.sha256,
                "size": art.size,
                "downloaded": (dest_dir / filename).is_file(),
            }
        return {
            "whisper": whisper_list,
            "servers": list_whisper_servers(config_path),
            "downloadable": WHISPER_CPP_MODELS,
            "downloaded": downloaded_names,
            "custom": custom_list,
        }

    @app.post("/api/models/download")
    async def start_download(request: Request) -> dict[str, Any]:
        from samwhispers.models import downloader

        body: dict[str, Any] = await request.json()
        name = str(body.get("name", ""))
        dest_dir = Path(current_app_config(config_path).whisper.model_path).parent
        try:
            downloader.start(name, dest_dir)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"started": True}

    @app.get("/api/models/download")
    def download_status() -> dict[str, Any]:
        from samwhispers.models import downloader

        return downloader.status()

    @app.delete("/api/models")
    async def delete_model_endpoint(request: Request) -> dict[str, Any]:
        from samwhispers.models import delete_model

        body: dict[str, Any] = await request.json()
        name = str(body.get("name", ""))
        # Guard: block deletion of the active model
        cfg = current_app_config(config_path)
        active_path = Path(cfg.whisper.model_path)
        dest_dir = active_path.parent
        target = dest_dir / f"ggml-{name}.bin"
        if not target.is_file():  # it may be listed from another folder
            for model in list_whisper_models(config_path):
                if model["label"] == target.name:
                    dest_dir = Path(model["path"]).parent
        if target.resolve() == active_path.resolve():
            raise HTTPException(
                status_code=409,
                detail="Cannot delete active model. Switch to a different model first.",
            )
        try:
            deleted = delete_model(name, dest_dir)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"deleted": True, "path": str(deleted)}

    @app.get("/api/models/discover")
    async def discover_models() -> Any:
        import fnmatch

        import httpx as _httpx

        from samwhispers.model_manifest import (
            _WHISPER_REVISION,
            load_custom_models,
        )
        from samwhispers.models import WHISPER_CPP_MODELS

        # Private-network rejection
        hf_host = "huggingface.co"
        try:
            addrs = socket.getaddrinfo(hf_host, 443, proto=socket.IPPROTO_TCP)
        except OSError as exc:
            log.warning("DNS resolution failed for %s: %s", hf_host, exc)
            raise HTTPException(status_code=502, detail="Could not reach Hugging Face. Try again later.") from exc

        for family, _, _, _, sockaddr in addrs:
            addr = ip_address(sockaddr[0])
            if addr.is_private or addr.is_loopback or addr.is_link_local:
                raise HTTPException(status_code=502, detail="Could not reach Hugging Face. Try again later.")

        url = f"https://huggingface.co/api/models/ggerganov/whisper.cpp/tree/{_WHISPER_REVISION}"
        try:
            async with _httpx.AsyncClient(timeout=_httpx.Timeout(15.0)) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                items = resp.json()
        except Exception as exc:
            log.warning("HF API request failed: %s", exc)
            raise HTTPException(status_code=502, detail="Could not reach Hugging Face. Try again later.") from exc

        # Filter to ggml-*.bin with LFS data
        dest_dir = Path(current_app_config(config_path).whisper.model_path).parent
        custom = load_custom_models()
        builtin_filenames = {f"ggml-{m}.bin" for m in WHISPER_CPP_MODELS}

        results: list[dict[str, Any]] = []
        for item in items:
            path_val = item.get("path", "")
            if not fnmatch.fnmatch(path_val, "ggml-*.bin"):
                continue
            lfs = item.get("lfs")
            if not lfs or "oid" not in lfs:
                continue
            filename = path_val
            # Exclude already downloaded or pinned or built-in
            if filename in custom or filename in builtin_filenames:
                continue
            if (dest_dir / filename).is_file():
                continue
            results.append({
                "filename": filename,
                "sha256": lfs["oid"],
                "size": lfs.get("size", item.get("size")),
            })
        return results

    @app.post("/api/models/pin")
    async def pin_model(request: Request) -> dict[str, Any]:
        import fnmatch
        import re

        from samwhispers.model_manifest import (
            ModelArtifact,
            _WHISPER_REVISION,
            save_custom_model,
        )

        body: dict[str, Any] = await request.json()
        filename = str(body.get("filename", ""))
        sha256 = str(body.get("sha256", ""))
        size = body.get("size")

        # Validate filename
        if not fnmatch.fnmatch(filename, "ggml-*.bin"):
            raise HTTPException(status_code=400, detail="Filename must match ggml-*.bin")
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(status_code=400, detail="Invalid filename")
        # Validate sha256
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise HTTPException(status_code=400, detail="sha256 must be 64 hex chars")
        # Path traversal check
        dest_dir = Path(current_app_config(config_path).whisper.model_path).parent
        resolved = (dest_dir / filename).resolve()
        if not str(resolved).startswith(str(dest_dir.resolve())):
            raise HTTPException(status_code=400, detail="Invalid filename")

        artifact = ModelArtifact(
            name=filename.removesuffix(".bin").removeprefix("ggml-"),
            filename=filename,
            url=f"https://huggingface.co/ggerganov/whisper.cpp/resolve/{_WHISPER_REVISION}/{filename}",
            revision=_WHISPER_REVISION,
            sha256=sha256,
            size=int(size) if size is not None else None,
        )
        save_custom_model(artifact)
        return {
            "name": artifact.name,
            "filename": artifact.filename,
            "url": artifact.url,
            "revision": artifact.revision,
            "sha256": artifact.sha256,
            "size": artifact.size,
        }

    @app.delete("/api/models/custom")
    async def delete_custom_model(request: Request) -> dict[str, Any]:
        from samwhispers.model_manifest import load_custom_models, remove_custom_model

        body: dict[str, Any] = await request.json()
        filename = str(body.get("filename", ""))

        # Path traversal defense-in-depth
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(status_code=400, detail="Invalid filename")

        # Check registry first
        custom = load_custom_models()
        if filename not in custom:
            raise HTTPException(status_code=404, detail="Model not in custom registry")

        # Active model guard
        cfg = current_app_config(config_path)
        active_path = Path(cfg.whisper.model_path)
        dest_dir = active_path.parent
        target = dest_dir / filename
        if target.resolve() == active_path.resolve():
            raise HTTPException(
                status_code=409,
                detail="Cannot delete active model. Switch to a different model first.",
            )

        # Containment check
        if not str(target.resolve()).startswith(str(dest_dir.resolve())):
            raise HTTPException(status_code=400, detail="Invalid filename")

        remove_custom_model(filename)
        if target.is_file():
            target.unlink()
        return {"deleted": True, "filename": filename}

    @app.post("/api/models/download/custom")
    async def start_custom_download(request: Request) -> dict[str, Any]:
        from samwhispers.model_manifest import load_custom_models
        from samwhispers.models import downloader

        body: dict[str, Any] = await request.json()
        filename = str(body.get("filename", ""))
        custom = load_custom_models()
        if filename not in custom:
            raise HTTPException(status_code=404, detail="Model not in custom registry")
        dest_dir = Path(current_app_config(config_path).whisper.model_path).parent
        try:
            downloader.start_custom(custom[filename], dest_dir)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"started": True}

    # Tells the page when the app it was opened by has been replaced
    instance = secrets.token_hex(8)

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        return {
            "state": supervisor.state.value if supervisor else "unknown",
            "instance": instance,
        }

    @app.get("/api/about")
    def about() -> dict[str, Any]:
        return {
            "version": __version__,
            "installed": launch.is_installed(),
            "program": launch.app_path() if launch.is_installed() else str(Path.cwd()),
            "settings": str(config_path or resolve_config_path()),
            "data": str(resolve_data_dir()),
            # The tray icon of the Linux package has no menu to quit from
            "quit_button": launch.is_installed() and sys.platform == "linux",
        }

    @app.get("/api/updates")
    def update_status() -> dict[str, Any]:
        return updater.status() if updater else {"supported": False}

    @app.post("/api/updates/check")
    def check_for_updates() -> dict[str, Any]:
        if updater is None or not launch.is_installed():
            raise HTTPException(status_code=400, detail="A source copy doesn't update itself")
        updater.check()
        return {"checking": True}

    @app.post("/api/updates/restart")
    def restart_to_update() -> dict[str, Any]:
        if updater is None:
            raise HTTPException(status_code=400, detail="A source copy doesn't update itself")
        try:
            updater.restart_to_update(restart_args or [])
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"restarting": True}

    setup = FirstSetup(supervisor, config_path) if supervisor else None
    gpu = GpuSupport(supervisor, config_path) if supervisor else None

    @app.get("/api/setup")
    def setup_status() -> dict[str, Any]:
        if supervisor is None or setup is None or not launch.is_installed():
            return {"needed": False}
        return {**setup.status(), "needed": supervisor.needs_setup()}

    @app.post("/api/setup")
    def start_setup(choice: dict[str, Any]) -> dict[str, Any]:
        if supervisor is None or setup is None or not supervisor.needs_setup():
            raise HTTPException(status_code=409, detail="SamWhispers is already set up")
        try:
            setup.start(str(choice.get("quality", "")), bool(choice.get("english_only")))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"started": True}

    @app.get("/api/gpu")
    def gpu_status() -> dict[str, Any]:
        if gpu is None or not launch.is_installed():
            return {"available": False}
        return gpu.status()

    @app.post("/api/gpu/install")
    def install_gpu_support() -> dict[str, Any]:
        if gpu is None:
            raise HTTPException(status_code=503, detail="No supervisor attached")
        try:
            gpu.install()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"started": True}

    @app.get("/api/logs")
    def get_logs() -> dict[str, Any]:
        return {"lines": supervisor.logs if supervisor else []}

    @app.get("/api/autostart")
    def get_autostart() -> dict[str, Any]:
        from samwhispers import autostart

        supported = autostart.is_supported()
        return {"supported": supported, "enabled": supported and autostart.is_enabled()}

    @app.put("/api/autostart")
    async def set_autostart(request: Request) -> dict[str, Any]:
        from samwhispers import autostart

        payload: dict[str, Any] = await request.json()
        if not autostart.is_supported():
            raise HTTPException(status_code=400, detail="Autostart not supported on this platform")
        try:
            if payload.get("enabled"):
                autostart.enable()
            else:
                autostart.disable()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Autostart update failed: {exc}") from exc
        return {"enabled": autostart.is_enabled()}

    @app.get("/api/config")
    def get_config() -> dict[str, Any]:
        try:
            return load_config_dict(config_path)
        except Exception as exc:
            detail = _safe_config_error(str(exc), config_path)
            raise HTTPException(status_code=500, detail=f"Config load failed: {detail}") from exc

    @app.put("/api/config")
    async def put_config(request: Request) -> dict[str, Any]:
        import warnings as _warnings

        payload: dict[str, Any] = await request.json()
        with _warnings.catch_warnings(record=True) as caught:
            _warnings.simplefilter("always")
            try:
                old_cfg = current_app_config(config_path)
                new_cfg = save_config_dict(payload, config_path)
            except ValueError as exc:
                detail = _safe_config_error(str(exc), config_path, payload)
                raise HTTPException(status_code=400, detail=detail) from exc
            except OSError as exc:
                detail = _safe_config_error(str(exc), config_path, payload)
                raise HTTPException(status_code=500, detail=f"Config save failed: {detail}") from exc

        warn_messages = [str(w.message) for w in caught if issubclass(w.category, UserWarning)]

        restarted = False
        whisper_restarted = False
        if supervisor is not None and requires_restart(old_cfg, new_cfg):
            whisper_restarted = _whisper_server_changed(old_cfg.whisper, new_cfg.whisper)
            # In a thread: loading a model takes a while, and the page must still answer
            await run_in_threadpool(supervisor.apply_config_change, whisper_restarted)
            restarted = True
        return {
            "saved": True,
            "restarted": restarted,
            "whisper_restarted": whisper_restarted,
            "warnings": warn_messages,
        }

    @app.get("/api/history")
    def get_history(
        limit: int = 50, before_id: int | None = None, q: str | None = None
    ) -> dict[str, Any]:
        items = store.list(limit=limit, before_id=before_id, search=q)
        # A short page is the last one: no cursor, so the UI stops offering more.
        next_before_id = items[-1]["id"] if items and len(items) >= limit else None
        return {"items": items, "next_before_id": next_before_id}

    @app.get("/api/history/limit")
    def get_history_limit() -> dict[str, Any]:
        return {"max_entries": store.max_entries, "count": store.count()}

    @app.put("/api/history/limit")
    def set_history_limit(body: dict[str, Any]) -> dict[str, Any]:
        limit = body.get("max_entries")
        if type(limit) is not int or limit < 0:
            raise HTTPException(status_code=400, detail="The limit must be a whole number, at least 0")
        store.max_entries = limit
        return {"max_entries": limit}

    @app.delete("/api/history/{entry_id}")
    def delete_history_entry(entry_id: int) -> dict[str, Any]:
        if not store.delete(entry_id):
            raise HTTPException(status_code=404, detail="Entry not found")
        return {"deleted": True}

    @app.post("/api/history/delete-batch")
    async def delete_history_batch(request: Request) -> dict[str, Any]:
        body: dict[str, Any] = await request.json()
        ids = body.get("ids", [])
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise HTTPException(status_code=400, detail="ids must be a list of integers")
        try:
            count = store.delete_batch(ids)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"deleted": count}

    @app.delete("/api/history")
    def clear_history() -> dict[str, Any]:
        return {"deleted": store.clear()}

    @app.post("/api/worker/{action}")
    def worker_action(action: str) -> dict[str, Any]:
        if supervisor is None:
            raise HTTPException(status_code=503, detail="No supervisor attached")
        if action == "pause":
            supervisor.pause()
        elif action == "resume":
            supervisor.resume()
        elif action == "restart":
            supervisor.restart()
        else:
            raise HTTPException(status_code=400, detail=f"Unknown action: {action}")
        return {"state": supervisor.state.value}

    @app.post("/api/supervisor/shutdown")
    def supervisor_shutdown() -> dict[str, Any]:
        if supervisor is None:
            raise HTTPException(status_code=503, detail="No supervisor attached")
        supervisor.request_shutdown()
        if stop_callback is not None:
            stop_callback()
        return {"shutting_down": True}

    @app.post("/api/supervisor/restart")
    def supervisor_restart() -> dict[str, Any]:
        if supervisor is None:
            raise HTTPException(status_code=503, detail="No supervisor attached")
        supervisor.request_relaunch()
        if stop_callback is not None:
            stop_callback()
        return {"restarting": True}

    return app


@dataclass
class WebServerHandle:
    """Handle to a running web server thread."""

    server: Any
    thread: threading.Thread
    host: str
    port: int

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    @property
    def is_ready(self) -> bool:
        """True once uvicorn has successfully bound the port.

        Reads ``server.started`` (a plain bool set by the uvicorn daemon thread).
        Safe across threads under CPython's GIL; not a language-level guarantee.
        """
        return bool(self.server.started)

    @property
    def csrf_token(self) -> str | None:
        """CSRF token for the web UI, or None if not available."""
        try:
            return str(self.server.config.app.state.csrf_token)
        except AttributeError as e:
            log.debug("csrf_token unavailable via server.config.app.state: %s", e)
            return None

    def shutdown(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5.0)
        if self.thread.is_alive():
            log.warning("Web server thread did not exit within 5s; port %d may remain occupied", self.port)


def serve(
    app: FastAPI,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> WebServerHandle:
    """Start the app with uvicorn in a daemon thread; return a stop handle."""
    import uvicorn

    app.state.web_host = host
    app.state.web_port = port
    # log_config=None: uvicorn's default needs sys.stderr, which is None under
    # pythonw (login start). Its messages go to our own logging instead.
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", log_config=None)
    server = uvicorn.Server(config)
    # uvicorn skips installing signal handlers when not on the main thread,
    # so it coexists with the tray/signal handling in the supervisor.
    thread = threading.Thread(target=server.run, daemon=True, name="web-server")
    thread.start()
    return WebServerHandle(server=server, thread=thread, host=host, port=port)
