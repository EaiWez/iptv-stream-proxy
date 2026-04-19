"""HLS Proxy FFmpeg — Ponto de entrada da aplicação.

Wrapper mínimo que expõe o app FastAPI e fornece o bloco
``if __name__ == "__main__"`` para execução direta.
"""

import shutil

import uvicorn

from app.logging_config import logger
from app.routes import app  # noqa: F401 — re-export para compatibilidade


def _check_ffmpeg() -> bool:
    """Verifica se FFmpeg está disponível no PATH."""
    if shutil.which("ffmpeg") is None:
        logger.critical("FFmpeg não encontrado! Instale: sudo apt install ffmpeg")
        return False
    return True


if __name__ == "__main__":
    if not _check_ffmpeg():
        exit(1)

    logger.info("🚀 HLS Proxy - FFmpeg Workers")

    from app.config import CACHE_DIR, VIEWER_TIMEOUT

    logger.info(f"   Cache: {CACHE_DIR}")
    logger.info(f"   Timeout: {VIEWER_TIMEOUT}s")

    try:
        uvicorn.run(app, host="0.0.0.0", port=8000)
    except KeyboardInterrupt:
        logger.info("Recebido sinal de interrupção, encerrando...")
    except Exception as exc:
        logger.critical(f"Erro fatal ao iniciar servidor: {exc}")
        raise
