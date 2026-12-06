# web — Interface web de Geocoucou (Flask + Jinja + htmx + Leaflet)
"""
Lancement : python -m web --help

Configuration (arguments de create_app, sinon variables d'environnement) :
  GPX_ROOT_FOLDER            dossier racine des traces (obligatoire)
  GPX_AUTH_CONFIG            fichier des comptes (défaut : config.yaml)
  GPX_INDEX_PATH             emplacement de l'index SQLite (défaut : ~/.local/share/geocoucou/)
  GEOCOUCOU_SECRET_KEY       clé de signature des sessions (défaut : cookie.key de config.yaml)
  GEOCOUCOU_REFRESH_MINUTES  rafraîchissement automatique de l'index (défaut : 15, 0 = jamais)
  GEOCOUCOU_SECURE_COOKIE=1  cookie de session réservé à HTTPS (à activer derrière HTTPS)
  GEOCOUCOU_PROXY=1          derrière un proxy inverse (adresse IP et schéma transmis par le proxy)
"""
import logging
import os
import secrets
from datetime import timedelta
from typing import Optional

from flask import Flask, abort, g, request, session

from gpx_files import MAX_UPLOAD_BYTES

from .auth import LoginThrottle, User, csrf_valid, load_auth_config, new_csrf_token
from .library import Library

log = logging.getLogger(__name__)

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Fonds de carte proposés (le premier est affiché par défaut)
BASEMAPS = [
    {"name": "OpenStreetMap", "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
     "attr": '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
     "max_zoom": 19},
    {"name": "OpenTopoMap (relief)", "url": "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
     "attr": 'Données &copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>, '
             'SRTM | Style &copy; <a href="https://opentopomap.org">OpenTopoMap</a> (CC-BY-SA)',
     "max_zoom": 17},
    {"name": "IGN Plan",
     "url": "https://data.geopf.fr/wmts?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0"
            "&LAYER=GEOGRAPHICALGRIDSYSTEMS.PLANIGNV2&STYLE=normal&TILEMATRIXSET=PM"
            "&FORMAT=image/png&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}",
     "attr": '&copy; <a href="https://www.ign.fr/">IGN</a> - Géoplateforme', "max_zoom": 19},
    {"name": "IGN Photos aériennes",
     "url": "https://data.geopf.fr/wmts?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0"
            "&LAYER=ORTHOIMAGERY.ORTHOPHOTOS&STYLE=normal&TILEMATRIXSET=PM"
            "&FORMAT=image/jpeg&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}",
     "attr": '&copy; <a href="https://www.ign.fr/">IGN</a> - Géoplateforme', "max_zoom": 19},
    {"name": "CyclOSM (vélo)",
     "url": "https://{s}.tile-cyclosm.openstreetmap.fr/cyclosm/{z}/{x}/{y}.png",
     "attr": '<a href="https://www.cyclosm.org">CyclOSM</a> | Données &copy; '
             '<a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>', "max_zoom": 20},
    {"name": "Satellite (Esri)",
     "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
     "attr": "Tiles &copy; Esri &mdash; Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community",
     "max_zoom": 19},
]

# Politique de sécurité du contenu : aucun script en ligne, tuiles de carte en https
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: https:; connect-src 'self'; frame-ancestors 'none'; "
       "base-uri 'self'; form-action 'self'")


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "oui")


def create_app(root: Optional[str] = None, *, local: bool = False, auth_config: Optional[str] = None,
               db_path: Optional[str] = None, secret_key: Optional[str] = None,
               refresh_on_start: bool = True, refresh_minutes: Optional[float] = None,
               testing: bool = False) -> Flask:
    """Crée l'application.

    local=True : pas de connexion, accès complet (réservé à un usage sur sa propre machine :
    python -m web --local n'écoute alors que sur 127.0.0.1).
    """
    root = root or os.environ.get("GPX_ROOT_FOLDER")
    if not root:
        raise RuntimeError("Dossier racine non défini (argument --root ou variable GPX_ROOT_FOLDER)")
    auth = load_auth_config(None if local else (
        auth_config or os.environ.get("GPX_AUTH_CONFIG") or os.path.join(os.getcwd(), "config.yaml")))
    if not local and not auth.users:
        log.warning("Aucun compte configuré : seul le dossier Public sera accessible")

    app = Flask(__name__)
    secret = secret_key or os.environ.get("GEOCOUCOU_SECRET_KEY") or auth.cookie_key
    if not secret:
        if not (local or testing):
            log.warning("Aucune clé de session configurée (cookie.key de config.yaml ou "
                        "GEOCOUCOU_SECRET_KEY) : clé aléatoire, les connexions seront perdues au redémarrage")
        secret = secrets.token_hex(32)
    app.config.update(
        SECRET_KEY=secret,
        TESTING=testing,
        SESSION_COOKIE_NAME="geocoucou_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=_env_flag("GEOCOUCOU_SECURE_COOKIE"),
        PERMANENT_SESSION_LIFETIME=timedelta(days=auth.expiry_days),
        # Plusieurs fichiers par envoi ; chaque fichier est en plus limité par gpx_files
        MAX_CONTENT_LENGTH=4 * MAX_UPLOAD_BYTES,
        MAX_FORM_MEMORY_SIZE=1024 * 1024,
        LOCAL_MODE=local,
        AUTH=auth,
        BASEMAPS=BASEMAPS,
        PROJECT_DIR=PROJECT_DIR,
    )
    if _env_flag("GEOCOUCOU_PROXY"):
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    library = Library(root, db_path)
    app.extensions["geocoucou_library"] = library
    app.extensions["geocoucou_throttle"] = LoginThrottle()

    @app.before_request
    def load_user_and_check_csrf():
        if "_csrf" not in session:
            session["_csrf"] = new_csrf_token()
        user = session.get("user")
        g.user = User(**user) if user and user.get("username") in auth.users else None
        if user and g.user is None:
            session.pop("user", None)  # Compte supprimé de config.yaml entre-temps
        g.full_access = local or g.user is not None
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            given = request.headers.get("X-CSRF-Token") or request.form.get("_csrf")
            if not csrf_valid(session.get("_csrf"), given):
                abort(400, description="Jeton de sécurité invalide : rechargez la page.")

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        # Les serveurs de tuiles (OpenStreetMap notamment) refusent les requêtes sans Referer :
        # on transmet l'origine du site (jamais le chemin des pages) aux autres domaines
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if not response.headers.get("Cache-Control") and request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"  # Pages et données dépendent du compte
        return response

    @app.context_processor
    def template_globals():
        return {"csrf_token": session.get("_csrf", ""), "current_user": g.get("user"),
                "full_access": g.get("full_access", False), "local_mode": local,
                "accounts_configured": bool(auth.users)}

    from .views import bp
    app.register_blueprint(bp)

    if refresh_on_start:
        library.refresh_in_background()
    if refresh_minutes is None:
        try:
            refresh_minutes = float(os.environ.get("GEOCOUCOU_REFRESH_MINUTES", "15"))
        except ValueError:
            refresh_minutes = 15
    if not testing:
        library.start_periodic_refresh(refresh_minutes)
    return app


def get_library() -> Library:
    from flask import current_app
    return current_app.extensions["geocoucou_library"]
