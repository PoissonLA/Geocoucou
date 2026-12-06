# web/account_views.py — Mon compte, gestion des comptes, partages et liens secrets
"""
  - /account                 : mot de passe, dossiers partagés, liens secrets (compte connecté)
  - /account/password        : changement de mot de passe (obligatoire après un mot de passe généré)
  - /admin/accounts          : création, mot de passe régénéré, désactivation, suppression (admin)
  - /s/<jeton>               : ouverture d'un lien secret (sans compte)

Les mots de passe générés sont affichés une seule fois, dans la réponse à la demande (jamais
stockés en clair, ni passés par un message flash qui transiterait dans le cookie de session).
"""
import logging
import os
import unicodedata

from flask import abort, current_app, flash, g, redirect, render_template, request, session, url_for

from gpx_files import FileOperationError, create_folder
from gpx_index import PUBLIC_FOLDER

from . import get_library
from .accounts import AccountError, validate_password, validate_username
from .views import bp, can_link, clean_folder, get_record

log = logging.getLogger(__name__)

MAX_OPEN_LINKS = 50  # Liens secrets mémorisés par session


def _require_account():
    if g.account is None or g.accounts is None:
        abort(403 if current_app.config["LOCAL_MODE"] else 404)
    return g.account


def _owned_folders():
    """Dossiers que la personne connectée peut partager (les siens ; tout sauf Public et la
    racine pour l'administratrice)"""
    return [f for f in get_library().folders(g.access) if f and g.access.owns(f)]


def link_url(token: str) -> str:
    return url_for("main.shared_link", token=token, _external=True)


# ---------------------------------------------------------------------------------------------
# Mon compte
# ---------------------------------------------------------------------------------------------


@bp.route("/account")
def account():
    me = _require_account()
    store = g.accounts
    return render_template("account.html", me=me, shares=store.shares_by(me.id),
                           received=store.shares_for(me.id), links=store.links_by(me.id),
                           folders=_owned_folders(), link_url=link_url)


@bp.route("/account/password", methods=["GET", "POST"])
def change_password():
    me = _require_account()
    error = None
    if request.method == "POST":
        current, new, confirm = (request.form.get(k, "") for k in ("current", "new", "confirm"))
        try:
            if not g.accounts.verify(me.username, current):
                raise AccountError("Mot de passe actuel incorrect")
            if new != confirm:
                raise AccountError("Les deux nouveaux mots de passe sont différents")
            if new == current:
                raise AccountError("Le nouveau mot de passe doit être différent de l'actuel")
            g.accounts.set_password(me.id, new, must_change=False)
        except AccountError as e:
            error = str(e)
        else:
            # Les autres sessions sont déconnectées ; celle-ci reste ouverte
            session["pwv"] = g.accounts.get_by_id(me.id).password_version
            flash("Mot de passe modifié.", "ok")
            return redirect(url_for("main.index") if me.must_change_password else url_for("main.account"))
    return render_template("password.html", me=me, error=error), (400 if error else 200)


@bp.route("/account/shares", methods=["POST"])
def add_share():
    me = _require_account()
    folder = clean_folder(request.form.get("folder", ""))
    try:
        if not folder or folder not in _owned_folders():
            raise AccountError("Vous ne pouvez partager que vos propres dossiers")
        g.accounts.share(folder, me.id, request.form.get("username", ""),
                         can_write=request.form.get("can_write") == "1")
    except AccountError as e:
        flash(str(e), "error")
    else:
        flash(f"Dossier « {folder} » partagé avec {request.form.get('username', '').strip()}.", "ok")
    return redirect(url_for("main.account"))


@bp.route("/account/shares/<int:share_id>/delete", methods=["POST"])
def delete_share(share_id: int):
    me = _require_account()
    share = g.accounts.get_share(share_id)
    # Supprimable par sa ou son propriétaire, la personne qui le reçoit, ou l'administratrice
    if share is None or not (me.is_admin or me.username in (share.owner, share.grantee)):
        abort(404)
    g.accounts.unshare(share_id)
    flash("Partage supprimé.", "ok")
    return redirect(request.form.get("back") == "admin" and me.is_admin
                    and url_for("main.admin_accounts") or url_for("main.account"))


@bp.route("/account/links", methods=["POST"])
def add_folder_link():
    me = _require_account()
    folder = clean_folder(request.form.get("folder", ""))
    if not folder or folder not in _owned_folders():
        flash("Vous ne pouvez créer un lien que pour vos propres dossiers.", "error")
    else:
        g.accounts.create_link("folder", folder, me.id)
        flash(f"Lien créé pour « {folder} ».", "ok")
    return redirect(url_for("main.account"))


@bp.route("/account/links/<token>/delete", methods=["POST"])
def delete_link(token: str):
    me = _require_account()
    link = next((l for l in (g.accounts.all_links() if me.is_admin else g.accounts.links_by(me.id))
                 if l.token == token), None)
    if link is None:
        abort(404)
    g.accounts.revoke_link(token)
    if request.headers.get("HX-Request"):
        return render_template("partials/message.html", ok=True, text="Lien supprimé : il ne fonctionne plus.")
    flash("Lien supprimé : il ne fonctionne plus.", "ok")
    return redirect(request.form.get("back") == "admin" and me.is_admin
                    and url_for("main.admin_accounts") or url_for("main.account"))


@bp.route("/actions/files/<int:file_id>/link", methods=["POST"])
def file_link(file_id: int):
    me = _require_account()
    with get_library().open_index() as idx:
        record = get_record(idx, file_id)
    if not can_link(record):
        abort(403)
    token = g.accounts.create_link("file", record.path, me.id)
    return render_template("partials/link.html", url=link_url(token), token=token)


# ---------------------------------------------------------------------------------------------
# Liens secrets
# ---------------------------------------------------------------------------------------------


@bp.route("/s/<token>")
def shared_link(token: str):
    link = g.accounts.get_link(token) if g.accounts else None
    if link is None:
        return render_template("link_invalid.html"), 404
    links = [t for t in session.get("links", []) if t != token]
    session["links"] = (links + [token])[-MAX_OPEN_LINKS:]
    session["focus"] = {"kind": link.kind, "target": link.target}
    return redirect(url_for("main.index"))


# ---------------------------------------------------------------------------------------------
# Administration des comptes
# ---------------------------------------------------------------------------------------------


def _admin():
    me = _require_account()
    if not me.is_admin:
        abort(404)
    return me


def _admin_page(**extra):
    store = g.accounts
    return render_template("admin_accounts.html", accounts=store.list(), shares=store.all_shares(),
                           links=store.all_links(), link_url=link_url,
                           private_folder=current_app.config["PRIVATE_FOLDER"], **extra)


@bp.route("/admin/accounts")
def admin_accounts():
    _admin()
    return _admin_page()


@bp.route("/admin/accounts", methods=["POST"])
def admin_create_account():
    _admin()
    library = get_library()
    private = current_app.config["PRIVATE_FOLDER"]
    username = request.form.get("username", "").strip()
    try:
        username = validate_username(username)
        if unicodedata.normalize("NFC", username).casefold() in {
                unicodedata.normalize("NFC", n).casefold() for n in (PUBLIC_FOLDER, private)}:
            raise AccountError("Ce nom est réservé")
        existing = os.path.join(library.root, private)
        if os.path.isdir(existing) and username.casefold() in {
                unicodedata.normalize("NFC", n).casefold() for n in os.listdir(existing)}:
            raise AccountError(f"Un dossier « {private}/{username} » existe déjà : choisissez un autre nom")
        folder = f"{private}/{username}"
        password = g.accounts.create(username, folder, name=request.form.get("name"),
                                     is_admin=request.form.get("is_admin") == "1")
        try:
            create_folder(library.root, folder, parents=True)
        except FileOperationError as e:
            g.accounts.delete(g.accounts.get(username).id)
            raise AccountError(f"Dossier non créé : {e}")
    except AccountError as e:
        return _admin_page(error=str(e)), 400
    library.invalidate_tree()
    log.info("Compte créé : %s", username)
    return _admin_page(created={"username": username, "password": password, "folder": folder})


@bp.route("/admin/accounts/<int:user_id>/<action>", methods=["POST"])
def admin_account_action(user_id: int, action: str):
    me = _admin()
    store = g.accounts
    target = store.get_by_id(user_id)
    if target is None:
        abort(404)
    if action == "reset-password":
        password = store.reset_password(user_id)
        return _admin_page(reset={"username": target.username, "password": password})
    if target.id == me.id:
        flash("Vous ne pouvez pas désactiver ou supprimer votre propre compte.", "error")
    elif action == "disable":
        store.set_disabled(user_id, True)
        flash(f"Compte {target.username} désactivé (ses liens secrets ne fonctionnent plus).", "ok")
    elif action == "enable":
        store.set_disabled(user_id, False)
        flash(f"Compte {target.username} réactivé.", "ok")
    elif action == "delete":
        if request.form.get("confirm") != target.username:
            flash("Suppression annulée : recopiez exactement le nom du compte pour confirmer.", "error")
        else:
            store.delete(user_id)
            flash(f"Compte {target.username} supprimé. Son dossier « {target.folder} » et ses traces "
                  "sont conservés.", "ok")
    else:
        abort(404)
    return redirect(url_for("main.admin_accounts"))
