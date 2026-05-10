#!/usr/bin/env python3
"""
Script utilitaire pour nettoyer un fichier GPX en enlevant les données personnelles.
Supprime les dates, vitesses, fréquences cardiaques, et autres métadonnées personnelles
pour créer une version "partageable" du GPX.

Usage: python clean_gpx.py <chemin_vers_fichier.gpx> [--output <fichier_sortie.gpx>]
"""

import sys
import argparse
import os
from datetime import datetime

try:
    import gpxpy
    import gpxpy.gpx
except ImportError:
    print("Erreur : gpxpy n'est pas installé.")
    print("Installez-le avec : pip install gpxpy")
    sys.exit(1)


def clean_gpx_file(input_path: str, output_path: str = None) -> bool:
    """
    Nettoie un fichier GPX en supprimant les données personnelles.
    
    Args:
        input_path: Chemin vers le fichier GPX d'entrée
        output_path: Chemin vers le fichier GPX de sortie (optionnel)
    
    Returns:
        True si succès, False sinon
    """
    if not os.path.exists(input_path):
        print(f"Erreur : Le fichier {input_path} n'existe pas.")
        return False
    
    try:
        # Lire le fichier GPX
        with open(input_path, 'r', encoding='utf-8') as f:
            gpx = gpxpy.parse(f)
        
        # Nettoyer les métadonnées du fichier
        if gpx.time:
            gpx.time = None
        if gpx.author_name:
            gpx.author_name = None
        if gpx.author_email:
            gpx.author_email = None
        if gpx.description:
            # Garder la description mais on peut la nettoyer si nécessaire
            pass
        
        # Nettoyer les traces
        for track in gpx.tracks:
            # Nettoyer les métadonnées de la trace
            if track.comment:
                track.comment = None
            
            for segment in track.segments:
                for point in segment.points:
                    # Supprimer la date/heure
                    point.time = None
                    
                    # Supprimer les extensions (vitesse, fréquence cardiaque, etc.)
                    if point.extensions:
                        point.extensions = []
                    
                    # Garder uniquement : latitude, longitude, altitude
                    # (l'altitude peut être gardée car elle n'est pas vraiment personnelle)
            
            # Nettoyer les extensions de la trace
            if track.extensions:
                track.extensions = []
        
        # Nettoyer les routes
        for route in gpx.routes:
            if route.comment:
                route.comment = None
            
            for point in route.points:
                point.time = None
                if point.extensions:
                    point.extensions = []
            
            if route.extensions:
                route.extensions = []
        
        # Nettoyer les waypoints (garder mais nettoyer les extensions)
        for waypoint in gpx.waypoints:
            waypoint.time = None
            if waypoint.extensions:
                # Garder les extensions des waypoints mais nettoyer les données personnelles
                # On peut les supprimer complètement ou les filtrer
                waypoint.extensions = []
        
        # Nettoyer les extensions au niveau du fichier
        if gpx.extensions:
            gpx.extensions = []
        
        # Déterminer le chemin de sortie
        if output_path is None:
            # Créer un nom de fichier avec suffixe "_clean"
            base_name = os.path.splitext(input_path)[0]
            extension = os.path.splitext(input_path)[1]
            output_path = f"{base_name}_clean{extension}"
        
        # Sauvegarder le fichier nettoyé
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(gpx.to_xml())
        
        print(f"✅ Fichier nettoyé créé : {output_path}")
        print(f"   Fichier original : {input_path}")
        print(f"   Données supprimées : dates, vitesses, fréquences cardiaques, extensions personnelles")
        return True
        
    except Exception as e:
        print(f"Erreur lors du nettoyage du fichier GPX : {e}")
        import traceback
        traceback.print_exc()
        return False


def main():
    parser = argparse.ArgumentParser(
        description="Nettoie un fichier GPX en supprimant les données personnelles (dates, vitesses, etc.)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Exemples:
  python clean_gpx.py trace.gpx
  python clean_gpx.py trace.gpx --output trace_partageable.gpx
  python clean_gpx.py /chemin/vers/trace.gpx
        """
    )
    parser.add_argument(
        'input_file',
        help='Chemin vers le fichier GPX à nettoyer'
    )
    parser.add_argument(
        '-o', '--output',
        dest='output_file',
        help='Chemin vers le fichier GPX de sortie (par défaut: <nom_fichier>_clean.gpx)'
    )
    
    args = parser.parse_args()
    
    success = clean_gpx_file(args.input_file, args.output_file)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
