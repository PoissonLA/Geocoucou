#!/usr/bin/env python3
# gpx_index.py — Index SQLite des fichiers GPX d'un dossier racine
"""
L'index est un cache entièrement reconstruisible : la source de vérité reste les fichiers
GPX, qui ne sont jamais modifiés ici. La base peut être supprimée à tout moment.

Par défaut, la base est stockée hors de l'arborescence GPX
(~/.local/share/geocoucou/index-<nom>-<empreinte>.sqlite, une base par dossier racine) ;
la variable d'environnement GPX_INDEX_PATH permet de choisir un autre emplacement.

Usage en ligne de commande :
  python gpx_index.py refresh RACINE [--full]
  python gpx_index.py search  RACINE [--tag Alpes] [--min-km 10] [--min-gain 800] [--from 2024-01-01] ...
  python gpx_index.py tags    RACINE
  python gpx_index.py info    RACINE
"""
import argparse
import hashlib
import json
import logging
import os
import sqlite3
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from gpx_core import (
    Bounds,
    GPXLibrary,
    ParsedFile,
    RouteData,
    TrackData,
    WaypointData,
    extract_keywords,
    parse_gpx_file,
)

logger = logging.getLogger(__name__)

# À incrémenter à chaque changement du schéma ou des calculs : l'index est alors reconstruit
SCHEMA_VERSION = 3  # 3 : dénivelé lissé

PUBLIC_FOLDER = "Public"

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE files (
    id               INTEGER PRIMARY KEY,
    path             TEXT NOT NULL UNIQUE,   -- chemin relatif à la racine, séparateur « / »
    folder           TEXT NOT NULL,          -- dossier relatif ('' pour la racine)
    name             TEXT NOT NULL,          -- nom du fichier
    size             INTEGER NOT NULL,
    mtime_ns         INTEGER NOT NULL,
    error            TEXT,                   -- message si le fichier est illisible
    gpx_name         TEXT,
    description      TEXT,
    creator          TEXT,
    is_public        INTEGER NOT NULL DEFAULT 0,
    track_count      INTEGER NOT NULL DEFAULT 0,
    route_count      INTEGER NOT NULL DEFAULT 0,
    waypoint_count   INTEGER NOT NULL DEFAULT 0,
    point_count      INTEGER NOT NULL DEFAULT 0,
    length_m         REAL,
    elevation_gain_m REAL,
    elevation_loss_m REAL,
    min_elevation    REAL,
    max_elevation    REAL,
    start_time       TEXT,                   -- ISO 8601 UTC
    end_time         TEXT,
    duration_s       REAL,
    min_lat REAL, min_lon REAL, max_lat REAL, max_lon REAL,
    search_text      TEXT,                   -- texte normalisé pour la recherche libre
    indexed_at       TEXT NOT NULL
);
CREATE INDEX files_folder ON files(folder);
CREATE INDEX files_start ON files(start_time);

CREATE TABLE tags (
    file_id  INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    tag      TEXT NOT NULL,
    tag_key  TEXT NOT NULL,                  -- étiquette normalisée (casse et accents ignorés)
    PRIMARY KEY (file_id, tag_key)
);
CREATE INDEX tags_key ON tags(tag_key);

CREATE TABLE lines (                         -- traces (segments) et routes
    id               INTEGER PRIMARY KEY,
    file_id          INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    kind             TEXT NOT NULL CHECK (kind IN ('track', 'route')),
    position         INTEGER NOT NULL,
    length_m         REAL,
    elevation_gain_m REAL,
    elevation_loss_m REAL,
    min_elevation    REAL,
    max_elevation    REAL,
    start_time       TEXT,
    end_time         TEXT,
    point_count      INTEGER,
    min_lat REAL, min_lon REAL, max_lat REAL, max_lon REAL,
    geometry         TEXT NOT NULL           -- JSON [[lat, lon], …] simplifié
);
CREATE INDEX lines_file ON lines(file_id);

CREATE TABLE waypoints (
    id          INTEGER PRIMARY KEY,
    file_id     INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    name        TEXT,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    icon        TEXT,
    description TEXT
);
CREATE INDEX waypoints_file ON waypoints(file_id);
"""

_TABLES = ("waypoints", "lines", "tags", "files", "meta")


def fold(text: Optional[str]) -> str:
    """Normalise un texte pour la comparaison : minuscules, sans accents"""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def search_tokens(text: Optional[str]) -> str:
    """Texte normalisé en mots séparés par des espaces, précédé d'un espace
    (« [2026][Lac Chambon] » → « 2026 lac chambon ») : permet de chercher des débuts de mots."""
    return " " + " ".join("".join(c if c.isalnum() else " " for c in fold(text)).split())


def default_index_path(root: str) -> str:
    """Emplacement par défaut de la base pour un dossier racine"""
    env = os.environ.get("GPX_INDEX_PATH")
    if env:
        return env
    root = os.path.abspath(root)
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    digest = hashlib.sha1(root.encode("utf-8")).hexdigest()[:10]
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in os.path.basename(root)) or "racine"
    return os.path.join(data_home, "geocoucou", f"index-{safe_name}-{digest}.sqlite")


# ---------------------------------------------------------------------------------------------
# Résultats
# ---------------------------------------------------------------------------------------------


@dataclass
class RefreshReport:
    """Bilan d'un rafraîchissement"""
    added: int = 0
    updated: int = 0
    removed: int = 0
    unchanged: int = 0
    errors: List[Tuple[str, str]] = field(default_factory=list)  # (chemin relatif, message)
    duration_s: float = 0.0

    def __str__(self) -> str:
        text = (f"{self.added} ajouté(s), {self.updated} mis à jour, {self.removed} supprimé(s), "
                f"{self.unchanged} inchangé(s), {len(self.errors)} illisible(s) — {self.duration_s:.1f} s")
        return text


@dataclass
class FileRecord:
    """Un fichier GPX tel qu'enregistré dans l'index"""
    id: int
    path: str                    # relatif à la racine
    abs_path: str
    folder: str
    name: str
    gpx_name: Optional[str]
    description: Optional[str]
    creator: Optional[str]
    tags: List[str]
    is_public: bool
    track_count: int
    route_count: int
    waypoint_count: int
    point_count: int
    length_m: Optional[float]
    elevation_gain_m: Optional[float]
    elevation_loss_m: Optional[float]
    min_elevation: Optional[float]
    max_elevation: Optional[float]
    start_time: Optional[str]
    end_time: Optional[str]
    duration_s: Optional[float]
    bounds: Optional[Bounds]
    error: Optional[str]

    @property
    def length_km(self) -> Optional[float]:
        return self.length_m / 1000 if self.length_m is not None else None


# ---------------------------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------------------------

ORDERS = {
    "date": "f.start_time IS NULL, f.start_time DESC, f.path",
    "date_asc": "f.start_time IS NULL, f.start_time, f.path",
    "path": "f.path",
    "length": "f.length_m IS NULL, f.length_m DESC",
    "gain": "f.elevation_gain_m IS NULL, f.elevation_gain_m DESC",
}


def scope_sql(within: Optional[Sequence[str]], also_paths: Sequence[str] = (),
              alias: str = "f", excluding: Sequence[str] = ()) -> Tuple[str, list]:
    """Condition SQL limitant les fichiers à une portée : ceux situés dans l'un des dossiers
    `within` (sous-dossiers compris, '' = toute la racine) ou dont le chemin est dans `also_paths`.
    within=None : aucune limite. Les dossiers `excluding` (sous-dossiers compris) sont retirés de
    la portée, sauf les dossiers de `within` qui s'y trouvent (la règle la plus précise l'emporte)
    et les fichiers de `also_paths`. Renvoie ("", []) s'il n'y a pas de limite."""
    def inside(prefix: str) -> Tuple[str, list]:
        return (f"({alias}.folder = ? OR substr({alias}.folder, 1, ?) = ?)",
                [prefix, len(prefix) + 1, prefix + "/"])

    allowed = None if within is None else sorted(set(within))
    excluded = sorted({e for e in excluding if e})
    unlimited = allowed is None or "" in allowed
    if unlimited and not excluded:
        return "", []
    parts, params = [], []
    if unlimited:
        parts.append("1")
    else:
        for prefix in allowed:
            sql, values = inside(prefix)
            parts.append(sql)
            params.extend(values)
    folders = "(" + " OR ".join(parts) + ")" if parts else "0"
    for prefix in excluded:
        sql, values = inside(prefix)
        params.extend(values)
        exceptions = [w for w in (allowed or []) if w == prefix or w.startswith(prefix + "/")]
        if exceptions:
            kept = [inside(w) for w in exceptions]
            sql = f"({sql} AND NOT (" + " OR ".join(k[0] for k in kept) + "))"
            for k in kept:
                params.extend(k[1])
        folders += f" AND NOT {sql}"
    paths = sorted(set(also_paths))
    if paths:
        params.extend(paths)
        return f"(({folders}) OR {alias}.path IN (%s))" % ", ".join("?" * len(paths)), params
    if folders == "0":
        return "0", []  # Portée vide : aucun fichier
    return f"({folders})", params


class GPXIndex:
    """Index SQLite des fichiers GPX situés sous un dossier racine"""

    def __init__(self, root: str, db_path: Optional[str] = None):
        self.root = os.path.abspath(root)
        if not os.path.isdir(self.root):
            raise FileNotFoundError(f"Dossier racine introuvable : {self.root}")
        self.db_path = db_path or default_index_path(self.root)
        if self.db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None,
                                    check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.create_function("fold", 1, fold, deterministic=True)
        self._ensure_schema()

    # -- Cycle de vie ------------------------------------------------------------------------

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "GPXIndex":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _meta(self, key: str) -> Optional[str]:
        try:
            row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        except sqlite3.OperationalError:
            return None
        return row[0] if row else None

    def _ensure_schema(self) -> None:
        version = self._meta("schema_version")
        if version == str(SCHEMA_VERSION):
            stored_root = self._meta("root")
            if stored_root and stored_root != self.root:
                raise ValueError(f"Cette base indexe un autre dossier : {stored_root}")
            return
        # Base absente ou d'une ancienne version : reconstruction complète (ce n'est qu'un cache)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for table in _TABLES:
                self.conn.execute(f"DROP TABLE IF EXISTS {table}")
            # Instructions exécutées une à une : executescript validerait la transaction en cours
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    self.conn.execute(statement)
            self.conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)",
                                  [("schema_version", str(SCHEMA_VERSION)), ("root", self.root)])
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    # -- Chemins -----------------------------------------------------------------------------

    def rel_path(self, path: str) -> str:
        """Chemin relatif à la racine (séparateur « / »), à partir d'un chemin absolu ou relatif"""
        if os.path.isabs(path):
            rel = os.path.relpath(os.path.abspath(path), self.root)
            if rel == os.curdir:
                return ""
            if rel.startswith(os.pardir):
                raise ValueError(f"{path} n'est pas sous la racine {self.root}")
            path = rel
        return "/".join(p for p in path.replace("\\", "/").split("/") if p not in ("", "."))

    def abs_path(self, rel: str) -> str:
        return os.path.join(self.root, *rel.split("/")) if rel else self.root

    # -- Rafraîchissement --------------------------------------------------------------------

    def scan(self) -> Dict[str, Tuple[int, int]]:
        """Fichiers GPX présents sur le disque : chemin relatif → (taille, date de modification)"""
        found: Dict[str, Tuple[int, int]] = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))  # cachés ignorés
            for name in filenames:
                if name.startswith(".") or not name.lower().endswith(".gpx"):
                    continue
                full = os.path.join(dirpath, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                found[self.rel_path(full)] = (st.st_size, st.st_mtime_ns)
        return found

    def refresh(self, full: bool = False,
                progress: Optional[Callable[[int, int, str], None]] = None) -> RefreshReport:
        """Met l'index à jour : seuls les fichiers nouveaux ou modifiés sont relus.

        full=True force la relecture de tous les fichiers.
        progress(i, total, chemin) est appelé avant chaque fichier relu.
        """
        started = time.monotonic()
        report = RefreshReport()
        on_disk = self.scan()
        known = {row["path"]: (row["size"], row["mtime_ns"])
                 for row in self.conn.execute("SELECT path, size, mtime_ns FROM files")}

        to_parse = [p for p, sig in sorted(on_disk.items()) if full or known.get(p) != sig]
        report.unchanged = len(on_disk) - len(to_parse)

        for i, rel in enumerate(to_parse):
            if progress:
                progress(i, len(to_parse), rel)
            size, mtime_ns = on_disk[rel]
            try:
                parsed, error = parse_gpx_file(self.abs_path(rel)), None
            except Exception as e:
                parsed, error = None, f"{type(e).__name__}: {e}"
                report.errors.append((rel, error))
            self._store(rel, size, mtime_ns, parsed, error)
            if rel in known:
                report.updated += 1
            else:
                report.added += 1

        removed = [p for p in known if p not in on_disk]
        if removed:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.executemany("DELETE FROM files WHERE path = ?", [(p,) for p in removed])
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
        report.removed = len(removed)

        self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_refresh', ?)",
                          (datetime.now().isoformat(timespec="seconds"),))
        report.duration_s = time.monotonic() - started
        return report

    def _store(self, rel: str, size: int, mtime_ns: int,
               parsed: Optional[ParsedFile], error: Optional[str]) -> None:
        """Enregistre un fichier (et remplace sa version précédente) en une transaction"""
        folder, _, name = rel.rpartition("/")
        values = {
            "path": rel, "folder": folder, "name": name, "size": size, "mtime_ns": mtime_ns,
            "error": error, "is_public": int(rel.split("/")[0] == PUBLIC_FOLDER and "/" in rel),
            "indexed_at": datetime.now().isoformat(timespec="seconds"),
            "search_text": search_tokens(rel),
        }
        if parsed is not None:
            values.update(_file_aggregates(parsed))
            values["search_text"] = search_tokens(" ".join(filter(None, [
                rel, parsed.gpx_name, parsed.description, " ".join(parsed.tags)])))

        columns = ", ".join(values)
        placeholders = ", ".join(f":{k}" for k in values)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DELETE FROM files WHERE path = ?", (rel,))
            file_id = self.conn.execute(
                f"INSERT INTO files ({columns}) VALUES ({placeholders})", values).lastrowid
            if parsed is not None:
                self._store_content(file_id, parsed)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _store_content(self, file_id: int, parsed: ParsedFile) -> None:
        seen_keys = set()
        tag_rows = []
        for position, tag in enumerate(parsed.tags):
            key = fold(tag)
            if key not in seen_keys:  # « Vélo » et « velo » : une seule entrée
                seen_keys.add(key)
                tag_rows.append((file_id, position, tag, key))
        self.conn.executemany("INSERT INTO tags (file_id, position, tag, tag_key) VALUES (?, ?, ?, ?)",
                              tag_rows)

        line_rows = []
        for kind, items in (("track", parsed.tracks), ("route", parsed.routes)):
            for position, item in enumerate(items):
                b = item.bounds or (None, None, None, None)
                line_rows.append((
                    file_id, kind, position, item.length, item.elevation_gain, item.elevation_loss,
                    item.min_elevation, item.max_elevation,
                    getattr(item, "start_time", None), getattr(item, "end_time", None),
                    item.point_count, b[0], b[1], b[2], b[3],
                    json.dumps([[round(lat, 6), round(lon, 6)] for lat, lon in item.geometry],
                               separators=(",", ":")),
                ))
        self.conn.executemany(
            "INSERT INTO lines (file_id, kind, position, length_m, elevation_gain_m, elevation_loss_m, "
            "min_elevation, max_elevation, start_time, end_time, point_count, "
            "min_lat, min_lon, max_lat, max_lon, geometry) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", line_rows)

        self.conn.executemany(
            "INSERT INTO waypoints (file_id, position, name, lat, lon, icon, description) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(file_id, i, w.name, w.lat, w.lon, w.icon, w.description)
             for i, w in enumerate(parsed.waypoints)])

    # -- Recherche ---------------------------------------------------------------------------

    def search(self, *,
               tags_all: Sequence[str] = (),
               tags_any: Sequence[str] = (),
               folders: Optional[Iterable[str]] = None,
               under: Optional[str] = None,
               text: Optional[str] = None,
               min_km: Optional[float] = None,
               max_km: Optional[float] = None,
               min_gain: Optional[float] = None,
               max_gain: Optional[float] = None,
               min_elevation: Optional[float] = None,
               max_elevation: Optional[float] = None,
               date_from: Optional[str] = None,
               date_to: Optional[str] = None,
               bbox: Optional[Bounds] = None,
               public_only: bool = False,
               within: Optional[Sequence[str]] = None,
               also_paths: Sequence[str] = (),
               excluding: Sequence[str] = (),
               with_tracks: Optional[bool] = None,
               include_errors: bool = False,
               order: str = "date",
               limit: Optional[int] = None) -> List[FileRecord]:
        """Recherche des fichiers ; tous les critères fournis doivent être satisfaits.

        tags_all : toutes ces étiquettes ; tags_any : au moins une (casse et accents ignorés).
        folders : dossiers exacts (non récursif) ; under : dossier et tous ses sous-dossiers.
        Les dossiers peuvent être donnés en chemin absolu ou relatif à la racine.
        text : recherche libre dans le chemin, le nom, la description et les étiquettes.
        min_elevation / max_elevation : altitude maximale atteinte par la trace.
        date_from / date_to : « AAAA-MM-JJ » inclus, sur la date de début.
        bbox : (min_lat, min_lon, max_lat, max_lon), fichiers dont l'emprise la recoupe.
        within / also_paths / excluding : portée autorisée (voir scope_sql), pour les droits d'accès.
        """
        where: List[str] = []
        params: List = []

        if not include_errors:
            where.append("f.error IS NULL")
        for tag in tags_all:
            where.append("EXISTS (SELECT 1 FROM tags t WHERE t.file_id = f.id AND t.tag_key = ?)")
            params.append(fold(tag))
        if tags_any:
            keys = [fold(t) for t in tags_any]
            where.append("EXISTS (SELECT 1 FROM tags t WHERE t.file_id = f.id AND t.tag_key IN (%s))"
                         % ", ".join("?" * len(keys)))
            params.extend(keys)
        if folders is not None:
            rels = sorted({self.rel_path(f) for f in folders})
            if not rels:
                return []
            where.append("f.folder IN (%s)" % ", ".join("?" * len(rels)))
            params.extend(rels)
        if under is not None:
            rel = self.rel_path(under)
            if rel:
                # Comparaison de préfixe sans LIKE (les noms peuvent contenir % ou _)
                where.append("(f.folder = ? OR substr(f.folder, 1, ?) = ?)")
                params.extend([rel, len(rel) + 1, rel + "/"])
        if text:
            # Chaque mot doit commencer un mot du texte indexé (« lac » trouve « lacs », pas « place »)
            for word in search_tokens(text).split():
                where.append("instr(f.search_text, ?) > 0")
                params.append(" " + word)
        for column, value, op in (("f.length_m", min_km, ">="), ("f.length_m", max_km, "<="),
                                  ("f.elevation_gain_m", min_gain, ">="),
                                  ("f.elevation_gain_m", max_gain, "<="),
                                  ("f.max_elevation", min_elevation, ">="),
                                  ("f.max_elevation", max_elevation, "<=")):
            if value is not None:
                where.append(f"{column} {op} ?")
                params.append(value * 1000 if column == "f.length_m" else value)
        if date_from:
            where.append("substr(f.start_time, 1, 10) >= ?")
            params.append(date_from[:10])
        if date_to:
            where.append("substr(f.start_time, 1, 10) <= ?")
            params.append(date_to[:10])
        if bbox is not None:
            min_lat, min_lon, max_lat, max_lon = bbox
            where.append("f.max_lat >= ? AND f.min_lat <= ? AND f.max_lon >= ? AND f.min_lon <= ?")
            params.extend([min_lat, max_lat, min_lon, max_lon])
        if public_only:
            where.append("f.is_public = 1")
        scope, scope_params = scope_sql(within, also_paths, excluding=excluding)
        if scope:
            where.append(scope)
            params.extend(scope_params)
        if with_tracks is not None:
            where.append("f.track_count > 0" if with_tracks else "f.track_count = 0")

        if order not in ORDERS:
            raise ValueError(f"Tri inconnu : {order} (possibles : {', '.join(ORDERS)})")
        sql = ("SELECT f.*, (SELECT json_group_array(tag) FROM "
               "(SELECT tag FROM tags WHERE file_id = f.id ORDER BY position)) AS tags_json "
               "FROM files f")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY " + ORDERS[order]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [self._record(row) for row in self.conn.execute(sql, params)]

    def get(self, path: str) -> Optional[FileRecord]:
        """Fiche d'un fichier (chemin absolu ou relatif)"""
        rel = self.rel_path(path)
        row = self.conn.execute(
            "SELECT f.*, (SELECT json_group_array(tag) FROM "
            "(SELECT tag FROM tags WHERE file_id = f.id ORDER BY position)) AS tags_json "
            "FROM files f WHERE f.path = ?", (rel,)).fetchone()
        return self._record(row) if row else None

    def get_by_id(self, file_id: int) -> Optional[FileRecord]:
        """Fiche d'un fichier d'après son identifiant (qui change quand le fichier est relu)"""
        row = self.conn.execute(
            "SELECT f.*, (SELECT json_group_array(tag) FROM "
            "(SELECT tag FROM tags WHERE file_id = f.id ORDER BY position)) AS tags_json "
            "FROM files f WHERE f.id = ?", (int(file_id),)).fetchone()
        return self._record(row) if row else None

    def all_tags(self, public_only: bool = False, within: Optional[Sequence[str]] = None,
                 also_paths: Sequence[str] = (), excluding: Sequence[str] = ()) -> List[Tuple[str, int]]:
        """Étiquettes utilisées et nombre de fichiers, des plus fréquentes aux plus rares
        (public_only : seulement celles des fichiers publics ; within/also_paths : portée)"""
        scope, params = scope_sql(within, also_paths, excluding=excluding)
        rows = self.conn.execute(
            "SELECT MIN(t.tag) AS tag, COUNT(*) AS n FROM tags t JOIN files f ON f.id = t.file_id "
            "WHERE f.error IS NULL" + (" AND f.is_public = 1" if public_only else "") +
            (f" AND {scope}" if scope else "") +
            " GROUP BY t.tag_key ORDER BY n DESC, fold(MIN(t.tag))", params)
        return [(r["tag"], r["n"]) for r in rows]

    def geometries(self, ids: Iterable[int], public_only: bool = False,
                   within: Optional[Sequence[str]] = None,
                   also_paths: Sequence[str] = (),
                   excluding: Sequence[str] = ()) -> Dict[int, Dict[str, list]]:
        """Géométries simplifiées des fichiers donnés, lues dans l'index (sans relire les GPX) :
        id → {"tracks": [...], "routes": [...], "waypoints": [...]}.
        Chaque trace/route : {"geometry": [[lat, lon], …], "length_m", "elevation_gain_m"} ;
        chaque waypoint : {"name", "lat", "lon", "icon", "description"}.
        Les id inconnus, ou hors de la portée demandée (public_only, within/also_paths), sont
        absents du résultat."""
        scope, scope_params = scope_sql(within, also_paths, alias="files", excluding=excluding)
        ids = sorted({int(i) for i in ids})
        result: Dict[int, Dict[str, list]] = {}
        for chunk_start in range(0, len(ids), 500):  # Limite du nombre de paramètres SQLite
            requested = ids[chunk_start:chunk_start + 500]
            marks = ", ".join("?" * len(requested))
            chunk = [row["id"] for row in self.conn.execute(
                f"SELECT id FROM files WHERE id IN ({marks})"
                + (" AND is_public = 1" if public_only else "")
                + (f" AND {scope}" if scope else ""), requested + scope_params)]
            if not chunk:
                continue
            marks = ", ".join("?" * len(chunk))
            for file_id in chunk:
                result[file_id] = {"tracks": [], "routes": [], "waypoints": []}
            for row in self.conn.execute(
                    f"SELECT file_id, kind, length_m, elevation_gain_m, geometry FROM lines "
                    f"WHERE file_id IN ({marks}) ORDER BY file_id, kind, position", chunk):
                result[row["file_id"]]["tracks" if row["kind"] == "track" else "routes"].append({
                    "geometry": json.loads(row["geometry"]), "length_m": row["length_m"],
                    "elevation_gain_m": row["elevation_gain_m"]})
            for row in self.conn.execute(
                    f"SELECT file_id, name, lat, lon, icon, description FROM waypoints "
                    f"WHERE file_id IN ({marks}) ORDER BY file_id, position", chunk):
                result[row["file_id"]]["waypoints"].append({
                    "name": row["name"], "lat": row["lat"], "lon": row["lon"],
                    "icon": row["icon"], "description": row["description"]})
        return result

    def folder_counts(self) -> Dict[str, int]:
        """Nombre de fichiers GPX lisibles par dossier (non récursif)"""
        rows = self.conn.execute(
            "SELECT folder, COUNT(*) AS n FROM files WHERE error IS NULL GROUP BY folder")
        return {r["folder"]: r["n"] for r in rows}

    def errors(self) -> List[Tuple[str, str]]:
        """Fichiers illisibles : (chemin relatif, message)"""
        return [(r["path"], r["error"]) for r in
                self.conn.execute("SELECT path, error FROM files WHERE error IS NOT NULL ORDER BY path")]

    def info(self) -> Dict[str, object]:
        row = self.conn.execute(
            "SELECT COUNT(*) AS files, SUM(error IS NOT NULL) AS errors, SUM(track_count) AS tracks, "
            "SUM(waypoint_count) AS waypoints, SUM(length_m) AS length_m FROM files").fetchone()
        return {"root": self.root, "db_path": self.db_path, "files": row["files"],
                "errors": row["errors"] or 0, "tracks": row["tracks"] or 0,
                "waypoints": row["waypoints"] or 0, "total_km": (row["length_m"] or 0) / 1000,
                "last_refresh": self._meta("last_refresh")}

    def _record(self, row: sqlite3.Row) -> FileRecord:
        has_bounds = row["min_lat"] is not None
        return FileRecord(
            id=row["id"], path=row["path"], abs_path=self.abs_path(row["path"]),
            folder=row["folder"], name=row["name"], gpx_name=row["gpx_name"],
            description=row["description"], creator=row["creator"],
            tags=json.loads(row["tags_json"]) if row["tags_json"] else [],
            is_public=bool(row["is_public"]),
            track_count=row["track_count"], route_count=row["route_count"],
            waypoint_count=row["waypoint_count"], point_count=row["point_count"],
            length_m=row["length_m"], elevation_gain_m=row["elevation_gain_m"],
            elevation_loss_m=row["elevation_loss_m"], min_elevation=row["min_elevation"],
            max_elevation=row["max_elevation"], start_time=row["start_time"],
            end_time=row["end_time"], duration_s=row["duration_s"],
            bounds=(row["min_lat"], row["min_lon"], row["max_lat"], row["max_lon"]) if has_bounds else None,
            error=row["error"],
        )

    # -- Chargement pour l'affichage ----------------------------------------------------------

    def load_library(self, library: GPXLibrary, records: Iterable[FileRecord]) -> None:
        """Remplit une GPXLibrary avec les fichiers donnés, sans relire les GPX"""
        library.clear()
        records = list(records)
        by_id = {r.id: r for r in records}
        if not by_id:
            return
        ids = list(by_id)
        for chunk_start in range(0, len(ids), 500):  # Limite du nombre de paramètres SQLite
            chunk = ids[chunk_start:chunk_start + 500]
            marks = ", ".join("?" * len(chunk))
            for row in self.conn.execute(
                    f"SELECT * FROM lines WHERE file_id IN ({marks}) ORDER BY file_id, kind, position", chunk):
                rec = by_id[row["file_id"]]
                common = dict(
                    file_path=rec.abs_path, folder_path=os.path.dirname(rec.abs_path), name=rec.name,
                    geometry=[tuple(c) for c in json.loads(row["geometry"])], length=row["length_m"],
                    keywords=extract_keywords(rec.abs_path), tags=rec.tags,
                    elevation_gain=row["elevation_gain_m"], elevation_loss=row["elevation_loss_m"],
                    min_elevation=row["min_elevation"], max_elevation=row["max_elevation"],
                    point_count=row["point_count"],
                    bounds=(row["min_lat"], row["min_lon"], row["max_lat"], row["max_lon"])
                    if row["min_lat"] is not None else None,
                )
                if row["kind"] == "track":
                    library.tracks.append(TrackData(**common, start_time=row["start_time"],
                                                    end_time=row["end_time"], description=rec.description))
                else:
                    library.routes.append(RouteData(**common))
            for row in self.conn.execute(
                    f"SELECT * FROM waypoints WHERE file_id IN ({marks}) ORDER BY file_id, position", chunk):
                rec = by_id[row["file_id"]]
                library.waypoints.append(WaypointData(
                    file_path=rec.abs_path, folder_path=os.path.dirname(rec.abs_path), name=row["name"],
                    lat=row["lat"], lon=row["lon"], keywords=extract_keywords(rec.abs_path), tags=rec.tags,
                    icon=row["icon"], description=row["description"]))


def _file_aggregates(parsed: ParsedFile) -> Dict[str, object]:
    """Statistiques d'un fichier : celles des traces, ou à défaut celles des routes"""
    lines = parsed.tracks or parsed.routes

    def total(attr: str) -> Optional[float]:
        values = [getattr(item, attr) for item in lines if getattr(item, attr) is not None]
        return sum(values) if values else None

    lows = [i.min_elevation for i in lines if i.min_elevation is not None]
    highs = [i.max_elevation for i in lines if i.max_elevation is not None]
    starts = [t.start_time for t in parsed.tracks if t.start_time]
    ends = [t.end_time for t in parsed.tracks if t.end_time]
    start_time = min(starts) if starts else None
    end_time = max(ends) if ends else None
    duration = None
    if start_time and end_time:
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        duration = (datetime.strptime(end_time, fmt) - datetime.strptime(start_time, fmt)).total_seconds()

    boxes = [i.bounds for i in parsed.tracks + parsed.routes if i.bounds]
    boxes += [(w.lat, w.lon, w.lat, w.lon) for w in parsed.waypoints]
    bounds = ((min(b[0] for b in boxes), min(b[1] for b in boxes),
               max(b[2] for b in boxes), max(b[3] for b in boxes)) if boxes else (None,) * 4)

    return {
        "gpx_name": parsed.gpx_name, "description": parsed.description, "creator": parsed.creator,
        "track_count": len(parsed.tracks), "route_count": len(parsed.routes),
        "waypoint_count": len(parsed.waypoints),
        "point_count": sum(i.point_count for i in parsed.tracks + parsed.routes),
        "length_m": total("length"), "elevation_gain_m": total("elevation_gain"),
        "elevation_loss_m": total("elevation_loss"),
        "min_elevation": min(lows) if lows else None, "max_elevation": max(highs) if highs else None,
        "start_time": start_time, "end_time": end_time, "duration_s": duration,
        "min_lat": bounds[0], "min_lon": bounds[1], "max_lat": bounds[2], "max_lon": bounds[3],
    }


# ---------------------------------------------------------------------------------------------
# Ligne de commande
# ---------------------------------------------------------------------------------------------


def _format_record(r: FileRecord) -> str:
    parts = [r.path]
    if r.length_km is not None:
        parts.append(f"{r.length_km:.1f} km")
    if r.elevation_gain_m is not None:
        parts.append(f"D+ {r.elevation_gain_m:.0f} m")
    if r.start_time:
        parts.append(r.start_time[:10])
    if r.tags:
        parts.append("[" + ", ".join(r.tags) + "]")
    return "  ".join(parts)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Index SQLite des fichiers GPX")
    parser.add_argument("--db", help="Chemin de la base (par défaut : hors de l'arborescence GPX)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_refresh = sub.add_parser("refresh", help="Mettre l'index à jour")
    p_refresh.add_argument("root")
    p_refresh.add_argument("--full", action="store_true", help="Relire tous les fichiers")

    p_search = sub.add_parser("search", help="Rechercher des traces")
    p_search.add_argument("root")
    p_search.add_argument("--tag", action="append", default=[], help="Étiquette requise (répétable)")
    p_search.add_argument("--any-tag", action="append", default=[], help="Au moins une de ces étiquettes")
    p_search.add_argument("--under", help="Dossier (et sous-dossiers)")
    p_search.add_argument("--text", help="Recherche libre")
    p_search.add_argument("--min-km", type=float)
    p_search.add_argument("--max-km", type=float)
    p_search.add_argument("--min-gain", type=float, help="Dénivelé positif minimal (m)")
    p_search.add_argument("--max-gain", type=float)
    p_search.add_argument("--from", dest="date_from", help="AAAA-MM-JJ")
    p_search.add_argument("--to", dest="date_to", help="AAAA-MM-JJ")
    p_search.add_argument("--public", action="store_true", help="Uniquement le dossier Public")
    p_search.add_argument("--order", choices=list(ORDERS), default="date")
    p_search.add_argument("--limit", type=int)

    for name, help_text in (("tags", "Lister les étiquettes"), ("info", "Résumé de l'index"),
                            ("errors", "Fichiers illisibles")):
        sub.add_parser(name, help=help_text).add_argument("root")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)

    with GPXIndex(args.root, args.db) as index:
        if args.command == "refresh":
            def show(i, total, rel):
                print(f"\r{i + 1}/{total} {rel[-60:]:<60}", end="", file=sys.stderr, flush=True)
            report = index.refresh(full=args.full, progress=show)
            print("\r" + " " * 80 + "\r", end="", file=sys.stderr)
            print(report)
            for rel, error in report.errors:
                print(f"  illisible : {rel} — {error}")
        elif args.command == "search":
            results = index.search(
                tags_all=args.tag, tags_any=args.any_tag, under=args.under, text=args.text,
                min_km=args.min_km, max_km=args.max_km, min_gain=args.min_gain, max_gain=args.max_gain,
                date_from=args.date_from, date_to=args.date_to, public_only=args.public,
                order=args.order, limit=args.limit)
            for r in results:
                print(_format_record(r))
            print(f"{len(results)} fichier(s)")
        elif args.command == "tags":
            for tag, n in index.all_tags():
                print(f"{n:5d}  {tag}")
        elif args.command == "errors":
            for rel, error in index.errors():
                print(f"{rel} — {error}")
        else:
            for key, value in index.info().items():
                print(f"{key:13s} {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
