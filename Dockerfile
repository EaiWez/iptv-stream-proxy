# HLS Proxy - FFmpeg como proxy/cache de segmentos
FROM python:3.11-slim

# Instala FFmpeg, curl e driver VAAPI Intel (necessário para h264_vaapi)
# Nota: libva-utils (vainfo) e pciutils (lspci) NÃO são necessários em runtime
# — a detecção de hardware é feita via Python (ffmpeg -encoders + /dev/dri check)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    intel-media-va-driver \
    && rm -rf /var/lib/apt/lists/*

# Cria diretório da aplicação
WORKDIR /app

# Copia requirements primeiro (para cache de layers)
COPY requirements.txt .

# Instala dependências Python
RUN pip install --no-cache-dir -r requirements.txt

# Copia o código da aplicação
COPY main.py .
COPY app/ ./app/

# Cria diretórios necessários
RUN mkdir -p /dev/shm/hls_proxyv2 && mkdir -p /app/data

# Expõe a porta 8000
EXPOSE 8000

# Variáveis de ambiente padrão
ENV PYTHONUNBUFFERED=1
ENV VIEWER_TIMEOUT=30.0
ENV HW_ACCEL=auto

# Health check no próprio Dockerfile
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Comando para iniciar a aplicação com 1 worker
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
