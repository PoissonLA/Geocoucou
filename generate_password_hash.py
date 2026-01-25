#!/usr/bin/env python3
"""
Script utilitaire pour générer les hash de mots de passe pour streamlit-authenticator
Usage: python generate_password_hash.py
"""
import bcrypt

if __name__ == "__main__":
    password = input("Entrez le mot de passe à hasher : ")
    hashed_password = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
    print(f"\nMot de passe hashé : {hashed_password}")
    print("\nCopiez cette valeur dans votre fichier config.yaml")
