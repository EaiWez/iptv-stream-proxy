"""Manifest rewriting — reescreve URLs de manifests HLS para o proxy."""

import re
from pathlib import Path

from . import cache as cache_module

SEGMENT_PREFIX = "playlist"


def is_segment_extension(ext: str) -> bool:
    """Verifica se a extensão é de um segmento HLS válido.

    Suporta .ts (MPEG-TS), .m4s/.mp4 (fmp4/CMAF), .m2ts (Blu-ray).
    """
    return ext.lower() in (".ts", ".m4s", ".mp4", ".m2ts")


def rewrite_manifest(
    manifest_content: str,
    proxy_base: str,
    encoded_channel: str,
) -> tuple[str, dict[str, str]]:
    """Reescreve um manifest HLS substituindo segmentos e URLs #EXT-X-MAP pelo proxy.

    Suporta segmentos .ts, .m4s, .mp4, .m2ts.
    Reescreve URLs absolutas em tags #EXT-X-MAP para passar pelo proxy.
    Reescreve URLs absolutas fora de tags (variantes de bitrate) como streams proxy.

    Args:
        manifest_content: Conteúdo cru do manifest HLS.
        proxy_base: URL base do proxy.
        encoded_channel: Hash do canal codificado.

    Returns:
        Tupla (manifest_reescrito, urls_absolutas) onde urls_absolutas é um dict
        {hash: url_original} para URLs que precisam ser registradas no url_map.
    """
    lines = manifest_content.split("\n")
    output: list[str] = []
    absolute_urls: dict[str, str] = {}

    for line in lines:
        line = line.strip()
        if line.startswith("#"):
            # Reescreve URLs absolutas em tags como #EXT-X-MAP:URI="http://..."
            if "URI=" in line:
                uri_match = re.search(r'URI="([^"]*)"', line)
                if uri_match:
                    uri = uri_match.group(1)
                    if uri.startswith(("http://", "https://")):
                        _hash = cache_module._generate_url_hash(uri)
                        encoded = f"{_hash}.m3u8"
                        new_uri = f"{proxy_base}/vod/{encoded}"
                        line = line.replace(f'URI="{uri}"', f'URI="{new_uri}"')
                        absolute_urls[_hash] = uri
                    elif not uri.startswith("http"):
                        pass
            output.append(line)
        elif line and not line.startswith("#"):
            seg_ext = Path(line).suffix
            if seg_ext and is_segment_extension(seg_ext):
                seg_name = line.split("/")[-1] if "/" in line else line
                seg_id_raw = seg_name.rsplit(seg_ext, 1)[0]
                seg_id = seg_id_raw.removeprefix(SEGMENT_PREFIX)
                proxy_url = f"{proxy_base}/segment/{encoded_channel}_{seg_id}{seg_ext}"
                output.append(proxy_url)
            elif line.startswith(("http://", "https://")):
                # URL absoluta de stream — reescreve para proxy
                _hash = cache_module._generate_url_hash(line)
                encoded = f"{_hash}.m3u8"
                proxy_url = f"{proxy_base}/stream/{encoded}"
                output.append(proxy_url)
                absolute_urls[_hash] = line
            else:
                output.append(line)
        else:
            output.append(line)

    content = "\n".join(output)
    if not content.endswith("\n"):
        content += "\n"
    return content, absolute_urls
