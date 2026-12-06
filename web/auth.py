# web/auth.py — Comptes, sessions et protection CSRF
"""
Les comptes sont lus dans le même config.yaml que l'application Streamlit :

    credentials:
      usernames:
        admin: {name: Administrateur, password: "$2b$12$…"}   # hachage bcrypt
    cookie:
      key: …            # clé de signature des sessions
      expiry_days: 30

Tout compte connecté a les droits d'écriture (upload, dossiers, étiquettes, publication).
Sans connexion, seul le dossier Public est visible, en lecture.
"""
import hmac
import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Dict, Optional

import bcrypt
import yaml

log = logging.getLogger(__name__)

PLACEHOLDER_KEYS = {"some_signature_key_change_this_in_production", "", None}
MAX_FAILURES = 5                 # Échecs de connexion tolérés par adresse…
FAILURE_WINDOW_S = 15 * 60       # …sur cette durée

# Hachage factice : vérifier un mot de passe pour un compte inconnu prend le même temps
_DUMMY_HASH = bcrypt.hashpw(b"geocoucou", bcrypt.gensalt(rounds=12))


@dataclass
class User:
    username: str
    name: str


@dataclass
class AuthConfig:
    users: Dict[str, dict]
    cookie_key: Optional[str] = None
    expiry_days: float = 30


def load_auth_config(path: Optional[str]) -> AuthConfig:
    """Lit config.yaml ; un fichier absent donne une configuration sans compte"""
    if not path:
        return AuthConfig(users={})
    try:
        with open(path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
    except FileNotFoundError:
        log.warning("Fichier de comptes introuvable : %s (aucune connexion possible)", path)
        return AuthConfig(users={})
    users = {str(k).lower(): v for k, v in
             ((config.get("credentials") or {}).get("usernames") or {}).items()}
    cookie = config.get("cookie") or {}
    key = cookie.get("key")
    return AuthConfig(users=users,
                      cookie_key=None if key in PLACEHOLDER_KEYS else str(key),
                      expiry_days=float(cookie.get("expiry_days") or 30))


def check_password(config: AuthConfig, username: str, password: str) -> Optional[User]:
    entry = config.users.get((username or "").strip().lower())
    stored = (entry or {}).get("password") or ""
    try:
        valid = bcrypt.checkpw((password or "").encode("utf-8"),
                               stored.encode("utf-8") if entry else _DUMMY_HASH)
    except ValueError:  # Hachage mal formé dans config.yaml
        log.error("Mot de passe mal haché pour le compte %r dans config.yaml", username)
        valid = False
    if not (entry and valid):
        return None
    username = (username or "").strip().lower()
    return User(username=username, name=str(entry.get("name") or username))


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
