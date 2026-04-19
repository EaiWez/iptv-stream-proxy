"""Metadados de canais — extração da playlist e persistência em disco."""

import json
import threading
import time
from pathlib import Path
from typing import Optional

from .logging_config import logger

# ─── Persistência em DATA_DIR (sobrevive a restarts) ────────────────────────

_CHANNEL_META_FILE: Optional[Path] = None
_channel_meta_disk: dict[str, dict] = {}
_channel_meta_lock = threading.Lock()
_channel_meta_dirty = False


def _set_persistent_meta_file(data_dir: Path) -> None:
    """Define o arquivo de metadados persistente (chamado no startup)."""
    global _CHANNEL_META_FILE, _channel_meta_disk
    _CHANNEL_META_FILE = data_dir / "channels_meta.json"
    _load_persistent_meta()


def _load_persistent_meta() -> None:
    """Carrega metadados persistentes do disco."""
    if _CHANNEL_META_FILE and _CHANNEL_META_FILE.exists():
        try:
            with open(_CHANNEL_META_FILE, "r") as f:
                _channel_meta_disk.update(json.load(f))
            logger.info(
                f"[Metadata] {len(_channel_meta_disk)} metadados carregados do disco"
            )
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning(f"[Metadata] Erro ao carregar metadados persistentes: {exc}")


def _flush_persistent_meta() -> bool:
    """Salva metadados persistentes no disco se houver alterações."""
    global _channel_meta_dirty
    if not _channel_meta_dirty or not _CHANNEL_META_FILE:
        return True
    try:
        _CHANNEL_META_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(_CHANNEL_META_FILE, "w") as f:
            json.dump(_channel_meta_disk, f)
        _channel_meta_dirty = False
        return True
    except OSError as exc:
        logger.error(f"[Metadata] Erro ao salvar metadados persistentes: {exc}")
        return False


def save_channel_metadata_persistent(url: str, metadata: dict) -> None:
    """Salva metadados por URL em disco persistente.

    Usa a URL como chave para sobreviver a restarts.
    Inclui channel_id para permitir lookup por diretório de cache.
    """
    # Gera channel_id a partir da URL se não fornecido
    import hashlib

    channel_id = metadata.get("channel_id", "")
    if not channel_id:
        channel_id = hashlib.md5(url.encode()).hexdigest()

    data = {
        "channel_id": channel_id,
        "name": metadata.get("name", "Desconhecido"),
        "group": metadata.get("group", "Sem grupo"),
        "logo": metadata.get("logo", ""),
        "url": url,
        "updated_at": time.time(),
    }
    with _channel_meta_lock:
        _channel_meta_disk[url] = data
        _channel_meta_dirty = True


def load_channel_metadata_persistent(url: str) -> Optional[dict]:
    """Carrega metadados por URL do disco persistente."""
    with _channel_meta_lock:
        return _channel_meta_disk.get(url)


def get_all_persistent_metadata() -> dict[str, dict]:
    """Retorna cópia de todos os metadados persistentes."""
    with _channel_meta_lock:
        return dict(_channel_meta_disk)


# ─── Funções originais (cache RAM — compatibilidade) ────────────────────────


def extract_channel_metadata(url: str, extinf_line: str) -> dict:
    """Extrai metadados de um canal a partir da linha #EXTINF.

    Args:
        url: URL do stream.
        extinf_line: Linha #EXTINF completa.

    Returns:
        Dict com name, group, logo.
    """
    name = (
        _extract_tvg_name(extinf_line)
        or _extract_display_name(extinf_line)
        or "Desconhecido"
    )
    group = _extract_group_title(extinf_line) or "Sem grupo"
    logo = _extract_tvg_logo(extinf_line) or ""

    return {"name": name, "group": group, "logo": logo}


def _extract_tvg_name(line: str) -> Optional[str]:
    match = _find_attr(line, "tvg-name")
    if match:
        return match
    return None


def _extract_display_name(line: str) -> Optional[str]:
    idx = line.rfind(",")
    if idx != -1 and idx < len(line) - 1:
        return line[idx + 1 :].strip()
    return None


def _extract_group_title(line: str) -> Optional[str]:
    return _find_attr(line, "group-title")


def _extract_tvg_logo(line: str) -> Optional[str]:
    return _find_attr(line, "tvg-logo")


def _find_attr(line: str, attr: str) -> Optional[str]:
    needle = f'{attr}="'
    start = line.find(needle)
    if start == -1:
        return None
    start += len(needle)
    end = line.find('"', start)
    if end == -1:
        return None
    return line[start:end].strip() or None


def save_channel_metadata(
    cache_path: Path, channel_id: str, url: str, metadata: dict
) -> None:
    """Salva metadados em disco (cache RAM — para uso atual) E em disco persistente.

    Args:
        cache_path: Diretório de cache do canal.
        channel_id: Hash do canal.
        url: URL original do stream.
        metadata: Dict com name, group, logo.
    """
    data = {
        "channel_id": channel_id,
        "name": metadata.get("name", "Desconhecido"),
        "group": metadata.get("group", "Sem grupo"),
        "logo": metadata.get("logo", ""),
        "url": url,
        "created_at": time.time(),
        "last_access": time.time(),
    }
    try:
        metadata_file = cache_path / "metadata.json"
        with open(metadata_file, "w") as f:
            json.dump(data, f, indent=2)
    except OSError as e:
        logger.error(f"[Metadata] Erro ao salvar metadata para {channel_id}: {e}")

    # Persiste em DATA_DIR (sobrevive a restarts)
    save_channel_metadata_persistent(url, {**metadata, "channel_id": channel_id})


def load_channel_metadata(cache_path: Path) -> Optional[dict]:
    """Carrega metadados do canal do disco (cache RAM)."""
    try:
        metadata_file = cache_path / "metadata.json"
        if metadata_file.exists():
            with open(metadata_file, "r") as f:
                return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.error(f"[Metadata] Erro ao carregar metadata: {e}")
    return None


def update_channel_last_access(cache_path: Path) -> None:
    """Atualiza o timestamp de último acesso do canal."""
    try:
        metadata_file = cache_path / "metadata.json"
        if metadata_file.exists():
            with open(metadata_file, "r") as f:
                data = json.load(f)
            data["last_access"] = time.time()
            with open(metadata_file, "w") as f:
                json.dump(data, f)
    except (json.JSONDecodeError, OSError) as e:
        logger.debug(f"[Metadata] Erro ao atualizar last_access: {e}")
