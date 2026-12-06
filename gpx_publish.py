#!/usr/bin/env python3
# gpx_publish.py — Publication d'une copie anonymisée d'un fichier GPX dans le dossier Public
"""
L'original n'est jamais modifié : une copie anonymisée est créée dans <racine>/Public/.

Anonymisation par liste blanche : un nouveau GPX est construit en ne recopiant que ce qui est
explicitement autorisé ; tout le reste (horaires, fréquence cardiaque, cadence, vitesse,
précision GPS, auteur, liens, commentaires, extensions inconnues…) est donc écarté, y compris
des données qu'on ne saurait pas encore identifier.

Conservé :
  - en-tête : nom, description, étiquettes (<keywords>) ; logiciel d'origine remplacé par « Geocoucou » ;
  - traces et routes : nom, description, type ; points : latitude, longitude, altitude
    (et nom/symbole des points de route) ;
  - waypoints : position, altitude, nom, description, symbole, icône/couleur OsmAnd.
Option trim_m : retire les trim_m premiers et derniers mètres de chaque trace et route, ainsi
que les waypoints situés à moins de trim_m de ces extrémités (pour ne pas révéler un domicile).

Usage :
  python gpx_publish.py TRACE.gpx --root RACINE [--to "Fait Maison/Cyclo-Route"] [--trim 300]
                        [--name "Nouveau nom.gpx"] [--no-description] [--replace] [--dry-run]
"""
import argparse
import copy
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import gpxpy
import gpxpy.gpx as G

from gpx_files import FileOperationError, resolve_folder, validate_gpx_filename, validate_name
from gpx_index import PUBLIC_FOLDER

CREATOR = "Geocoucou"
# Extensions de waypoint conservées (nom local de la balise) : apparence dans OsmAnd
WAYPOINT_EXTENSIONS = {"icon", "background", "color"}


class PublishError(Exception):
    """La publication a été refusée ; rien n'a été écrit"""


@dataclass
class PublishOptions:
    trim_m: float = 0.0                  # Mètres retirés au début et à la fin des traces/routes
    keep_description: bool = True        # Descriptions (fichier, traces, waypoints)


@dataclass
class PublishResult:
    source: str
    destination: str
    replaced: bool = False
    written: bool = False
    removed: Dict[str, int] = field(default_factory=dict)   # Ce qui a été écarté, par catégorie
    kept_texts: List[str] = field(default_factory=list)      # Descriptions publiées, à relire

    def summary(self) -> str:
        if not self.removed:
            return "rien à retirer"
        return ", ".join(f"{label} : {n}" for label, n in self.removed.items())


# ---------------------------------------------------------------------------------------------
# Anonymisation
# ---------------------------------------------------------------------------------------------


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _namespace(tag: str) -> Optional[str]:
    return tag[1:].split("}", 1)[0] if tag.startswith("{") else None


def _trim_range(points, trim_m: float) -> Tuple[int, int]:
    """Indices [début, fin[ des points conservés après retrait de trim_m mètres à chaque extrémité"""
    if trim_m <= 0 or len(points) < 2:
        return 0, len(points)
    cumulative = [0.0]
    for previous, point in zip(points, points[1:]):
        cumulative.append(cumulative[-1] + (point.distance_2d(previous) or 0.0))
    total = cumulative[-1]
    start = next((i for i, d in enumerate(cumulative) if d >= trim_m), len(points))
    end = next((i + 1 for i in range(len(points) - 1, -1, -1) if cumulative[i] <= total - trim_m), 0)
    return (start, end) if end - start >= 2 else (0, 0)


def anonymize(source: G.GPX, options: PublishOptions = PublishOptions()) -> Tuple[G.GPX, Dict[str, int]]:
    """Construit un nouveau GPX ne contenant que les données autorisées.

    Retourne (GPX anonymisé, compteurs de ce qui a été écarté).
    """
    removed: Dict[str, int] = {}

    def count(label: str, n: int = 1) -> None:
        if n:
            removed[label] = removed.get(label, 0) + n

    def desc(text: Optional[str]) -> Optional[str]:
        if text and not options.keep_description:
            count("descriptions")
            return None
        return text

    out = G.GPX()
    out.creator = CREATOR
    out.name = source.name
    out.description = desc(source.description)
    out.keywords = source.keywords
    if source.creator and source.creator != CREATOR:
        count("logiciel d'origine")
    count("date du fichier", int(source.time is not None))
    count("auteur", int(bool(source.author_name or source.author_email or source.author_link)))
    count("liens", int(bool(source.link)))
    count("extensions de l'en-tête", len(source.extensions or []) + len(source.metadata_extensions or []))

    endpoints: List[Tuple[G.GPXTrackPoint, G.GPXTrackPoint]] = []  # Extrémités d'origine

    def copy_points(points, make_point, label: str):
        start, end = _trim_range(points, options.trim_m)
        if points:
            endpoints.append((points[0], points[-1]))
        count(f"points retirés aux extrémités ({label})", len(points) - (end - start))
        kept = []
        for p in points[start:end]:
            kept.append(make_point(p))
            count("horaires", int(p.time is not None))
            count("extensions de points (fréquence cardiaque, cadence, température…)",
                  int(bool(p.extensions)))
            count("vitesse, cap, précision GPS", int(any(getattr(p, a, None) is not None for a in (
                "speed", "course", "satellites", "horizontal_dilution", "vertical_dilution",
                "position_dilution", "type_of_gpx_fix", "age_of_dgps_data", "dgps_id"))))
        return kept

    for track in source.tracks:
        new_track = G.GPXTrack(name=track.name, description=desc(track.description))
        new_track.type = track.type
        count("commentaires", int(bool(track.comment)))
        count("liens", int(bool(track.link)))
        count("extensions de traces", len(track.extensions or []))
        for segment in track.segments:
            points = copy_points(
                segment.points,
                lambda p: G.GPXTrackPoint(p.latitude, p.longitude, elevation=p.elevation), "traces")
            count("extensions de segments", len(segment.extensions or []))
            if points:
                new_segment = G.GPXTrackSegment()
                new_segment.points = points
                new_track.segments.append(new_segment)
        if new_track.segments:
            out.tracks.append(new_track)

    for route in source.routes:
        new_route = G.GPXRoute(name=route.name, description=desc(route.description))
        new_route.type = route.type
        count("commentaires", int(bool(route.comment)))
        count("liens", int(bool(route.link)))
        count("extensions de routes", len(route.extensions or []))
        new_route.points = copy_points(
            route.points,
            lambda p: G.GPXRoutePoint(p.latitude, p.longitude, elevation=p.elevation,
                                      name=p.name, symbol=p.symbol), "routes")
        if new_route.points:
            out.routes.append(new_route)

    namespaces = {}
    for wpt in source.waypoints:
        if options.trim_m > 0 and any(
                wpt.distance_2d(a) is not None and wpt.distance_2d(a) < options.trim_m
                for pair in endpoints for a in pair):
            count("waypoints proches des extrémités")
            continue
        new_wpt = G.GPXWaypoint(wpt.latitude, wpt.longitude, elevation=wpt.elevation, name=wpt.name,
                                description=desc(wpt.description), symbol=wpt.symbol)
        new_wpt.type = wpt.type
        count("horaires", int(wpt.time is not None))
        count("commentaires", int(bool(wpt.comment)))
        count("liens", int(bool(wpt.link)))
        kept_ext = []
        for ext in wpt.extensions or []:
            if _local(ext.tag) in WAYPOINT_EXTENSIONS and len(ext) == 0:
                kept_ext.append(copy.deepcopy(ext))
                ns = _namespace(ext.tag)
                if ns:
                    prefix = next((k for k, v in (source.nsmap or {}).items() if v == ns and k != "defaultns"),
                                  f"ns{len(namespaces)}")
                    namespaces[prefix] = ns
            else:
                count("extensions de waypoints")
        new_wpt.extensions = kept_ext
        out.waypoints.append(new_wpt)

    out.nsmap = namespaces
    return out, removed


def published_texts(gpx: G.GPX) -> List[str]:
    """Textes libres qui seront publiés (descriptions) : à relire, ils peuvent contenir
    des informations personnelles (prénoms, adresses…)"""
    texts = [("Fichier", gpx.description)]
    texts += [(f"Trace « {t.name or ''} »", t.description) for t in gpx.tracks]
    texts += [(f"Route « {r.name or ''} »", r.description) for r in gpx.routes]
    texts += [(f"Waypoint « {w.name or ''} »", w.description) for w in gpx.waypoints]
    return [f"{label} : {' '.join(text.split())}" for label, text in texts if text and text.strip()]


def _verify(xml: str, anonymized: G.GPX) -> None:
    """Relit le résultat et contrôle qu'il ne contient que ce qui est autorisé"""
    try:
        root = ET.fromstring(xml.encode("utf-8"))
        reread = gpxpy.parse(xml)
    except Exception as e:
        raise PublishError(f"Le fichier anonymisé ne se relit pas : {e}") from e
    forbidden = {"time", "author", "email", "link", "cmt", "src", "copyright", "speed", "course",
                 "sat", "hdop", "vdop", "pdop", "fix", "ageofdgpsdata", "dgpsid"}
    parents = {child: parent for parent in root.iter() for child in parent}
    for elem in root.iter():
        name = _local(elem.tag)
        if name in forbidden:
            raise PublishError(f"Donnée non autorisée dans le résultat : <{name}>")
        if name == "extensions":
            # Seules les extensions d'apparence des waypoints sont admises
            if _local(parents[elem].tag) != "wpt" or any(_local(c.tag) not in WAYPOINT_EXTENSIONS for c in elem):
                raise PublishError("Extension non autorisée dans le résultat")
    if reread.creator != CREATOR:
        raise PublishError("Logiciel d'origine non remplacé")

    def coords(g):
        return ([[(p.latitude, p.longitude, p.elevation) for s in t.segments for p in s.points] for t in g.tracks],
                [[(p.latitude, p.longitude, p.elevation) for p in r.points] for r in g.routes],
                [(w.latitude, w.longitude, w.name) for w in g.waypoints])
    def close(a, b) -> bool:
        """Égalité à 1e-9 près : gpxpy arrondit à 10 décimales les nombres très proches de 0
        (longitudes près du méridien de Greenwich) pour éviter la notation scientifique."""
        if isinstance(a, (list, tuple)):
            return isinstance(b, (list, tuple)) and len(a) == len(b) and all(map(close, a, b))
        if isinstance(a, float) and isinstance(b, float):
            return abs(a - b) <= 1e-9
        return a == b

    if not close(coords(reread), coords(anonymized)):
        raise PublishError("Les coordonnées relues ne correspondent pas")


# ---------------------------------------------------------------------------------------------
# Publication
# ---------------------------------------------------------------------------------------------


def _is_our_publication(path: str) -> bool:
    """Vrai si le fichier a été produit par cette publication (creator="Geocoucou")"""
    try:
        for _, elem in ET.iterparse(path, events=("start",)):
            return elem.get("creator") == CREATOR
    except ET.ParseError:
        return False
    return False


def public_destination(root: str, to: str, filename: str) -> str:
    """Chemin de destination sous <racine>/Public, sans possibilité d'en sortir
    (mêmes règles de nommage que l'upload : voir gpx_files)"""
    if "/" in filename or "\\" in filename:
        raise PublishError(f"Nom de fichier invalide : {filename}")
    try:
        name = validate_gpx_filename(filename)
        parts = [p for p in to.replace("\\", "/").split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise FileOperationError(f"Dossier de destination invalide : {to}")
        parts = [validate_name(p, "Nom de dossier") for p in parts]
        folder = resolve_folder(root, "/".join([PUBLIC_FOLDER] + parts), must_exist=False)
    except FileOperationError as e:
        raise PublishError(str(e)) from e
    return os.path.join(folder, name)


def publish(source: str, root: str, to: str = "", name: Optional[str] = None,
            options: PublishOptions = PublishOptions(), replace: bool = False,
            dry_run: bool = False) -> PublishResult:
    """Crée une copie anonymisée de source dans <racine>/Public/<to>/<name>.

    Refuse d'écraser un fichier existant, sauf replace=True et s'il s'agit d'une publication
    précédente (creator="Geocoucou") : un fichier déposé à la main n'est jamais remplacé.
    """
    source = os.path.abspath(source)
    destination = public_destination(root, to, name or os.path.basename(source))
    if os.path.realpath(source) == destination:
        raise PublishError("La source et la destination sont le même fichier")

    try:
        with open(source, "r", encoding="utf-8-sig") as f:
            original = gpxpy.parse(f)
    except Exception as e:
        raise PublishError(f"Fichier source illisible : {e}") from e

    anonymized, removed = anonymize(original, options)
    if not (anonymized.tracks or anonymized.routes or anonymized.waypoints):
        raise PublishError("Rien à publier après anonymisation (trace trop courte pour la coupe demandée ?)")
    xml = anonymized.to_xml(version="1.1")
    _verify(xml, anonymized)

    result = PublishResult(source=source, destination=destination, removed=removed,
                           kept_texts=published_texts(anonymized))
    if os.path.exists(destination):
        if not replace:
            raise PublishError(f"Le fichier existe déjà : {destination} (option replace pour le remplacer)")
        if not _is_our_publication(destination):
            raise PublishError(f"{destination} n'a pas été publié par {CREATOR} : il ne sera pas remplacé")
        result.replaced = True
    if dry_run:
        return result

    folder = os.path.dirname(destination)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".", suffix=".gpx.tmp")
    try:
        # mkstemp crée le fichier lisible par son seul propriétaire : permissions habituelles
        # (valeur fixe : lire le umask le modifierait un instant pour tout le processus)
        os.chmod(tmp, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(xml)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(destination) and not result.replaced:
            raise PublishError(f"Le fichier existe déjà : {destination}")
        os.replace(tmp, destination)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    result.written = True
    return result


def anonymize_file(input_path: str, output_path: str, options: PublishOptions = PublishOptions(),
                   overwrite: bool = False) -> Dict[str, int]:
    """Anonymise un fichier vers un autre chemin quelconque (utilisé par clean_gpx.py)"""
    if os.path.abspath(input_path) == os.path.abspath(output_path):
        raise PublishError("Le fichier de sortie doit être différent de l'original")
    if os.path.exists(output_path) and not overwrite:
        raise PublishError(f"Le fichier existe déjà : {output_path}")
    with open(input_path, "r", encoding="utf-8-sig") as f:
        anonymized, removed = anonymize(gpxpy.parse(f), options)
    xml = anonymized.to_xml(version="1.1")
    _verify(xml, anonymized)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(xml)
    return removed


# ---------------------------------------------------------------------------------------------
# Ligne de commande
# ---------------------------------------------------------------------------------------------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Publie une copie anonymisée d'un GPX dans le dossier Public")
    parser.add_argument("source", help="Fichier GPX à publier (jamais modifié)")
    parser.add_argument("--root", default=os.environ.get("GPX_ROOT_FOLDER"),
                        help="Dossier racine (par défaut : variable GPX_ROOT_FOLDER)")
    parser.add_argument("--to", default="", help="Sous-dossier de Public/ (créé si besoin)")
    parser.add_argument("--name", help="Nom du fichier publié (par défaut : celui de la source)")
    parser.add_argument("--trim", type=float, default=0.0, metavar="MÈTRES",
                        help="Retirer ces mètres au début et à la fin des traces")
    parser.add_argument("--no-description", action="store_true", help="Retirer les descriptions")
    parser.add_argument("--replace", action="store_true",
                        help="Remplacer une publication précédente du même nom")
    parser.add_argument("--dry-run", action="store_true", help="Montrer ce qui serait fait, sans écrire")
    args = parser.parse_args(argv)
    if not args.root:
        parser.error("indiquer --root ou définir GPX_ROOT_FOLDER")

    options = PublishOptions(trim_m=args.trim, keep_description=not args.no_description)
    try:
        result = publish(args.source, args.root, args.to, args.name, options,
                         replace=args.replace, dry_run=args.dry_run)
    except (PublishError, OSError) as e:
        print(f"Erreur : {e} — rien n'a été écrit.", file=sys.stderr)
        return 1
    action = "Serait publié" if args.dry_run else ("Remplacé" if result.replaced else "Publié")
    print(f"{action} : {os.path.relpath(result.destination, args.root)}")
    print(f"Retiré : {result.summary()}")
    if result.kept_texts:
        print(f"Descriptions publiées ({len(result.kept_texts)}) — à relire, --no-description pour les retirer :")
        for text in result.kept_texts[:10]:
            print(f"  {text[:120]}")
        if len(result.kept_texts) > 10:
            print(f"  … et {len(result.kept_texts) - 10} autre(s)")
    print("L'original n'a pas été modifié.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
