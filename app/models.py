"""Modelos de dados — FFmpegWorker e tipos auxiliares."""

import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .config import VIEWER_TIMEOUT
from . import ffmpeg as ffmpeg_module
from .logging_config import logger


@dataclass
class FFmpegWorker:
    """Worker que gerencia um processo FFmpeg para um canal.

    Attributes:
        channel_id: Identificador único do canal (hash de 32 chars).
        original_url: URL original do stream de entrada.
        cache_path: Diretório onde os segmentos HLS são armazenados.
        referer: Header Referer para simulação de player.
        origin: Header Origin para simulação de player.
        hw_encoder: Encoder de hardware (ex: "h264_nvenc") ou None (CPU).
        active: Indica se o worker está ativo.
        last_viewer_activity: Timestamp da última atividade de viewer.
        failure_count: Contador de falhas consecutivas ao iniciar FFmpeg.
        process: Processo FFmpeg subprocess (gerenciado internamente).
        _log_thread: Thread de leitura de logs do FFmpeg.
    """

    channel_id: str
    original_url: str
    cache_path: Path

    # Headers HTTP para simular player de TV
    referer: Optional[str] = None
    origin: Optional[str] = None

    # Encoder de hardware (None = CPU/libx264)
    hw_encoder: Optional[str] = None

    active: bool = True
    last_viewer_activity: float = field(default_factory=time.time)
    failure_count: int = 0

    # Campos privados — processo e thread de logs
    process: Optional[subprocess.Popen] = field(default=None, repr=False)
    _log_thread: Optional[threading.Thread] = field(default=None, repr=False)

    # ─── Ciclo de vida ───────────────────────────────────────────────────

    def touch(self) -> None:
        """Registra atividade de viewer (reset do timeout)."""
        self.last_viewer_activity = time.time()

    def has_viewers(self) -> bool:
        """Verifica se há viewers ativos (dentro do timeout)."""
        return (time.time() - self.last_viewer_activity) < VIEWER_TIMEOUT

    def start_ffmpeg(self) -> None:
        """Inicia processo FFmpeg para fazer proxy/cache do stream."""
        # Se já está rodando, não reinicia
        if self.process and self.process.poll() is None:
            return

        # Constrói headers HTTP para simular player de TV
        headers_str = ffmpeg_module.build_ffmpeg_headers(
            referer=self.referer,
            origin=self.origin,
        )

        # Inicia o processo FFmpeg (com encoder de hardware se disponível)
        self.process, self._log_thread = ffmpeg_module.start_ffmpeg_process(
            original_url=self.original_url,
            cache_path=self.cache_path,
            headers_str=headers_str,
            channel_id=self.channel_id,
            hw_encoder=self.hw_encoder,
        )

    def stop_ffmpeg(self) -> None:
        """Para o processo FFmpeg de forma graciosa."""
        ffmpeg_module.stop_ffmpeg_process(
            self.process, self.channel_id, self._log_thread
        )
        self.process = None
        self._log_thread = None

    def update_url(self, new_url: str) -> None:
        """Atualiza a URL original do stream (ex: token renovado).

        Args:
            new_url: Nova URL com token fresco.
        """
        self.original_url = new_url
        logger.info(f"[Worker {self.channel_id}] URL atualizada: {new_url[:80]}...")

    def is_ffmpeg_running(self) -> bool:
        """Verifica se o processo FFmpeg ainda está ativo."""
        return ffmpeg_module.is_ffmpeg_running(self.process)
