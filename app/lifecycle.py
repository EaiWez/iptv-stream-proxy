"""Ciclo de vida da aplicação — gerenciamento de workers, startup/shutdown e monitor."""

import asyncio
import shutil
from pathlib import Path
from typing import Optional

from . import cache as cache_module
from .config import CACHE_DIR, FFMPEG_MAX_FAILURES, HW_ACCEL, SINGLE_WORKER_MODE
from .ffmpeg import clean_stale_cache, detect_hw_accel
from .logging_config import logger
from .metadata import save_channel_metadata, _set_persistent_meta_file, _flush_persistent_meta, get_all_persistent_metadata
from .models import FFmpegWorker
from .utils import extract_headers_from_url


class WorkerRegistry:
    """Registro thread-safe de workers com locks individuais."""

    def __init__(self) -> None:
        self._workers: dict[str, FFmpegWorker] = {}
        self._lock = asyncio.Lock()
        self._restart_locks: dict[str, asyncio.Lock] = {}
        self._monitors: set[str] = set()

    # ── Acesso básico ──

    async def get(self, channel_id: str) -> Optional[FFmpegWorker]:
        """Retorna um worker ativo pelo channel_id."""
        async with self._lock:
            return self._workers.get(channel_id)

    async def get_all(self) -> dict[str, FFmpegWorker]:
        """Retorna cópia thread-safe do dicionário de workers."""
        async with self._lock:
            return dict(self._workers)

    async def touch(self, channel_id: str) -> bool:
        """Registra atividade de viewer. Retorna True se encontrou."""
        async with self._lock:
            worker = self._workers.get(channel_id)
            if worker:
                worker.touch()
                return True
            return False

    # ── Restart locks ──

    async def get_restart_lock(self, channel_id: str) -> asyncio.Lock:
        """Obtém o lock individual de um worker para serializar reinícios."""
        async with self._lock:
            if channel_id not in self._restart_locks:
                self._restart_locks[channel_id] = asyncio.Lock()
            return self._restart_locks[channel_id]

    # ── Monitor tracking ──

    def has_monitor(self, channel_id: str) -> bool:
        """Verifica se um worker já tem monitor ativo."""
        return channel_id in self._monitors

    def mark_monitor_started(self, channel_id: str) -> None:
        """Marca que um monitor foi iniciado para o worker."""
        self._monitors.add(channel_id)

    def mark_monitor_stopped(self, channel_id: str) -> None:
        """Marca que um monitor foi encerrado."""
        self._monitors.discard(channel_id)

    # ── Gerenciamento ──

    async def stop_and_remove(self, channel_id: str) -> None:
        """Para um worker e remove seu cache.

        Adquire o lock internamente para uso seguro direto.
        O I/O de disco é executado em thread para não bloquear o event loop.
        """
        async with self._lock:
            await self._stop_and_remove_internal(channel_id)

    async def _stop_and_remove_internal(self, channel_id: str) -> None:
        """Implementação interna — caller DEVE segurar o lock."""
        worker = self._workers.get(channel_id)
        if worker is None:
            return

        worker.active = False
        worker.stop_ffmpeg()

        cache_to_remove = worker.cache_path if worker.cache_path.exists() else None

        self._workers.pop(channel_id, None)

        if cache_to_remove:
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, shutil.rmtree, cache_to_remove)
            except OSError as exc:
                logger.warning(f"[SingleWorker] Erro ao remover cache de {channel_id}: {exc}")

        self._restart_locks.pop(channel_id, None)
        self._monitors.discard(channel_id)

    async def stop_all(self) -> None:
        """Para todos os workers e limpa registro."""
        async with self._lock:
            worker_ids = list(self._workers.keys())
            for worker_id in worker_ids:
                await self._stop_and_remove_internal(worker_id)

        await asyncio.sleep(0.2)
        logger.info("[Lifecycle] Todos os workers foram parados")

    async def snapshot_and_clear(self) -> list[tuple[FFmpegWorker, Path]]:
        """Retorna snapshot de todos os workers e limpa o registro."""
        async with self._lock:
            snapshot = [(w, w.cache_path) for w in self._workers.values()]
            self._workers.clear()
            self._restart_locks.clear()
            self._monitors.clear()
            return snapshot

    # ── Single worker mode ──

    async def enforce_single_worker(self, channel_id: str) -> None:
        """Modo single worker: mata todos os outros workers e limpa cache.

        Estratégia:
        1. Marca workers como inativos (monitors param no próximo ciclo)
        2. Para FFmpeg imediatamente (terminate + kill)
        3. Remove workers do registry e limpa cache (libera RAM)
        """
        async with self._lock:
            other_ids = [wid for wid in self._workers if wid != channel_id]
            if not other_ids:
                return

            logger.info(
                f"[SingleWorker] Modo ativado. Parando {len(other_ids)} outro(s) worker(s)"
            )

            caches_to_remove: list[tuple[str, Path]] = []

            for other_id in other_ids:
                worker = self._workers.get(other_id)
                if worker is None:
                    continue

                # 1. Sinaliza para monitor parar (checa no próximo ciclo de 5s)
                worker.active = False

                # 2. Remove do tracking de monitor (evita que task nova seja criada)
                self._monitors.discard(other_id)

                # 3. Para FFmpeg imediatamente (terminate + kill com timeout)
                worker.stop_ffmpeg()

                # 4. Coleta path do cache para remoção
                if worker.cache_path.exists():
                    caches_to_remove.append((other_id, worker.cache_path))

                # 5. Remove do registry
                self._workers.pop(other_id, None)
                self._restart_locks.pop(other_id, None)

        # 6. Remove caches em paralelo (fora do lock — libera RAM)
        if caches_to_remove:
            tasks = [
                asyncio.to_thread(shutil.rmtree, path)
                for _, path in caches_to_remove
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for (wid, _), result in zip(caches_to_remove, results):
                if isinstance(result, OSError):
                    logger.warning(f"[SingleWorker] Erro ao remover cache de {wid}: {result}")


# ─── Instância singleton ─────────────────────────────────────────────────────

registry = WorkerRegistry()
_cleanup_task: asyncio.Task | None = None

# Encoder de hardware detectado (None = CPU). Definido no startup.
_hw_encoder: Optional[str] = None


def get_hw_encoder() -> Optional[str]:
    """Retorna o encoder de hardware ativo (para uso em outros módulos)."""
    return _hw_encoder


# ─── Helpers para compatibilidade ────────────────────────────────────────────

# Alias para código existente que acessa _workers diretamente
_workers = registry._workers
_workers_lock = registry._lock
_worker_restart_locks = registry._restart_locks
_workers_with_monitors = registry._monitors


def _set_cleanup_task(task: asyncio.Task) -> None:
    """Define a task de cleanup."""
    global _cleanup_task
    _cleanup_task = task


def _get_cleanup_task() -> asyncio.Task | None:
    """Retorna a task de cleanup se existir."""
    return _cleanup_task


# ─── Worker lifecycle ────────────────────────────────────────────────────────

async def get_or_create_worker(channel_id: str, original_url: str) -> FFmpegWorker:
    """Obtém worker existente ou cria um novo.

    Se o worker existe mas FFmpeg morreu, reinicia com restart_lock.
    Se o worker já desistiu (failure_count >= limite), remove e recria.
    """
    # Modo single worker
    if SINGLE_WORKER_MODE:
        await registry.enforce_single_worker(channel_id)

    # Worker já existe?
    existing = await registry.get(channel_id)
    if existing is not None:
        return await _handle_existing_worker(existing, channel_id)

    # Cria novo worker
    return await _create_new_worker(channel_id, original_url)


async def _handle_existing_worker(worker: FFmpegWorker, channel_id: str) -> FFmpegWorker:
    """Trata worker existente — reinicia se FFmpeg morreu ou desistiu."""
    if worker.failure_count >= FFMPEG_MAX_FAILURES:
        logger.warning(
            f"[Worker {channel_id}] Worker desistiu ({worker.failure_count} falhas) "
            f"— removendo para recriar"
        )
        await registry._stop_and_remove_internal(channel_id)
        return await _create_fallback_worker(channel_id, worker.original_url)

    worker.touch()
    if not worker.is_ffmpeg_running():
        restart_lock = await registry.get_restart_lock(channel_id)
        async with restart_lock:
            if not worker.is_ffmpeg_running():
                worker.start_ffmpeg()
    return worker


async def _create_new_worker(channel_id: str, original_url: str) -> FFmpegWorker:
    """Cria um novo worker do zero."""
    cache_path = CACHE_DIR / channel_id
    cache_path.mkdir(parents=True, exist_ok=True)

    clean_stale_cache(cache_path)

    referer, origin = extract_headers_from_url(original_url)
    logger.info(
        f"[Worker {channel_id}] Headers extraídos - Referer: {referer}, "
        f"Origin: {origin}"
    )

    md = await cache_module.get_channel_metadata(original_url)
    if md:
        save_channel_metadata(cache_path, channel_id, original_url, md)

    worker = FFmpegWorker(
        channel_id=channel_id,
        original_url=original_url,
        cache_path=cache_path,
        referer=referer,
        origin=origin,
        hw_encoder=_hw_encoder,
    )

    async with registry._lock:
        registry._workers[channel_id] = worker

    worker.start_ffmpeg()

    if not registry.has_monitor(channel_id):
        registry.mark_monitor_started(channel_id)
        asyncio.create_task(monitor_worker(channel_id, worker))

    return worker


async def _create_fallback_worker(channel_id: str, original_url: str) -> FFmpegWorker:
    """Fallback para criar worker após remoção de worker desistente."""
    # Reutiliza a lógica de criação (precisa de nova URL — usa a original)
    return await _create_new_worker(channel_id, original_url)


# Compatibilidade — expõe método interno para chamadas dentro do lock
async def _stop_and_remove_worker_no_lock(channel_id: str) -> None:
    """Alias para registry._stop_and_remove_internal (compatibilidade)."""
    await registry._stop_and_remove_internal(channel_id)


async def get_worker_restart_lock(channel_id: str) -> asyncio.Lock:
    """Obtém o lock individual de um worker para serializar reinícios."""
    return await registry.get_restart_lock(channel_id)


_get_worker_restart_lock = get_worker_restart_lock


async def snapshot_and_clear_workers() -> list[tuple[FFmpegWorker, Path]]:
    """Retorna snapshot de todos os workers e limpa o registro."""
    return await registry.snapshot_and_clear()


# ─── Monitor ─────────────────────────────────────────────────────────────────

async def monitor_worker(channel_id: str, worker: FFmpegWorker) -> None:
    """Monitora um worker e reinicia FFmpeg se necessário.

    Quando não há viewers, encerra o worker e limpa o cache.
    Após FFMPEG_MAX_FAILURES falhas consecutivas, para de tentar reiniciar.
    """
    logger.info(f"[Monitor {channel_id}] Iniciado")

    restart_lock = await registry.get_restart_lock(channel_id)

    while True:
        await asyncio.sleep(5)

        # Checa se foi sinalizado para parar (após sleep, pode ter mudado)
        if not worker.active:
            logger.info(f"[Monitor {channel_id}] Worker inativo, encerrando monitor...")
            worker.stop_ffmpeg()

            # Finaliza sessão de watch history
            from .watch_history import watch_history
            watch_history.end_session(channel_id)

            # Remove cache se existir
            if worker.cache_path.exists():
                try:
                    shutil.rmtree(worker.cache_path)
                except OSError as exc:
                    logger.error(f"[Monitor {channel_id}] Erro ao remover cache: {exc}")
            break

        if not worker.is_ffmpeg_running():
            worker.failure_count += 1

            if worker.failure_count >= FFMPEG_MAX_FAILURES:
                logger.error(
                    f"[Monitor {channel_id}] FFmpeg falhou {worker.failure_count}x "
                    f"consecutivas — desistindo."
                )
                worker.active = False
                worker.stop_ffmpeg()

                # Finaliza sessão de watch history
                from .watch_history import watch_history
                watch_history.end_session(channel_id)
                break

            async with restart_lock:
                if worker.is_ffmpeg_running():
                    worker.failure_count = 0
                    continue

                logger.warning(
                    f"[Monitor {channel_id}] FFmpeg morreu, reiniciando... "
                    f"(tentativa {worker.failure_count}/{FFMPEG_MAX_FAILURES})"
                )

                if not worker.cache_path.exists():
                    try:
                        worker.cache_path.mkdir(parents=True, exist_ok=True)
                    except OSError:
                        worker.active = False
                        break

                clean_stale_cache(worker.cache_path)
                worker.start_ffmpeg()
            continue

        worker.failure_count = 0

        if not worker.has_viewers():
            logger.info(f"[Monitor {channel_id}] Sem viewers, encerrando...")
            worker.active = False
            worker.stop_ffmpeg()

            # Finaliza sessão de watch history
            from .watch_history import watch_history
            watch_history.end_session(channel_id)

            try:
                shutil.rmtree(worker.cache_path)
            except OSError as exc:
                logger.error(f"[Monitor {channel_id}] Erro ao remover cache: {exc}")

            break

    async with registry._lock:
        registry._workers.pop(channel_id, None)
        registry._restart_locks.pop(channel_id, None)
        registry._monitors.discard(channel_id)

    logger.info(f"[Monitor {channel_id}] Encerrado")


# ─── API pública ─────────────────────────────────────────────────────────────

async def get_worker(channel_id: str) -> Optional[FFmpegWorker]:
    """Retorna um worker ativo pelo channel_id."""
    return await registry.get(channel_id)


async def touch_worker(channel_id: str) -> None:
    """Registra atividade de viewer para um worker."""
    await registry.touch(channel_id)


async def get_all_workers() -> dict[str, FFmpegWorker]:
    """Retorna uma cópia thread-safe do dicionário de workers."""
    return await registry.get_all()


async def stop_all_workers() -> None:
    """Para todos os workers e limpa seus caches."""
    await registry.stop_all()


# ─── Startup / Shutdown ──────────────────────────────────────────────────────

async def startup_event() -> None:
    """Inicializa a aplicação — carrega cache, detecta HW e agenda tarefas."""
    logger.info("Aplicação iniciando...")

    # Carrega URL map do disco
    cache_module.init_url_map()

    # Inicializa persistência de metadados (DATA_DIR = volume Docker)
    from .config import DATA_DIR
    _set_persistent_meta_file(DATA_DIR)

    # Popula cache de metadados em RAM com dados persistentes
    for url, md in get_all_persistent_metadata().items():
        cache_module._channel_metadata.store(url, md)

    # Detecta aceleração por hardware
    global _hw_encoder
    if HW_ACCEL == "none":
        _hw_encoder = None
        logger.info("[HW] Aceleração por hardware desativada (HW_ACCEL=none)")
    elif HW_ACCEL in ("nvenc", "vaapi", "qsv"):
        # Força encoder específico
        encoder_map = {"nvenc": "h264_nvenc", "vaapi": "h264_vaapi", "qsv": "h264_qsv"}
        _hw_encoder = encoder_map[HW_ACCEL]
        logger.info(f"[HW] Encoder forçado via env: {_hw_encoder}")
    else:
        # Auto-detecção
        _hw_encoder = detect_hw_accel()
        if _hw_encoder:
            logger.info(f"[HW] Aceleração por hardware detectada: {_hw_encoder}")
        else:
            logger.info("[HW] Nenhum encoder de hardware encontrado — usando CPU (libx264)")

    # Agenda tarefa de limpeza periódica
    _set_cleanup_task(asyncio.create_task(cleanup_task()))

    logger.info(f"Cache dir: {CACHE_DIR}, Data dir: {cache_module.URL_MAP_FILE.parent}")


async def shutdown_event() -> None:
    """Encerra a aplicação — salva estado e para workers."""
    logger.info("Encerrando workers...")

    task = _get_cleanup_task()
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    await cache_module.flush_url_map()
    _flush_persistent_meta()
    await stop_all_workers()
    logger.info("Cleanup completo")


async def cleanup_task() -> None:
    """Tarefa periódica para limpar cache expirado e segmentos stale."""
    logger.info("Task de cleanup de cache iniciada")
    while True:
        await asyncio.sleep(3600)
        logger.debug("Executando limpeza de cache expirado...")
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, cache_module.clean_expired_playlist_cache)

            stats = await loop.run_in_executor(None, cache_module.clean_stale_segments)
            if stats.get("files_removed", 0) > 0 or stats.get("dirs_removed", 0) > 0:
                freed = stats.get("bytes_freed", 0) / (1024 * 1024)
                logger.info(
                    f"[Cleanup] {stats['files_removed']} segmentos e "
                    f"{stats['dirs_removed']} dirs removidos — {freed:.1f} MB liberados"
                )

            logger.debug("Limpeza de cache concluída")
        except Exception as exc:
            logger.error(f"Erro durante limpeza de cache: {exc}")
