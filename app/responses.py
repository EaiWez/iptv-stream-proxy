"""Helpers de resposta HTTP — streaming, chunked e playlist."""

from fastapi.responses import PlainTextResponse, StreamingResponse

_CHUNK_SIZE = 8192


async def generate_chunks(content: str):
    """Gera chunks de conteúdo para streaming."""
    for i in range(0, len(content), _CHUNK_SIZE):
        yield content[i : i + _CHUNK_SIZE]


def build_chunked_headers(cache_status: str) -> dict[str, str]:
    """Constrói headers para resposta chunked."""
    return {
        "Content-Description": "File Transfer",
        "Cache-Control": "must-revalidate",
        "Pragma": "public",
        "Expires": "0",
        "X-Proxy-Cache": cache_status,
        "X-Detected-As": "hls-manifest",
        "Content-Disposition": 'attachment; filename="playlist.m3u"',
    }


def build_standard_headers(cache_status: str, content_length: int) -> dict[str, str]:
    """Constrói headers para resposta padrão com Content-Length."""
    return {
        "Content-Length": str(content_length),
        "Content-Description": "File Transfer",
        "Cache-Control": "must-revalidate",
        "Pragma": "public",
        "Expires": "0",
        "X-Proxy-Cache": cache_status,
        "X-Detected-As": "hls-manifest",
        "Content-Disposition": 'attachment; filename="playlist.m3u"',
    }


def build_playlist_response(
    content: str,
    use_chunked: bool,
    cache_hit: bool,
) -> StreamingResponse | PlainTextResponse:
    """Constrói a resposta da playlist (chunked ou padrão).

    Args:
        content: Conteúdo da playlist processada.
        use_chunked: Se True, retorna como streaming chunked.
        cache_hit: Se True, indica cache HIT nos headers.

    Returns:
        Response apropriada (StreamingResponse ou PlainTextResponse).
    """
    if use_chunked:
        cache_status = "HIT-CHUNKED" if cache_hit else "MISS-CHUNKED"
        return StreamingResponse(
            generate_chunks(content),
            media_type="application/octet-stream",
            headers=build_chunked_headers(cache_status),
        )

    cache_status = "HIT" if cache_hit else "MISS"
    content_length = len(content.encode("utf-8"))

    return PlainTextResponse(
        content=content,
        media_type="application/octet-stream",
        headers=build_standard_headers(cache_status, content_length),
    )
