# web — Interface web de Geocoucou (Flask + Jinja + htmx + Leaflet)
"""
Lancement : python -m web --help

Configuration (arguments de create_app, sinon variables d'environnement) :
  GPX_ROOT_FOLDER            dossier racine des traces (obligatoire)
  GEOCOUCOU_ACCOUNTS_DB      base des comptes (défaut : ~/.local/share/geocoucou/accounts.sqlite)
  GEOCOUCOU_PRIVATE_FOLDER   dossier contenant les dossiers personnels (défaut : Privé)
  GPX_AUTH_CONFIG            config.yaml, dont seule la section cookie est lue (défaut : ./config.yaml)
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

from flask import Flask, abort, g, redirect, request, session, url_for

from gpx_files import MAX_UPLOAD_BYTES

from .access import DEFAULT_PRIVATE_FOLDER, build_access, private_container
from .accounts import AccountStore, default_accounts_path
from .auth import LoginThrottle, csrf_valid, load_session_config, new_csrf_token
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


# Pages accessibles tant que le mot de passe provisoire n'a pas été changé
_ALLOWED_BEFORE_PASSWORD_CHANGE = {"main.change_password", "main.logout", "main.logo", "static"}


def create_app(root: Optional[str] = None, *, local: bool = False, auth_config: Optional[str] = None,
               db_path: Optional[str] = None, accounts_db: Optional[str] = None,
               secret_key: Optional[str] = None,
               refresh_on_start: bool = True, refresh_minutes: Optional[float] = None,
               testing: bool = False) -> Flask:
    """Crée l'application.

    local=True : pas de connexion, accès complet (réservé à un usage sur sa propre machine :
    python -m web --local n'écoute alors que sur 127.0.0.1).
    """
    root = root or os.environ.get("GPX_ROOT_FOLDER")
    if not root:
        raise RuntimeError("Dossier racine non défini (argument --root ou variable GPX_ROOT_FOLDER)")
    auth = load_session_config(None if local else (
        auth_config or os.environ.get("GPX_AUTH_CONFIG") or os.path.join(os.getcwd(), "config.yaml")))
    accounts_db = None if local else (accounts_db or default_accounts_path())
    if accounts_db:
        with AccountStore(accounts_db) as store:  # Crée la base si besoin
            if not store.count():
                log.warning("Aucun compte dans %s : seul le dossier Public sera accessible "
                            "(python -m web.accounts --help)", accounts_db)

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
        ACCOUNTS_DB=accounts_db,
        BASEMAPS=BASEMAPS,
        PROJECT_DIR=PROJECT_DIR,
    )
    if _env_flag("GEOCOUCOU_PROXY"):
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    library = Library(root, db_path)
    app.config["PRIVATE_FOLDER"] = private_container(
        library.root, os.environ.get("GEOCOUCOU_PRIVATE_FOLDER") or DEFAULT_PRIVATE_FOLDER)
    app.extensions["geocoucou_library"] = library
    app.extensions["geocoucou_throttle"] = LoginThrottle()

    @app.before_request
    def load_user_and_check_csrf():
        if "_csrf" not in session:
            session["_csrf"] = new_csrf_token()
        g.accounts = AccountStore(accounts_db) if accounts_db else None
        account = None
        uid = session.get("uid")
        if uid is not None and g.accounts is not None:
            account = g.accounts.get_by_id(uid)
            # Compte supprimé ou désactivé, mot de passe changé ailleurs : session terminée
            if account is None or account.disabled or session.get("pwv") != account.password_version:
                for key in ("uid", "pwv"):
                    session.pop(key, None)
                account = None
        g.account = account
        g.access = build_access(g.accounts, account, session.get("links", []), local=local)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            given = request.headers.get("X-CSRF-Token") or request.form.get("_csrf")
            if not csrf_valid(session.get("_csrf"), given):
                abort(400, description="Jeton de sécurité invalide : rechargez la page.")
        if account and account.must_change_password and request.endpoint not in _ALLOWED_BEFORE_PASSWORD_CHANGE:
            if request.headers.get("HX-Request"):
                abort(403)
            return redirect(url_for("main.change_password"))

    @app.teardown_request
    def close_accounts(exc=None):
        store = g.pop("accounts", None)
        if store is not None:
            store.close()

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
        access = g.get("access")
        return {"csrf_token": session.get("_csrf", ""), "current_user": g.get("account"),
                "access": access, "is_admin": bool(access and access.admin),
                "can_write_somewhere": bool(access and (access.admin or access.write)),
                "local_mode": local, "accounts_enabled": accounts_db is not None}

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
