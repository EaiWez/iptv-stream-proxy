"""Rotas FastAPI — todos os endpoints da aplicação.

Módulo refatorado: lógica delegada para módulos especializados.
"""

import asyncio
import os
import re
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)

from . import cache as cache_module
from . import lifecycle
from .admin import (
    handle_clear_cache,
    handle_clear_playlist_cache,
    handle_clear_ram_cache,
    handle_stop_channel,
)
from .auth import (
    check_rate_limit_and_login,
    create_session_cookie,
    is_auth_required,
    require_auth,
    verify_session,
)
from .config import (
    CACHE_DIR as _CACHE_DIR,
    CACHE_MAX_SIZE_MB,
    FFMPEG_MAX_FAILURES,
    PLAYLIST_CACHE_DIR,
    PRE_BUFFER_MIN_SEGMENTS as _PRE_BUFFER_MIN_SEGMENTS,
    PRE_BUFFER_TIMEOUT as _PRE_BUFFER_TIMEOUT,
    SEGMENT_MAX_AGE_SECONDS,
    VIEWER_TIMEOUT,
    get_proxy_base_url,
)
from .lifecycle import get_hw_encoder
from .dashboard import load_channel_metadata_cached, serve_dashboard
from .http_client import (
    close_http_client,
    force_recreate_http_client,
    get_http_client,
    get_http_client_error_count,
    get_http_client_error_threshold,
    record_http_client_error,
    reset_http_client_errors,
)
from .logging_config import logger
from .manifest import rewrite_manifest
from .responses import build_playlist_response
from .sse import broadcast_metrics
from .watch_history import watch_history
from .utils import process_playlist_content, rewrite_proxy_urls

# ─── Constantes ──────────────────────────────────────────────────────────────

SEGMENT_PREFIX = "playlist"

# ─── Login page HTML (antes do primeiro uso em dashboard_page) ───────────────

_LOGIN_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Login — Dashboard</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: #0d1117; color: #c9d1d9;
            display: flex; align-items: center; justify-content: center;
            min-height: 100vh;
        }
        .login-box {
            background: #161b22; border: 1px solid #30363d;
            border-radius: 12px; padding: 40px; width: 100%; max-width: 360px;
        }
        h1 { font-size: 24px; color: #58a6ff; margin-bottom: 8px; text-align: center; }
        .subtitle { color: #8b949e; font-size: 14px; text-align: center; margin-bottom: 24px; }
        .error-msg {
            background: #da363333; border: 1px solid #da363366;
            color: #f85149; padding: 10px 14px; border-radius: 8px;
            font-size: 14px; text-align: center; margin-bottom: 16px;
        }
        .blocked-msg {
            background: #9e6a0333; border: 1px solid #9e6a0366;
            color: #d29922; padding: 10px 14px; border-radius: 8px;
            font-size: 14px; text-align: center; margin-bottom: 16px;
        }
        input[type="password"] {
            width: 100%; padding: 12px 16px; border-radius: 8px;
            border: 1px solid #30363d; background: #0d1117; color: #c9d1d9;
            font-size: 16px; margin-bottom: 16px; outline: none;
        }
        input[type="password"]:focus { border-color: #58a6ff; }
        button {
            width: 100%; padding: 12px; border-radius: 8px; border: none;
            background: #238636; color: #fff; font-size: 16px; font-weight: 600;
            cursor: pointer;
        }
        button:hover { background: #2ea043; }
    </style>
</head>
<body>
    <div class="login-box" id="login-box"></div>
    <script>
        // Detecta erro na URL e monta o HTML com mensagem
        const params = new URLSearchParams(window.location.search);
        const hasError = params.get('error');

        let errorHtml = '';
        if (hasError === 'blocked') {
            errorHtml = '<div class="blocked-msg">⏳ Muitas tentativas. Aguarde 60 segundos.</div>';
        } else if (hasError) {
            errorHtml = '<div class="error-msg">❌ Senha incorreta</div>';
        }

        document.getElementById('login-box').innerHTML = `
            <h1>🔒 Dashboard</h1>
            <p class="subtitle">Digite a senha para acessar</p>
            ${errorHtml}
            <form method="post" action="/dashboard/login">
                <input type="password" name="password" placeholder="Senha" autofocus required>
                <button type="submit">Entrar</button>
            </form>
        `;
    </script>
    <noscript>
        <div style="padding:20px;">
            <h1 style="color:#58a6ff;">🔒 Dashboard</h1>
            <p style="color:#8b949e;text-align:center;margin-bottom:24px;">Digite a senha para acessar</p>
            <form method="post" action="/dashboard/login">
                <input type="password" name="password" placeholder="Senha" style="width:100%;padding:12px;margin-bottom:16px;">
                <button type="submit">Entrar</button>
            </form>
        </div>
    </noscript>
</body>
</html>"""

# ─── Criação do app FastAPI ──────────────────────────────────────────────────

app = FastAPI(title="HLS Proxy FFmpeg", version="1.0.0")


# ─── Endpoint: /stream/{encoded_url} ─────────────────────────────────────────


@app.get("/stream/{encoded_url}")
async def stream_channel(request: Request, encoded_url: str):
    """Retorna o manifest HLS de um canal codificado."""
    try:
        original_url = await cache_module.decode_url(encoded_url)
    except ValueError as exc:
        logger.error(f"[Stream] URL inválida: {exc}")
        raise HTTPException(status_code=400, detail=str(exc))

    logger.info(f"[Stream] Request para URL: {original_url[:100]}...")

    if not original_url.startswith(("http://", "https://")):
        logger.warning(f"[Stream] URL não é HTTP/HTTPS: {original_url[:100]}")
        raise HTTPException(status_code=400, detail="URL inválida")

    proxy_base = get_proxy_base_url(request)

    channel_id = encoded_url[:32] if len(encoded_url) >= 32 else encoded_url

    if not re.match(r"^[a-zA-Z0-9_\-]+$", channel_id):
        logger.warning(f"[Stream] channel_id inválido: {channel_id!r}")
        raise HTTPException(status_code=400, detail="ID de canal inválido")

    # Busca metadados de múltiplas fontes para usar no watch history
    from .metadata import load_channel_metadata_persistent, get_all_persistent_metadata

    # Tenta obter metadados: cache RAM -> metadados persistentes por URL -> metadados persistentes por channel_id
    md = await cache_module.get_channel_metadata(original_url)
    if md is None:
        md = load_channel_metadata_persistent(original_url)
    if md is None:
        # Fallback: busca em todos os metadados persistentes por channel_id
        all_meta = get_all_persistent_metadata()
        for url, meta in all_meta.items():
            if meta.get("channel_id") == channel_id:
                md = meta
                break

    channel_name = md.get("name", channel_id[:12]) if md else channel_id[:12]
    channel_group = md.get("group", "") if md else ""

    worker = await lifecycle.get_or_create_worker(channel_id, original_url)
    await lifecycle.touch_worker(channel_id)

    # Inicia sessão de watch history com metadados corretos
    watch_history.start_session(channel_id, channel_name, original_url, channel_group)

    manifest_path = worker.cache_path / "playlist.m3u8"
    max_iterations = max(1, int(_PRE_BUFFER_TIMEOUT / 0.5))

    for _ in range(max_iterations):
        if manifest_path.exists():
            manifest_content = await asyncio.to_thread(manifest_path.read_text)
            segment_count = manifest_content.count("#EXTINF")
            if segment_count >= _PRE_BUFFER_MIN_SEGMENTS:
                break
        if not worker.is_ffmpeg_running():
            logger.error(
                f"[Stream] FFmpeg morreu enquanto aguardava manifest para {encoded_url}"
            )
            raise HTTPException(
                status_code=502, detail="FFmpeg falhou ao criar manifest"
            )
        await asyncio.sleep(0.5)

    if not manifest_path.exists():
        logger.error(f"[Stream] FFmpeg não criou manifest para {encoded_url}")
        raise HTTPException(
            status_code=502, detail="FFmpeg não conseguiu criar manifest"
        )

    encoded_clean = encoded_url.rsplit(".", 1)[0] if "." in encoded_url else encoded_url

    content, absolute_urls = rewrite_manifest(
        manifest_content, proxy_base, encoded_clean
    )

    if absolute_urls:
        cache_module.register_urls_sync(absolute_urls)
        logger.debug(
            f"[Stream] {len(absolute_urls)} URLs absolutas registradas no url_map"
        )

    logger.debug(f"[Stream] Retornando manifest para {encoded_url}")

    return PlainTextResponse(
        content=content,
        media_type="application/x-mpegurl",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


# ─── Endpoint: /segment/{segment_path} ───────────────────────────────────────


@app.get("/segment/{segment_path:path}")
async def get_segment(segment_path: str):
    """Retorna um segmento HLS.

    Formato esperado: /segment/{encoded_channel}_{seg_num}.ts
    Exemplo: /segment/1e546447_0.ts
    """
    if not segment_path.endswith((".ts", ".m4s", ".mp4", ".m2ts")):
        logger.warning(f"[Segment] Arquivo inválido: {segment_path}")
        raise HTTPException(status_code=400, detail="Formato de segmento inválido")

    ext = Path(segment_path).suffix
    path_without_ext = segment_path[: -len(ext)]

    last_underscore = path_without_ext.rfind("_")
    if last_underscore == -1:
        logger.warning(f"[Segment] Formato inválido (sem underscore): {segment_path}")
        raise HTTPException(status_code=400, detail="Formato de segmento inválido")

    encoded_channel = path_without_ext[:last_underscore]
    seg_id = path_without_ext[last_underscore + 1 :]

    if not encoded_channel or not seg_id:
        logger.warning(
            f"[Segment] Formato inválido: channel={encoded_channel}, id={seg_id}"
        )
        raise HTTPException(status_code=400, detail="Formato de segmento inválido")

    if not re.match(r"^[a-zA-Z0-9_\-]+$", seg_id):
        logger.warning(
            f"[Segment] seg_id inválido (possível path traversal): {seg_id!r}"
        )
        raise HTTPException(status_code=400, detail="ID de segmento inválido")

    segment_name = f"{SEGMENT_PREFIX}{seg_id}{ext}"

    worker = await lifecycle.get_worker(encoded_channel)
    if worker is None:
        logger.warning(f"[Segment] Canal não encontrado: {encoded_channel}")
        raise HTTPException(status_code=404, detail="Canal não encontrado")

    await lifecycle.touch_worker(encoded_channel)

    # Registra request de segmento para histórico
    watch_history.record_segment(encoded_channel)

    if not worker.is_ffmpeg_running():
        if worker.failure_count >= FFMPEG_MAX_FAILURES:
            logger.error(
                f"[Segment] FFmpeg desistiu para {encoded_channel} "
                f"({worker.failure_count} falhas) — stream indisponível"
            )
            raise HTTPException(
                status_code=502,
                detail=f"Stream indisponível após {worker.failure_count} falhas",
            )
        logger.warning(
            f"[Segment] FFmpeg parado para {encoded_channel}, reiniciando..."
        )
        restart_lock = await lifecycle.get_worker_restart_lock(encoded_channel)
        async with restart_lock:
            if not worker.is_ffmpeg_running():
                worker.start_ffmpeg()

    seg_path = worker.cache_path / segment_name

    for _ in range(10):
        if seg_path.exists():
            break
        await asyncio.sleep(0.5)

    if not seg_path.exists():
        logger.warning(f"[Segment] Segmento não encontrado: {segment_name}")
        raise HTTPException(status_code=404, detail="Segmento não encontrado")

    logger.debug(f"[Segment] Servindo {segment_name} para {encoded_channel}")

    return FileResponse(
        path=seg_path,
        media_type="video/mpeg",
    )


# ─── Endpoint: /vod/{encoded_url} ────────────────────────────────────────────


@app.get("/vod/{encoded_url:path}")
async def get_vod(encoded_url: str):
    """Redireciona para URL original de VOD (filme/série).

    Protegido contra open redirect: só permite URLs que estejam
    registradas no url_map (decodificadas via encode_url).
    """
    try:
        original_url = await cache_module.decode_url(encoded_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not original_url.startswith(("http://", "https://")):
        logger.warning(f"[VOD] URL decodificada não é HTTP/HTTPS: {original_url[:100]}")
        raise HTTPException(status_code=400, detail="URL de VOD inválida")

    url_map = await cache_module.get_url_map()
    hash_part = encoded_url[:32] if len(encoded_url) >= 32 else encoded_url
    if hash_part not in url_map:
        logger.warning(f"[VOD] URL não está no url_map: {original_url[:100]}")
        raise HTTPException(status_code=403, detail="URL não autorizada para VOD")

    return RedirectResponse(url=original_url, status_code=307)


# ─── Endpoint: /playlist ─────────────────────────────────────────────────────


@app.get("/playlist")
async def get_playlist_query(
    request: Request,
    url: str = Query(..., description="URL da playlist original (obrigatório)"),
    remove_vods: bool = Query(
        True, description="Remove VODs da playlist (padrão: true)"
    ),
    chunked: bool = Query(
        False, description="Entrega em chunked encoding (padrão: false)"
    ),
):
    """Retorna playlist processada com URLs reescritas para o proxy."""
    original_url = url
    should_remove_vods = remove_vods
    use_chunked = chunked

    logger.info(
        f"[Playlist-Query] Recebendo request para URL: {original_url[:100]}... "
        f"remove_vods={should_remove_vods}, chunked={use_chunked}"
    )

    if not original_url.startswith(("http://", "https://")):
        logger.warning(f"[Playlist-Query] URL não é HTTP/HTTPS: {original_url[:100]}")
        raise HTTPException(
            status_code=400,
            detail="URL inválida - deve começar com http:// ou https://",
        )

    proxy_base = get_proxy_base_url(request)

    cache_key = f"{original_url}|remove_vods={should_remove_vods}"

    # Tenta usar cache
    cached = cache_module.get_cached_playlist(cache_key)

    if cached:
        logger.info(f"[Playlist-Query] Cache HIT para {original_url[:100]}")
        content_output = rewrite_proxy_urls(cached, proxy_base)
        return build_playlist_response(content_output, use_chunked, cache_hit=True)

    # Cache miss — busca playlist original
    logger.info(f"[Playlist-Query] Cache MISS, buscando playlist original...")

    try:
        client = await get_http_client()
        if get_http_client_error_count() >= get_http_client_error_threshold():
            logger.warning(
                f"[Playlist-Query] Recriando httpx client após "
                f"{get_http_client_error_count()} erros consecutivos"
            )
            await force_recreate_http_client()
            client = await get_http_client()

        headers = {
            "User-Agent": "Mozilla/5.0 (SMART-TV; Linux; WebOS) IPTVSmartersPro",
            "Accept": "*/*",
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": "",
            "Connection": "keep-alive",
        }
        response = await client.get(original_url, headers=headers, timeout=30.0)
        response.raise_for_status()
        content = response.text
        reset_http_client_errors()
        logger.info(
            f"[Playlist-Query] Playlist recebida, tamanho: {len(content)} bytes"
        )
    except httpx.HTTPError as exc:
        record_http_client_error()
        logger.error(
            f"[Playlist-Query] Erro HTTP ao buscar playlist {original_url[:100]}: {exc}"
        )
        raise HTTPException(status_code=502, detail=f"Erro ao buscar playlist: {exc}")
    except Exception as exc:
        record_http_client_error()
        logger.error(
            f"[Playlist-Query] Erro inesperado ao buscar playlist {original_url[:100]}: {exc}"
        )
        raise HTTPException(status_code=502, detail=f"Erro ao buscar playlist: {exc}")

    def _encode_url_sync(url_param: str) -> str:
        h = cache_module._generate_url_hash(url_param)
        encoded = f"{h}.m3u8"
        cache_module.register_urls_sync({h: url_param})
        return encoded

    def _on_channel_found(url_param: str, metadata: dict) -> None:
        cache_module.register_channel_metadata_sync(url_param, metadata)
        # Persiste em disco (DATA_DIR — sobrevive a restarts)
        from .metadata import save_channel_metadata_persistent

        save_channel_metadata_persistent(url_param, metadata)
        # Atualiza sessão de watch history se existir
        watch_history.update_session_by_url(
            url_param,
            metadata.get("name", ""),
            metadata.get("group", ""),
        )

    content_output = process_playlist_content(
        content,
        proxy_base,
        should_remove_vods,
        _encode_url_sync,
        metadata_callback=_on_channel_found,
    )

    await cache_module.flush_url_map()
    from .metadata import _flush_persistent_meta

    _flush_persistent_meta()
    cache_module.save_playlist_cache(cache_key, content_output)

    logger.info(f"[Playlist-Query] Processamento completo.")

    return build_playlist_response(content_output, use_chunked, cache_hit=False)


# ─── Eventos de lifecycle ────────────────────────────────────────────────────


@app.on_event("startup")
async def _on_startup():
    """Delegate startup para o módulo de lifecycle."""
    await lifecycle.startup_event()


@app.on_event("shutdown")
async def _on_shutdown():
    """Delegate shutdown para o módulo de lifecycle e limpa recursos."""
    await close_http_client()
    await lifecycle.shutdown_event()


# ─── Startup time para métricas ──────────────────────────────────────────────

_STARTUP_TIME = time.time()


# ─── Endpoint: /health ───────────────────────────────────────────────────────


@app.get("/health")
async def health_check():
    """Health check leve — retorna apenas status."""
    return {"status": "ok"}


# ─── Endpoint: /metrics ──────────────────────────────────────────────────────


@app.get("/metrics")
async def metrics():
    """Retorna métricas detalhadas da aplicação."""
    workers_dict = await lifecycle.get_all_workers()
    active_workers = len(workers_dict)

    cache_ram_mb = 0.0
    if _CACHE_DIR.exists():
        try:
            cache_ram_mb = await asyncio.to_thread(
                lambda: (
                    sum(f.stat().st_size for f in _CACHE_DIR.rglob("*") if f.is_file())
                    / (1024 * 1024)
                )
            )
        except OSError:
            pass

    ram_total_mb = 0.0
    ram_available_mb = 0.0
    ram_percent = 0.0
    try:
        st = await asyncio.to_thread(os.statvfs, str(_CACHE_DIR))
        block_size = st.f_frsize
        ram_total_mb = (st.f_blocks * block_size) / (1024 * 1024)
        ram_available_mb = (st.f_bavail * block_size) / (1024 * 1024)
        ram_used = ram_total_mb - ram_available_mb
        ram_percent = (ram_used / ram_total_mb * 100) if ram_total_mb > 0 else 0
    except OSError:
        ram_total_mb = cache_ram_mb
        ram_available_mb = 0.0
        ram_percent = 0.0 if cache_ram_mb == 0 else 100.0
        logger.debug(
            "[Metrics] statvfs falhou — usando tamanho de arquivos como fallback"
        )

    worker_details: list[dict] = []
    for wid, worker in workers_dict.items():
        worker_cache_mb = 0.0
        if worker.cache_path.exists():
            try:
                worker_cache_mb = await asyncio.to_thread(
                    lambda wp=worker.cache_path: (
                        sum(f.stat().st_size for f in wp.glob("*") if f.is_file())
                        / (1024 * 1024)
                    )
                )
            except OSError:
                pass

        meta = await asyncio.to_thread(
            load_channel_metadata_cached, worker.cache_path, worker.original_url
        )

        worker_details.append(
            {
                "channel_id": wid,
                "name": meta.get("name", worker.original_url.split("/")[-1])
                if meta
                else worker.original_url.split("/")[-1],
                "group": meta.get("group", "—") if meta else "—",
                "logo": meta.get("logo", "") if meta else "",
                "running": worker.is_ffmpeg_running(),
                "viewers": worker.has_viewers(),
                "cache_mb": round(worker_cache_mb, 2),
                "failures": worker.failure_count,
                "hw_encoder": worker.hw_encoder or "libx264 (CPU)",
                "referer": worker.referer,
                "origin": worker.origin,
            }
        )

    playlist_cache_files = 0
    if PLAYLIST_CACHE_DIR.exists():
        try:
            playlist_cache_files = await asyncio.to_thread(
                lambda: sum(1 for f in PLAYLIST_CACHE_DIR.glob("*.json") if f.is_file())
            )
        except OSError:
            pass

    url_map_size = len(await cache_module.get_url_map())
    uptime = time.time() - _STARTUP_TIME

    # Watch history summary
    watch_data = watch_history.get_all()
    active_watching = watch_data["active"]
    completed_recent = watch_data["completed"][:10]  # Últimos 10

    return {
        "status": "ok",
        "active_workers": active_workers,
        "hw_encoder": get_hw_encoder() or "libx264 (CPU)",
        "cache_ram_mb": round(cache_ram_mb, 2),
        "ram_total_mb": round(ram_total_mb, 1),
        "ram_used_mb": round(ram_total_mb - ram_available_mb, 1),
        "ram_available_mb": round(ram_available_mb, 1),
        "ram_percent": round(ram_percent, 1),
        "segment_max_age_seconds": SEGMENT_MAX_AGE_SECONDS,
        "cache_max_size_mb": CACHE_MAX_SIZE_MB,
        "playlist_cache_files": playlist_cache_files,
        "url_map_size": url_map_size,
        "uptime_seconds": round(uptime, 1),
        "channels": worker_details,
        "watch_active": active_watching,
        "watch_history": completed_recent,
    }


# ─── Dashboard Auth ──────────────────────────────────────────────────────────


@app.post("/dashboard/login")
async def dashboard_login(request: Request):
    """Valida senha e retorna cookie de sessão."""
    form = await request.form()
    password = form.get("password", "")
    client_ip = request.client.host if request.client else "unknown"

    success, blocked = check_rate_limit_and_login(password, client_ip)

    if success:
        token, _ = create_session_cookie()
        response = RedirectResponse(url="/dashboard", status_code=303)
        response.set_cookie(
            key="dash_auth",
            value=token,
            httponly=True,
            max_age=86400,
            samesite="lax",
        )
        return response

    # Senha errada ou bloqueado → volta para login com erro
    return RedirectResponse(
        url="/dashboard?error=1" if not blocked else "/dashboard?error=blocked",
        status_code=303,
    )


@app.get("/dashboard/logout")
async def dashboard_logout(request: Request):
    """Invalida sessão e redireciona para login."""
    response = RedirectResponse(url="/dashboard", status_code=303)
    response.delete_cookie(key="dash_auth")
    return response


# ─── Dashboard ───────────────────────────────────────────────────────────────


@app.get("/dashboard")
async def dashboard_page(request: Request):
    """Serve o dashboard HTML (protegido por senha se configurado)."""
    if is_auth_required() and not verify_session(request.cookies.get("dash_auth")):
        # Retorna página de login
        return PlainTextResponse(
            content=_LOGIN_HTML,
            media_type="text/html; charset=utf-8",
            status_code=200,
        )
    return await serve_dashboard()


@app.get("/dashboard/events")
async def dashboard_events(request: Request):
    """Stream SSE — envia métricas atualizadas a cada 2s (protegido)."""
    if is_auth_required() and not verify_session(request.cookies.get("dash_auth")):
        # Envia evento especial para o cliente parar de reconectar
        async def _auth_error_stream():
            yield "event: auth_error\ndata: {}\n\n"

        return StreamingResponse(
            _auth_error_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )
    return StreamingResponse(
        broadcast_metrics(metrics),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ─── Admin ───────────────────────────────────────────────────────────────────


@app.post("/admin/clear-cache")
async def clear_cache(request: Request):
    """Endpoint administrativo para limpar todo o cache e workers (POST)."""
    if is_auth_required() and not await require_auth(request):
        raise HTTPException(status_code=401, detail="Não autenticado")
    return await handle_clear_cache(request)


@app.post("/admin/stop-channel/{channel_id}")
async def stop_channel(channel_id: str, request: Request):
    """Para um canal específico."""
    if is_auth_required() and not await require_auth(request):
        raise HTTPException(status_code=401, detail="Não autenticado")
    return await handle_stop_channel(channel_id)


@app.post("/admin/clear-ram-cache")
async def clear_ram_cache(request: Request):
    """Limpa cache de RAM (segmentos HLS)."""
    if is_auth_required() and not await require_auth(request):
        raise HTTPException(status_code=401, detail="Não autenticado")
    return await handle_clear_ram_cache()


@app.post("/admin/clear-playlist-cache")
async def clear_playlist_cache(request: Request):
    """Limpa cache de playlists."""
    if is_auth_required() and not await require_auth(request):
        raise HTTPException(status_code=401, detail="Não autenticado")
    return await handle_clear_playlist_cache()


@app.get("/watch-history")
async def get_watch_history():
    """Retorna histórico de visualização (ativo + completo)."""
    return watch_history.get_all()
