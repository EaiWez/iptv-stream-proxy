"""SSE (Server-Sent Events) broadcaster para dashboard."""

import asyncio
import json
from typing import AsyncGenerator, Callable, Any


_sse_clients: set[object] = set()
_sse_lock: asyncio.Lock | None = None


def _get_sse_lock() -> asyncio.Lock:
    """Retorna (ou cria) o SSE lock lazy para evitar problemas com reload."""
    global _sse_lock
    if _sse_lock is None:
        _sse_lock = asyncio.Lock()
    return _sse_lock


async def add_sse_client(client: object) -> None:
    """Registra um novo cliente SSE."""
    async with _get_sse_lock():
        _sse_clients.add(client)


async def remove_sse_client(client: object) -> None:
    """Remove um cliente SSE."""
    async with _get_sse_lock():
        _sse_clients.discard(client)


async def broadcast_metrics(metrics_fn: Callable[[], Any]) -> AsyncGenerator[str, None]:
    """Generator SSE que envia métricas atualizadas a cada 2s.

    Args:
        metrics_fn: Coroutine que retorna o dict de métricas.
    """
    client: object = object()  # Sentinel único (hashable)
    await add_sse_client(client)
    try:
        while True:
            try:
                data = await metrics_fn()
                yield f"data: {json.dumps(data)}\n\n"
                await asyncio.sleep(2)
            except (ConnectionError, asyncio.CancelledError, GeneratorExit, RuntimeError, BrokenPipeError):
                return
    except Exception as exc:
        from .logging_config import logger
        logger.debug(f"[SSE] Client desconectado com erro: {exc}")
    finally:
        await remove_sse_client(client)
