#!/usr/bin/env python3
# gpx_tags.py — Lecture et écriture sûre des étiquettes d'un fichier GPX
"""
Les étiquettes sont stockées dans le champ standard du format GPX :
  - GPX 1.1 : <gpx><metadata><keywords>rando, Alpes</keywords></metadata>
  - GPX 1.0 : <gpx><keywords>rando, Alpes</keywords>
Le fichier reste ainsi autonome et lisible par d'autres logiciels.

Garanties de l'écriture :
  - seul le texte du nœud <keywords> est inséré ou remplacé : le reste du fichier
    est conservé octet pour octet (mise en forme, namespaces, extensions inconnues…) ;
  - le résultat est relu et comparé à l'original (traces, points, waypoints, extensions)
    avant de remplacer quoi que ce soit ;
  - le remplacement est atomique (fichier temporaire puis renommage) ;
  - avant la toute première modification, l'original est copié dans
    <dossier>/.gpx_originals/<nom>.gpx.orig ; cette copie n'est jamais écrasée.

Usage en ligne de commande :
  python gpx_tags.py show  trace.gpx
  python gpx_tags.py add   trace.gpx rando Alpes
  python gpx_tags.py remove trace.gpx Alpes
  python gpx_tags.py set   trace.gpx triathlon "Lac d'Annecy"
"""
import argparse
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from typing import Iterable, List, Optional, Tuple
from xml.sax.saxutils import escape

import gpxpy

BACKUP_DIR_NAME = ".gpx_originals"
BACKUP_SUFFIX = ".orig"
SEPARATOR = ", "


class TagWriteError(Exception):
    """L'écriture des étiquettes a été refusée ; le fichier d'origine n'a pas été modifié"""


# ---------------------------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------------------------


def parse_keywords(text: Optional[str]) -> List[str]:
    """Découpe un champ <keywords> (séparé par des virgules) en liste d'étiquettes"""
    return normalize_tags([text]) if text else []


def normalize_tags(tags: Iterable[str]) -> List[str]:
    """Nettoie une liste d'étiquettes : découpe sur les virgules, espaces superflus retirés,
    doublons supprimés sans tenir compte de la casse (la première écriture est gardée)."""
    result: List[str] = []
    seen = set()
    for tag in tags:
        for part in (tag or "").split(","):
            clean = " ".join(part.split())
            if clean and clean.casefold() not in seen:
                seen.add(clean.casefold())
                result.append(clean)
    return result


# ---------------------------------------------------------------------------------------------
# Lecture
# ---------------------------------------------------------------------------------------------


def read_tags(path: str) -> List[str]:
    """Étiquettes d'un fichier GPX"""
    with open(path, "r", encoding="utf-8-sig") as f:
        return parse_keywords(gpxpy.parse(f).keywords)


def read_tags_fast(path: str) -> List[str]:
    """Étiquettes d'un fichier GPX, en ne lisant que son en-tête (bien plus rapide que
    read_tags sur les grosses traces). Repli sur read_tags si l'en-tête est inhabituel."""
    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    stack: List[str] = []
    try:
        for event, elem in ET.iterparse(path, events=("start", "end")):
            name = local(elem.tag)
            if event == "start":
                if name in ("wpt", "rte", "trk"):
                    break  # Fin de l'en-tête : pas d'étiquettes
                stack.append(name)
                continue
            stack.pop()
            # GPX 1.1 : gpx/metadata/keywords ; GPX 1.0 : gpx/keywords
            if name == "keywords" and stack in (["gpx", "metadata"], ["gpx"]):
                return parse_keywords(elem.text)
            if name == "metadata":
                return []  # Métadonnées lues entièrement, sans <keywords>
    except ET.ParseError:
        return read_tags(path)
    return []


# ---------------------------------------------------------------------------------------------
# Modification ciblée du texte XML
# ---------------------------------------------------------------------------------------------

_ROOT_RE = re.compile(r"<(?P<prefix>[A-Za-z_][\w.-]*:)?gpx\b(?P<attrs>[^>]*)>")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_ENCODING_RE = re.compile(r"""^\s*<\?xml[^>]*encoding\s*=\s*["']([^"']+)["']""")


def _mask_comments(text: str) -> str:
    """Remplace les commentaires par des espaces (même longueur) pour que les recherches les ignorent"""
    return _COMMENT_RE.sub(lambda m: " " * len(m.group(0)), text)


def _line_indent(text: str, pos: int) -> str:
    """Indentation de la ligne contenant pos (si pos n'est précédé que d'espaces sur sa ligne)"""
    line_start = text.rfind("\n", 0, pos) + 1
    before = text[line_start:pos]
    return before if before.strip() == "" else ""


def _compute_edit(text: str, tags: List[str]) -> Tuple[int, int, str]:
    """Calcule la modification à apporter : (début, fin, texte de remplacement).

    Le nouveau contenu est text[:début] + remplacement + text[fin:].
    """
    masked = _mask_comments(text)
    root = _ROOT_RE.search(masked)
    if not root:
        raise TagWriteError("Élément racine <gpx> introuvable")
    if root.group("attrs").rstrip().endswith("/"):
        raise TagWriteError("Fichier GPX vide (<gpx/>)")
    p = root.group("prefix") or ""
    version_match = re.search(r"""\bversion\s*=\s*["']([^"']+)["']""", root.group("attrs"))
    version = version_match.group(1) if version_match else "1.1"
    newline = "\r\n" if "\r\n" in text else "\n"
    keywords_text = escape(SEPARATOR.join(tags))
    keywords_el = f"<{p}keywords>{keywords_text}</{p}keywords>"
    body_start = root.end()

    def find_keywords(start: int, end: int) -> Optional[Tuple[int, int]]:
        """Position d'un <keywords>…</keywords> ou <keywords/> entre start et end"""
        m = re.compile(rf"<{re.escape(p)}keywords\b[^>]*?(/>|>.*?</{re.escape(p)}keywords\s*>)",
                       re.DOTALL).search(masked, start, end)
        return (m.start(), m.end()) if m else None

    def remove(span: Tuple[int, int]) -> Tuple[int, int, str]:
        # Retire aussi l'indentation et le saut de ligne qui précèdent, si la balise est seule sur sa ligne
        start, end = span
        indent = _line_indent(text, start)
        if indent or (start > 0 and text[start - 1] == "\n"):
            start -= len(indent)
            if text[max(0, start - 2):start] == "\r\n":
                start -= 2
            elif start > 0 and text[start - 1] == "\n":
                start -= 1
        return start, end, ""

    def insert_before(pos: int, sibling_indent: Optional[str] = None) -> Tuple[int, int, str]:
        """Insère <keywords> avant pos ; sibling_indent force l'indentation (cas d'une balise fermante)"""
        indent = _line_indent(text, pos)
        if indent or (pos > 0 and text[pos - 1] == "\n"):
            # La balise suivante est seule sur sa ligne : on insère une nouvelle ligne
            line_start = pos - len(indent)
            own_indent = indent if sibling_indent is None else sibling_indent
            return line_start, line_start, f"{own_indent}{keywords_el}{newline}"
        return pos, pos, keywords_el

    if version.startswith("1.0"):
        # GPX 1.0 : <keywords> est un enfant direct de <gpx>, placé avant bounds/wpt/rte/trk
        header_end_m = re.compile(rf"<{re.escape(p)}(bounds|wpt|rte|trk|extensions)\b|</{re.escape(p)}gpx\s*>").search(
            masked, body_start)
        header_end = header_end_m.start() if header_end_m else len(text)
        existing = find_keywords(body_start, header_end)
        if existing:
            return remove(existing) if not tags else (existing[0], existing[1], keywords_el)
        if not tags:
            return body_start, body_start, ""
        return insert_before(header_end)

    # GPX 1.1 : <keywords> est dans <metadata>, qui doit être le premier enfant de <gpx>
    metadata_re = re.compile(rf"<{re.escape(p)}metadata\b[^>]*?(/>|>(?P<inner>.*?)</{re.escape(p)}metadata\s*>)",
                             re.DOTALL)
    first_child = re.compile(r"<(?![!?/])").search(masked, body_start)
    metadata = metadata_re.match(masked, first_child.start()) if first_child else None

    if metadata is None:
        if re.compile(rf"<{re.escape(p)}metadata\b").search(masked, body_start):
            raise TagWriteError("<metadata> n'est pas le premier élément du fichier (GPX non conforme)")
        if not tags:
            return body_start, body_start, ""
        child_indent = _line_indent(text, first_child.start()) if first_child else "  "
        block = (f"{newline}{child_indent}<{p}metadata>{newline}{child_indent * 2 or '  '}{keywords_el}"
                 f"{newline}{child_indent}</{p}metadata>")
        return body_start, body_start, block

    if metadata.group(1) == "/>":  # <metadata/>
        if not tags:
            return body_start, body_start, ""
        return metadata.start(), metadata.end(), f"<{p}metadata>{keywords_el}</{p}metadata>"

    inner_start, inner_end = metadata.start("inner"), metadata.end("inner")
    # Ne pas chercher dans les <extensions> des métadonnées
    ext = re.compile(rf"<{re.escape(p)}extensions\b").search(masked, inner_start, inner_end)
    search_end = ext.start() if ext else inner_end
    existing = find_keywords(inner_start, search_end)
    if existing:
        return remove(existing) if not tags else (existing[0], existing[1], keywords_el)
    if not tags:
        return body_start, body_start, ""
    # Ordre imposé par le schéma : … time, keywords, bounds, extensions
    anchor = re.compile(rf"<{re.escape(p)}(bounds|extensions)\b").search(masked, inner_start, inner_end)
    if anchor:
        return insert_before(anchor.start())
    # Insertion avant </metadata> : même indentation que les autres enfants de <metadata>
    first_inner = re.compile(r"<(?![!?/])").search(masked, inner_start, inner_end)
    sibling_indent = (_line_indent(text, first_inner.start()) if first_inner
                      else _line_indent(text, metadata.start()) + "  ")
    return insert_before(inner_end, sibling_indent)


# ---------------------------------------------------------------------------------------------
# Vérification
# ---------------------------------------------------------------------------------------------


def _extensions_signature(extensions) -> list:
    return [ET.tostring(e) for e in (extensions or [])]


def _point_signature(pt) -> tuple:
    return (pt.latitude, pt.longitude, pt.elevation, pt.time, pt.name, pt.symbol,
            pt.description, pt.comment, pt.type, _extensions_signature(pt.extensions))


def _gpx_signature(gpx) -> tuple:
    """Tout le contenu significatif d'un GPX, sauf les étiquettes"""
    return (
        gpx.version, gpx.creator, gpx.name, gpx.description, gpx.author_name, gpx.author_email,
        gpx.time, gpx.link, gpx.copyright_author,
        (gpx.bounds.min_latitude, gpx.bounds.max_latitude, gpx.bounds.min_longitude,
         gpx.bounds.max_longitude) if gpx.bounds else None,
        _extensions_signature(gpx.extensions),
        _extensions_signature(getattr(gpx, "metadata_extensions", None)),
        [(t.name, t.description, t.comment, t.type, t.number, _extensions_signature(t.extensions),
          [([_point_signature(p) for p in s.points], _extensions_signature(s.extensions))
           for s in t.segments])
         for t in gpx.tracks],
        [(r.name, r.description, r.comment, r.type, r.number, _extensions_signature(r.extensions),
          [_point_signature(p) for p in r.points])
         for r in gpx.routes],
        [_point_signature(w) for w in gpx.waypoints],
    )


def _verify(before, modified: str, expected_tags: List[str]) -> None:
    """Vérifie que seul le champ des étiquettes a changé (before : original déjà lu par gpxpy)"""
    try:
        ET.fromstring(modified.encode("utf-8"))  # XML bien formé (gpxpy retouche le texte avant lecture)
        after = gpxpy.parse(modified)
    except Exception as e:
        raise TagWriteError(f"Le fichier modifié ne se relit pas correctement : {e}") from e
    if _gpx_signature(before) != _gpx_signature(after):
        raise TagWriteError("Le contenu du fichier modifié diffère de l'original (hors étiquettes)")
    if parse_keywords(after.keywords) != expected_tags:
        raise TagWriteError("Les étiquettes relues ne correspondent pas à celles demandées")


# ---------------------------------------------------------------------------------------------
# Écriture
# ---------------------------------------------------------------------------------------------


def backup_path(path: str) -> str:
    """Emplacement de la copie de l'original"""
    folder, name = os.path.split(os.path.abspath(path))
    return os.path.join(folder, BACKUP_DIR_NAME, name + BACKUP_SUFFIX)


def _backup_original(path: str, raw: bytes) -> None:
    """Copie l'original avant sa première modification (jamais écrasée ensuite)"""
    dest = backup_path(path)
    if os.path.exists(dest):
        return
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "xb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    shutil.copystat(path, dest)


def write_tags(path: str, tags: Iterable[str], backup: bool = True) -> bool:
    """Remplace les étiquettes d'un fichier GPX.

    Retourne True si le fichier a été modifié, False si les étiquettes étaient déjà celles-là.
    Lève TagWriteError (fichier intact) si l'écriture ne peut pas être faite sans risque.
    """
    tags = normalize_tags(tags)
    stat_before = os.stat(path)
    with open(path, "rb") as f:
        raw = f.read()

    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw[3:].decode("utf-8") if bom else raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise TagWriteError("Le fichier n'est pas encodé en UTF-8") from e
    declared = _ENCODING_RE.match(text)
    if declared and declared.group(1).lower().replace("_", "-") not in ("utf-8", "utf8"):
        raise TagWriteError(f"Encodage {declared.group(1)} non pris en charge (UTF-8 uniquement)")

    try:
        original_gpx = gpxpy.parse(text)
    except Exception as e:
        raise TagWriteError(f"Fichier GPX illisible : {e}") from e
    if parse_keywords(original_gpx.keywords) == tags:
        return False

    start, end, replacement = _compute_edit(text, tags)
    modified = text[:start] + replacement + text[end:]
    _verify(original_gpx, modified, tags)

    if backup:
        _backup_original(path, raw)

    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=folder, prefix=".", suffix=".gpx.tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write((b"\xef\xbb\xbf" if bom else b"") + modified.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        shutil.copymode(path, tmp_path)
        # Dernière vérification : le fichier n'a pas été modifié par ailleurs entre-temps
        stat_now = os.stat(path)
        if (stat_now.st_mtime_ns, stat_now.st_size) != (stat_before.st_mtime_ns, stat_before.st_size):
            raise TagWriteError("Le fichier a été modifié pendant l'opération")
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise
    return True


def add_tags(path: str, tags: Iterable[str]) -> bool:
    """Ajoute des étiquettes à celles existantes"""
    return write_tags(path, read_tags(path) + list(tags))


def remove_tags(path: str, tags: Iterable[str]) -> bool:
    """Retire des étiquettes (sans tenir compte de la casse)"""
    to_remove = {t.casefold() for t in normalize_tags(tags)}
    return write_tags(path, [t for t in read_tags(path) if t.casefold() not in to_remove])


# ---------------------------------------------------------------------------------------------
# Ligne de commande
# ---------------------------------------------------------------------------------------------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Étiquettes d'un fichier GPX (<metadata><keywords>)")
    parser.add_argument("action", choices=["show", "add", "remove", "set"])
    parser.add_argument("file", help="Fichier GPX")
    parser.add_argument("tags", nargs="*", help="Étiquettes (séparées par des espaces ou des virgules)")
    args = parser.parse_args(argv)

    try:
        if args.action == "show":
            changed = None
        elif args.action == "add":
            changed = add_tags(args.file, args.tags)
        elif args.action == "remove":
            changed = remove_tags(args.file, args.tags)
        else:
            changed = write_tags(args.file, args.tags)
    except (TagWriteError, OSError) as e:
        print(f"Erreur : {e} — le fichier n'a pas été modifié.", file=sys.stderr)
        return 1

    if changed is False:
        print("Aucun changement.")
    elif changed:
        print(f"Étiquettes enregistrées (original sauvegardé dans {backup_path(args.file)}).")
    print("Étiquettes :", SEPARATOR.join(read_tags(args.file)) or "(aucune)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
