# web/library.py — Accès à la bibliothèque GPX pour l'interface web
"""
Un objet Library par application :
  - chaque requête ouvre sa propre connexion à l'index (sqlite n'aime pas les connexions
    partagées entre threads) ;
  - les rafraîchissements de l'index sont sérialisés par un verrou : un seul à la fois,
    au démarrage, périodiquement, à la demande ou après une écriture (upload, étiquettes…) ;
  - l'arborescence des dossiers est gardée en cache quelques secondes (le parcours d'un disque
    Windows depuis WSL est lent).
"""
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from gpx_core import build_tree
from gpx_index import PUBLIC_FOLDER, GPXIndex, RefreshReport

log = logging.getLogger(__name__)

TREE_CACHE_SECONDS = 30


@dataclass
class RefreshStatus:
    running: bool = False
    full: bool = False
    done: int = 0                      # Fichiers relus pendant le rafraîchissement en cours
    total: int = 0                     # Fichiers à relire
    current: str = ""
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    last_report: Optional[RefreshReport] = None
    last_error: Optional[str] = None


@dataclass
class FolderNode:
    name: str
    rel: str                           # Chemin relatif à la racine (« / »), '' pour la racine
    count: int                         # Nombre de GPX dans le dossier et ses sous-dossiers
    children: List["FolderNode"] = field(default_factory=list)

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()


class Library:
    def __init__(self, root: str, db_path: Optional[str] = None):
        self.root = os.path.abspath(root)
        if not os.path.isdir(self.root):
            raise FileNotFoundError(f"Dossier racine introuvable : {self.root}")
        self.db_path = db_path
        self.status = RefreshStatus()
        self._lock = threading.Lock()
        self._tree_cache: Dict[bool, tuple] = {}
        self._periodic: Optional[threading.Thread] = None
        # Crée la base (ou la met au bon schéma) dès maintenant, dans le thread principal
        with self.open_index():
            pass

    # -- Index -------------------------------------------------------------------------------

    def open_index(self) -> GPXIndex:
        return GPXIndex(self.root, self.db_path)

    def refresh(self, full: bool = False, wait: bool = True) -> Optional[RefreshReport]:
        """Met l'index à jour. wait=False : ne fait rien (renvoie None) si un rafraîchissement
        est déjà en cours."""
        if not self._lock.acquire(blocking=wait, timeout=600 if wait else -1):
            return None
        try:
            return self._refresh_locked(full)
        finally:
            self._lock.release()

    def refresh_in_background(self, full: bool = False) -> bool:
        """Lance un rafraîchissement dans un thread ; False si un autre est déjà en cours"""
        if not self._lock.acquire(blocking=False):
            return False
        self.status.running = True  # Visible tout de suite, avant le démarrage du thread

        def run():
            try:
                self._refresh_locked(full)
            finally:
                self._lock.release()

        threading.Thread(target=run, name="geocoucou-refresh", daemon=True).start()
        return True

    def start_periodic_refresh(self, minutes: float) -> None:
        """Rafraîchissement incrémental toutes les `minutes` (0 : désactivé)"""
        if minutes <= 0 or self._periodic is not None:
            return

        def loop():
            while True:
                time.sleep(minutes * 60)
                try:
                    self.refresh(wait=False)
                except Exception:
                    log.exception("Rafraîchissement périodique")

        self._periodic = threading.Thread(target=loop, name="geocoucou-periodic", daemon=True)
        self._periodic.start()

    def _refresh_locked(self, full: bool) -> Optional[RefreshReport]:
        st = self.status
        st.running, st.full, st.done, st.total, st.current = True, full, 0, 0, ""
        st.started_at, st.last_error = time.time(), None

        def progress(i: int, total: int, rel: str) -> None:
            st.done, st.total, st.current = i, total, rel

        report = None
        try:
            with self.open_index() as index:
                report = index.refresh(full=full, progress=progress)
            st.last_report = report
            if report.added or report.removed:
                self.invalidate_tree()
            log.info("Index rafraîchi : %s", report)
        except Exception as e:
            st.last_error = f"{type(e).__name__}: {e}"
            log.exception("Rafraîchissement de l'index")
        finally:
            st.running, st.finished_at = False, time.time()
        return report

    # -- Arborescence ------------------------------------------------------------------------

    def invalidate_tree(self) -> None:
        self._tree_cache.clear()

    def tree(self, full_access: bool) -> Optional[FolderNode]:
        """Arborescence visible : toute la bibliothèque, ou seulement Public (None s'il n'existe pas)"""
        cached = self._tree_cache.get(full_access)
        if cached and time.monotonic() - cached[0] < TREE_CACHE_SECONDS:
            return cached[1]
        if full_access:
            start, prefix = self.root, ""
        else:
            start, prefix = os.path.join(self.root, PUBLIC_FOLDER), PUBLIC_FOLDER
            if not os.path.isdir(start):
                return None

        def convert(node: dict, rel: str) -> FolderNode:
            return FolderNode(
                name=node["name"], rel=rel, count=node["gpx_count"],
                children=[convert(c, f"{rel}/{c['name']}" if rel else c["name"])
                          for c in node["children"]])

        tree = convert(build_tree(start), prefix)
        if full_access:
            tree.name = os.path.basename(self.root) or self.root
        self._tree_cache[full_access] = (time.monotonic(), tree)
        return tree

    def folders(self, full_access: bool) -> List[str]:
        tree = self.tree(full_access)
        return [n.rel for n in tree.walk()] if tree else []

    # -- Fichiers ----------------------------------------------------------------------------

    def safe_abs_path(self, rel: str) -> Optional[str]:
        """Chemin absolu d'un fichier de l'index, s'il est bien sous la racine (liens symboliques
        compris) ; None sinon"""
        path = os.path.join(self.root, *rel.split("/"))
        real_root = os.path.realpath(self.root)
        real = os.path.realpath(path)
        try:
            if os.path.commonpath([real_root, real]) != real_root:
                return None
        except ValueError:
            return None
        return real if os.path.isfile(real) else None
