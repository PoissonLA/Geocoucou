# web/views.py — Pages, fragments htmx, données JSON de la carte et actions
"""
Trois sortes de routes :
  - pages complètes : /, /login ;
  - fragments HTML chargés par htmx : /partials/… et /actions/… (les actions renvoient un
    message et l'en-tête HX-Trigger « library-changed » pour que la page se mette à jour) ;
  - données JSON pour la carte : /api/… (géométries, profil, géocodage).

Les fichiers sont désignés par leur identifiant dans l'index, jamais par un chemin venu du
navigateur. Sans connexion, seuls les fichiers du dossier Public sont accessibles : les autres
répondent 404, comme s'ils n'existaient pas.
"""
import json
import logging
import math
import os
import re
import time
from functools import wraps
from typing import Dict, List, Optional

from flask import (Blueprint, abort, current_app, g, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

from gpx_core import compute_elevation_profile, emoji_for_icon, geocode
from gpx_files import (MAX_UPLOAD_BYTES, FileOperationError, create_folder, save_upload,
                       validate_name)
from gpx_index import ORDERS, PUBLIC_FOLDER, FileRecord
from gpx_publish import PublishError, PublishOptions, publish
from gpx_tags import TagWriteError, normalize_tags, write_tags

from . import get_library
from .auth import check_password, new_csrf_token

log = logging.getLogger(__name__)

bp = Blueprint("main", __name__)

MAX_RESULTS = 2000          # Fichiers listés et affichés sur la carte
MAX_GEOMETRY_IDS = 300      # Fichiers par requête de géométries
MAX_PROFILE_POINTS = 1500   # Points envoyés pour le graphique du profil
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---------------------------------------------------------------------------------------------
# Utilitaires
# ---------------------------------------------------------------------------------------------


def write_access(view):
    """Réservé aux comptes connectés (ou au mode local)"""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not g.full_access:
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def get_record(index, file_id: int) -> FileRecord:
    record = index.get_by_id(file_id)
    if record is None or record.error or not (g.full_access or record.is_public):
        abort(404)
    return record


def changed(response_body: str, **detail) -> tuple:
    """Réponse d'une action qui a modifié la bibliothèque"""
    return response_body, 200, {"HX-Trigger": json.dumps({"library-changed": detail})}


def _float(value: Optional[str]) -> Optional[float]:
    if value is None or not value.strip():
        return None
    try:
        number = float(value.replace(",", ".").strip())
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _valid_rel_folder(rel: str) -> bool:
    parts = rel.replace("\\", "/").split("/")
    return not rel.startswith("/") and ".." not in parts and len(rel) < 1000


def search_arguments(args) -> Dict:
    """Critères de recherche lus dans la requête (formulaire de filtres)"""
    tags = [t.strip() for t in args.getlist("tag") if t.strip()][:50]
    folders = [f for f in args.getlist("folder") if _valid_rel_folder(f)]
    kwargs = {
        "text": (args.get("q") or "").strip()[:200] or None,
        "min_km": _float(args.get("min_km")), "max_km": _float(args.get("max_km")),
        "min_gain": _float(args.get("min_gain")), "max_gain": _float(args.get("max_gain")),
        "min_elevation": _float(args.get("min_alt")), "max_elevation": _float(args.get("max_alt")),
        "date_from": args.get("date_from") if DATE_RE.match(args.get("date_from") or "") else None,
        "date_to": args.get("date_to") if DATE_RE.match(args.get("date_to") or "") else None,
        "order": args.get("order") if args.get("order") in ORDERS else "date",
        "public_only": not g.full_access,
    }
    if args.get("tag_mode") == "any":
        kwargs["tags_any"] = tags
    else:
        kwargs["tags_all"] = tags
    if folders:
        kwargs["folders"] = folders
    return kwargs


def record_summary(r: FileRecord) -> Dict:
    """Données d'un fichier utiles au navigateur (liste et carte)"""
    return {"id": r.id, "name": r.name, "title": os.path.splitext(r.name)[0],
            "folder": r.folder, "tags": r.tags, "public": r.is_public,
            "km": round(r.length_km, 2) if r.length_km is not None else None,
            "gain": round(r.elevation_gain_m) if r.elevation_gain_m is not None else None,
            "date": (r.start_time or "")[:10] or None, "bounds": r.bounds}


# ---------------------------------------------------------------------------------------------
# Filtres Jinja
# ---------------------------------------------------------------------------------------------


@bp.app_template_filter("km")
def format_km(meters) -> str:
    return "—" if meters is None else f"{meters / 1000:.1f} km".replace(".", ",")


@bp.app_template_filter("meters")
def format_meters(value) -> str:
    return "—" if value is None else f"{value:.0f} m"


@bp.app_template_filter("duration")
def format_duration(seconds) -> str:
    if not seconds:
        return "—"
    minutes = int(round(seconds / 60))
    return f"{minutes // 60} h {minutes % 60:02d}" if minutes >= 60 else f"{minutes} min"


@bp.app_template_filter("date_fr")
def format_date(iso: Optional[str]) -> str:
    if not iso or len(iso) < 10:
        return "—"
    y, m, d = iso[:10].split("-")
    text = f"{d}/{m}/{y}"
    if len(iso) >= 16 and iso[10] == "T":
        text += f" {iso[11:16]} UTC"
    return text


@bp.app_template_filter("ago")
def format_ago(timestamp: Optional[float]) -> str:
    if not timestamp:
        return "jamais"
    delta = time.time() - timestamp
    if delta < 60:
        return "à l'instant"
    if delta < 3600:
        return f"il y a {int(delta // 60)} min"
    return f"il y a {int(delta // 3600)} h"


# ---------------------------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------------------------


@bp.route("/")
def index():
    library = get_library()
    with library.open_index() as idx:
        tags = idx.all_tags(public_only=not g.full_access)
    placeholder = 987654321  # Remplacé par « {id} » : le navigateur construit les adresses
    config = {"basemaps": current_app.config["BASEMAPS"], "urls": {
        name: url_for(endpoint, file_id=placeholder).replace(str(placeholder), "{id}")
        for name, endpoint in (("file", "main.file_detail"), ("profile", "main.profile"))}}
    config["urls"].update(geometry=url_for("main.geometry"), geocode=url_for("main.geocode_place"),
                          status=url_for("main.status"))
    return render_template("index.html", tags=tags, orders=ORDERS, map_config=config,
                           folders=library.folders(True) if g.full_access else [],
                           public_folder=PUBLIC_FOLDER, max_upload_mb=MAX_UPLOAD_BYTES // (1024 * 1024))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_app.config["LOCAL_MODE"]:
        return redirect(url_for("main.index"))
    error = None
    if request.method == "POST":
        throttle = current_app.extensions["geocoucou_throttle"]
        key = request.remote_addr or "?"
        if throttle.blocked(key):
            error = "Trop de tentatives : réessayez dans quelques minutes."
        else:
            user = check_password(current_app.config["AUTH"], request.form.get("username", ""),
                                  request.form.get("password", ""))
            if user:
                throttle.success(key)
                session.clear()  # Nouvelle session : pas de réutilisation d'un identifiant antérieur
                session.permanent = True
                session["user"] = {"username": user.username, "name": user.name}
                session["_csrf"] = new_csrf_token()
                return redirect(url_for("main.index"))
            throttle.failure(key)
            error = "Nom d'utilisateur ou mot de passe incorrect."
    return render_template("login.html", error=error), (401 if error else 200)


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("main.index"))


@bp.route("/logo.jpg")
def logo():
    path = os.path.join(current_app.config["PROJECT_DIR"], "logo.jpg")
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, mimetype="image/jpeg", max_age=86400)


# ---------------------------------------------------------------------------------------------
# Fragments
# ---------------------------------------------------------------------------------------------


@bp.route("/partials/tree")
def tree():
    return render_template("partials/tree.html", tree=get_library().tree(g.full_access),
                           selected=set(request.args.getlist("folder")))


@bp.route("/partials/tags")
def tags():
    with get_library().open_index() as idx:
        all_tags = idx.all_tags(public_only=not g.full_access)
    return render_template("partials/tags.html", tags=all_tags,
                           selected=set(request.args.getlist("tag")))


@bp.route("/partials/results")
def results():
    kwargs = search_arguments(request.args)
    with get_library().open_index() as idx:
        records = idx.search(**kwargs, limit=MAX_RESULTS + 1)
    truncated = len(records) > MAX_RESULTS
    records = records[:MAX_RESULTS]
    totals = {"km": sum(r.length_m or 0 for r in records),
              "gain": sum(r.elevation_gain_m or 0 for r in records)}
    return render_template("partials/results.html", records=records, truncated=truncated,
                           totals=totals, max_results=MAX_RESULTS,
                           data=[record_summary(r) for r in records],
                           folder_filter=bool(kwargs.get("folders")))


@bp.route("/partials/files/<int:file_id>")
def file_detail(file_id: int):
    library = get_library()
    with library.open_index() as idx:
        record = get_record(idx, file_id)
        tags = idx.all_tags() if g.full_access else []
    return render_template("partials/file.html", r=record, known_tags=tags,
                           public_folders=[f for f in library.folders(True)
                                           if f == PUBLIC_FOLDER or f.startswith(PUBLIC_FOLDER + "/")]
                           if g.full_access else [],
                           public_folder=PUBLIC_FOLDER)


@bp.route("/partials/status")
def status():
    library = get_library()
    headers = {}
    # Fin d'un rafraîchissement suivi par la page : elle recharge la liste et l'arborescence
    if request.args.get("was_running") and not library.status.running:
        headers["HX-Trigger"] = json.dumps({"library-changed": {"refresh": True}})
    info = None
    if g.full_access:
        with library.open_index() as idx:
            info = idx.info()
    return render_template("partials/status.html", st=library.status, info=info), 200, headers


@bp.route("/partials/errors")
@write_access
def errors():
    with get_library().open_index() as idx:
        return render_template("partials/errors.html", errors=idx.errors())


# ---------------------------------------------------------------------------------------------
# Données JSON
# ---------------------------------------------------------------------------------------------


@bp.route("/api/geometry")
def geometry():
    try:
        ids = [int(x) for x in (request.args.get("ids") or "").split(",") if x.strip()]
    except ValueError:
        abort(400)
    if len(ids) > MAX_GEOMETRY_IDS:
        abort(400, description=f"{MAX_GEOMETRY_IDS} fichiers au plus par requête")
    with get_library().open_index() as idx:
        data = idx.geometries(ids, public_only=not g.full_access)
    for item in data.values():
        for wpt in item["waypoints"]:
            wpt["emoji"] = emoji_for_icon(wpt["icon"], wpt["name"] or "")
    return jsonify({str(k): v for k, v in data.items()})


@bp.route("/api/files/<int:file_id>/profile")
def profile(file_id: int):
    library = get_library()
    with library.open_index() as idx:
        record = get_record(idx, file_id)
    path = library.safe_abs_path(record.path)
    if path is None:
        abort(404)
    try:
        p = compute_elevation_profile(path)
    except Exception as e:
        log.warning("Profil illisible pour %s : %s", record.path, e)
        return jsonify({"error": "Fichier illisible"}), 422
    step = max(1, math.ceil(len(p.elevations) / MAX_PROFILE_POINTS))
    keep = list(range(0, len(p.elevations), step))
    if p.elevations and keep[-1] != len(p.elevations) - 1:
        keep.append(len(p.elevations) - 1)
    return jsonify({
        "id": record.id, "name": record.name,
        "distances": [round(p.distances_km[i], 3) for i in keep],
        "elevations": [round(p.elevations[i], 1) for i in keep],
        "coords": [[round(p.coords[i][0], 6), round(p.coords[i][1], 6)] for i in keep],
        "total_km": round(p.total_distance_km, 2),
        "min": p.min_elevation, "max": p.max_elevation, "gain": round(p.elevation_gain),
    })


@bp.route("/files/<int:file_id>/download")
def download(file_id: int):
    library = get_library()
    with library.open_index() as idx:
        record = get_record(idx, file_id)
    path = library.safe_abs_path(record.path)
    if path is None:
        abort(404)
    return send_file(path, mimetype="application/gpx+xml", as_attachment=True,
                     download_name=record.name)


@bp.route("/api/geocode")
def geocode_place():
    query = (request.args.get("q") or "").strip()
    if not query or len(query) > 200:
        abort(400)
    coords = geocode(query)
    if not coords:
        return jsonify({"found": False}), 404
    return jsonify({"found": True, "lat": coords[0], "lon": coords[1]})


# ---------------------------------------------------------------------------------------------
# Actions (comptes connectés)
# ---------------------------------------------------------------------------------------------


@bp.route("/actions/refresh", methods=["POST"])
@write_access
def refresh():
    library = get_library()
    library.refresh_in_background(full=request.form.get("full") == "1")
    return status()


@bp.route("/actions/upload", methods=["POST"])
@write_access
def upload():
    library = get_library()
    folder = request.form.get("folder", "")
    tags = normalize_tags([request.form.get("tags", "")])
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if not files:
        return render_template("partials/message.html", ok=False, text="Aucun fichier choisi.")
    outcomes = []
    for f in files:
        data = f.stream.read(MAX_UPLOAD_BYTES + 1)
        try:
            result = save_upload(library.root, folder, f.filename, data, tags)
            outcomes.append({"name": f.filename, "ok": True, "result": result})
        except FileOperationError as e:
            outcomes.append({"name": f.filename, "ok": False, "error": str(e)})
        except Exception:
            log.exception("Upload de %s", f.filename)
            outcomes.append({"name": f.filename, "ok": False, "error": "erreur inattendue"})
    body = render_template("partials/upload_result.html", outcomes=outcomes, folder=folder)
    if not any(o["ok"] for o in outcomes):
        return body
    library.refresh()
    library.invalidate_tree()
    return changed(body, folder=folder)


@bp.route("/actions/mkdir", methods=["POST"])
@write_access
def mkdir():
    library = get_library()
    parent = request.form.get("parent", "")
    try:
        name = validate_name(request.form.get("name", ""), "Nom de dossier")
        if not _valid_rel_folder(parent):
            raise FileOperationError("Dossier parent invalide")
        rel = f"{parent}/{name}" if parent else name
        create_folder(library.root, rel)
    except FileOperationError as e:
        return render_template("partials/message.html", ok=False, text=str(e))
    library.invalidate_tree()
    return changed(render_template("partials/message.html", ok=True,
                                   text=f"Dossier créé : {rel}"), folder=rel)


@bp.route("/actions/files/<int:file_id>/tags", methods=["POST"])
@write_access
def set_tags(file_id: int):
    library = get_library()
    with library.open_index() as idx:
        record = get_record(idx, file_id)
    path = library.safe_abs_path(record.path)
    if path is None:
        abort(404)
    tags = normalize_tags([request.form.get("tags", "")])
    try:
        modified = write_tags(path, tags)
    except TagWriteError as e:
        return render_template("partials/message.html", ok=False,
                               text=f"Étiquettes non modifiées : {e}")
    if not modified:
        return render_template("partials/message.html", ok=True, text="Aucun changement.")
    library.refresh()
    with library.open_index() as idx:
        new = idx.get(record.path)
    return changed(render_template("partials/message.html", ok=True,
                                   text="Étiquettes enregistrées (original sauvegardé dans .gpx_originals)."),
                   file_id=new.id if new else None, old_id=file_id)


@bp.route("/actions/files/<int:file_id>/publish", methods=["POST"])
@write_access
def publish_file(file_id: int):
    library = get_library()
    with library.open_index() as idx:
        record = get_record(idx, file_id)
    path = library.safe_abs_path(record.path)
    if path is None:
        abort(404)
    form = request.form
    trim = _float(form.get("trim")) or 0.0
    options = PublishOptions(trim_m=max(0.0, min(trim, 10000.0)),
                             keep_description=form.get("keep_description") == "1")
    dry_run = form.get("mode") != "publish"
    try:
        result = publish(path, library.root, to=form.get("to", "").strip(),
                         name=(form.get("name") or "").strip() or None, options=options,
                         replace=form.get("replace") == "1", dry_run=dry_run)
    except PublishError as e:
        return render_template("partials/message.html", ok=False, text=str(e))
    except Exception:
        log.exception("Publication de %s", record.path)
        return render_template("partials/message.html", ok=False, text="Erreur inattendue.")
    rel_destination = os.path.relpath(result.destination, library.root).replace(os.sep, "/")
    body = render_template("partials/publish_result.html", result=result, dry_run=dry_run,
                           destination=rel_destination)
    if dry_run:
        return body
    library.refresh()
    library.invalidate_tree()
    return changed(body, published=rel_destination)
