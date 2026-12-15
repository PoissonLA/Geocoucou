# Geocoucou

Bibliothèque de traces GPX : carte, recherche transversale, étiquettes, upload et publication
anonymisée dans un dossier Public.

Principe : **les fichiers GPX restent autonomes et les originaux ne sont jamais abîmés**.
L'index SQLite n'est qu'un cache (reconstructible) ; la seule modification apportée à un fichier
est l'écriture de ses étiquettes, après sauvegarde de l'original dans `.gpx_originals/`.

Toutes les commandes se lancent depuis le dossier du projet, avec le Python du venv
(`source venvs/venv310/bin/activate`, ou `venvs/venv310/bin/python` à la place de `python`).
Dans les exemples, `RACINE` est le dossier des traces (celui qui contient `Public/` et `Privé/`).

## Interface web

```
pip install -r requirements.txt

# Sur sa machine, sans connexion (n'écoute que sur 127.0.0.1)
python -m web --local --root RACINE

# Hébergé : comptes dans config.yaml (voir config.yaml.example) ; sans connexion, seul Public est visible
GPX_ROOT_FOLDER=RACINE python -m web --host 127.0.0.1 --port 8502
```

Puis ouvrir http://localhost:8000/ (mode local) ou passer par le proxy nginx (hébergé).
Options : `python -m web --help`. Variables d'environnement (voir `web/__init__.py`) :

| Variable | Rôle |
|---|---|
| `GPX_ROOT_FOLDER` | dossier racine des traces |
| `GEOCOUCOU_ACCOUNTS_DB` | base des comptes (défaut : `~/.local/share/geocoucou/accounts.sqlite`) — **à sauvegarder** |
| `GEOCOUCOU_PRIVATE_FOLDER` | dossier contenant les dossiers personnels (défaut : `Privé`) |
| `GPX_AUTH_CONFIG` | `config.yaml`, dont seule la section `cookie` (clé de session) est lue |
| `GPX_INDEX_PATH` | emplacement de l'index (défaut : `~/.local/share/geocoucou/`) |
| `GEOCOUCOU_REFRESH_MINUTES` | rafraîchissement automatique de l'index (défaut 15, 0 = jamais) |
| `GEOCOUCOU_SECURE_COOKIE=1` | cookie de session réservé à HTTPS |
| `GEOCOUCOU_PROXY=1` | derrière un proxy inverse (nginx) |

Clé de session : `python generate_cookie_key.py`, à mettre dans `cookie.key` de `config.yaml`.

### Comptes et partages

- **Visiteurs** : dossier `Public/` en lecture.
- **Comptes** : chacun a un dossier personnel `Privé/<nom>` où il peut ajouter des traces, créer
  des dossiers et modifier les étiquettes. Il voit Public, son dossier et les dossiers partagés
  avec lui, et peut publier une copie anonymisée de ses traces dans Public (il ne peut remplacer
  ou étiqueter que ses propres publications).
- **Administratrice** : voit et modifie tout, sauf les dossiers personnels des autres comptes
  (elle ne les voit que s'ils sont partagés avec elle) ; page « Comptes » pour créer un compte (mot de
  passe provisoire généré, à changer à la première connexion), régénérer un mot de passe,
  désactiver ou supprimer un compte (son dossier et ses traces sont conservés).
- **Partage de dossier** (page « Mon compte ») : un de ses dossiers, avec un autre compte, en
  lecture ou en écriture.
- **Lien secret** : accès en lecture, sans compte, à une trace (bouton dans sa fiche) ou à un
  dossier (page « Mon compte ») ; supprimer le lien coupe l'accès.

Dépannage en ligne de commande (sur le serveur, avec la même `GEOCOUCOU_ACCOUNTS_DB`) :
```
python -m web.accounts list
python -m web.accounts reset-password NOM          # mot de passe oublié, y compris le sien
python -m web.accounts create NOM --admin --folder "Privé/NOM"
python -m web.accounts import-config config.yaml --admin NOM --folder "NOM=Privé/DOSSIER"
```

### Mise à jour du serveur

```
cd /var/www/geocoucou
git pull --ff-only
venvs/venv310/bin/python -m unittest discover tests
sudo systemctl restart geocoucou
```

## Outils en ligne de commande

### Étiquettes d'un fichier — `gpx_tags.py`
```
python gpx_tags.py show   trace.gpx
python gpx_tags.py add    trace.gpx Randonnée Alpes
python gpx_tags.py remove trace.gpx Alpes
python gpx_tags.py set    trace.gpx "Vélo, Bretagne"   # remplace toutes les étiquettes
```
Seul le champ `<keywords>` est modifié, avec vérification avant enregistrement ; l'original est
sauvegardé dans `.gpx_originals/` à la première modification.

### Mots entre crochets du nom de fichier → étiquettes — `gpx_bracket_tags.py`
```
python gpx_bracket_tags.py RACINE                      # simulation, rien n'est écrit
python gpx_bracket_tags.py RACINE --apply --alias "Ski de Fond=SkiDeFond"
```
- `--skip-years` : pas d'étiquette pour les années (`[2023]`) ;
- `--alias ANCIEN=NOUVEAU` : regroupe deux orthographes (répétable).

Relancer ne crée ni doublon ni nouvelle modification.

### Index et recherche transversale — `gpx_index.py`
```
python gpx_index.py refresh RACINE          # mise à jour incrémentale (--full : tout relire)
python gpx_index.py search  RACINE --tag Randonnée --tag Alpes --min-km 10 --max-gain 1200
python gpx_index.py search  RACINE --text "lac" --under "Privé/Vélo" --from 2024-01-01
python gpx_index.py tags    RACINE          # étiquettes et nombre de traces
python gpx_index.py info    RACINE          # résumé de l'index
python gpx_index.py errors  RACINE          # fichiers illisibles
```

| Option de `search` | Effet |
|---|---|
| `--tag` | étiquette requise (toutes doivent être présentes) |
| `--any-tag` | au moins une de ces étiquettes |
| `--under` | dossier et ses sous-dossiers |
| `--text` | recherche libre (début de mot, accents ignorés) |
| `--min-km`, `--max-km` | distance |
| `--min-gain`, `--max-gain` | D+ en mètres |
| `--from`, `--to` | dates, au format AAAA-MM-JJ |
| `--public` | uniquement le dossier Public |
| `--order` | tri : `date`, `date_asc`, `path`, `length`, `gain` |
| `--limit` | nombre maximal de résultats |

Option globale `--db` : emplacement de la base (sinon `GPX_INDEX_PATH` ou le défaut).

### Publication anonymisée dans Public — `gpx_publish.py`
```
python gpx_publish.py Privé/Rando/trace.gpx --root RACINE --dry-run   # aperçu
python gpx_publish.py Privé/Rando/trace.gpx --root RACINE --to Rando --trim 300
```
- `--to` : sous-dossier de Public (créé si besoin) ;
- `--name` : nom du fichier publié ;
- `--trim M` : retire M mètres au début et à la fin ;
- `--no-description` : retire les descriptions ;
- `--replace` : remplace une publication précédente (seulement si elle a été créée par Geocoucou).

Les descriptions conservées sont affichées pour relecture. `--root` est inutile si
`GPX_ROOT_FOLDER` est défini.

### Nettoyage d'un fichier hors bibliothèque — `clean_gpx.py`
```
python clean_gpx.py trace.gpx [-o sortie.gpx] [--trim 300] [--force]
```
Crée `trace_clean.gpx` (même anonymisation que la publication) ; `--force` pour remplacer une
sortie existante.

### Upload et création de dossiers — `gpx_files.py`
```
python gpx_files.py mkdir  RACINE "Privé/Vélo/2027" --parents
python gpx_files.py upload RACINE "Privé/Rando" a.gpx b.gpx --tag Randonnée --tag Alpes
```
Fichiers copiés tels quels ; un nom déjà pris devient « nom (2).gpx » (rien n'est écrasé).

## Sauvegarde et ménage

La copie de référence est celle du serveur. Sauvegarder aussi la base des comptes
(`GEOCOUCOU_ACCOUNTS_DB`), qui n'est pas un cache : elle contient comptes, partages et liens. Sauvegarde vers le PC (sens unique, du serveur vers
le PC ; sans `--delete`, un fichier supprimé sur le serveur reste dans la sauvegarde) :
```
rsync -av UTILISATEUR@SERVEUR:RACINE/ "/mnt/c/Users/…/Sauvegarde-Geocoucou/"
```
Restauration : même commande dans l'autre sens, puis `sudo systemctl restart geocoucou`
(l'index se reconstruit au démarrage).

Originaux sauvegardés (`.gpx_originals/`) : on peut les supprimer quand les fichiers conviennent.
Une sauvegarde n'est créée qu'à la première modification d'un fichier : une fois supprimée, la
version d'origine est perdue (sauf dans la sauvegarde PC). Faire un rsync avant le ménage.
```
# Lister les originaux de plus de 6 mois
find RACINE -path '*/.gpx_originals/*.orig' -mtime +180 -print
# Les supprimer, puis retirer les dossiers .gpx_originals vides
find RACINE -path '*/.gpx_originals/*.orig' -mtime +180 -delete
find RACINE -type d -name .gpx_originals -empty -delete
```
`-mtime` porte sur la date du fichier d'origine (conservée par la copie) ; sans `-mtime +180`,
tous les originaux sont supprimés.

## Ancienne interface (Streamlit)

```
streamlit run app.py
```

## Tests

```
python -m unittest discover tests
```

## Licence

Code sous licence MIT (voir `LICENSE`) : libre d'utilisation, de modification et de
redistribution, en conservant la mention de copyright. Les bibliothèques incluses dans
`web/static/vendor/` (Leaflet, Leaflet.markercluster, htmx) gardent leur propre licence.
