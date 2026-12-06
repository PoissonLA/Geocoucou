#!/usr/bin/env python3
# gpx_files.py — Ajout de fichiers GPX (upload) et création de dossiers, en toute sécurité
"""
Règles communes :
  - tout se passe sous le dossier racine : les chemins qui en sortiraient (« .. », liens
    symboliques) sont refusés ;
  - les noms cachés (commençant par « . », comme .gpx_originals) sont refusés ;
  - les noms doivent être valides sous Windows (caractères <>:"/\\|?*, noms réservés CON, NUL…,
    point ou espace final) car la bibliothèque peut être sur un disque Windows ;
  - rien n'est jamais écrasé.

Upload : le contenu doit être un GPX lisible et non vide ; il est enregistré tel quel, octet
pour octet (aucune réécriture). Si le nom existe déjà, le fichier est renommé « nom (2).gpx ».

Usage :
  python gpx_files.py mkdir  RACINE "Privé/Vélo/2027" [--parents]
  python gpx_files.py upload RACINE "Privé/Vélo" trace1.gpx trace2.gpx [--tag Alpes]
"""
import argparse
import os
import re
import sys
import tempfile
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable, List, Optional

import gpxpy

from gpx_tags import TagWriteError, normalize_tags, parse_keywords, write_tags

MAX_UPLOAD_BYTES = 50 * 1024 * 1024   # Les plus grosses traces connues font ~17 Mo
MAX_NAME_LENGTH = 200                 # Marge sous la limite de 255 des systèmes de fichiers

_WINDOWS_FORBIDDEN = set('<>:"/\\|?*')
_WINDOWS_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(\..*)?$", re.IGNORECASE)


class FileOperationError(Exception):
    """L'opération a été refusée ; rien n'a été écrit"""


# ---------------------------------------------------------------------------------------------
# Validation des noms et des chemins
# ---------------------------------------------------------------------------------------------


def validate_name(name: str, what: str = "Nom") -> str:
    """Vérifie un nom de fichier ou de dossier (un seul élément de chemin) ; renvoie sa forme
    normalisée (Unicode NFC, espaces de début et de fin retirés)."""
    if not isinstance(name, str):
        raise FileOperationError(f"{what} invalide")
    clean = unicodedata.normalize("NFC", name).strip()
    if not clean:
        raise FileOperationError(f"{what} vide")
    if clean in (".", "..") or clean.startswith("."):
        raise FileOperationError(f"{what} invalide (nom caché ou réservé) : {name!r}")
    bad = sorted({c for c in clean if c in _WINDOWS_FORBIDDEN or ord(c) < 32 or ord(c) == 127})
    if bad:
        shown = " ".join(repr(c) for c in bad)
        raise FileOperationError(f"{what} invalide : caractère(s) interdit(s) {shown} dans {name!r}")
    if clean.endswith("."):
        raise FileOperationError(f"{what} invalide (point final) : {name!r}")
    if _WINDOWS_RESERVED.match(clean):
        raise FileOperationError(f"{what} réservé sous Windows : {name!r}")
    if len(clean.encode("utf-8")) > MAX_NAME_LENGTH:
        raise FileOperationError(f"{what} trop long : {name!r}")
    return clean


def validate_gpx_filename(name: str) -> str:
    """Nom de fichier GPX valide ; un éventuel chemin envoyé par le navigateur
    (« C:\\fakepath\\trace.gpx ») est réduit au seul nom."""
    base = re.split(r"[\\/]", name or "")[-1]
    clean = validate_name(base, "Nom de fichier")
    if not clean.lower().endswith(".gpx") or len(clean) <= 4:
        raise FileOperationError(f"Seuls les fichiers .gpx sont acceptés : {name!r}")
    return clean


def resolve_folder(root: str, folder: str, must_exist: bool = True) -> str:
    """Chemin absolu d'un dossier donné relativement à la racine (« Privé/Vélo »), en refusant
    tout ce qui sortirait de la racine ou viserait un dossier caché."""
    real_root = os.path.realpath(root)
    if not os.path.isdir(real_root):
        raise FileOperationError(f"Dossier racine introuvable : {root}")
    parts = [p for p in (folder or "").replace("\\", "/").split("/") if p not in ("", ".")]
    for part in parts:
        if part == ".." or part.startswith("."):
            raise FileOperationError(f"Dossier invalide : {folder!r}")
    path = os.path.realpath(os.path.join(real_root, *parts))  # Résout aussi les liens symboliques
    if os.path.commonpath([real_root, path]) != real_root:
        raise FileOperationError(f"Le dossier doit être dans la racine : {folder!r}")
    if must_exist and not os.path.isdir(path):
        raise FileOperationError(f"Dossier introuvable : {folder!r}")
    return path


# ---------------------------------------------------------------------------------------------
# Création de dossiers
# ---------------------------------------------------------------------------------------------


def create_folder(root: str, path: str, parents: bool = False) -> str:
    """Crée le dossier <racine>/<path> (ex. « Privé/Vélo/2027 ») et renvoie son chemin absolu.

    Sans parents=True, le dossier parent doit exister. Refuse si le dossier existe déjà.
    """
    parts = [p for p in (path or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts:
        raise FileOperationError("Nom de dossier vide")
    names = [validate_name(p, "Nom de dossier") for p in parts]
    current = resolve_folder(root, "")
    created = None
    for i, name in enumerate(names):
        target = os.path.join(current, name)
        last = i == len(names) - 1
        if os.path.isdir(target):
            if last:
                raise FileOperationError(f"Le dossier existe déjà : {'/'.join(names)}")
        elif os.path.exists(target):
            raise FileOperationError(f"Un fichier porte déjà ce nom : {'/'.join(names[:i + 1])}")
        elif not last and not parents:
            raise FileOperationError(f"Dossier parent introuvable : {'/'.join(names[:i + 1])}")
        else:
            try:
                os.mkdir(target)
            except FileExistsError:
                raise FileOperationError(f"Le dossier existe déjà : {'/'.join(names[:i + 1])}")
            created = target
        # Vérifie à chaque niveau qu'on est toujours dans la racine (liens symboliques)
        current = resolve_folder(root, "/".join(names[:i + 1]))
    return created or current


# ---------------------------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------------------------


@dataclass
class UploadResult:
    path: str                        # Chemin absolu du fichier enregistré
    name: str                        # Nom final (peut différer du nom envoyé)
    renamed: bool = False            # True si le nom existait déjà
    tags: List[str] = field(default_factory=list)
    track_count: int = 0
    waypoint_count: int = 0
    route_count: int = 0
    warning: Optional[str] = None    # Fichier enregistré mais étiquettes non écrites


def check_gpx_content(data: bytes, max_bytes: int = MAX_UPLOAD_BYTES):
    """Vérifie qu'un contenu est un GPX acceptable et renvoie l'objet gpxpy lu"""
    if not data:
        raise FileOperationError("Fichier vide")
    if len(data) > max_bytes:
        raise FileOperationError(f"Fichier trop volumineux ({len(data) // (1024 * 1024)} Mo, "
                                 f"maximum {max_bytes // (1024 * 1024)} Mo)")
    head = data[:4096].lstrip(b"\xef\xbb\xbf").lstrip()
    if not head.startswith(b"<"):
        raise FileOperationError("Ce n'est pas un fichier XML")
    # DOCTYPE et entités : inutiles en GPX et vecteurs d'attaques (expansion d'entités)
    if re.search(rb"<!\s*(DOCTYPE|ENTITY)", data, re.IGNORECASE):
        raise FileOperationError("Fichier refusé : déclarations DOCTYPE/ENTITY non autorisées")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise FileOperationError("Le fichier doit être encodé en UTF-8")
    if not re.search(r"<(\w+:)?gpx\b", text[:4096]):
        raise FileOperationError("Ce n'est pas un fichier GPX (élément <gpx> absent)")
    try:
        gpx = gpxpy.parse(text)
    except Exception as e:
        raise FileOperationError(f"Fichier GPX illisible : {e}")
    points = sum(len(s.points) for t in gpx.tracks for s in t.segments)
    if not (points or gpx.waypoints or any(r.points for r in gpx.routes)):
        raise FileOperationError("Le fichier GPX ne contient ni trace, ni route, ni waypoint")
    return gpx


def _candidate_names(name: str) -> Iterable[str]:
    stem, ext = os.path.splitext(name)
    yield name
    for n in range(2, 1000):
        yield f"{stem} ({n}){ext}"


def save_upload(root: str, folder: str, filename: str, data: bytes,
                tags: Iterable[str] = (), max_bytes: int = MAX_UPLOAD_BYTES) -> UploadResult:
    """Enregistre un GPX envoyé dans <racine>/<folder>/, sans jamais écraser un fichier.

    Le contenu est enregistré tel quel. Si des étiquettes sont fournies, elles sont ajoutées
    ensuite par écriture sûre (gpx_tags), la version envoyée étant conservée dans .gpx_originals/.
    """
    name = validate_gpx_filename(filename)
    destination_dir = resolve_folder(root, folder)
    gpx = check_gpx_content(data, max_bytes)

    fd, tmp = tempfile.mkstemp(dir=destination_dir, prefix=".", suffix=".gpx.tmp")
    final_path = None
    try:
        os.chmod(tmp, 0o644)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        # Réservation atomique du nom (O_EXCL) : deux envois simultanés ne peuvent pas obtenir
        # le même nom, et un fichier existant n'est jamais remplacé
        for candidate in _candidate_names(name):
            path = os.path.join(destination_dir, candidate)
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            except FileExistsError:
                continue
            final_path = path
            break
        if final_path is None:
            raise FileOperationError(f"Trop de fichiers nommés {name}")
        os.replace(tmp, final_path)  # Remplace la réservation vide par le contenu complet
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        if final_path and os.path.exists(final_path) and os.path.getsize(final_path) == 0:
            os.remove(final_path)  # Réservation inutilisée
        raise

    final_name = os.path.basename(final_path)
    result = UploadResult(
        path=final_path, name=final_name, renamed=final_name != name,
        track_count=len(gpx.tracks), route_count=len(gpx.routes), waypoint_count=len(gpx.waypoints))
    result.tags = parse_keywords(gpx.keywords)
    wanted = normalize_tags(tags)
    if wanted:
        merged = normalize_tags(result.tags + wanted)
        try:
            if write_tags(final_path, merged):
                result.tags = merged
        except TagWriteError as e:
            # Le fichier est bien enregistré (tel qu'envoyé) : on le signale sans échouer
            result.warning = f"étiquettes non écrites : {e}"
    return result


# ---------------------------------------------------------------------------------------------
# Ligne de commande
# ---------------------------------------------------------------------------------------------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Créer des dossiers et ajouter des GPX à la bibliothèque")
    sub = parser.add_subparsers(dest="command", required=True)
    p_mkdir = sub.add_parser("mkdir", help="Créer un dossier")
    p_mkdir.add_argument("root")
    p_mkdir.add_argument("path", help="Chemin relatif à la racine, ex. « Privé/Vélo/2027 »")
    p_mkdir.add_argument("--parents", action="store_true", help="Créer aussi les dossiers parents")
    p_upload = sub.add_parser("upload", help="Ajouter des fichiers GPX")
    p_upload.add_argument("root")
    p_upload.add_argument("folder", help="Dossier de destination, relatif à la racine")
    p_upload.add_argument("files", nargs="+")
    p_upload.add_argument("--tag", action="append", default=[], help="Étiquette à ajouter (répétable)")
    args = parser.parse_args(argv)

    if args.command == "mkdir":
        try:
            path = create_folder(args.root, args.path, parents=args.parents)
        except (FileOperationError, OSError) as e:
            print(f"Erreur : {e}", file=sys.stderr)
            return 1
        print(f"Dossier créé : {os.path.relpath(path, args.root)}")
        return 0

    status = 0
    for file in args.files:
        try:
            with open(file, "rb") as f:
                data = f.read(MAX_UPLOAD_BYTES + 1)
            result = save_upload(args.root, args.folder, os.path.basename(file), data, tags=args.tag)
        except (FileOperationError, OSError) as e:
            print(f"Refusé : {file} — {e}", file=sys.stderr)
            status = 1
            continue
        note = " (renommé : le nom existait déjà)" if result.renamed else ""
        print(f"Ajouté : {os.path.relpath(result.path, args.root)}{note}"
              + (f" [{', '.join(result.tags)}]" if result.tags else ""))
        if result.warning:
            print(f"  Attention : {result.warning}", file=sys.stderr)
    return status


if __name__ == "__main__":
    sys.exit(main())
