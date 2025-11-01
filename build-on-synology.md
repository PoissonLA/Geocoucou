# Construire l'image directement sur Synology

## Étape 1 : Transférer les fichiers sur Synology

### Option A : Via File Station (Interface Web)
1. Ouvrez **File Station** dans l'interface Synology
2. Naviguez vers `/volume1/docker/` (ou créez le dossier si nécessaire)
3. Créez un dossier `visu_gpx`
4. Téléversez tous les fichiers du projet :
   - `app.py`
   - `Dockerfile`
   - `requirements.txt`
   - `logo.jpg` (si disponible)
   - `.dockerignore`

### Option B : Via SCP (depuis votre machine)
```bash
scp -r /mnt/c/Users/Laure-Anne/Documents/Workspace/visu_gpx/* admin@votre-synology-ip:/volume1/docker/visu_gpx/
```

## Étape 2 : Se connecter en SSH

```bash
ssh admin@votre-synology-ip
```

## Étape 3 : Construire l'image Docker

```bash
# Aller dans le dossier du projet
cd /volume1/docker/visu_gpx

# Construire l'image (cela prendra quelques minutes la première fois)
docker build -t visu-gpx:latest .

# Vérifier que l'image est créée
docker images | grep visu-gpx
```

## Étape 4 : Créer le conteneur via l'interface Docker

1. Ouvrez **Docker** dans l'interface Synology
2. Allez dans **Conteneur** > **Créer**
3. Sélectionnez l'image **visu-gpx:latest**
4. Cliquez sur **Paramètres avancés** :

   **Volume** :
   - Cliquez sur **Ajouter un dossier**
   - Dossier : `/volume1/docker/gpx` (créez ce dossier et placez-y vos fichiers GPX)
   - Chemin de montage : `/data/gpx`
   - Mode : Lecture seule ☑️

   **Port** :
   - Port local : `8501`
   - Port conteneur : `8501`

   **Variables d'environnement** :
   - `GPX_ROOT` = `/data/gpx`
   - `STREAMLIT_SERVER_PORT` = `8501`
   - `STREAMLIT_SERVER_ADDRESS` = `0.0.0.0`
   - `STREAMLIT_SERVER_HEADLESS` = `true`

   **Redémarrage automatique** :
   - Activez "Redémarrer automatiquement le conteneur"

5. Cliquez sur **Créer** puis **Démarrer**

## Accéder à l'application

Ouvrez votre navigateur et allez à :
```
http://votre-synology-ip:8501
```

Dans le champ "Dossier racine", entrez : `/data/gpx`

