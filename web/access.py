# web/access.py — Qui peut lire et écrire quoi
"""
  - mode local : tout ;
  - administratrice : tout, sauf les dossiers personnels des autres comptes (vie privée), qu'elle
    ne voit que s'ils sont partagés avec elle, comme n'importe quel compte ;
  - compte connecté : lecture de Public, de son dossier personnel et des dossiers partagés avec
    lui ; écriture dans son dossier et dans les dossiers partagés en écriture ; publication
    (copie anonymisée) de ses traces dans Public ;
  - visiteur : lecture de Public ;
  - tout le monde : lecture des traces et dossiers des liens secrets ouverts dans la session.

Les chemins sont relatifs à la racine, avec « / » (comme dans l'index).
"""
import os
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set

from gpx_index import PUBLIC_FOLDER

from .accounts import Account, AccountStore, Link, under

DEFAULT_PRIVATE_FOLDER = "Privé"


@dataclass
class Access:
    admin: bool = False
    account: Optional[Account] = None
    read: List[str] = field(default_factory=list)      # Dossiers lisibles (sous-dossiers compris)
    write: List[str] = field(default_factory=list)     # Dossiers modifiables (sous-dossiers compris)
    files: Set[str] = field(default_factory=set)       # Fichiers lisibles un à un (liens)
    links: List[Link] = field(default_factory=list)    # Liens secrets ouverts dans la session
    hidden: List[str] = field(default_factory=list)    # Administratrice : dossiers des autres comptes

    @property
    def logged_in(self) -> bool:
        return self.account is not None

    @property
    def user_id(self) -> Optional[int]:
        return self.account.id if self.account else None

    def scope(self) -> Dict[str, object]:
        """Portée pour les requêtes de l'index (arguments within, also_paths et excluding)"""
        if not self.admin:
            return {"within": self.read, "also_paths": sorted(self.files)}
        if not self.hidden:
            return {"within": None}
        return {"within": [""] + self.read, "also_paths": sorted(self.files), "excluding": self.hidden}

    def _all(self, path: str) -> bool:
        """Administratrice : tout, sauf les dossiers personnels des autres comptes"""
        return self.admin and not any(under(path, h) for h in self.hidden)

    def can_read_file(self, path: str) -> bool:
        return self._all(path) or path in self.files or any(under(path, f) for f in self.read)

    def can_read_folder(self, folder: str) -> bool:
        return self._all(folder) or any(under(folder, f) for f in self.read)

    def can_write(self, folder: str) -> bool:
        return self._all(folder) or any(under(folder, f) for f in self.write)

    def owns(self, path: str) -> bool:
        """Vrai pour ce qui est dans le dossier personnel (seule sa ou son propriétaire peut le
        partager ou créer un lien) ; l'administratrice possède aussi tout ce qui n'est ni dans
        Public ni dans le dossier personnel d'un autre compte"""
        if self.account is not None and under(path, self.account.folder):
            return True
        return self._all(path) and not under(path, PUBLIC_FOLDER)


def build_access(store: Optional[AccountStore], account: Optional[Account], link_tokens: Sequence[str],
                 local: bool = False) -> Access:
    if local:
        return Access(admin=True)
    access = Access(admin=bool(account and account.is_admin), account=account, read=[PUBLIC_FOLDER])
    if account and store is not None:
        if account.is_admin:
            # Comptes désactivés compris : leurs traces restent privées
            access.hidden = [a.folder for a in store.list() if a.id != account.id and a.folder]
        access.read.append(account.folder)
        access.write.append(account.folder)
        for share in store.shares_for(account.id):
            access.read.append(share.folder)
            if share.can_write:
                access.write.append(share.folder)
    if store is not None:
        for token in link_tokens:
            link = store.get_link(token)
            if link is None:
                continue  # Lien révoqué entre-temps
            access.links.append(link)
            if link.kind == "folder":
                access.read.append(link.target)
            else:
                access.files.add(link.target)
    return access


def private_container(root: str, name: str = DEFAULT_PRIVATE_FOLDER) -> str:
    """Nom réel sur le disque du dossier des comptes (les accents peuvent y être décomposés)"""
    wanted = unicodedata.normalize("NFC", name).casefold()
    try:
        for entry in os.listdir(root):
            if unicodedata.normalize("NFC", entry).casefold() == wanted and os.path.isdir(os.path.join(root, entry)):
                return entry
    except OSError:
        pass
    return unicodedata.normalize("NFC", name)
