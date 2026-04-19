"""Utilitários — extração de headers, detecção VOD, sanitização e processamento de playlists."""

import re
from typing import Callable, Match, Optional
from urllib.parse import urlparse

from .config import BLOCKED_KEYWORDS
from .logging_config import logger
from .metadata import extract_channel_metadata


# ─── Constantes ──────────────────────────────────────────────────────────────

_ALLOWED_CHARS = re.compile(r"[^a-zA-Z0-9\s.,\-_=:;\/#|()\[\]@'&!?+%\"]")

_STREAM_EXTENSIONS = (".m3u8", ".m3u", ".m2ts", ".ts")


# ─── Extração de headers HTTP ────────────────────────────────────────────────


def extract_headers_from_url(url: str) -> tuple[str, str]:
    """Extrai Referer e Origin automaticamente da URL.

    Exemplo:
    http://servidor-iptv.com:8080/live/xyz.m3u8
    Resultado: referer="http://servidor-iptv.com:8080/", origin="http://servidor-iptv.com:8080"
    """
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    referer = f"{base}/"
    origin = base
    logger.debug(
        f"[Headers] Extraído de {url[:100]}... -> Referer: {referer}, Origin: {origin}"
    )
    return referer, origin


# ─── Detecção de VOD ─────────────────────────────────────────────────────────


def is_vod_url(url: str) -> bool:
    """Detecta se URL é VOD (filme/série) ou stream ao vivo.

    Retorna True se a URL **não** contém extensão de streaming no path.
    """
    parsed = urlparse(url)
    url_lower = parsed.path.lower()
    is_stream = any(url_lower.endswith(ext) for ext in _STREAM_EXTENSIONS)
    return not is_stream


# ─── Sanitização ─────────────────────────────────────────────────────────────

_EMOJI_PATTERN = re.compile(
    "["
    "\U0001F600-\U0001F64F"
    "\U0001F300-\U0001F5FF"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002700-\U000027BF"  # dingbats (⚽ etc)
    "\U00002600-\U000026FF"  # misc symbols (♠ ♦ ⚽ etc)
    "]+",
    flags=re.UNICODE,
)

# remove seletores e junções invisíveis
_EXTRA_EMOJI_CHARS = re.compile(r"[\uFE0F\u200D]")

def remove_emojis(text: str) -> str:
    text = _EMOJI_PATTERN.sub("", text)
    text = _EXTRA_EMOJI_CHARS.sub("", text)
    return text

def _sanitize_text(text: str) -> str:
    """Remove todos caracteres exceto alfanuméricos, espaço e essenciais para M3U."""
    text = remove_emojis(text)
    # return _ALLOWED_CHARS.sub("", text)
    return text


# ─── UPPERCASE para EXTINF ───────────────────────────────────────────────────


def _uppercase_extinf(line: str) -> str:
    """Converte tvg-name, group-title e nome do canal para UPPERCASE em linhas #EXTINF."""
    # Converte tvg-name para uppercase
    if 'tvg-name="' in line:
        line = re.sub(
            r'tvg-name="([^"]*)"', lambda m: f'tvg-name="{m.group(1).upper().strip()}"', line
        )

    # Converte group-title para uppercase
    if 'group-title="' in line:
        line = re.sub(
            r'group-title="([^"]*)"',
            lambda m: f'group-title="{m.group(1).upper().strip()}"',
            line,
        )

    # Converte nome do canal (após a vírgula) para uppercase
    if line.startswith("#EXTINF") and "," in line:
        comma_idx = line.rfind(",")
        if comma_idx != -1:
            prefix = line[:comma_idx]
            channel_name = line[comma_idx + 1 :].strip()
            line = f"{prefix},{channel_name.upper().strip()}"

    return line


# ─── Processamento de playlist ───────────────────────────────────────────────


def process_playlist_content(
    content: str,
    proxy_base: str,
    remove_vods: bool,
    encode_url_fn: Callable[[str], str],
    metadata_callback: Optional[Callable[[str, dict], None]] = None,
) -> str:
    """Processa o conteúdo da playlist aplicando filtros e reescrita de URLs.

    Usa buffer de linhas de comentário para remover corretamente metadados
    (EXTINF, KODIPROP, etc) ao descartar VODs.
    """
    output: list[str] = []
    pending_comments: list[str] = []
    skip_channel = False
    current_group = ""
    last_extinf: Optional[str] = None

    for line in content.split("\n"):
        line = line.strip()

        if not line:
            if not skip_channel:
                output.append(line)
            continue

        if skip_channel:
            if line.startswith(("http://", "https://")):
                skip_channel = False
                pending_comments.clear()
            continue

        if line.startswith("#"):
            if 'group-title="' in line:
                match = re.search(r'group-title="([^"]*)"', line)
                current_group = match.group(1).lower() if match else ""

            last_extinf = line

            if BLOCKED_KEYWORDS:
                combined = line.lower() + " " + current_group
                if any(kw in combined for kw in BLOCKED_KEYWORDS):
                    logger.debug(
                        f"[Playlist] Bloqueando canal (keyword): {line[:60]}..."
                    )
                    skip_channel = True
                    pending_comments.clear()
                    continue

            line = _uppercase_extinf(_sanitize_text(line))
            pending_comments.append(line)
            continue

        if line.startswith(("http://", "https://")):
            if is_vod_url(line):
                if remove_vods:
                    logger.debug(f"[Playlist] Descartando VOD: {line[:100]}...")
                    pending_comments.clear()
                else:
                    logger.debug(f"[Playlist] Mantendo VOD: {line[:100]}...")
                    output.extend(pending_comments)
                    pending_comments.clear()
                    output.append(line)
                continue

            # Stream ao vivo → proxy
            output.extend(pending_comments)
            pending_comments.clear()
            encoded = encode_url_fn(line)
            output.append(f"{proxy_base}/stream/{encoded}")

            if metadata_callback and last_extinf:
                try:
                    md = extract_channel_metadata(line, last_extinf)
                    metadata_callback(line, md)
                except Exception as exc:
                    logger.debug(f"[Playlist] Erro ao armazenar metadados: {exc}")

            last_extinf = None
            continue

        # Outras linhas
        last_extinf = None
        output.append(line)

    result = "\n".join(output)
    if not result.endswith("\n"):
        result += "\n"
    if not result.startswith("#EXTM3U"):
        result = "#EXTM3U\n" + result

    return result


def rewrite_proxy_urls(content: str, proxy_base: str) -> str:
    """Reescreve URLs do cache substituindo o proxy_base antigo pelo atual."""

    def _replace(match: Match[str]) -> str:
        return f"{proxy_base}{match.group(1)}"

    return re.sub(
        r"https?://[^/]+(/(?:stream|vod)/[^\s]+)",
        _replace,
        content,
    )
