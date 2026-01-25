#!/usr/bin/env python3
"""Script pour extraire icon_mapping depuis app.py et créer icon_mapping.json"""
import re
import json
import ast

# Lire app.py
with open('app.py', 'r', encoding='utf-8') as f:
    content = f.read()

# Trouver le dictionnaire icon_mapping
match = re.search(r'icon_mapping\s*=\s*\{', content)
if not match:
    print("Erreur: icon_mapping non trouvé")
    exit(1)

start = match.end() - 1  # Inclure l'accolade ouvrante
# Trouver l'accolade fermante correspondante
depth = 0
end = start
for i in range(start, len(content)):
    if content[i] == '{':
        depth += 1
    elif content[i] == '}':
        depth -= 1
        if depth == 0:
            end = i + 1
            break

# Extraire le dictionnaire
dict_str = content[start:end]

# Évaluer le dictionnaire (en sécurité)
try:
    icon_mapping = ast.literal_eval(dict_str)
except Exception as e:
    print(f"Erreur lors de l'évaluation: {e}")
    exit(1)

# Sauvegarder en JSON
with open('icon_mapping.json', 'w', encoding='utf-8') as f:
    json.dump(icon_mapping, f, ensure_ascii=False, indent=2)

print(f"✅ Fichier icon_mapping.json créé avec {len(icon_mapping)} entrées")
