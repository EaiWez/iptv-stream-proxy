"""Gerenciamento de processos FFmpeg — construção de comandos, logs e ciclo de vida."""

import random
import re
import subprocess
import threading
from pathlib import Path
from typing import Optional

from .logging_config import logger

# ─── User-Agents de apps reais de TV (LG WebOS) ─────────────────────────────
# Rotacionados aleatoriamente para evitar fingerprint de proxy
_TV_USER_AGENTS: list[str] = [
    "Mozilla/5.0 (SMART-TV; Linux; WebOS) IPTVSmartersPro",
    "Mozilla/5.0 (SMART-TV; Linux; WebOS) IPTV Smarters Pro",
    "Mozilla/5.0 (SMART-TV; Linux; WebOS) XCIPTV",
    "Mozilla/5.0 (SMART-TV; Linux; WebOS) XCIPTV Player",
]

# ─── Padrões de erro FFmpeg ──────────────────────────────────────────────────

_ERROR_PATTERNS: list[tuple[str, str]] = [
    (r"error.*404|404.*not found|http.*404", "HTTP 404 - Stream não encontrado"),
    (r"error.*403|403.*forbidden|forbidden", "HTTP 403 - Acesso negado (possível token expirado)"),
    (r"error.*401|401.*unauthorized", "HTTP 401 - Não autorizado (token expirado)"),
    (r"error.*502|502.*bad gateway", "HTTP 502 - Gateway error"),
    (r"error.*503|503.*unavailable", "HTTP 503 - Serviço indisponível"),
    (r"error.*301|error.*302|error.*307|error.*308", "HTTP redirect — reconectando com nova URL"),
    (r"timeout|timed out|connection.*timed", "Timeout na conexão"),
    (r"connection refused|connection reset|broken pipe", "Erro de conexão"),
    (r"invalid data|corrupt|malformed", "Dados inválidos/corrompidos"),
    (r"codec.*not found|unknown.*codec|unsupported codec", "Codec não suportado"),
    (r"network.*unreachable|no route to host", "Rede inacessível"),
    (r"dns.*error|name.*resolution|resolve.*failed", "Erro de DNS"),
    (r"error opening|failed to open|cannot open", "Falha ao abrir stream"),
]

# ─── Detectores de hardware ─────────────────────────────────────────────────

# Ordem de preferência: NVIDIA > VAAPI (Intel/AMD) > QSV (Intel) > CPU
_HW_ENCODER_PRIORITY: list[str] = ["h264_nvenc", "h264_vaapi", "h264_qsv"]

# Dispositivo VAAPI padrão no Linux
_VAAPI_DEVICE = "/dev/dri/renderD128"


def _check_encoder_available(encoder: str) -> bool:
    """Verifica se um encoder está compilado no FFmpeg."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=5,
        )
        return encoder in result.stdout
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return False


def _check_device_exists(device_path: str) -> bool:
    """Verifica se um dispositivo de hardware existe no filesystem."""
    return Path(device_path).exists()


def _check_hw_device_init(hw_method: str) -> bool:
    """Testa se um método de hardware realmente inicializa.

    Usa `-init_hw_device` para verificar se o driver/hardware está
    funcional — não apenas compilado no FFmpeg.

    Args:
        hw_method: "qsv", "vaapi", "cuda".
    """
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-init_hw_device", hw_method],
            capture_output=True, text=True, timeout=5,
        )
        return result.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return False


def _check_qsv_with_device() -> bool:
    """Testa se QSV funciona com /dev/dri/renderD128."""
    cmd = [
        "ffmpeg", "-hide_banner",
        "-init_hw_device", "qsv=hw:/dev/dri/renderD128",
        "-f", "lavfi", "-i", "nullsrc=s=256x256",
        "-c:v", "h264_qsv",
        "-frames:v", "1", "-f", "null", "-",
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=5,
        )
        return result.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return False


def _check_vaapi_with_device() -> bool:
    """Testa se VAAPI funciona com /dev/dri/renderD128."""
    cmd = [
        "ffmpeg", "-hide_banner",
        "-init_hw_device", "vaapi=hw:/dev/dri/renderD128",
        "-f", "lavfi", "-i", "nullsrc=s=256x256",
        "-vf", "hwupload",
        "-c:v", "h264_vaapi",
        "-frames:v", "1", "-f", "null", "-",
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=5,
        )
        return result.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return False


def _check_nvenc_available() -> bool:
    """Testa se NVENC funciona (sem precisar de device explícito)."""
    cmd = [
        "ffmpeg", "-hide_banner",
        "-f", "lavfi", "-i", "nullsrc=s=256x256",
        "-c:v", "h264_nvenc",
        "-frames:v", "1", "-f", "null", "-",
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=5,
        )
        return result.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return False


def detect_hw_accel() -> Optional[str]:
    """Detecta o melhor encoder de hardware disponível.

    Testa cada encoder com um frame dummy para verificar se funciona
    de verdade (não apenas se está compilado).

    Ordem: h264_nvenc (NVIDIA) > h264_vaapi (Intel/AMD) > h264_qsv (Intel).

    Returns:
        Nome do encoder ou None para fallback CPU (libx264).
    """
    # 1. NVIDIA NVENC
    if _check_encoder_available("h264_nvenc"):
        if _check_nvenc_available():
            return "h264_nvenc"
        logger.debug("[HW] h264_nvenc compilado, mas teste de encoding falhou")

    # 2. Intel VAAPI (testa antes — mais genérico, funciona em Intel e AMD)
    if _check_encoder_available("h264_vaapi"):
        if _check_device_exists(_VAAPI_DEVICE) and _check_vaapi_with_device():
            return "h264_vaapi"
        logger.debug("[HW] h264_vaapi compilado, mas teste de encoding falhou")

    # 3. Intel QSV (precisa de libmfx funcionando)
    if _check_encoder_available("h264_qsv"):
        if _check_device_exists(_VAAPI_DEVICE) and _check_qsv_with_device():
            return "h264_qsv"
        logger.debug("[HW] h264_qsv compilado, mas teste de encoding falhou")

    return None


# ─── Construção de headers ───────────────────────────────────────────────────

def build_ffmpeg_headers(
    referer: Optional[str] = None,
    origin: Optional[str] = None,
) -> str:
    """Constrói string de headers HTTP para o FFmpeg."""
    headers: list[str] = []

    user_agent = random.choice(_TV_USER_AGENTS)
    headers.append(f"User-Agent: {user_agent}")

    if referer:
        headers.append(f"Referer: {referer}")

    if origin:
        headers.append(f"Origin: {origin}")

    headers.append("Accept: */*")
    headers.append("Accept-Language: pt-BR,pt;q=0.9")
    headers.append("Accept-Encoding: identity")
    headers.append("Connection: keep-alive")

    headers_str = "\r\n".join(headers) + "\r\n"
    logger.debug(f"[FFmpeg Headers] User-Agent={user_agent}")
    return headers_str


# ─── Construção do comando FFmpeg ────────────────────────────────────────────

def _build_hw_encoder_args(
    hw_encoder: str,
) -> tuple[list[str], list[str]]:
    """Constrói argumentos para encoder de hardware.

    Retorna (input_args, output_args) porque VAAPI exige flags de input
    ANTES do `-i`, enquanto NVENC/QSV são apenas output options.

    Args:
        hw_encoder: "h264_nvenc", "h264_vaapi" ou "h264_qsv".

    Returns:
        Tupla (input_args, output_args).
    """
    if hw_encoder == "h264_nvenc":
        return [], [
            "-c:v", "h264_nvenc",
            "-preset", "p4",
            "-tune", "ll",
            "-cq", "20",
            "-g", "48",
            "-keyint_min", "48",
        ]

    if hw_encoder == "h264_vaapi":
        # VAAPI com decode + encode full HW — frames já estão na GPU
        # via -hwaccel_output_format vaapi, sem necessidade de hwupload
        return [
            "-hwaccel", "vaapi",
            "-hwaccel_device", _VAAPI_DEVICE,
            "-hwaccel_output_format", "vaapi",
        ], [
            "-c:v", "h264_vaapi",
            "-qp", "24",
            "-g", "48",
            "-keyint_min", "48",
        ]

    if hw_encoder == "h264_qsv":
        return [], [
            "-c:v", "h264_qsv",
            "-preset", "veryfast",
            "-look_ahead", "0",
            "-g", "48",
            "-keyint_min", "48",
        ]

    logger.warning(f"[FFmpeg] Encoder de hardware desconhecido: {hw_encoder}")
    return [], []


def build_ffmpeg_command(
    original_url: str,
    cache_path: Path,
    headers_str: str,
    hw_encoder: Optional[str] = None,
) -> list[str]:
    """Constrói o comando FFmpeg completo para proxy/cache de stream HLS.

    Args:
        original_url: URL original do stream.
        cache_path: Diretório onde os segmentos e playlist serão salvos.
        headers_str: String de headers HTTP.
        hw_encoder: Encoder de hardware ou None para CPU (libx264).

    Returns:
        Lista de argumentos para subprocess.Popen.
    """
    input_hw_args, output_hw_args = (
        _build_hw_encoder_args(hw_encoder) if hw_encoder else ([], [])
    )

    # ── Input flags ──
    cmd: list[str] = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "warning",

        "-fflags", "+discardcorrupt+genpts+igndts",
        "-err_detect", "ignore_err",

        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_on_network_error", "1",
        "-reconnect_on_http_error", "4xx,5xx",
        "-reconnect_delay_max", "5",

        "-rw_timeout", "15000000",
        "-timeout", "15000000",

        "-probesize", "5000000",
        "-analyzeduration", "1000000",

        "-avoid_negative_ts", "disabled",

        "-headers", headers_str,

        # VAAPI input args (-hwaccel vaapi etc.) — ANTES do -i
        *input_hw_args,

        "-i", original_url,
    ]

    # ── Output flags ──
    cmd.extend([
        "-max_muxing_queue_size", "2048",
        "-sn",
        "-dn",
        "-fps_mode", "passthrough",
    ])

    # ── Codec de vídeo ──
    if output_hw_args:
        cmd.extend(output_hw_args)
    else:
        cmd.extend([
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-g", "48",
            "-keyint_min", "48",
        ])

    # ── Codec de áudio ──
    cmd.extend([
        "-c:a", "aac",
        "-b:a", "128k",
    ])

    # ── Formato HLS ──
    cmd.extend([
        "-f", "hls",
        "-hls_time", "4",
        "-hls_list_size", "120",
        "-hls_delete_threshold", "30",
        "-hls_flags", "delete_segments+append_list+omit_endlist+independent_segments+program_date_time+discont_start",
        "-hls_segment_type", "mpegts",
        "-hls_allow_cache", "1",

        str(cache_path / "playlist.m3u8"),
    ])

    return cmd


# ─── Leitura de logs do FFmpeg ───────────────────────────────────────────────

def _detect_error_description(line_lower: str) -> Optional[str]:
    """Detecta descrição de erro a partir de uma linha de log."""
    for pattern, description in _ERROR_PATTERNS:
        if re.search(pattern, line_lower):
            return description
    return None


def read_ffmpeg_logs(
    process: subprocess.Popen,
    channel_id: str,
) -> None:
    """Lê stderr do FFmpeg e loga erros. Executada em thread dedicada."""
    if not process or not process.stderr:
        return

    try:
        for line in process.stderr:
            line = line.strip()
            if not line:
                continue

            line_lower = line.lower()
            detected_error = _detect_error_description(line_lower)

            if detected_error:
                logger.error(f"[FFmpeg {channel_id}] {detected_error}: {line[:200]}")
            elif "error" in line_lower:
                logger.error(f"[FFmpeg {channel_id}] {line[:200]}")
            elif "warning" in line_lower:
                logger.warning(f"[FFmpeg {channel_id}] {line[:200]}")
            else:
                logger.info(f"[FFmpeg {channel_id}] {line[:200]}")

    except Exception as exc:
        logger.error(f"[FFmpeg {channel_id}] Erro ao ler logs: {exc}")


# ─── Ciclo de vida do processo ───────────────────────────────────────────────

def clean_stale_cache(cache_path: Path) -> None:
    """Limpa manifest e segmentos antigos antes de iniciar novo FFmpeg."""
    try:
        for item in cache_path.iterdir():
            if item.name == "metadata.json":
                continue
            if item.is_file() and item.suffix in (".m3u8", ".ts", ".m4s", ".mp4"):
                item.unlink()
    except OSError as exc:
        logger.warning(f"[FFmpeg] Erro ao limpar cache stale: {exc}")


def start_ffmpeg_process(
    original_url: str,
    cache_path: Path,
    headers_str: str,
    channel_id: str,
    hw_encoder: Optional[str] = None,
) -> tuple[subprocess.Popen, threading.Thread]:
    """Inicia processo FFmpeg para fazer proxy/cache.

    Args:
        original_url: URL original do stream.
        cache_path: Diretório de cache do canal.
        headers_str: Headers HTTP para a requisição.
        channel_id: Identificador do canal para logging.
        hw_encoder: Encoder de hardware opcional.

    Returns:
        Tupla (processo, thread_de_logs).
    """
    cmd = build_ffmpeg_command(original_url, cache_path, headers_str, hw_encoder)

    logger.info(f"[FFmpeg {channel_id}] Iniciando processo")
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        cwd=str(cache_path),
        bufsize=1,
        universal_newlines=True,
    )

    logger.info(f"[FFmpeg {channel_id}] Iniciado PID: {process.pid}")

    log_thread = threading.Thread(
        target=read_ffmpeg_logs,
        args=(process, channel_id),
        daemon=True,
    )
    log_thread.start()

    return process, log_thread


def stop_ffmpeg_process(
    process: Optional[subprocess.Popen],
    channel_id: str,
    log_thread: Optional[threading.Thread] = None,
) -> None:
    """Para um processo FFmpeg de forma graciosa (ou forçada se necessário)."""
    if process is None:
        return

    try:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait()
            except ProcessLookupError:
                pass
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(f"[FFmpeg {channel_id}] Erro ao parar: {exc}")
    finally:
        if process and process.stderr:
            try:
                process.stderr.close()
            except OSError:
                pass

        if log_thread and log_thread.is_alive():
            log_thread.join(timeout=3)
            if log_thread.is_alive():
                logger.warning(
                    f"[FFmpeg {channel_id}] Thread de logs não terminou em 3s"
                )

        logger.info(f"[FFmpeg {channel_id}] Parado")


def is_ffmpeg_running(process: Optional[subprocess.Popen]) -> bool:
    """Verifica se o processo FFmpeg ainda está ativo."""
    return process is not None and process.poll() is None
