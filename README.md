# Geocoucou

## Interface web (Flask)

```
source venvs/venv310/bin/activate
pip install -r requirements.txt

# Sur sa machine, sans connexion (n'écoute que sur 127.0.0.1)
python -m web --local --root "/chemin/vers/Carte"

# Hébergé : comptes dans config.yaml (voir config.yaml.example), visiteurs = dossier Public
GPX_ROOT_FOLDER=/chemin/vers/Carte python -m web --host 0.0.0.0 --port 8000
```

Puis ouvrir http://localhost:8000/. Options : `python -m web --help` ; variables
d'environnement : voir `web/__init__.py`.

## Ancienne interface (Streamlit)

```
streamlit run app.py
```

## Tests

```
python -m unittest discover tests
```
