# Guide de déploiement sur Synology

## Méthode 1 : Via l'interface Docker de Synology (avec image pré-construite)

### Étape 1 : Construire l'image sur votre machine

Sur votre machine locale (Windows/Mac/Linux), dans le dossier du projet :

```bash
# Construire l'image
docker build -t visu-gpx:latest .

# Exporter l'image en fichier tar
docker save -o visu-gpx.tar visu-gpx:latest
```

### Étape 2 : Transférer l'image sur Synology

Transférez le fichier `visu-gpx.tar` sur votre Synology (via File Station, SCP, etc.)

### Étape 3 : Charger l'image dans Docker (via SSH)

Connectez-vous en SSH à votre Synology :

```bash
ssh admin@votre-synology-ip

# Charger l'image dans Docker
docker load -i /chemin/vers/visu-gpx.tar

# Vérifier que l'image est chargée
docker images | grep visu-gpx
```

### Étape 4 : Créer le conteneur via l'interface web

1. Ouvrez **Docker** dans l'interface Synology
2. Allez dans **Conteneur** > **Créer**
3. Sélectionnez l'image **visu-gpx:latest**
4. Cliquez sur **Paramètres avancés** et configurez :

   **Volume** :
   - Cliquez sur **Ajouter un dossier**
   - Dossier : `/volume1/docker/gpx` (ou votre chemin GPX)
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

---

## Méthode 2 : Construire directement sur Synology via SSH (Recommandé)

### Étape 1 : Transférer les fichiers du projet

Transférez tout le dossier `visu_gpx` sur votre Synology (via File Station, SCP, etc.) vers `/volume1/docker/visu_gpx`

### Étape 2 : Se connecter en SSH et construire l'image

```bash
ssh admin@votre-synology-ip

# Aller dans le dossier du projet
cd /volume1/docker/visu_gpx

# Construire l'image Docker
docker build -t visu-gpx:latest .
```

Cela prendra quelques minutes la première fois (téléchargement des couches).

### Étape 3 : Créer le conteneur via l'interface web

Suivez les étapes de la **Méthode 1, Étape 4** pour créer le conteneur via l'interface.

---

## Méthode 3 : Utiliser docker-compose (via SSH - Le plus simple)

### Étape 1 : Transférer les fichiers

Transférez tout le dossier `visu_gpx` sur votre Synology vers `/volume1/docker/visu_gpx`

### Étape 2 : Modifier docker-compose.yml

Éditez le fichier `docker-compose.yml` et ajustez le chemin du volume GPX :

```yaml
volumes:
  - /volume1/docker/gpx:/data/gpx:ro  # Modifiez selon votre configuration
```

### Étape 3 : Lancer avec docker-compose

```bash
ssh admin@votre-synology-ip
cd /volume1/docker/visu_gpx

# Construire et lancer en une commande
docker-compose up -d

# Voir les logs
docker-compose logs -f

# Arrêter
docker-compose down
```

**Note** : Docker Compose n'est pas installé par défaut sur Synology. Vous pouvez :
- L'installer via Docker Compose V2 (disponible dans les packages)
- Ou utiliser les méthodes 1 ou 2 ci-dessus

---

## Vérification

Après le démarrage du conteneur, accédez à :
```
http://votre-synology-ip:8501
```

Dans le champ "Dossier racine", entrez : `/data/gpx`

---

## Commandes utiles

```bash
# Voir les images Docker
docker images

# Voir les conteneurs en cours d'exécution
docker ps

# Voir les logs d'un conteneur
docker logs visu-gpx

# Arrêter un conteneur
docker stop visu-gpx

# Redémarrer un conteneur
docker restart visu-gpx

# Supprimer un conteneur
docker rm visu-gpx

# Supprimer une image
docker rmi visu-gpx:latest
```

