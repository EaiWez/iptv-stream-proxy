"""Configurações e constantes da aplicação.

Mantém compatibilidade total com exports existentes (CACHE_DIR, VIEWER_TIMEOUT, etc.)
para não quebrar imports em outros módulos.
"""

import os
from pathlib import Path
from typing import Optional

from fastapi import Request


# ─── Environment helpers ─────────────────────────────────────────────────────

def _env_int(name: str, default: str) -> int:
    return int(os.getenv(name, default))


def _env_float(name: str, default: str) -> float:
    return float(os.getenv(name, default))


def _env_bool(name: str, default: str = "1") -> bool:
    return os.getenv(name, default) == "1"


# ─── Data directory ──────────────────────────────────────────────────────────

def _resolve_data_dir() -> Path:
    """Resolve o diretório de dados persistente.

    Prioridade:
        1) Variável DATA_DIR
        2) ./data no diretório do script
        3) /data se existir
        4) /tmp/hls_proxy_data (fallback)
    """
    env_data_dir = os.getenv("DATA_DIR")
    if env_data_dir:
        return Path(env_data_dir)

    local_data = Path(__file__).resolve().parent.parent / "data"
    try:
        local_data.mkdir(parents=True, exist_ok=True)
        return local_data
    except OSError:
        pass

    if Path("/data").exists():
        return Path("/data")

    return Path("/tmp/hls_proxy_data")


# ─── Proxy / Network ────────────────────────────────────────────────────────

PROXY_BASE: Optional[str] = os.getenv("PROXY_BASE_URL")

# ─── Timeouts ────────────────────────────────────────────────────────────────

VIEWER_TIMEOUT: float = _env_float("VIEWER_TIMEOUT", "30.0")
PRE_BUFFER_TIMEOUT: float = _env_float("PRE_BUFFER_TIMEOUT", "30.0")
PRE_BUFFER_MIN_SEGMENTS: int = _env_int("PRE_BUFFER_MIN_SEGMENTS", "3")

# ─── Modes ───────────────────────────────────────────────────────────────────

SINGLE_WORKER_MODE: bool = _env_bool("SINGLE_WORKER_MODE", "1")

# ─── FFmpeg ──────────────────────────────────────────────────────────────────

FFMPEG_MAX_FAILURES: int = _env_int("FFMPEG_MAX_FAILURES", "5")

# Aceleração por hardware: "auto" (detecção automática), "nvenc", "vaapi",
# "qsv" ou "none" (forçar CPU). Default: "auto".
HW_ACCEL: str = os.getenv("HW_ACCEL", "auto").lower()

# ─── Cache paths ─────────────────────────────────────────────────────────────

_RAM_CACHE_BASE = Path("/dev/shm") if Path("/dev/shm").exists() else Path("/tmp")
CACHE_DIR: Path = Path(os.getenv("CACHE_DIR", str(_RAM_CACHE_BASE / "hls_proxy")))
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# ─── Cache TTLs ──────────────────────────────────────────────────────────────

PLAYLIST_CACHE_TTL: int = _env_int("PLAYLIST_CACHE_TTL", "86400")  # 24h
SEGMENT_MAX_AGE_SECONDS: int = _env_int("SEGMENT_MAX_AGE_SECONDS", "600")  # 10min
CACHE_MAX_SIZE_MB: int = _env_int("CACHE_MAX_SIZE_MB", "0")  # 0 = ilimitado

# ─── Blocked keywords ────────────────────────────────────────────────────────

BLOCKED_KEYWORDS: list[str] = [
    kw.strip().lower()
    for kw in os.getenv("BLOCKED_KEYWORDS", "").split(",")
    if kw.strip()
]

# ─── Data paths ──────────────────────────────────────────────────────────────

DATA_DIR: Path = _resolve_data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)

URL_MAP_FILE: Path = DATA_DIR / "url_map.json"

PLAYLIST_CACHE_DIR: Path = DATA_DIR / "playlist_cache"
PLAYLIST_CACHE_DIR.mkdir(parents=True, exist_ok=True)


# ─── Dashboard ───────────────────────────────────────────────────────────────

# Senha do dashboard (apenas senha, sem usuário). Se não definido → modo dev.
DASHBOARD_PASSWORD: Optional[str] = os.getenv("DASHBOARD_PASSWORD")


# ─── Helpers ─────────────────────────────────────────────────────────────────

def get_proxy_base_url(request: Request) -> str:
    """Retorna a URL base do proxy.

    Usa PROXY_BASE se configurado, caso contrário constrói a partir do request.
    Respeita o header X-Forwarded-Proto para funcionar atrás de reverse proxy.
    """
    if PROXY_BASE:
        return PROXY_BASE.rstrip("/")
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("host", "localhost:8000")
    return f"{scheme}://{host}"
