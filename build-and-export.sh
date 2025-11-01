#!/bin/bash
# Script pour construire l'image Docker et l'exporter pour Synology

set -e

IMAGE_NAME="visu-gpx"
IMAGE_TAG="latest"
OUTPUT_FILE="visu-gpx.tar"

echo "🔨 Construction de l'image Docker..."
docker build -t ${IMAGE_NAME}:${IMAGE_TAG} .

echo "💾 Export de l'image vers ${OUTPUT_FILE}..."
docker save -o ${OUTPUT_FILE} ${IMAGE_NAME}:${IMAGE_TAG}

echo "✅ Image exportée avec succès !"
echo ""
echo "📦 Fichier créé : ${OUTPUT_FILE}"
echo ""
echo "📤 Pour transférer sur Synology :"
echo "   scp ${OUTPUT_FILE} admin@votre-synology-ip:/volume1/docker/"
echo ""
echo "🔧 Sur Synology, chargez l'image avec :"
echo "   docker load -i /volume1/docker/${OUTPUT_FILE}"
echo ""
echo "📊 Taille du fichier :"
ls -lh ${OUTPUT_FILE}

