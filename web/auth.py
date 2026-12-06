# web/auth.py — Clé de session, limitation des tentatives de connexion et protection CSRF
"""
Les comptes sont dans la base SQLite (voir accounts.py). De config.yaml, seule la section
« cookie » est encore lue :

    cookie:
      key: …            # clé de signature des sessions (secrète)
      expiry_days: 30   # durée d'une session
"""
import hmac
import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Optional

import yaml

log = logging.getLogger(__name__)

PLACEHOLDER_KEYS = {"some_signature_key_change_this_in_production", "", None}
MAX_FAILURES = 5                 # Échecs de connexion tolérés par adresse…
FAILURE_WINDOW_S = 15 * 60       # …sur cette durée


@dataclass
class SessionConfig:
    cookie_key: Optional[str] = None
    expiry_days: float = 30


def load_session_config(path: Optional[str]) -> SessionConfig:
    """Lit la section cookie de config.yaml (fichier absent : valeurs par défaut)"""
    if not path:
        return SessionConfig()
    try:
        with open(path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
    except FileNotFoundError:
        return SessionConfig()
    cookie = config.get("cookie") or {}
    key = cookie.get("key")
    return SessionConfig(cookie_key=None if key in PLACEHOLDER_KEYS else str(key),
                         expiry_days=float(cookie.get("expiry_days") or 30))
class LoginThrottle:
    """Limite les tentatives de connexion par adresse IP (en mémoire)"""

    def __init__(self, max_failures: int = MAX_FAILURES, window_s: float = FAILURE_WINDOW_S):
        self.max_failures, self.window_s = max_failures, window_s
        self._failures = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque:
        q = self._failures[key]
        while q and now - q[0] > self.window_s:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._prune(key, time.monotonic())) >= self.max_failures

    def failure(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._prune(key, now).append(now)

    def success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_valid(expected: Optional[str], given: Optional[str]) -> bool:
    return bool(expected and given) and hmac.compare_digest(expected, given)
