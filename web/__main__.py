# python -m web — Lance l'interface web de Geocoucou
import argparse
import logging
import os
import sys

from . import create_app


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m web", description="Interface web de Geocoucou",
        epilog="Exemples :\n"
               "  python -m web --local --root ~/Traces          # sur sa machine, sans connexion\n"
               "  GPX_ROOT_FOLDER=/srv/traces python -m web --host 0.0.0.0   # hébergé, avec comptes",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=os.environ.get("GPX_ROOT_FOLDER"),
                        help="Dossier racine des traces (défaut : variable GPX_ROOT_FOLDER)")
    parser.add_argument("--local", action="store_true",
                        help="Sans connexion, accès complet ; n'écoute que sur cette machine")
    parser.add_argument("--auth-config", help="config.yaml (clé de session ; défaut : ./config.yaml)")
    parser.add_argument("--accounts-db", help="Base des comptes (défaut : GEOCOUCOU_ACCOUNTS_DB "
                                              "ou ~/.local/share/geocoucou/accounts.sqlite)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Adresse d'écoute (défaut : 127.0.0.1 ; 0.0.0.0 pour le réseau)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--dev", action="store_true",
                        help="Serveur de développement Flask (rechargement automatique du code)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s : %(message)s")
    if not args.root:
        parser.error("indiquez le dossier des traces avec --root ou GPX_ROOT_FOLDER")
    local_host = args.host in ("127.0.0.1", "localhost", "::1")
    if args.local and not local_host:
        parser.error("--local (sans connexion) n'est possible qu'en écoute locale (--host 127.0.0.1)")
    if args.dev and not local_host:
        # Le débogueur Flask permet d'exécuter du code depuis le navigateur
        parser.error("--dev n'est possible qu'en écoute locale (--host 127.0.0.1)")

    app = create_app(args.root, local=args.local, auth_config=args.auth_config,
                     accounts_db=args.accounts_db)
    print(f"Geocoucou : http://{'localhost' if args.host in ('127.0.0.1', '::1') else args.host}:{args.port}/",
          file=sys.stderr)
    if args.dev:
        # Pas de rechargeur : il lancerait deux fois les rafraîchissements de l'index
        app.run(host=args.host, port=args.port, debug=True, use_reloader=False, threaded=True)
    else:
        from waitress import serve
        serve(app, host=args.host, port=args.port, threads=args.threads)
    return 0


if __name__ == "__main__":
    sys.exit(main())
