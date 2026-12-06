# gpx_core.py — Logique métier GPX, indépendante de toute interface (Streamlit, Flask, CLI)
"""
Lecture des fichiers GPX, calcul des statistiques, simplification des traces,
profil d'altitude, arborescence des dossiers, correspondance icônes → emojis,
géocodage et export CSV.

Ce module ne doit importer ni Streamlit ni Folium : il est destiné à être
réutilisé tel quel par une future interface Flask.
"""
import csv
import json
import logging
import math
import os
from dataclasses import dataclass, field
from datetime import timezone
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import gpxpy
import gpxpy.gpx
import requests

from gpx_tags import parse_keywords

logger = logging.getLogger(__name__)

LatLon = Tuple[float, float]

# Tolérance de simplification des traces pour l'affichage (en mètres)
DEFAULT_SIMPLIFY_TOLERANCE_M = 10.0

# Seuil de lissage du dénivelé (en mètres) : 5 m élimine l'essentiel du bruit des altimètres
# barométriques ; les altitudes issues du seul GPS (téléphone) restent surestimées.
ELEVATION_HYSTERESIS_M = 5.0

DEFAULT_ICON_MAPPING = {'waypoint': '📍', 'poi': '📍', 'marker': '📍'}
DEFAULT_EMOJI = "📍"

# ---------------------------------------------------------------------------------------------
# Structures de données
# ---------------------------------------------------------------------------------------------
# Les objets gpxpy complets ne sont pas conservés : seules les données utiles à l'affichage
# (géométrie simplifiée, statistiques) sont gardées, ce qui réduit fortement la mémoire.


Bounds = Tuple[float, float, float, float]  # (min_lat, min_lon, max_lat, max_lon)


@dataclass
class TrackData:
    """Données d'un segment de trace GPX"""
    file_path: str                       # Identifiant unique du fichier GPX
    folder_path: str
    name: str
    geometry: List[LatLon]               # Points simplifiés (lat, lon) pour l'affichage
    length: float                        # Longueur 3D en mètres
    elevation_gain: float                # Dénivelé positif en mètres
    start_time: Optional[str] = None     # ISO 8601 UTC (« 2025-07-01T08:00:00Z »)
    end_time: Optional[str] = None
    keywords: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)  # Étiquettes du fichier (<keywords>)
    description: Optional[str] = None
    elevation_loss: float = 0.0          # Dénivelé négatif en mètres (valeur positive)
    min_elevation: Optional[float] = None
    max_elevation: Optional[float] = None
    point_count: int = 0                 # Nombre de points d'origine (avant simplification)
    bounds: Optional[Bounds] = None      # Emprise calculée sur tous les points

    @property
    def start(self) -> Optional[LatLon]:
        return self.geometry[0] if self.geometry else None


@dataclass
class RouteData:
    """Données d'une route GPX"""
    file_path: str
    folder_path: str
    name: str
    geometry: List[LatLon]
    length: float
    keywords: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)  # Étiquettes du fichier (<keywords>)
    elevation_gain: float = 0.0
    elevation_loss: float = 0.0
    min_elevation: Optional[float] = None
    max_elevation: Optional[float] = None
    point_count: int = 0
    bounds: Optional[Bounds] = None

    @property
    def start(self) -> Optional[LatLon]:
        return self.geometry[0] if self.geometry else None


@dataclass
class WaypointData:
    """Données d'un waypoint GPX"""
    file_path: str
    folder_path: str
    name: str
    lat: float
    lon: float
    keywords: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)  # Étiquettes du fichier (<keywords>)
    icon: Optional[str] = None
    description: Optional[str] = None


@dataclass
class ElevationProfile:
    """Profil altitude/distance d'un fichier GPX"""
    distances_km: List[float]            # Distance cumulée de chaque point ayant une altitude
    elevations: List[float]              # Altitude correspondante (m)
    total_distance_km: float
    min_elevation: Optional[float]
    max_elevation: Optional[float]
    elevation_gain: float
    coords: List[LatLon] = field(default_factory=list)  # Position (lat, lon) de chaque point du profil

    @property
    def has_data(self) -> bool:
        return bool(self.elevations)


@dataclass
class ParsedFile:
    """Contenu analysé d'un fichier GPX"""
    file_path: str
    gpx_name: Optional[str]              # <metadata><name>
    description: Optional[str]
    creator: Optional[str]
    tags: List[str]
    tracks: List[TrackData]
    routes: List[RouteData]
    waypoints: List[WaypointData]


# ---------------------------------------------------------------------------------------------
# Fonctions utilitaires
# ---------------------------------------------------------------------------------------------


def extract_keywords(file_path: str) -> List[str]:
    """Extrait les mots-clés du chemin du fichier"""
    return [part.lower() for part in Path(file_path).parts if part and part not in ('/', '\\')]


def elevation_gain(elevations: Iterable[Optional[float]],
                   threshold_m: float = None) -> float:
    """Dénivelé positif cumulé, lissé (voir elevation_stats)"""
    return elevation_stats(elevations, threshold_m)[0]


def elevation_stats(elevations: Iterable[Optional[float]], threshold_m: float = None
                    ) -> Tuple[float, float, Optional[float], Optional[float]]:
    """(dénivelé positif, dénivelé négatif, altitude min, altitude max).

    Le dénivelé est lissé par hystérésis : une variation n'est comptée que lorsque
    l'altitude s'est éloignée d'au moins threshold_m mètres du dernier point de référence.
    Le bruit des mesures (quelques mètres d'oscillation) est ainsi ignoré, quel que soit
    l'espacement des points. threshold_m=0 donne le cumul brut. Les points sans altitude
    sont ignorés ; les altitudes min et max sont celles mesurées.
    """
    if threshold_m is None:
        threshold_m = ELEVATION_HYSTERESIS_M
    gain = loss = 0.0
    reference = lowest = highest = None
    for ele in elevations:
        if ele is None:
            continue
        lowest = ele if lowest is None else min(lowest, ele)
        highest = ele if highest is None else max(highest, ele)
        if reference is None:
            reference = ele
            continue
        diff = ele - reference
        if diff > 0 and diff >= threshold_m:
            gain += diff
            reference = ele
        elif diff < 0 and -diff >= threshold_m:
            loss -= diff
            reference = ele
    return gain, loss, lowest, highest


def coords_bounds(coords: List[LatLon]) -> Optional[Bounds]:
    """Emprise (min_lat, min_lon, max_lat, max_lon) d'une liste de points"""
    if not coords:
        return None
    lats = [c[0] for c in coords]
    lons = [c[1] for c in coords]
    return (min(lats), min(lons), max(lats), max(lons))


def iso_utc(dt) -> Optional[str]:
    """Date au format ISO 8601 UTC « AAAA-MM-JJTHH:MM:SSZ » (les dates sans fuseau sont
    considérées en UTC, comme l'impose la norme GPX) ; ce format se trie comme du texte."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def simplify_line(coords: List[LatLon], tolerance_m: float = DEFAULT_SIMPLIFY_TOLERANCE_M) -> List[LatLon]:
    """Simplifie une polyligne (algorithme de Douglas-Peucker, version itérative).

    Contrairement à l'échantillonnage « 1 point sur N », les virages sont conservés
    et les lignes droites allégées. La version itérative évite les dépassements de
    pile sur les très longues traces.
    """
    n = len(coords)
    if n < 3:
        return list(coords)

    # Projection équirectangulaire locale en mètres (précision suffisante à cette échelle)
    lat0 = math.radians(sum(c[0] for c in coords) / n)
    kx = 111_320.0 * math.cos(lat0)
    ky = 110_540.0
    xs = [c[1] * kx for c in coords]
    ys = [c[0] * ky for c in coords]

    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        start, end = stack.pop()
        if end - start < 2:
            continue
        dx = xs[end] - xs[start]
        dy = ys[end] - ys[start]
        seg_len = math.hypot(dx, dy)
        max_dist = -1.0
        max_idx = -1
        for i in range(start + 1, end):
            px = xs[i] - xs[start]
            py = ys[i] - ys[start]
            if seg_len == 0:  # Boucle : début et fin confondus
                dist = math.hypot(px, py)
            else:
                dist = abs(dy * px - dx * py) / seg_len
            if dist > max_dist:
                max_dist = dist
                max_idx = i
        if max_dist > tolerance_m:
            keep[max_idx] = True
            stack.append((start, max_idx))
            stack.append((max_idx, end))

    return [c for c, k in zip(coords, keep) if k]


def _clean(text: Optional[str]) -> Optional[str]:
    return text.strip() if text and text.strip() else None


def extract_waypoint_icon(waypoint: gpxpy.gpx.GPXWaypoint) -> Optional[str]:
    """Extrait l'icône d'un waypoint (<osmand:icon>, puis <sym> en extension, puis <sym>)"""
    extensions = getattr(waypoint, 'extensions', None) or []
    for wanted in ('icon', 'sym'):
        for ext in extensions:
            # gpxpy expose les balises sous la forme « {namespace}nom » : on compare le nom local
            local_name = (getattr(ext, 'tag', '') or '').rsplit('}', 1)[-1]
            if local_name == wanted:
                value = _clean(getattr(ext, 'text', None))
                if value:
                    return value
    return _clean(getattr(waypoint, 'symbol', None))


# ---------------------------------------------------------------------------------------------
# Icônes → emojis
# ---------------------------------------------------------------------------------------------


def _icon_mapping_path() -> str:
    return os.environ.get("ICON_MAPPING_FILE", "icon_mapping.json")


@lru_cache(maxsize=4)
def _load_icon_mapping_cached(path: str, mtime: float) -> Dict[str, str]:
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def load_icon_mapping() -> Dict[str, str]:
    """Charge le mapping des icônes (mis en cache, rechargé si le fichier change)"""
    path = _icon_mapping_path()
    try:
        mapping = _load_icon_mapping_cached(path, os.path.getmtime(path))
    except (OSError, ValueError) as e:
        logger.warning("Mapping d'icônes indisponible (%s) : %s", path, e)
        return DEFAULT_ICON_MAPPING
    return mapping or DEFAULT_ICON_MAPPING


def emoji_for_icon(icon: Optional[str], waypoint_name: str = "") -> str:
    """Convertit une icône GPX en emoji, en se rabattant sur le nom du waypoint"""
    mapping = load_icon_mapping()

    # 1. Priorité : l'icône GPX
    if icon:
        icon_clean = icon.lower().replace('_', ' ').replace('-', ' ').replace(',', ' ')
        for key, emoji in mapping.items():
            if key in icon_clean or icon_clean in key:
                return emoji

    # 2. Repli : les mots du nom du waypoint
    if waypoint_name:
        for word in waypoint_name.lower().split():
            clean_word = ''.join(c for c in word if c.isalnum())
            if not clean_word:
                continue
            for key, emoji in mapping.items():
                if clean_word == key or key in clean_word:
                    return emoji

    return DEFAULT_EMOJI


# ---------------------------------------------------------------------------------------------
# Bibliothèque GPX
# ---------------------------------------------------------------------------------------------


def parse_gpx_file(file_path: str,
                   simplify_tolerance_m: float = DEFAULT_SIMPLIFY_TOLERANCE_M) -> ParsedFile:
    """Lit et analyse un fichier GPX (lève une exception si le fichier est illisible)"""
    with open(file_path, 'r', encoding='utf-8-sig') as f:
        gpx = gpxpy.parse(f)

    folder_path = os.path.dirname(file_path)
    name = os.path.basename(file_path)
    keywords = extract_keywords(file_path)
    description = _clean(gpx.description)
    tags = parse_keywords(gpx.keywords)

    tracks: List[TrackData] = []
    for track in gpx.tracks:
        for segment in track.segments:
            if not segment.points:
                continue
            time_bounds = segment.get_time_bounds()
            coords = [(p.latitude, p.longitude) for p in segment.points]
            gain, loss, lowest, highest = elevation_stats(p.elevation for p in segment.points)
            tracks.append(TrackData(
                file_path=file_path,
                folder_path=folder_path,
                name=name,
                geometry=simplify_line(coords, simplify_tolerance_m),
                length=segment.length_3d(),
                elevation_gain=gain,
                elevation_loss=loss,
                min_elevation=lowest,
                max_elevation=highest,
                start_time=iso_utc(time_bounds.start_time),
                end_time=iso_utc(time_bounds.end_time),
                keywords=keywords, tags=tags,
                description=description,
                point_count=len(coords),
                bounds=coords_bounds(coords),
            ))

    routes: List[RouteData] = []
    for route in gpx.routes:
        if not route.points:
            continue
        length = sum(route.points[i].distance_3d(route.points[i - 1]) or 0.0
                     for i in range(1, len(route.points)))
        coords = [(p.latitude, p.longitude) for p in route.points]
        gain, loss, lowest, highest = elevation_stats(p.elevation for p in route.points)
        routes.append(RouteData(
            file_path=file_path,
            folder_path=folder_path,
            name=name,
            geometry=simplify_line(coords, simplify_tolerance_m),
            length=length,
            keywords=keywords, tags=tags,
            elevation_gain=gain,
            elevation_loss=loss,
            min_elevation=lowest,
            max_elevation=highest,
            point_count=len(coords),
            bounds=coords_bounds(coords),
        ))

    waypoints = [
        WaypointData(
            file_path=file_path,
            folder_path=folder_path,
            name=wpt.name or name,
            lat=wpt.latitude,
            lon=wpt.longitude,
            keywords=keywords, tags=tags,
            icon=extract_waypoint_icon(wpt),
            description=_clean(wpt.description),
        )
        for wpt in gpx.waypoints
    ]

    return ParsedFile(
        file_path=file_path,
        gpx_name=_clean(gpx.name),
        description=description,
        creator=_clean(gpx.creator),
        tags=tags,
        tracks=tracks,
        routes=routes,
        waypoints=waypoints,
    )


def list_gpx_files(folders: Iterable[str]) -> List[str]:
    """Liste les fichiers GPX situés directement dans les dossiers donnés (non récursif).

    La sélection de l'arborescence contient déjà explicitement chaque sous-dossier coché :
    un parcours récursif compterait plusieurs fois les fichiers des sous-dossiers.
    """
    files = set()
    for folder in set(folders):
        try:
            for entry in os.scandir(folder):
                # Les fichiers cachés sont ignorés (ex. « ._trace.gpx » créés par macOS)
                if (entry.is_file() and entry.name.lower().endswith('.gpx')
                        and not entry.name.startswith('.')):
                    files.add(os.path.normpath(entry.path))
        except OSError as e:
            logger.warning("Dossier illisible %s : %s", folder, e)
    return sorted(files)


class GPXLibrary:
    """Ensemble des traces, routes et waypoints chargés depuis des dossiers"""

    def __init__(self, simplify_tolerance_m: float = DEFAULT_SIMPLIFY_TOLERANCE_M):
        self.simplify_tolerance_m = simplify_tolerance_m
        self.tracks: List[TrackData] = []
        self.routes: List[RouteData] = []
        self.waypoints: List[WaypointData] = []

    def is_empty(self) -> bool:
        return not (self.tracks or self.routes or self.waypoints)

    def clear(self) -> None:
        self.tracks = []
        self.routes = []
        self.waypoints = []

    def load_folders(self, folders: Iterable[str],
                     progress: Optional[Callable[[int, int, str], None]] = None) -> None:
        """Charge tous les GPX des dossiers donnés.

        progress(i, total, file_path) est appelé avant chaque fichier, si fourni.
        """
        self.clear()
        files = list_gpx_files(folders)
        for i, file_path in enumerate(files):
            if progress:
                progress(i, len(files), file_path)
            self.load_file(file_path)

    def load_file(self, file_path: str) -> None:
        """Lit un fichier GPX et ajoute son contenu à la bibliothèque"""
        try:
            parsed = parse_gpx_file(file_path, self.simplify_tolerance_m)
        except Exception as e:
            logger.error("Impossible de lire %s : %s", file_path, e)
            return
        self.add(parsed)

    def add(self, parsed: ParsedFile) -> None:
        """Ajoute le contenu d'un fichier déjà analysé"""
        self.tracks.extend(parsed.tracks)
        self.routes.extend(parsed.routes)
        self.waypoints.extend(parsed.waypoints)

    def track_files(self) -> List[str]:
        """Fichiers GPX contenant au moins une trace (sans doublon, dans l'ordre)"""
        return list(dict.fromkeys(t.file_path for t in self.tracks))

    def first_point(self) -> Optional[LatLon]:
        """Premier point trouvé (trace, puis route, puis waypoint)"""
        for item in self.tracks + self.routes:
            if item.start:
                return item.start
        if self.waypoints:
            return (self.waypoints[0].lat, self.waypoints[0].lon)
        return None


# ---------------------------------------------------------------------------------------------
# Profil d'altitude
# ---------------------------------------------------------------------------------------------


def compute_elevation_profile(file_path: str) -> ElevationProfile:
    """Calcule le profil altitude/distance et ses statistiques en une seule lecture du fichier.

    Les segments sont mis bout à bout sans compter la distance entre eux ; les points
    sans altitude comptent pour la distance mais n'apparaissent pas dans le profil.
    """
    with open(file_path, 'r', encoding='utf-8-sig') as f:
        gpx = gpxpy.parse(f)

    distances: List[float] = []
    elevations: List[float] = []
    coords: List[LatLon] = []
    cumulative_km = 0.0
    for track in gpx.tracks:
        for segment in track.segments:
            previous = None
            for point in segment.points:
                if previous is not None:
                    cumulative_km += (previous.distance_2d(point) or 0.0) / 1000
                previous = point
                if point.elevation is not None:
                    distances.append(cumulative_km)
                    elevations.append(point.elevation)
                    coords.append((point.latitude, point.longitude))

    return ElevationProfile(
        distances_km=distances,
        elevations=elevations,
        total_distance_km=cumulative_km,
        min_elevation=min(elevations) if elevations else None,
        max_elevation=max(elevations) if elevations else None,
        elevation_gain=elevation_gain(elevations),
        coords=coords,
    )


# ---------------------------------------------------------------------------------------------
# Arborescence
# ---------------------------------------------------------------------------------------------


def build_tree(root_dir: str) -> Dict:
    """Construit l'arborescence des dossiers en un seul parcours.

    Chaque nœud contient : name, path, children, gpx_count (nombre de GPX du dossier
    et de ses sous-dossiers).
    """
    node = {"name": os.path.basename(os.path.normpath(root_dir)) or root_dir,
            "path": root_dir, "children": [], "gpx_count": 0}
    try:
        entries = sorted(os.scandir(root_dir), key=lambda e: e.name)
    except OSError:
        return node
    for entry in entries:
        try:
            if entry.name.startswith('.'):
                continue  # Dossiers et fichiers cachés (dont les sauvegardes .gpx_originals)
            if entry.is_dir():
                child = build_tree(entry.path)
                node["children"].append(child)
                node["gpx_count"] += child["gpx_count"]
            elif entry.is_file() and entry.name.lower().endswith('.gpx'):
                node["gpx_count"] += 1
        except OSError:
            continue
    return node


# ---------------------------------------------------------------------------------------------
# Géocodage
# ---------------------------------------------------------------------------------------------


def geocode(location: str, timeout: float = 10) -> Optional[LatLon]:
    """Géocode un lieu via Nominatim (OpenStreetMap)"""
    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={'q': location, 'format': 'json', 'limit': 1},
            headers={'User-Agent': 'GPX-Visualizer/1.0'},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        if data:
            return (float(data[0]['lat']), float(data[0]['lon']))
    except Exception as e:
        logger.error("Géocodage échoué pour '%s' : %s", location, e)
    return None


# ---------------------------------------------------------------------------------------------
# Export CSV
# ---------------------------------------------------------------------------------------------

CSV_HEADER = ['name', 'type', 'length_m', 'elevation_gain', 'time_start', 'time_end',
              'lat', 'lon', 'keywords']


def write_csv(output_path: str, library: GPXLibrary, include_tracks: bool = True,
              include_routes: bool = True, include_waypoints: bool = True) -> None:
    """Écrit un récapitulatif CSV de la bibliothèque (champs correctement échappés)"""
    with open(output_path, 'w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADER)

        if include_tracks:
            for t in library.tracks:
                lat, lon = t.start or ('', '')
                writer.writerow([t.name, 'track', f"{t.length:.2f}", f"{t.elevation_gain:.2f}",
                                 t.start_time or '', t.end_time or '', lat, lon,
                                 ','.join(t.keywords)])
        if include_routes:
            for r in library.routes:
                lat, lon = r.start or ('', '')
                writer.writerow([r.name, 'route', f"{r.length:.2f}", 0, '', '', lat, lon,
                                 ','.join(r.keywords)])
        if include_waypoints:
            for w in library.waypoints:
                writer.writerow([w.name, 'waypoint', 0, 0, '', '', w.lat, w.lon,
                                 ','.join(w.keywords)])
