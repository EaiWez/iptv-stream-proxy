"""HTTP client singleton — connection pooling e recriação automática."""

import asyncio

import httpx

from .logging_config import logger

_http_client: httpx.AsyncClient | None = None
_http_client_lock: asyncio.Lock | None = None
_http_client_error_count: int = 0
_HTTP_CLIENT_ERROR_THRESHOLD = 5


def _get_http_client_lock() -> asyncio.Lock:
    """Retorna (ou cria) o lock do httpx client lazy."""
    global _http_client_lock
    if _http_client_lock is None:
        _http_client_lock = asyncio.Lock()
    return _http_client_lock


async def get_http_client() -> httpx.AsyncClient:
    """Retorna (ou cria) um client HTTP reutilizável.

    Async-safe via asyncio.Lock para evitar criação duplicada.

    - Connection pooling automático (reduz handshakes TLS)
    - follow_redirects=True
    - Timeout de 30s
    - Recriação automática após falhas consecutivas excessivas
    """
    global _http_client, _http_client_error_count
    async with _get_http_client_lock():
        if _http_client is None or _http_client.is_closed:
            if _http_client is not None and not _http_client.is_closed:
                try:
                    await _http_client.aclose()
                except Exception:
                    pass
            _http_client = httpx.AsyncClient(
                timeout=30.0,
                follow_redirects=True,
            )
            _http_client_error_count = 0
        return _http_client


def record_http_client_error() -> None:
    """Registra erro do httpx client para possível recriação."""
    global _http_client_error_count
    _http_client_error_count += 1


def reset_http_client_errors() -> None:
    """Reseta contador de erros após requisição bem-sucedida."""
    global _http_client_error_count
    _http_client_error_count = 0


def get_http_client_error_count() -> int:
    """Retorna o contador de erros consecutivos."""
    return _http_client_error_count


def get_http_client_error_threshold() -> int:
    """Retorna o threshold de erros para recriação."""
    return _HTTP_CLIENT_ERROR_THRESHOLD


async def force_recreate_http_client() -> None:
    """Força recriação do client em caso de estado inconsistente."""
    global _http_client
    async with _get_http_client_lock():
        if _http_client is not None and not _http_client.is_closed:
            try:
                await _http_client.aclose()
            except Exception:
                pass
        _http_client = None
        _http_client_error_count = 0


async def close_http_client() -> None:
    """Fecha o client HTTP singleton se estiver aberto."""
    global _http_client
    if _http_client and not _http_client.is_closed:
        await _http_client.aclose()
        _http_client = None
