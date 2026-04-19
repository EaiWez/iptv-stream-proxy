"""Histórico de canais assistidos — rastreamento por requests de segmentos.

Mede tempo real de visualização baseado em atividade do player (requests de
segmentos), não tempo de vida do worker.
"""

import time
from dataclasses import dataclass, field
from typing import Optional

# Duração média de um segmento HLS (definida em -hls_time no ffmpeg.py)
_SEGMENT_DURATION = 4.0

# Máximo de entradas no histórico completo (remove mais antigas se exceder)
_MAX_HISTORY = 200


@dataclass
class WatchSession:
    """Sessão de visualização ativa."""

    channel_id: str
    channel_name: str
    channel_url: str
    group: str
    first_request: float
    last_request: float
    segment_count: int = 0


@dataclass
class CompletedSession:
    """Sessão de visualização encerrada."""

    channel_id: str
    channel_name: str
    channel_url: str
    group: str
    first_request: float
    last_request: float
    segment_count: int
    watched_seconds: float
    ended_at: float


class WatchHistory:
    """Rastreia histórico de canais assistidos.

    Thread-safe (chamado de múltiplas threads/requests).
    """

    def __init__(self) -> None:
        self._active: dict[str, WatchSession] = {}
        self._completed: list[CompletedSession] = []

    # ── Sessão ativa ──

    def start_session(
        self,
        channel_id: str,
        channel_name: str,
        channel_url: str,
        group: str = "",
    ) -> None:
        """Inicia sessão de visualização (chamado no /stream/)."""
        if channel_id not in self._active:
            now = time.time()
            self._active[channel_id] = WatchSession(
                channel_id=channel_id,
                channel_name=channel_name,
                channel_url=channel_url,
                group=group,
                first_request=now,
                last_request=now,
                segment_count=0,
            )

    def record_segment(self, channel_id: str) -> None:
        """Registra request de segmento (chamado no /segment/)."""
        session = self._active.get(channel_id)
        if session is None:
            # Sessão pode ter sido encerrada antes do segmento chegar
            # Recria com base no timestamp atual
            now = time.time()
            self._active[channel_id] = WatchSession(
                channel_id=channel_id,
                channel_name=channel_id[:12],  # Nome temporário
                channel_url="",
                group="",
                first_request=now,
                last_request=now,
                segment_count=1,
            )
            return

        session.last_request = time.time()
        session.segment_count += 1

    def update_session_info(
        self,
        channel_id: str,
        channel_name: str,
        channel_url: str,
        group: str = "",
    ) -> None:
        """Atualiza info da sessão (chamado quando metadados ficam disponíveis).

        Sempre atualiza se receber metadados válidos da playlist.
        """
        session = self._active.get(channel_id)
        if session is not None:
            # Sempre atualiza se tiver um nome válido
            if channel_name and channel_name.strip():
                session.channel_name = channel_name
            # Atualiza URL se não estiver definido
            if not session.channel_url:
                session.channel_url = channel_url
            # Sempre atualiza o grupo se fornecido
            if group and group.strip():
                session.group = group

    def update_session_by_url(
        self, channel_url: str, channel_name: str, group: str = ""
    ) -> None:
        """Atualiza sessão por URL (chamado pelo callback de playlist).

        Sempre atualiza o nome e grupo quando recebidos da playlist,
        pois a playlist é a fonte confiável de metadados.
        """
        for session in self._active.values():
            if session.channel_url == channel_url:
                # Sempre atualiza se tiver um nome válido da playlist
                if channel_name and channel_name.strip():
                    session.channel_name = channel_name
                # Sempre atualiza o grupo se fornecido
                if group and group.strip():
                    session.group = group

    def end_session(self, channel_id: str) -> Optional[CompletedSession]:
        """Encerra sessão e move para histórico completo.

        Called quando worker é encerrado (sem viewers).
        """
        session = self._active.pop(channel_id, None)
        if session is None:
            return None

        watched = self._calculate_watched_time(session)
        completed = CompletedSession(
            channel_id=session.channel_id,
            channel_name=session.channel_name,
            channel_url=session.channel_url,
            group=session.group,
            first_request=session.first_request,
            last_request=session.last_request,
            segment_count=session.segment_count,
            watched_seconds=watched,
            ended_at=time.time(),
        )

        self._completed.append(completed)
        self._trim_history()
        return completed

    # ── Consultas ──

    def get_active(self) -> list[dict]:
        """Retorna sessões ativas com tempo calculado."""
        now = time.time()
        result = []
        for s in self._active.values():
            watched = self._calculate_watched_time(s)
            result.append(
                {
                    "channel_id": s.channel_id,
                    "channel_name": s.channel_name,
                    "channel_url": s.channel_url,
                    "group": s.group or "—",
                    "watched_seconds": round(watched, 0),
                    "segment_count": s.segment_count,
                    "first_request": s.first_request,
                    "last_request": s.last_request,
                    "is_active": True,
                }
            )
        # Ordena por último request (mais recente primeiro)
        result.sort(key=lambda x: x["last_request"], reverse=True)
        return result

    def get_completed(self) -> list[dict]:
        """Retorna histórico completo."""
        result = []
        for s in self._completed:
            result.append(
                {
                    "channel_id": s.channel_id,
                    "channel_name": s.channel_name,
                    "channel_url": s.channel_url,
                    "group": s.group or "—",
                    "watched_seconds": round(s.watched_seconds, 0),
                    "segment_count": s.segment_count,
                    "first_request": s.first_request,
                    "last_request": s.last_request,
                    "ended_at": s.ended_at,
                    "is_active": False,
                }
            )
        # Ordena por ended_at (mais recente primeiro)
        result.sort(key=lambda x: x["ended_at"], reverse=True)
        return result

    def get_all(self) -> dict:
        """Retorna ativo + completo."""
        return {
            "active": self.get_active(),
            "completed": self.get_completed(),
        }

    # ── Internos ──

    @staticmethod
    def _calculate_watched_time(session: WatchSession) -> float:
        """Calcula tempo assistido: (último - primeiro) + duração do último segmento."""
        if session.segment_count == 0:
            # Nenhum segmento registrado — usa tempo decorrido
            return max(0, time.time() - session.first_request)
        return (session.last_request - session.first_request) + _SEGMENT_DURATION

    def _trim_history(self) -> None:
        """Remove entradas mais antigas se exceder limite."""
        if len(self._completed) > _MAX_HISTORY:
            # Mantém apenas os mais recentes
            self._completed = self._completed[-_MAX_HISTORY:]


# Singleton
watch_history = WatchHistory()
