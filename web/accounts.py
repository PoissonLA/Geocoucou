# web/accounts.py — Comptes, partages de dossiers et liens secrets
"""
Base SQLite des comptes (ce n'est PAS un cache : à sauvegarder avec les traces).
Emplacement : variable GEOCOUCOU_ACCOUNTS_DB, sinon ~/.local/share/geocoucou/accounts.sqlite.

Règles :
  - nom d'utilisateur : lettres sans accent et chiffres, 3 à 32 caractères, unique sans tenir
    compte de la casse ; chaque compte a un dossier personnel (par défaut « Privé/<nom> ») ;
  - mots de passe hachés avec bcrypt ; un mot de passe généré par l'administratrice doit être
    changé à la première connexion ; changer de mot de passe déconnecte les autres sessions ;
  - partage de dossier : la ou le propriétaire d'un dossier (dans son dossier personnel) le
    partage avec un autre compte, en lecture ou en écriture ;
  - lien secret : donne accès en lecture, sans compte, à une trace ou à un dossier ; révocable.

Ligne de commande (dépannage, reprise de l'ancien config.yaml) :
  python -m web.accounts list
  python -m web.accounts create NOM [--admin] [--folder "Privé/NOM"] [--name "Nom affiché"]
  python -m web.accounts reset-password NOM
  python -m web.accounts import-config config.yaml --admin LAP          # dossier : Privé/LAP
"""
import argparse
import os
import re
import secrets
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

import bcrypt

USERNAME_RE = re.compile(r"^[A-Za-z0-9]{3,32}$")
BCRYPT_ROUNDS = 12               # Coût du hachage (abaissé dans les tests)
MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 72          # Limite de bcrypt (en octets)
_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # sans 0/O, 1/l/I

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id                   INTEGER PRIMARY KEY,
    username             TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name                 TEXT NOT NULL,
    password_hash        TEXT NOT NULL,
    password_version     INTEGER NOT NULL DEFAULT 1,   -- change à chaque nouveau mot de passe
    must_change_password INTEGER NOT NULL DEFAULT 1,
    is_admin             INTEGER NOT NULL DEFAULT 0,
    disabled             INTEGER NOT NULL DEFAULT 0,
    folder               TEXT NOT NULL,                -- dossier personnel, relatif à la racine
    created_at           TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shares (
    id         INTEGER PRIMARY KEY,
    folder     TEXT NOT NULL,                          -- dossier partagé (et ses sous-dossiers)
    owner_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    grantee_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    can_write  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (folder, grantee_id)
);
CREATE TABLE IF NOT EXISTS links (
    token      TEXT PRIMARY KEY,
    kind       TEXT NOT NULL CHECK (kind IN ('file', 'folder')),
    target     TEXT NOT NULL,                          -- chemin relatif du fichier ou du dossier
    owner_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS publications (
    path       TEXT PRIMARY KEY,                       -- fichier publié (relatif à la racine)
    owner_id   INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);
"""


class AccountError(Exception):
    """Opération refusée (message destiné à l'utilisatrice ou l'utilisateur)"""


@dataclass
class Account:
    id: int
    username: str
    name: str
    is_admin: bool
    disabled: bool
    must_change_password: bool
    password_version: int
    folder: str
    created_at: str


@dataclass
class Share:
    id: int
    folder: str
    owner: str
    grantee: str
    can_write: bool
    created_at: str


@dataclass
class Link:
    token: str
    kind: str
    target: str
    owner: str
    created_at: str


def default_accounts_path() -> str:
    env = os.environ.get("GEOCOUCOU_ACCOUNTS_DB")
    if env:
        return env
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(data_home, "geocoucou", "accounts.sqlite")


def generate_password() -> str:
    """Mot de passe facile à dicter : 3 groupes de 4 caractères sans ambiguïté (~70 bits)"""
    return "-".join("".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(4)) for _ in range(3))


def validate_username(username: str) -> str:
    username = (username or "").strip()
    if not USERNAME_RE.match(username):
        raise AccountError("Nom d'utilisateur invalide : 3 à 32 lettres (sans accent) ou chiffres, "
                           "sans espace ni caractère spécial")
    return username


def validate_password(password: str) -> str:
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise AccountError(f"Mot de passe trop court ({MIN_PASSWORD_LENGTH} caractères minimum)")
    if len(password.encode("utf-8")) > MAX_PASSWORD_LENGTH:
        raise AccountError(f"Mot de passe trop long ({MAX_PASSWORD_LENGTH} octets maximum)")
    return password


def _hash(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("ascii")


_DUMMY_HASH = _hash("geocoucou-factice")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def under(path: str, folder: str) -> bool:
    """Vrai si path est le dossier folder ou se trouve dessous ('' = toute la racine)"""
    return folder == "" or path == folder or path.startswith(folder + "/")


class AccountStore:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or default_accounts_path()
        if self.db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None,
                                    check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                self.conn.execute(statement)
        if self.db_path != ":memory:":
            try:
                os.chmod(self.db_path, 0o600)  # Hachages des mots de passe : lisible par le seul service
            except OSError:
                pass

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "AccountStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- Comptes -----------------------------------------------------------------------------

    @staticmethod
    def _account(row) -> Optional[Account]:
        if row is None:
            return None
        return Account(id=row["id"], username=row["username"], name=row["name"],
                       is_admin=bool(row["is_admin"]), disabled=bool(row["disabled"]),
                       must_change_password=bool(row["must_change_password"]),
                       password_version=row["password_version"], folder=row["folder"],
                       created_at=row["created_at"])

    def get(self, username: str) -> Optional[Account]:
        return self._account(self.conn.execute(
            "SELECT * FROM users WHERE username = ?", ((username or "").strip(),)).fetchone())

    def get_by_id(self, user_id: int) -> Optional[Account]:
        return self._account(self.conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())

    def list(self) -> List[Account]:
        return [self._account(r) for r in self.conn.execute("SELECT * FROM users ORDER BY username COLLATE NOCASE")]

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def folder_taken(self, folder: str) -> bool:
        return self.conn.execute("SELECT 1 FROM users WHERE folder = ? COLLATE NOCASE",
                                 (folder,)).fetchone() is not None

    def create(self, username: str, folder: str, name: Optional[str] = None, is_admin: bool = False,
               password: Optional[str] = None, password_hash: Optional[str] = None,
               must_change: bool = True) -> str:
        """Crée un compte ; renvoie le mot de passe (généré si non fourni, '' si password_hash)"""
        username = validate_username(username)
        if self.get(username):
            raise AccountError(f"Le nom d'utilisateur « {username} » est déjà pris")
        if self.folder_taken(folder):
            raise AccountError(f"Le dossier « {folder} » appartient déjà à un compte")
        if password_hash is None:
            password = validate_password(password) if password else generate_password()
            password_hash = _hash(password)
        self.conn.execute(
            "INSERT INTO users (username, name, password_hash, must_change_password, is_admin, folder, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (username, (name or username).strip()[:100] or username, password_hash, int(must_change),
             int(is_admin), folder, _now()))
        return password or ""

    def verify(self, username: str, password: str) -> Optional[Account]:
        """Compte correspondant au couple nom/mot de passe (et actif), sinon None"""
        row = self.conn.execute("SELECT * FROM users WHERE username = ?", ((username or "").strip(),)).fetchone()
        stored = row["password_hash"].encode("ascii") if row else _DUMMY_HASH.encode("ascii")
        try:
            valid = bcrypt.checkpw((password or "").encode("utf-8")[:MAX_PASSWORD_LENGTH], stored)
        except ValueError:
            valid = False
        if not (row and valid) or row["disabled"]:
            return None
        return self._account(row)

    def set_password(self, user_id: int, password: str, must_change: bool = False) -> None:
        validate_password(password)
        self.conn.execute(
            "UPDATE users SET password_hash = ?, must_change_password = ?, "
            "password_version = password_version + 1 WHERE id = ?",
            (_hash(password), int(must_change), user_id))

    def reset_password(self, user_id: int) -> str:
        """Nouveau mot de passe généré, à changer à la prochaine connexion"""
        password = generate_password()
        self.set_password(user_id, password, must_change=True)
        return password

    def set_disabled(self, user_id: int, disabled: bool) -> None:
        # Désactiver déconnecte aussi les sessions ouvertes
        self.conn.execute("UPDATE users SET disabled = ?, password_version = password_version + 1 "
                          "WHERE id = ?", (int(disabled), user_id))

    def delete(self, user_id: int) -> None:
        """Supprime le compte, ses partages et ses liens (son dossier et ses traces restent)"""
        self.conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    def admin_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM users WHERE is_admin = 1 AND disabled = 0").fetchone()[0]

    # -- Partages ----------------------------------------------------------------------------

    def _shares(self, where: str, params) -> List[Share]:
        rows = self.conn.execute(
            "SELECT s.*, o.username AS owner, g.username AS grantee FROM shares s "
            "JOIN users o ON o.id = s.owner_id JOIN users g ON g.id = s.grantee_id "
            f"WHERE {where} ORDER BY s.folder, g.username COLLATE NOCASE", params)
        return [Share(id=r["id"], folder=r["folder"], owner=r["owner"], grantee=r["grantee"],
                      can_write=bool(r["can_write"]), created_at=r["created_at"]) for r in rows]

    def shares_by(self, owner_id: int) -> List[Share]:
        return self._shares("s.owner_id = ?", (owner_id,))

    def shares_for(self, grantee_id: int) -> List[Share]:
        return self._shares("s.grantee_id = ? AND g.disabled = 0 AND o.disabled = 0", (grantee_id,))

    def all_shares(self) -> List[Share]:
        return self._shares("1", ())

    def share(self, folder: str, owner_id: int, grantee_username: str, can_write: bool) -> None:
        grantee = self.get(grantee_username)
        if not grantee:
            raise AccountError(f"Compte inconnu : {grantee_username}")
        if grantee.id == owner_id:
            raise AccountError("Inutile de partager un dossier avec soi-même")
        self.conn.execute(
            "INSERT INTO shares (folder, owner_id, grantee_id, can_write, created_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (folder, grantee_id) DO UPDATE SET can_write = excluded.can_write, "
            "owner_id = excluded.owner_id",
            (folder, owner_id, grantee.id, int(can_write), _now()))

    def get_share(self, share_id: int) -> Optional[Share]:
        found = self._shares("s.id = ?", (share_id,))
        return found[0] if found else None

    def unshare(self, share_id: int) -> None:
        self.conn.execute("DELETE FROM shares WHERE id = ?", (share_id,))

    # -- Liens secrets -----------------------------------------------------------------------

    def _links(self, where: str, params) -> List[Link]:
        rows = self.conn.execute(
            "SELECT l.*, u.username AS owner FROM links l JOIN users u ON u.id = l.owner_id "
            f"WHERE {where} ORDER BY l.created_at DESC", params)
        return [Link(token=r["token"], kind=r["kind"], target=r["target"], owner=r["owner"],
                     created_at=r["created_at"]) for r in rows]

    def create_link(self, kind: str, target: str, owner_id: int) -> str:
        existing = self._links("l.kind = ? AND l.target = ? AND l.owner_id = ?", (kind, target, owner_id))
        if existing:
            return existing[0].token  # Un seul lien par élément et par personne
        token = secrets.token_urlsafe(24)
        self.conn.execute("INSERT INTO links (token, kind, target, owner_id, created_at) VALUES (?, ?, ?, ?, ?)",
                          (token, kind, target, owner_id, _now()))
        return token

    def get_link(self, token: str) -> Optional[Link]:
        """Lien valide (propriétaire actif), sinon None"""
        if not token or len(token) > 100:
            return None
        found = self._links("l.token = ? AND u.disabled = 0", (token,))
        return found[0] if found else None

    def links_by(self, owner_id: int) -> List[Link]:
        return self._links("l.owner_id = ?", (owner_id,))

    def all_links(self) -> List[Link]:
        return self._links("1", ())

    def revoke_link(self, token: str) -> None:
        self.conn.execute("DELETE FROM links WHERE token = ?", (token,))

    # -- Publications ------------------------------------------------------------------------

    def record_publication(self, path: str, owner_id: Optional[int]) -> None:
        self.conn.execute("INSERT INTO publications (path, owner_id, created_at) VALUES (?, ?, ?) "
                          "ON CONFLICT (path) DO UPDATE SET owner_id = excluded.owner_id",
                          (path, owner_id, _now()))

    def publication_owner(self, path: str) -> Optional[int]:
        row = self.conn.execute("SELECT owner_id FROM publications WHERE path = ?", (path,)).fetchone()
        return row["owner_id"] if row else None


# ---------------------------------------------------------------------------------------------
# Ligne de commande
# ---------------------------------------------------------------------------------------------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m web.accounts", description="Gestion des comptes Geocoucou")
    parser.add_argument("--db", help="Base des comptes (défaut : GEOCOUCOU_ACCOUNTS_DB ou ~/.local/share/geocoucou)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="Lister les comptes")
    p = sub.add_parser("create", help="Créer un compte (mot de passe généré et affiché)")
    p.add_argument("username")
    p.add_argument("--name")
    p.add_argument("--folder", help="Dossier personnel (défaut : Privé/<nom>) ; non créé par cette commande")
    p.add_argument("--admin", action="store_true")
    p = sub.add_parser("reset-password", help="Générer un nouveau mot de passe (à changer à la connexion)")
    p.add_argument("username")
    p = sub.add_parser("import-config", help="Reprendre les comptes d'un config.yaml (mêmes mots de passe)")
    p.add_argument("config")
    p.add_argument("--admin", action="append", default=[], help="Compte administrateur (répétable)")
    p.add_argument("--folder", action="append", default=[], metavar="NOM=DOSSIER",
                   help="Dossier personnel d'un compte, ex. marie=Privé/Marie (défaut : Privé/<nom>)")
    args = parser.parse_args(argv)

    with AccountStore(args.db) as store:
        try:
            if args.command == "list":
                for a in store.list():
                    flags = ", ".join(f for f, on in (("admin", a.is_admin), ("désactivé", a.disabled),
                                                      ("mot de passe à changer", a.must_change_password)) if on)
                    print(f"{a.username:<20} {a.folder:<30} {a.name}" + (f"  [{flags}]" if flags else ""))
                print(f"Base : {store.db_path}", file=sys.stderr)
            elif args.command == "create":
                password = store.create(args.username, args.folder or f"Privé/{args.username}",
                                        name=args.name, is_admin=args.admin)
                print(f"Compte {args.username} créé. Mot de passe (à changer à la connexion) : {password}")
            elif args.command == "reset-password":
                account = store.get(args.username)
                if not account:
                    raise AccountError(f"Compte inconnu : {args.username}")
                print(f"Nouveau mot de passe de {account.username} : {store.reset_password(account.id)}")
            elif args.command == "import-config":
                import yaml
                with open(args.config, encoding="utf-8") as f:
                    config = yaml.safe_load(f) or {}
                folders = dict(item.split("=", 1) for item in args.folder)
                admins = {a.lower() for a in args.admin}
                for username, entry in ((config.get("credentials") or {}).get("usernames") or {}).items():
                    username = str(username)
                    if store.get(username):
                        print(f"{username} : existe déjà, ignoré")
                        continue
                    store.create(username, folders.get(username, f"Privé/{username}"),
                                 name=str(entry.get("name") or username),
                                 is_admin=username.lower() in admins,
                                 password_hash=str(entry["password"]), must_change=False)
                    print(f"{username} : importé" + (" (administrateur)" if username.lower() in admins else ""))
        except AccountError as e:
            print(f"Erreur : {e}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
