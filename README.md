# GEOCOUCOU - Visualisation de fichiers GPX

Application Streamlit pour visualiser et analyser vos fichiers GPX sur une carte interactive.

## Installation locale

```bash
# Activer l'environnement virtuel
source venv/bin/activate

# Installer les dépendances
pip install -r requirements.txt

# Lancer l'application
streamlit run app.py
```

## Déploiement Docker sur Synology

### Prérequis

- Synology avec Docker installé (via le gestionnaire de paquets)
- Accès SSH au serveur Synology (ou utilisez Docker via l'interface web)

### Option 1 : Utilisation de docker-compose (recommandé)

1. **Préparer votre répertoire GPX sur Synology** :
   - Créez un répertoire pour vos fichiers GPX (ex: `/volume1/docker/gpx`)
   - Placez vos fichiers et dossiers GPX dans ce répertoire

2. **Transférer les fichiers sur Synology** :
   ```bash
   # Depuis votre machine, copiez le projet sur Synology
   scp -r visu_gpx/ user@synology:/volume1/docker/visu_gpx/
   ```

3. **Modifier docker-compose.yml** :
   - Ouvrez `docker-compose.yml`
   - Modifiez le chemin du volume pour correspondre à votre répertoire GPX :
     ```yaml
     volumes:
       - /volume1/docker/gpx:/data/gpx:ro
     ```

4. **Construire et lancer le conteneur** :
   ```bash
   ssh user@synology
   cd /volume1/docker/visu_gpx
   docker-compose up -d
   ```

5. **Accéder à l'application** :
   - Ouvrez votre navigateur et allez à `http://synology-ip:8501`
   - Dans le champ "Dossier racine", entrez `/data/gpx` (le chemin dans le conteneur)

### Option 2 : Utilisation via l'interface Docker de Synology

1. **Construire l'image** :
   - Connectez-vous à l'interface web Synology
   - Allez dans "Docker" > "Registry"
   - Ou construisez depuis les fichiers : "Docker" > "Image" > "Ajouter" > "Depuis un fichier"

2. **Créer le conteneur** :
   - "Docker" > "Conteneur" > "Créer"
   - Configurez :
     - **Image** : `visu-gpx` (après construction)
     - **Port** : `8501:8501`
     - **Volume** : 
       - Chemin hôte : `/volume1/docker/gpx`
       - Chemin conteneur : `/data/gpx`
       - Mode : Lecture seule (read-only)
     - **Variables d'environnement** :
       - `GPX_ROOT=/data/gpx`
       - `STREAMLIT_SERVER_PORT=8501`
       - `STREAMLIT_SERVER_ADDRESS=0.0.0.0`
       - `STREAMLIT_SERVER_HEADLESS=true`
     - **Redémarrage automatique** : Activé

3. **Lancer le conteneur** et accéder à `http://synology-ip:8501`

### Commandes utiles

```bash
# Voir les logs
docker-compose logs -f

# Arrêter le conteneur
docker-compose down

# Redémarrer le conteneur
docker-compose restart

# Reconstruire l'image
docker-compose build --no-cache
```

### Configuration du chemin GPX

Le chemin par défaut dans le conteneur est `/data/gpx`. Vous pouvez :

1. **Utiliser la variable d'environnement** : Le champ "Dossier racine" sera pré-rempli avec `/data/gpx`
2. **Utiliser un autre chemin** : Vous pouvez monter un autre volume et modifier `GPX_ROOT` dans `docker-compose.yml`

### Sécurité

- Les volumes sont montés en **lecture seule** (`:ro`) pour protéger vos fichiers GPX
- L'application est accessible sur le réseau local uniquement (port 8501)
- Pour une utilisation sur Internet, configurez un reverse proxy (nginx, traefik) avec authentification

### Dépannage

**Le conteneur ne démarre pas** :
```bash
docker-compose logs visu-gpx
```

**Les fichiers GPX ne s'affichent pas** :
- Vérifiez que le volume est correctement monté : `docker inspect visu-gpx | grep -A 10 Mounts`
- Vérifiez les permissions du répertoire GPX sur Synology
- Assurez-vous que le chemin dans l'application est `/data/gpx`

**L'application est lente** :
- Augmentez les limites de mémoire dans `docker-compose.yml`
- Vérifiez les ressources disponibles sur votre Synology
