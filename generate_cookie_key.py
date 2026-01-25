#!/usr/bin/env python3
"""
Script utilitaire pour générer une clé aléatoire sécurisée pour cookie.key
Usage: python generate_cookie_key.py
"""
import secrets
import string

if __name__ == "__main__":
    # Générer une clé aléatoire de 64 caractères
    alphabet = string.ascii_letters + string.digits + string.punctuation
    cookie_key = ''.join(secrets.choice(alphabet) for _ in range(64))
    
    print(f"\nClé générée : {cookie_key}")
    print("\nCopiez cette valeur dans votre fichier config.yaml pour remplacer 'cookie.key'")
    print("\n⚠️  IMPORTANT : Gardez cette clé secrète et ne la partagez pas !")
