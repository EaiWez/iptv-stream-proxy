"""Gerenciamento de cache — playlists, mapeamento de URLs e limpeza.

Classes internas encapsulam estado, funções de módulo mantêm compatibilidade.
"""

import asyncio
import hashlib
import json
import shutil
import threading
import time
from pathlib import Path
from typing import Optional

from .config import CACHE_DIR, PLAYLIST_CACHE_DIR, PLAYLIST_CACHE_TTL, URL_MAP_FILE
from .config import CACHE_MAX_SIZE_MB, SEGMENT_MAX_AGE_SECONDS
from .logging_config import logger

# ─── Classes internas ────────────────────────────────────────────────────────


class URLMapManager:
    """Gerencia o mapeamento hash → URL original."""

    __slots__ = (
        "_entries", "_timestamps", "_dirty", "_lock",
        "_max_size", "_entry_ttl",
    )

    def __init__(self, max_size: int = 10000, entry_ttl: int = 86400) -> None:
        self._entries: dict[str, str] = {}
        self._timestamps: dict[str, float] = {}
        self._dirty = False
        self._lock = threading.Lock()
        self._max_size = max_size
        self._entry_ttl = entry_ttl

    # ── Propriedades ──

    @property
    def dirty(self) -> bool:
        return self._dirty

    @dirty.setter
    def dirty(self, value: bool) -> None:
        self._dirty = value

    # ── Operações protegidas por lock ──

    def get_snapshot(self) -> dict[str, str]:
        """Retorna cópia segura do mapa."""
        with self._lock:
            return dict(self._entries)

    def get_timestamps_snapshot(self) -> dict[str, float]:
        """Retorna cópia segura dos timestamps."""
        with self._lock:
            return dict(self._timestamps)

    def size(self) -> int:
        """Quantidade de entradas no mapa."""
        with self._lock:
            return len(self._entries)

    def get(self, key: str) -> Optional[str]:
        """Retorna URL por hash."""
        with self._lock:
            return self._entries.get(key)

    def contains(self, key: str) -> bool:
        """Verifica se hash existe no mapa."""
        with self._lock:
            return key in self._entries

    def register(self, url_hash_map: dict[str, str]) -> None:
        """Registra múltiplas URLs de forma thread-safe."""
        with self._lock:
            for h, url in url_hash_map.items():
                if h not in self._entries:
                    self._entries[h] = url
                    self._timestamps[h] = time.time()
                    self._dirty = True

            if len(self._entries) > self._max_size:
                self._clean_expired()
                if len(self._entries) > self._max_size:
                    self._entries.clear()
                    self._timestamps.clear()
                    logger.warning(
                        f"[Cache] url_map excedeu {self._max_size} entradas — limpo"
                    )

    def register_single(self, url_hash: str, url: str) -> None:
        """Registra uma única URL."""
        with self._lock:
            if url_hash not in self._entries:
                self._entries[url_hash] = url
                self._timestamps[url_hash] = time.time()
                self._dirty = True
                self._force_clean_if_needed()

    def clear(self) -> int:
        """Limpa o mapa. Retorna quantidade removida."""
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            self._timestamps.clear()
            self._dirty = True
            return count

    def update(self, entries: dict[str, str], timestamps: dict[str, float]) -> None:
        """Atualiza mapa com entradas externas (ex: reload do disco)."""
        with self._lock:
            self._entries.update(entries)
            self._timestamps.update(timestamps)

    def load_from_disk(self) -> tuple[dict[str, str], dict[str, float]]:
        """Carrega do disco (sem lock — caller decide)."""
        return _load_url_map_from_disk_impl()

    def _save_to_disk(self) -> bool:
        """Salva no disco (sem lock — caller copia dados antes).

        Método privado — use flush_url_map() que faz I/O em thread segura.
        """
        return _save_url_map_to_disk_impl(self._entries, self._timestamps)

    # ── Métodos privados (caller deve segurar lock) ──

    def _clean_expired(self) -> None:
        """Remove entradas expiradas."""
        now = time.time()
        expired = [
            k for k, ts in self._timestamps.items()
            if now - ts > self._entry_ttl
        ]
        for key in expired:
            self._entries.pop(key, None)
            self._timestamps.pop(key, None)
        if expired:
            logger.debug(f"[Cache] {len(expired)} entradas expiradas removidas do url_map")

    def _force_clean_if_needed(self) -> None:
        """Força limpeza se excedeu o limite."""
        if len(self._entries) > self._max_size:
            self._clean_expired()
            if len(self._entries) > self._max_size:
                self._entries.clear()
                self._timestamps.clear()
                logger.warning(f"[Cache] url_map excedeu {self._max_size} entradas — limpo")


class PlaylistCacheManager:
    """Gerencia cache de playlists em disco."""

    def __init__(self, cache_dir: Path, ttl: int) -> None:
        self._cache_dir = cache_dir
        self._ttl = ttl

    def _cache_path(self, url: str) -> Path:
        url_hash = hashlib.md5(url.encode()).hexdigest()
        return self._cache_dir / f"{url_hash}.json"

    def get(self, url: str) -> Optional[str]:
        """Retorna playlist do cache se válida (dentro do TTL)."""
        cache_path = self._cache_path(url)
        if not cache_path.exists():
            return None

        try:
            with open(cache_path, "r") as f:
                data = json.load(f)

            cached_time = data.get("timestamp", 0)
            if time.time() - cached_time > self._ttl:
                logger.debug(f"[Cache] Playlist expirada para {url[:100]}")
                return None

            cached_content = data.get("content", "")
            if not cached_content or len(cached_content.strip()) == 0:
                logger.debug(f"[Cache] Playlist vazia no cache para {url[:100]}")
                return None

            return cached_content
        except (json.JSONDecodeError, OSError, KeyError) as exc:
            logger.warning(f"[Cache] Erro ao ler cache para {url[:100]}: {exc}")
            return None

    def save(self, url: str, content: str) -> None:
        """Salva playlist no cache com timestamp."""
        cache_path = self._cache_path(url)
        try:
            data = {"url": url, "content": content, "timestamp": time.time()}
            with open(cache_path, "w") as f:
                json.dump(data, f)
        except OSError as exc:
            logger.error(f"Erro ao salvar cache da playlist {url[:100]}: {exc}")

    def clean_expired(self) -> None:
        """Remove arquivos de cache expirados."""
        try:
            for cache_file in self._cache_dir.glob("*.json"):
                try:
                    with open(cache_file, "r") as f:
                        data = json.load(f)
                    cached_time = data.get("timestamp", 0)
                    if time.time() - cached_time > self._ttl:
                        cache_file.unlink()
                except (json.JSONDecodeError, OSError, KeyError) as exc:
                    logger.debug(f"Erro ao processar cache file {cache_file}: {exc}")
        except OSError as exc:
            logger.error(f"Erro ao limpar cache expirado: {exc}")


class ChannelMetadataCache:
    """Cache de metadados de canais por URL."""

    def __init__(self, max_size: int = 5000) -> None:
        self._cache: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._max_size = max_size

    def get(self, url: str) -> Optional[dict]:
        """Retorna metadados de um canal por URL."""
        with self._lock:
            return self._cache.get(url)

    def store(self, url: str, metadata: dict) -> None:
        """Armazena metadados. Remove entradas antigas se exceder limite."""
        with self._lock:
            if len(self._cache) >= self._max_size and url not in self._cache:
                to_remove = max(1, self._max_size // 10)
                keys = list(self._cache.keys())[:to_remove]
                for key in keys:
                    del self._cache[key]
                logger.debug(
                    f"[Cache] Metadata cache excedeu {self._max_size}, "
                    f"removidas {len(keys)} entradas"
                )
            self._cache[url] = metadata

    def register(self, url: str, metadata: dict) -> None:
        """Alias para store (compatibilidade)."""
        self.store(url, metadata)

    def snapshot(self) -> dict[str, dict]:
        """Retorna cópia segura do cache."""
        with self._lock:
            return dict(self._cache)


# ─── Instâncias singleton ────────────────────────────────────────────────────

_url_map_manager = URLMapManager()
_playlist_cache = PlaylistCacheManager(PLAYLIST_CACHE_DIR, PLAYLIST_CACHE_TTL)
_channel_metadata = ChannelMetadataCache()


# ─── Helpers internos de I/O ─────────────────────────────────────────────────

def _load_url_map_from_disk_impl() -> tuple[dict[str, str], dict[str, float]]:
    """Carrega o mapeamento de URLs e timestamps do disco."""
    if URL_MAP_FILE.exists():
        try:
            with open(URL_MAP_FILE, "r") as f:
                data = json.load(f)
            # Formato antigo: dict simples (não vazio)
            if isinstance(data, dict) and data:
                first_val = next(iter(data.values()), None)
                if first_val is not None and not isinstance(first_val, dict):
                    return data, {}
            # Formato novo: dict com 'entries' e 'timestamps'
            url_map = data.get("entries", {})
            timestamps = data.get("timestamps", {})
            return url_map, timestamps
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning(
                f"[Cache] url_map corrompido ou ilegível em {URL_MAP_FILE}: {exc} — "
                f"retornando mapa vazio."
            )
    return {}, {}


def _save_url_map_to_disk_impl(entries: dict[str, str], timestamps: dict[str, float]) -> bool:
    """Salva o mapeamento no disco."""
    try:
        URL_MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {"entries": entries, "timestamps": timestamps}
        with open(URL_MAP_FILE, "w") as f:
            json.dump(data, f)
        return True
    except OSError as exc:
        logger.error(f"Erro ao salvar url_map: {exc}")
        return False


# ─── API de módulo (façade — compatibilidade total) ─────────────────────────

def _is_entry_expired(timestamp: float) -> bool:
    """Verifica se uma entrada do url_map está expirada."""
    return (time.time() - timestamp) > _url_map_manager._entry_ttl


def _get_playlist_cache_path(url: str) -> Path:
    """Gera caminho do arquivo de cache baseado na URL."""
    return _playlist_cache._cache_path(url)


def init_url_map() -> None:
    """Carrega o url_map e timestamps do disco ao iniciar."""
    entries, timestamps = _url_map_manager.load_from_disk()
    _url_map_manager.update(entries, timestamps)
    logger.info(f"[Cache] URL map carregado: {_url_map_manager.size()} entradas")


def get_cached_playlist(url: str) -> Optional[str]:
    """Retorna playlist do cache se válida (dentro do TTL)."""
    return _playlist_cache.get(url)


def save_playlist_cache(url: str, content: str) -> None:
    """Salva playlist no cache com timestamp."""
    _playlist_cache.save(url, content)


def clean_expired_playlist_cache() -> None:
    """Remove arquivos de cache expirados."""
    _playlist_cache.clean_expired()


async def store_channel_metadata(url: str, metadata: dict) -> None:
    """Armazena metadados de um canal extraídos da playlist."""
    _channel_metadata.store(url, metadata)


async def get_channel_metadata(url: str) -> Optional[dict]:
    """Retorna metadados de um canal por URL."""
    return _channel_metadata.get(url)


def register_channel_metadata_sync(url: str, metadata: dict) -> None:
    """Registra metadados de canal de forma síncrona e thread-safe."""
    _channel_metadata.register(url, metadata)


async def get_url_map() -> dict[str, str]:
    """Retorna uma cópia do mapa de URLs atual."""
    return _url_map_manager.get_snapshot()


async def clear_url_map() -> int:
    """Limpa o mapa de URLs. Retorna quantidade removida."""
    _url_map_manager.dirty = True
    return _url_map_manager.clear()


def register_urls_sync(url_hash_map: dict[str, str]) -> None:
    """Registra múltiplas URLs no url_map de forma thread-safe."""
    _url_map_manager.register(url_hash_map)


def _generate_url_hash(url: str) -> str:
    """Gera hash MD5 de 32 chars para uma URL."""
    return hashlib.md5(url.encode()).hexdigest()


async def encode_url(url: str, metadata: Optional[dict] = None) -> str:
    """Gera um hash curto (32 chars) para a URL e armazena o mapeamento."""
    url_hash = _generate_url_hash(url)
    _url_map_manager.register_single(url_hash, url)

    if metadata:
        _channel_metadata.store(url, metadata)

    return f"{url_hash}.m3u8"


async def decode_url(encoded: str) -> str:
    """Recupera a URL original a partir do hash codificado."""
    if len(encoded) > 32:
        encoded = encoded[:32]

    # Busca em memória primeiro
    url = _url_map_manager.get(encoded)
    if url is not None:
        return url

    # Recarrega do disco
    disk_map, disk_timestamps = _url_map_manager.load_from_disk()
    fresh_map = {}
    fresh_timestamps = {}
    for key, val in disk_map.items():
        ts = disk_timestamps.get(key, 0)
        if not _is_entry_expired(ts):
            fresh_map[key] = val
            fresh_timestamps[key] = ts

    if fresh_map:
        _url_map_manager.update(fresh_map, fresh_timestamps)
        url = _url_map_manager.get(encoded)
        if url is not None:
            return url

    raise ValueError(f"URL não encontrada no mapa: {encoded}")


async def flush_url_map() -> bool:
    """Salva o url_map e timestamps no disco se houver alterações pendentes."""
    if not _url_map_manager.dirty:
        return True

    entries = _url_map_manager.get_snapshot()
    timestamps = _url_map_manager.get_timestamps_snapshot()
    _url_map_manager.dirty = False

    success = await asyncio.get_running_loop().run_in_executor(
        None, lambda: _save_url_map_to_disk_impl(entries, timestamps),
    )
    if not success:
        _url_map_manager.dirty = True
    else:
        logger.debug(f"[Cache] URL map salvo: {len(entries)} entradas")
    return success


def clean_stale_segments(active_channel_ids: set[str] | None = None) -> dict:
    """Limpa segmentos HLS stale no cache de RAM.

    Protege contra estouro de tmpfs removendo apenas:
    1. Segmentos de canais órfãos mais antigos que SEGMENT_MAX_AGE_SECONDS.
    2. Se CACHE_MAX_SIZE_MB > 0 e excedeu, remove mais antigos.
    3. Diretórios de canais órfãos vazios.

    Args:
        active_channel_ids: Set de channel_ids com workers ativos.

    Returns:
        Dict com estatísticas da limpeza.
    """
    from . import lifecycle as _lifecycle

    stats = {"files_removed": 0, "bytes_freed": 0, "dirs_removed": 0, "errors": 0}
    now = time.time()

    if not CACHE_DIR.exists():
        return stats

    if active_channel_ids is None:
        active_channel_ids = set(_lifecycle._workers.keys())

    segment_extensions = {".ts", ".m3u8", ".m4s", ".mp4"}
    max_age = SEGMENT_MAX_AGE_SECONDS
    playlist_name = "playlist.m3u8"

    # 1. Limpeza por idade: APENAS canais órfãos
    try:
        channel_dirs = list(CACHE_DIR.iterdir())
    except (OSError, RuntimeError):
        # RuntimeError se dir modificado durante iteração
        channel_dirs = []

    for channel_dir in channel_dirs:
        if not channel_dir.is_dir():
            continue
        if channel_dir.name in active_channel_ids:
            continue

        for segment_file in channel_dir.iterdir():
            if not segment_file.is_file():
                continue
            if segment_file.suffix not in segment_extensions:
                continue
            try:
                file_age = now - segment_file.stat().st_mtime
                if file_age > max_age:
                    sz = segment_file.stat().st_size
                    segment_file.unlink()
                    stats["files_removed"] += 1
                    stats["bytes_freed"] += sz
            except OSError:
                stats["errors"] += 1

    # 2. Se CACHE_MAX_SIZE_MB definido, remove mais se excedeu
    if CACHE_MAX_SIZE_MB > 0:
        max_bytes = CACHE_MAX_SIZE_MB * 1024 * 1024
        try:
            total_size = sum(
                f.stat().st_size for f in CACHE_DIR.rglob("*") if f.is_file()
            )
        except OSError:
            total_size = 0

        if total_size > max_bytes:
            orphan_segments: list[tuple[float, Path, int]] = []
            active_segments: list[tuple[float, Path, int]] = []

            try:
                for channel_dir in CACHE_DIR.iterdir():
                    if not channel_dir.is_dir():
                        continue
                    is_orphan = channel_dir.name not in active_channel_ids
                    target = orphan_segments if is_orphan else active_segments

                    for f in channel_dir.iterdir():
                        if f.is_file() and f.suffix in segment_extensions:
                            if not is_orphan and f.name == playlist_name:
                                continue
                            try:
                                st = f.stat()
                                target.append((st.st_mtime, f, st.st_size))
                            except OSError:
                                pass
            except OSError:
                pass

            orphan_segments.sort(key=lambda x: x[0])
            active_segments.sort(key=lambda x: x[0])
            all_segments = orphan_segments + active_segments

            for _, seg_path, seg_size in all_segments:
                if total_size <= max_bytes:
                    break
                try:
                    seg_path.unlink()
                    total_size -= seg_size
                    stats["files_removed"] += 1
                    stats["bytes_freed"] += seg_size
                except OSError:
                    stats["errors"] += 1

    # 3. Remove diretórios de canais órfãos vazios
    try:
        orphan_dirs = [
            d for d in CACHE_DIR.iterdir()
            if d.is_dir() and d.name not in active_channel_ids
        ]
    except (OSError, RuntimeError):
        orphan_dirs = []

    for channel_dir in orphan_dirs:
        try:
            has_any = any(f.is_file() for f in channel_dir.iterdir())
            if not has_any:
                shutil.rmtree(channel_dir)
                stats["dirs_removed"] += 1
        except OSError:
            stats["errors"] += 1

    if stats["files_removed"] > 0 or stats["dirs_removed"] > 0:
        freed_mb = stats["bytes_freed"] / (1024 * 1024)
        logger.info(
            f"[Cache] Limpeza de segmentos: {stats['files_removed']} arquivos, "
            f"{stats['dirs_removed']} dirs, {freed_mb:.1f} MB liberados"
        )

    return stats


# ─── Compatibilidade — expõe aliases das instâncias ──────────────────────────

# Para código que precisa acessar os managers diretamente
url_map_manager = _url_map_manager
playlist_cache = _playlist_cache
channel_metadata_cache = _channel_metadata
