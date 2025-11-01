@echo off
REM Script Windows pour construire l'image Docker et l'exporter pour Synology

set IMAGE_NAME=visu-gpx
set IMAGE_TAG=latest
set OUTPUT_FILE=visu-gpx.tar

echo 🔨 Construction de l'image Docker...
docker build -t %IMAGE_NAME%:%IMAGE_TAG% .

if %ERRORLEVEL% NEQ 0 (
    echo ❌ Erreur lors de la construction de l'image
    exit /b 1
)

echo 💾 Export de l'image vers %OUTPUT_FILE%...
docker save -o %OUTPUT_FILE% %IMAGE_NAME%:%IMAGE_TAG%

if %ERRORLEVEL% NEQ 0 (
    echo ❌ Erreur lors de l'export de l'image
    exit /b 1
)

echo ✅ Image exportée avec succès !
echo.
echo 📦 Fichier créé : %OUTPUT_FILE%
echo.
echo 📤 Pour transférer sur Synology :
echo    Utilisez File Station ou WinSCP pour transférer %OUTPUT_FILE%
echo.
echo 🔧 Sur Synology (via SSH), chargez l'image avec :
echo    docker load -i /volume1/docker/%OUTPUT_FILE%
echo.
echo 📊 Taille du fichier :
dir %OUTPUT_FILE%

pause

