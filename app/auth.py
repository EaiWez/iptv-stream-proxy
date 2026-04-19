"""Autenticação do dashboard — senha única com cookie seguro."""

import hashlib
import hmac
import secrets
import time
from typing import Optional

from fastapi import Request
from fastapi.responses import RedirectResponse

from .config import DASHBOARD_PASSWORD
from .logging_config import logger

_COOKIE_NAME = "dash_auth"
_COOKIE_TTL = 86400  # 24h
_MAX_TOKENS = 1000  # Limite para evitar memory leak
_MAX_FAILED_ATTEMPTS = 5  # Tentativas antes de bloquear
_BLOCK_DURATION = 60  # Segundos de bloqueio após excesso

# Tokens válidos em memória: {token_hash: expiry_time}
_valid_tokens: dict[str, float] = {}

# Rate limiting: {ip: (count, first_attempt_time)}
_failed_attempts: dict[str, tuple[int, float]] = {}


def _hash_token(token: str) -> str:
    """Hash do token para armazenamento."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _clean_expired_tokens() -> None:
    """Remove tokens expirados para evitar memory leak."""
    now = time.time()
    expired = [h for h, exp in _valid_tokens.items() if now > exp]
    for h in expired:
        _valid_tokens.pop(h, None)


def _enforce_token_limit() -> None:
    """Remove tokens mais antigos se exceder limite."""
    if len(_valid_tokens) <= _MAX_TOKENS:
        return
    # Remove os mais antigos (menor expiry)
    sorted_tokens = sorted(_valid_tokens.items(), key=lambda x: x[1])
    to_remove = len(_valid_tokens) - _MAX_TOKENS
    for h, _ in sorted_tokens[:to_remove]:
        _valid_tokens.pop(h, None)


def _clean_expired_failed_attempts() -> None:
    """Remove registros de tentativas falhas expirados."""
    now = time.time()
    expired = [
        ip for ip, (count, first_time) in _failed_attempts.items()
        if now - first_time > _BLOCK_DURATION
    ]
    for ip in expired:
        _failed_attempts.pop(ip, None)


def _check_rate_limit(ip: str) -> bool:
    """Verifica se o IP pode tentar login.

    Returns:
        True se permitido, False se bloqueado.
    """
    _clean_expired_failed_attempts()
    count, first_time = _failed_attempts.get(ip, (0, 0))
    if count >= _MAX_FAILED_ATTEMPTS:
        if time.time() - first_time < _BLOCK_DURATION:
            return False  # Bloqueado
        # Período expirou — reseta
        _failed_attempts.pop(ip, None)
    return True


def _record_failed_attempt(ip: str) -> None:
    """Registra tentativa falha de login."""
    now = time.time()
    if ip in _failed_attempts:
        count, first_time = _failed_attempts[ip]
        _failed_attempts[ip] = (count + 1, first_time)
    else:
        _failed_attempts[ip] = (1, now)


def _reset_failed_attempts(ip: str) -> None:
    """Reseta tentativas falhas após login bem-sucedido."""
    _failed_attempts.pop(ip, None)


def _create_token() -> str:
    """Gera token aleatório e registra com expiry."""
    token = secrets.token_hex(32)
    token_hash = _hash_token(token)
    _valid_tokens[token_hash] = time.time() + _COOKIE_TTL
    _clean_expired_tokens()
    _enforce_token_limit()
    return token


def _validate_token(token: str) -> bool:
    """Verifica se o token é válido e não expirado."""
    token_hash = _hash_token(token)
    expiry = _valid_tokens.get(token_hash)
    if expiry is None:
        return False
    if time.time() > expiry:
        _valid_tokens.pop(token_hash, None)
        return False
    # Renova o token (estende expiração)
    _valid_tokens[token_hash] = time.time() + _COOKIE_TTL
    return True


def _remove_token(token: str) -> None:
    """Invalida um token."""
    token_hash = _hash_token(token)
    _valid_tokens.pop(token_hash, None)


def check_password(password: str) -> bool:
    """Verifica a senha fornecida."""
    if not DASHBOARD_PASSWORD:
        return True  # Modo dev — sem senha
    return hmac.compare_digest(password, DASHBOARD_PASSWORD)


def is_auth_required() -> bool:
    """Retorna True se autenticação é necessária."""
    return DASHBOARD_PASSWORD is not None


def create_session_cookie() -> tuple[str, float]:
    """Cria um token de sessão.

    Returns:
        Tupla (cookie_value, expiry_timestamp).
    """
    token = _create_token()
    return token, time.time() + _COOKIE_TTL


def verify_session(cookie_value: Optional[str]) -> bool:
    """Verifica o cookie de sessão.

    Args:
        cookie_value: Valor do cookie 'dash_auth' (string ou None).
    """
    if not is_auth_required():
        return True
    if not cookie_value:
        return False
    return _validate_token(cookie_value)


async def require_auth(request: Request) -> bool:
    """Verifica autenticação a partir do request.

    Returns:
        True se autenticado ou se auth não é necessária.
    """
    cookie_value = request.cookies.get(_COOKIE_NAME)
    return verify_session(cookie_value)


def check_rate_limit_and_login(password: str, client_ip: str) -> tuple[bool, bool]:
    """Verifica rate limit e depois a senha.

    Args:
        password: Senha fornecida.
        client_ip: IP do cliente para rate limiting.

    Returns:
        Tupla (sucesso, bloqueado).
        - sucesso=True: login ok
        - bloqueado=True: IP bloqueado por tentativas excessivas
        - (False, False): senha errada, pode tentar de novo
    """
    if not _check_rate_limit(client_ip):
        return False, True

    if check_password(password):
        _reset_failed_attempts(client_ip)
        return True, False

    _record_failed_attempt(client_ip)
    return False, False
