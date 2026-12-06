#!/usr/bin/env python3
"""
Script utilitaire pour nettoyer un fichier GPX en enlevant les données personnelles.
Crée une version « partageable » du GPX ; l'original n'est jamais modifié.

L'anonymisation est celle de gpx_publish.py (liste blanche : seuls la géométrie, les altitudes,
les noms, descriptions, étiquettes et icônes de waypoints sont conservés). Pour publier
directement dans le dossier Public de la bibliothèque, utiliser gpx_publish.py.

Usage: python clean_gpx.py <chemin_vers_fichier.gpx> [--output <fichier_sortie.gpx>] [--trim 300]
"""

import argparse
import os
import sys

from gpx_publish import PublishError, PublishOptions, anonymize_file


def clean_gpx_file(input_path: str, output_path: str = None, trim_m: float = 0.0,
                   overwrite: bool = False) -> bool:
    """
    Nettoie un fichier GPX en supprimant les données personnelles.

    Args:
        input_path: Chemin vers le fichier GPX d'entrée (jamais modifié)
        output_path: Chemin du fichier de sortie (par défaut : <nom>_clean.gpx)
        trim_m: Mètres retirés au début et à la fin des traces
        overwrite: Autoriser le remplacement d'un fichier de sortie existant

    Returns:
        True si succès, False sinon
    """
    if not os.path.exists(input_path):
        print(f"Erreur : Le fichier {input_path} n'existe pas.")
        return False

    if output_path is None:
        base_name, extension = os.path.splitext(input_path)
        output_path = f"{base_name}_clean{extension}"

    try:
        removed = anonymize_file(input_path, output_path, PublishOptions(trim_m=trim_m), overwrite)
    except (PublishError, OSError, ValueError) as e:
        print(f"Erreur lors du nettoyage du fichier GPX : {e}")
        return False

    print(f"✅ Fichier nettoyé créé : {output_path}")
    print(f"   Fichier original : {input_path} (non modifié)")
    print("   Données supprimées : " + (", ".join(f"{k} : {n}" for k, n in removed.items()) or "aucune"))
    return True


def main():
    parser = argparse.ArgumentParser(
        description="Nettoie un fichier GPX en supprimant les données personnelles (dates, vitesses, etc.)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Exemples:
  python clean_gpx.py trace.gpx
  python clean_gpx.py trace.gpx --output trace_partageable.gpx
  python clean_gpx.py trace.gpx --trim 300
        """
    )
    parser.add_argument('input_file', help='Chemin vers le fichier GPX à nettoyer')
    parser.add_argument('-o', '--output', dest='output_file',
                        help='Chemin du fichier de sortie (par défaut: <nom_fichier>_clean.gpx)')
    parser.add_argument('--trim', type=float, default=0.0, metavar='MÈTRES',
                        help='Retirer ces mètres au début et à la fin des traces')
    parser.add_argument('--force', action='store_true', help='Remplacer le fichier de sortie s\'il existe')
    args = parser.parse_args()

    success = clean_gpx_file(args.input_file, args.output_file, args.trim, args.force)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
