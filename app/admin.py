"""Endpoints administrativos — operações admin."""

import asyncio
import shutil

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import cache as cache_module
from . import lifecycle
from .config import CACHE_DIR, PLAYLIST_CACHE_DIR
from .logging_config import logger


async def handle_clear_cache(request: Request) -> JSONResponse:
    """Limpa todo o cache e workers.

    Nota: A verificação de auth é feita pelo caller (routes.py).
    """
    cleared: dict[str, int | list[str]] = {
        "playlist_cache_files": 0,
        "workers_stopped": 0,
        "workers_failed": 0,
        "url_mappings": 0,
        "errors": [],
    }

    # Limpa cache de playlists (I/O em thread)
    try:
        count, errors = await _clear_playlist_cache()
        cleared["playlist_cache_files"] = count
        cleared["errors"].extend(errors)
        logger.info(f"[Admin] {cleared['playlist_cache_files']} arquivos de cache removidos")
    except Exception as exc:
        cleared["errors"].append(f"Erro ao limpar cache de playlists: {exc}")

    # Coleta snapshot de workers e limpa registro (thread-safe)
    workers_to_stop = await lifecycle.snapshot_and_clear_workers()

    # Executa parada e limpeza fora do lock
    for worker, cache_path in workers_to_stop:
        try:
            worker.active = False
            worker.stop_ffmpeg()
        except Exception as exc:
            cleared["workers_failed"] += 1
            cleared["errors"].append(
                f"Erro ao parar worker {worker.channel_id}: {exc}"
            )
        if cache_path.exists():
            try:
                await asyncio.to_thread(shutil.rmtree, cache_path)
            except OSError as exc:
                cleared["errors"].append(
                    f"Erro ao remover cache de {worker.channel_id}: {exc}"
                )
        cleared["workers_stopped"] += 1

    # Limpa URL mappings
    cleared["url_mappings"] = await cache_module.clear_url_map()
    flush_ok = await cache_module.flush_url_map()
    if not flush_ok:
        cleared["errors"].append("Falha ao persistir limpeza do URL map em disco")
    logger.info(f"[Admin] {cleared['url_mappings']} mapeamentos de URL removidos")

    status_code = 200 if not cleared["errors"] else 207
    return JSONResponse(
        status_code=status_code,
        content={"status": "ok", "message": "Cache limpo com sucesso", "cleared": cleared},
    )


async def _clear_playlist_cache() -> tuple[int, list[str]]:
    """Remove todos os arquivos de cache de playlist.

    Returns:
        Tupla (quantidade_removida, lista_de_erros).
    """
    count = 0
    errors: list[str] = []
    if PLAYLIST_CACHE_DIR.exists():
        for cache_file in PLAYLIST_CACHE_DIR.glob("*.json"):
            try:
                cache_file.unlink()
                count += 1
            except OSError as exc:
                errors.append(f"Erro ao remover {cache_file}: {exc}")
    return count, errors


# ─── Stop channel ────────────────────────────────────────────────────────────

async def handle_stop_channel(channel_id: str) -> JSONResponse:
    """Para um canal específico (worker + FFmpeg + cache).

    Remove o worker do registry imediatamente (não espera o monitor).
    """
    from .watch_history import watch_history

    worker = await lifecycle.get_worker(channel_id)
    if worker is None:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "message": f"Canal {channel_id} não encontrado"},
        )

    try:
        # Finaliza sessão de watch history ANTES de remover o worker
        watch_history.end_session(channel_id)

        # Sinaliza para o monitor parar (se ainda estiver rodando)
        worker.active = False

        # Para FFmpeg imediatamente
        worker.stop_ffmpeg()

        # Remove cache do canal
        cache_path = worker.cache_path
        if cache_path.exists():
            await asyncio.to_thread(shutil.rmtree, cache_path)

        # Remove do registry imediatamente (não espera monitor)
        await lifecycle.registry._stop_and_remove_internal(channel_id)

        logger.info(f"[Admin] Canal {channel_id} parado e removido")
        return JSONResponse(
            content={"status": "ok", "message": f"Canal {channel_id} parado com sucesso"},
        )
    except Exception as exc:
        logger.error(f"[Admin] Erro ao parar canal {channel_id}: {exc}")
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": f"Erro ao parar canal: {exc}"},
        )


# ─── Clear RAM cache ────────────────────────────────────────────────────────

async def handle_clear_ram_cache() -> JSONResponse:
    """Limpa segmentos HLS do cache de RAM (CACHE_DIR)."""
    try:
        if not CACHE_DIR.exists():
            return JSONResponse(
                content={"status": "ok", "message": "Cache de RAM vazio", "freed_mb": 0}
            )

        # Calcula tamanho antes
        total_before = sum(
            f.stat().st_size for f in CACHE_DIR.rglob("*") if f.is_file()
        ) / (1024 * 1024)

        # Remove tudo exceto metadata.json
        removed = 0
        errors: list[str] = []
        for item in CACHE_DIR.rglob("*"):
            if item.is_file() and item.name != "metadata.json":
                try:
                    item.unlink()
                    removed += 1
                except OSError as exc:
                    errors.append(str(exc))

        # Remove dirs vazios
        for d in sorted(CACHE_DIR.iterdir(), key=lambda p: p.name):
            if d.is_dir() and not any(d.iterdir()):
                try:
                    d.rmdir()
                except OSError:
                    pass

        total_after = sum(
            f.stat().st_size for f in CACHE_DIR.rglob("*") if f.is_file()
        ) / (1024 * 1024)
        freed = total_before - total_after

        logger.info(f"[Admin] RAM cache limpo: {removed} arquivos, {freed:.1f} MB liberados")
        return JSONResponse(
            content={
                "status": "ok",
                "message": f"{removed} arquivos removidos",
                "freed_mb": round(freed, 1),
                "errors": errors[:5],
            }
        )
    except Exception as exc:
        logger.error(f"[Admin] Erro ao limpar RAM cache: {exc}")
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": f"Erro ao limpar RAM cache: {exc}"},
        )


# ─── Clear playlist cache ───────────────────────────────────────────────────

async def handle_clear_playlist_cache() -> JSONResponse:
    """Limpa cache de playlists em disco."""
    try:
        if not PLAYLIST_CACHE_DIR.exists():
            return JSONResponse(
                content={"status": "ok", "message": "Cache de playlists vazio", "removed": 0}
            )

        files = list(PLAYLIST_CACHE_DIR.glob("*.json"))
        count = len(files)
        for f in files:
            try:
                f.unlink()
            except OSError:
                pass

        logger.info(f"[Admin] Playlist cache limpo: {count} arquivos removidos")
        return JSONResponse(
            content={"status": "ok", "message": f"{count} playlists removidas", "removed": count}
        )
    except Exception as exc:
        logger.error(f"[Admin] Erro ao limpar playlist cache: {exc}")
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": f"Erro ao limpar playlist cache: {exc}"},
        )
