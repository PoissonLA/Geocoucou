# web/views.py — Pages, fragments htmx, données JSON de la carte et actions
"""
Trois sortes de routes :
  - pages complètes : /, /login ;
  - fragments HTML chargés par htmx : /partials/… et /actions/… (les actions renvoient un
    message et l'en-tête HX-Trigger « library-changed » pour que la page se mette à jour) ;
  - données JSON pour la carte : /api/… (géométries, profil, géocodage).

Les fichiers sont désignés par leur identifiant dans l'index, jamais par un chemin venu du
navigateur. Les droits sont ceux de g.access (voir access.py) : un fichier hors de portée répond
404, comme s'il n'existait pas. Les dossiers venus du navigateur passent par clean_folder avant
tout contrôle de droits.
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
from gpx_publish import PublishError, PublishOptions, public_destination, publish
from gpx_tags import TagWriteError, normalize_tags, write_tags

from . import get_library
from .auth import new_csrf_token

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
    """Réservé à qui peut écrire quelque part (compte connecté ou mode local)"""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not (g.access.admin or g.access.write):
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def admin_only(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not g.access.admin:
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def get_record(index, file_id: int) -> FileRecord:
    record = index.get_by_id(file_id)
    if record is None or record.error or not g.access.can_read_file(record.path):
        abort(404)
    return record


def clean_folder(rel: Optional[str]) -> Optional[str]:
    """Chemin de dossier relatif venu du navigateur, sous forme canonique ; None s'il est
    invalide (« .. », « . », segments vides, barres obliques inverses, chemin absolu)"""
    if rel is None or len(rel) > 1000 or "\\" in rel or "\x00" in rel:
        return None
    if rel == "":
        return ""
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return rel


def can_edit_tags(record: FileRecord) -> bool:
    access = g.access
    if record.is_public:
        # Fichiers publiés : l'administratrice, ou la personne qui les a publiés
        return access.admin or (access.user_id is not None and g.accounts is not None
                                and g.accounts.publication_owner(record.path) == access.user_id)
    return access.can_write(record.folder)


def can_publish(record: FileRecord) -> bool:
    return not record.is_public and g.access.can_write(record.folder)


def can_link(record: FileRecord) -> bool:
    """Lien secret : seulement pour ses propres traces (pas en mode local, sans compte)"""
    return g.account is not None and not record.is_public and g.access.owns(record.path)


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


def search_arguments(args) -> Dict:
    """Critères de recherche lus dans la requête (formulaire de filtres)"""
    tags = [t.strip() for t in args.getlist("tag") if t.strip()][:50]
    folders = [f for f in (clean_folder(x) for x in args.getlist("folder")) if f is not None]
    within, also_paths = g.access.scope()
    kwargs = {
        "text": (args.get("q") or "").strip()[:200] or None,
        "min_km": _float(args.get("min_km")), "max_km": _float(args.get("max_km")),
        "min_gain": _float(args.get("min_gain")), "max_gain": _float(args.get("max_gain")),
        "min_elevation": _float(args.get("min_alt")), "max_elevation": _float(args.get("max_alt")),
        "date_from": args.get("date_from") if DATE_RE.match(args.get("date_from") or "") else None,
        "date_to": args.get("date_to") if DATE_RE.match(args.get("date_to") or "") else None,
        "order": args.get("order") if args.get("order") in ORDERS else "date",
        "within": within, "also_paths": also_paths,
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
    within, also_paths = g.access.scope()
    with library.open_index() as idx:
        tags = idx.all_tags(within=within, also_paths=also_paths)
        initial = {}
        focus = session.pop("focus", None)  # Arrivée par un lien secret
        if focus and focus.get("kind") == "folder":
            initial["folders"] = [focus["target"]]
        elif focus and focus.get("kind") == "file":
            record = idx.get(focus["target"])
            if record and g.access.can_read_file(record.path):
                initial["file_id"] = record.id
    placeholder = 987654321  # Remplacé par « {id} » : le navigateur construit les adresses
    config = {"basemaps": current_app.config["BASEMAPS"], "urls": {
        name: url_for(endpoint, file_id=placeholder).replace(str(placeholder), "{id}")
        for name, endpoint in (("file", "main.file_detail"), ("profile", "main.profile"))}}
    config["urls"].update(geometry=url_for("main.geometry"), geocode=url_for("main.geocode_place"),
                          status=url_for("main.status"))
    config["initial"] = initial
    return render_template("index.html", tags=tags, orders=ORDERS, map_config=config,
                           folders=library.folders(g.access, writable=True),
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
            account = g.accounts.verify(request.form.get("username", ""),
                                        request.form.get("password", "")) if g.accounts else None
            if account:
                throttle.success(key)
                links = session.get("links", [])
                session.clear()  # Nouvelle session : pas de réutilisation d'un identifiant antérieur
                session.permanent = True
                session["uid"], session["pwv"] = account.id, account.password_version
                session["_csrf"] = new_csrf_token()
                if links:
                    session["links"] = links  # Les liens secrets ouverts restent accessibles
                if account.must_change_password:
                    return redirect(url_for("main.change_password"))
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
    return render_template("partials/tree.html", tree=get_library().tree(g.access),
                           selected=set(request.args.getlist("folder")))


@bp.route("/partials/tags")
def tags():
    within, also_paths = g.access.scope()
    with get_library().open_index() as idx:
        all_tags = idx.all_tags(within=within, also_paths=also_paths)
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
    rights = {"tags": can_edit_tags(record), "publish": can_publish(record), "link": can_link(record)}
    return render_template("partials/file.html", r=record, rights=rights,
                           public_folders=[f for f in library.folders(g.access)
                                           if f == PUBLIC_FOLDER or f.startswith(PUBLIC_FOLDER + "/")]
                           if rights["publish"] else [],
                           public_folder=PUBLIC_FOLDER)


@bp.route("/partials/status")
def status():
    library = get_library()
    headers = {}
    # Fin d'un rafraîchissement suivi par la page : elle recharge la liste et l'arborescence
    if request.args.get("was_running") and not library.status.running:
        headers["HX-Trigger"] = json.dumps({"library-changed": {"refresh": True}})
    info = None
    if g.access.admin:
        with library.open_index() as idx:
            info = idx.info()
    return render_template("partials/status.html", st=library.status, info=info), 200, headers


@bp.route("/partials/errors")
@admin_only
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
        within, also_paths = g.access.scope()
        data = idx.geometries(ids, within=within, also_paths=also_paths)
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
@admin_only
def refresh():
    library = get_library()
    library.refresh_in_background(full=request.form.get("full") == "1")
    return status()


@bp.route("/actions/upload", methods=["POST"])
@write_access
def upload():
    library = get_library()
    folder = clean_folder(request.form.get("folder", ""))
    if folder is None or not g.access.can_write(folder):
        return render_template("partials/message.html", ok=False,
                               text="Vous ne pouvez pas ajouter de traces dans ce dossier.")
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
    parent = clean_folder(request.form.get("parent", ""))
    try:
        name = validate_name(request.form.get("name", ""), "Nom de dossier")
        if parent is None or not g.access.can_write(parent):
            raise FileOperationError("Vous ne pouvez pas créer de dossier ici")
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
    if not can_edit_tags(record):
        abort(403)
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
    if not can_publish(record):
        abort(403)
    path = library.safe_abs_path(record.path)
    if path is None:
        abort(404)
    form = request.form
    trim = _float(form.get("trim")) or 0.0
    options = PublishOptions(trim_m=max(0.0, min(trim, 10000.0)),
                             keep_description=form.get("keep_description") == "1")
    dry_run = form.get("mode") != "publish"
    to, name = form.get("to", "").strip(), (form.get("name") or "").strip() or None
    replace = form.get("replace") == "1"
    try:
        destination = public_destination(library.root, to, name or os.path.basename(path))
        dest_rel = os.path.relpath(destination, os.path.realpath(library.root)).replace(os.sep, "/")
        if replace and os.path.exists(destination) and not g.access.admin and (
                g.accounts is None or g.accounts.publication_owner(dest_rel) != g.access.user_id):
            raise PublishError("Vous ne pouvez remplacer que vos propres publications")
        result = publish(path, library.root, to=to, name=name, options=options,
                         replace=replace, dry_run=dry_run)
    except PublishError as e:
        return render_template("partials/message.html", ok=False, text=str(e))
    except Exception:
        log.exception("Publication de %s", record.path)
        return render_template("partials/message.html", ok=False, text="Erreur inattendue.")
    rel_destination = os.path.relpath(result.destination, os.path.realpath(library.root)).replace(os.sep, "/")
    body = render_template("partials/publish_result.html", result=result, dry_run=dry_run,
                           destination=rel_destination)
    if dry_run:
        return body
    if g.accounts is not None:
        g.accounts.record_publication(rel_destination, g.access.user_id)
    library.refresh()
    library.invalidate_tree()
    return changed(body, published=rel_destination)


# Pages de compte et d'administration (enregistrées sur le même blueprint)
from . import account_views  # noqa: E402,F401
