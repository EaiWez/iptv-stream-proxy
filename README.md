# IPTV/Stream/HLS Proxy com Cache

Proxy de streams IPTV/HLS com cache local, feito para tentar salvar streams ruins ou instáveis em redes LAN.

---

## ⚠️ AVISO IMPORTANTE

> **Este projeto foi desenvolvido em grande parte com assistencia de IA e pode conter bugs e problemas não identificados.**
>
> - **Uso esperado:** Redes LAN locais (NÃO exponha a WAN/Internet)
> - **Sem garantias:** O proxy tenta melhorar streams problemáticos, com drops, cortes, erros de timestamps, fazendo reencode e melhorias com FFmpeg, mas **não faz milagres**
> - **Compatibilidade limitada:** Nem todas as playlists M3U/M3U8 são suportadas

---

## Funcionalidades

- **Cache HLS/IPTV** - armazena segmentos em RAM para melhorar streams instáveis
- **Dashboard Administrativo** - interface web para monitorar e gerenciar o proxy
- **Autenticação** - proteção do dashboard com senha
- **Transcoding parcial** - suporte a aceleração por hardware (VAAPI, NVENC, QSV)
- **Server-Sent Events (SSE)** - updates em tempo real no dashboard
- **Filtragem de conteúdo** - bloqueio por palavras-chave
- **Timeout configurável** - para viewers inativos e pre-buffering

---

## Compatibilidade

Este proxy **não é compatível com todas as playlists M3U/M3U8**.

- A rescrita da playlist para passar pelo proxy precisa que o links dos canais tenham extensões identificaveis (.ts, .mpegts, .m3u8, ...)

---

## Instalação

1. Clone o repositório:

```bash
git clone <link-desse-repositorio>
cd iptv-stream-proxy
```

2. Configure as variáveis de ambiente no `docker-compose.yml` conforme necessário:

```yaml
environment:
  # Timeout em segundos para considerar viewer inativo
  VIEWER_TIMEOUT: "3600.0"

  # Aceleracao por hardware: auto, nvenc, vaapi, qsv, none
  HW_ACCEL: "vaapi"

  # Diretorio de cache em RAM
  CACHE_DIR: "/dev/shm/hls_proxyv2"

  # TTL do cache de playlists em segundos
  PLAYLIST_CACHE_TTL: "600"

  # Senha do dashboard
  DASHBOARD_PASSWORD: "mudasenha"

  # Palavras-chave bloqueadas (separadas por vírgula)
  BLOCKED_KEYWORDS: "adult,porno,xxx,sex"
```

3. Inicie o container:

```bash
docker-compose up -d
```

4. Acesse o dashboard em: `http://localhost:8102`

---

## Endpoints Principais

| Endpoint | Descrição |
|----------|-----------|
| `GET /` | Nada |
| `GET /health` | Health check |
| `GET /dashboard` | Painel administrativo |

---

## Variáveis de Ambiente

| Variável | Padrão | Descrição |
|----------|--------|-----------|
| `PROXY_BASE_URL` | - | URL base do proxy (opcional - se nao definido, usa o host do request) |
| `VIEWER_TIMEOUT` | `3600.0` | Timeout do viewer inativo (segundos) |
| `HW_ACCEL` | `vaapi` | Aceleração de hardware (nvenc/vaapi/qsv/none) |
| `CACHE_DIR` | `/dev/shm/iptv-stream-proxy` | Diretório de cache |
| `DATA_DIR` | `/app/data` | Diretório de persistência |
| `SINGLE_WORKER_MODE` | `1` | Modo single worker: quando ativado (1), mata outros workers ao iniciar um novo. |
| `PLAYLIST_CACHE_TTL` | `600` | TTL do cache de playlists (segundos) |
| `PRE_BUFFER_MIN_SEGMENTS` | `1` | Numero minimo de segmentos antes de retornar o manifest |
| `PRE_BUFFER_TIMEOUT` | `30.0` | Timeout do pre-buffering |
| `SEGMENT_MAX_AGE_SECONDS` | `800` | TTL de segmentos em RAM em segundos |
| `CACHE_MAX_SIZE_MB` | `600` | Tamanho máximo do cache em RAM |
| `DASHBOARD_PASSWORD` | `mudasenha` | Senha do dashboard (vazio = modo dev) |
| `BLOCKED_KEYWORDS` | `adult,porno,xxx,sex` | Palavras-chave bloqueadas |

---

## Stack Técnica

- **FastAPI** - framework web
- **Uvicorn** - servidor ASGI
- **httpx** - cliente HTTP
- **FFmpeg** - processamento de mídia

---

## Limitações Conhecidas

1. **Não é um milagre** - o proxy tenta melhorar streams ruins, mas há limites
2. **Compatibilidade parcial** - nem todas as playlists M3U/M3U8 funcionam
3. **Sem garantia de estabilidade** - pode conter bugs não descobertos
4. **Performance dependente do hardware** - GPUs Intel/AMD/NVIDIA auxiliam

---

## Suporte

Este projeto é para fins educacionais e uso pessoal em redes LAN. Para problemas e issues, use o repositório GitHub.