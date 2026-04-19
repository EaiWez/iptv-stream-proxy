"""Dashboard routes — HTML page e helper de metadados."""

import asyncio
import json
from pathlib import Path
from typing import Optional

from fastapi.responses import PlainTextResponse

from .metadata import get_all_persistent_metadata

_TEMPLATE_DIR = Path(__file__).parent / "templates"


async def serve_dashboard() -> PlainTextResponse:
    """Serve o dashboard HTML."""
    html_file = _TEMPLATE_DIR / "dashboard.html"
    if html_file.exists():
        content = await asyncio.to_thread(html_file.read_text, encoding="utf-8")
        return PlainTextResponse(
            content=content,
            media_type="text/html; charset=utf-8",
        )
    return PlainTextResponse(content="Dashboard não encontrado", status_code=404)


def load_channel_metadata_cached(
    cache_path: Path, original_url: str = ""
) -> Optional[dict]:
    """Carrega metadados do canal — RAM primeiro, fallback para disco persistente."""
    # Tenta cache RAM primeiro
    try:
        metadata_file = cache_path / "metadata.json"
        if metadata_file.exists():
            with open(metadata_file, "r") as f:
                return json.load(f)
    except (json.JSONDecodeError, OSError):
        pass

    # Fallback: metadados persistentes por channel_id
    channel_id = cache_path.name
    all_meta = get_all_persistent_metadata()

    for url, md in all_meta.items():
        if md.get("channel_id") == channel_id:
            return md

    # Fallback adicional: busca por URL original se fornecido
    if original_url and original_url in all_meta:
        return all_meta[original_url]

    return None
