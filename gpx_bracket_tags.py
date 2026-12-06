#!/usr/bin/env python3
# gpx_bracket_tags.py — Conversion des mots entre crochets des noms de fichiers en étiquettes
"""
« [2026][Alpes][Beaufortain][ViaFerrata] Roc du Vent.gpx » reçoit les étiquettes
2026, Alpes, Beaufortain, ViaFerrata dans <metadata><keywords>.

  - Par défaut, simulation : rien n'est écrit, la liste des changements est affichée.
  - Avec --apply, les étiquettes sont écrites via gpx_tags.write_tags (écriture vérifiée,
    atomique, original sauvegardé dans .gpx_originals/).
  - Les étiquettes existantes sont conservées : on ne fait qu'ajouter.
  - Les fichiers ne sont jamais renommés.

Usage :
  python gpx_bracket_tags.py RACINE                      # simulation
  python gpx_bracket_tags.py RACINE --apply              # écriture
  python gpx_bracket_tags.py RACINE --skip-years         # sans les années ([2026])
  python gpx_bracket_tags.py RACINE --alias "Ski de Fond=SkiDeFond" --alias "IdF=Ile-de-France"
"""
import argparse
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from gpx_tags import TagWriteError, normalize_tags, read_tags_fast, write_tags

BRACKET_RE = re.compile(r"\[([^\[\]]*)\]")
YEAR_RE = re.compile(r"^(19|20)\d\d$")


def _key(tag: str) -> str:
    """Clé de comparaison souple : sans casse, accents, espaces ni ponctuation"""
    decomposed = unicodedata.normalize("NFKD", tag)
    return "".join(c for c in decomposed if c.isalnum() and not unicodedata.combining(c)).casefold()


def parse_aliases(specs: Iterable[str]) -> Dict[str, str]:
    """« Ancien=Nouveau » → {clé(Ancien): Nouveau}"""
    aliases = {}
    for spec in specs:
        if "=" not in spec:
            raise ValueError(f"Alias invalide (attendu « Ancien=Nouveau ») : {spec}")
        old, new = (s.strip() for s in spec.split("=", 1))
        if not old or not new:
            raise ValueError(f"Alias invalide : {spec}")
        aliases[_key(old)] = new
    return aliases


def tags_from_name(filename: str, skip_years: bool = False,
                   aliases: Optional[Dict[str, str]] = None) -> List[str]:
    """Étiquettes déduites des crochets du nom de fichier"""
    stem = os.path.splitext(os.path.basename(filename))[0]
    tags = []
    for raw in BRACKET_RE.findall(stem):
        for tag in normalize_tags([raw]):
            if skip_years and YEAR_RE.match(tag):
                continue
            tags.append((aliases or {}).get(_key(tag), tag))
    return normalize_tags(tags)


@dataclass
class PlannedChange:
    path: str
    current: List[str]
    proposed: List[str]

    @property
    def added(self) -> List[str]:
        current = {t.casefold() for t in self.current}
        return [t for t in self.proposed if t.casefold() not in current]


@dataclass
class Plan:
    root: str
    changes: List[PlannedChange] = field(default_factory=list)
    unchanged: int = 0
    without_brackets: int = 0
    unreadable: List[Tuple[str, str]] = field(default_factory=list)

    def tag_counts(self) -> Counter:
        counts = Counter()
        for change in self.changes:
            counts.update(change.added)
        return counts

    def variants(self) -> List[List[str]]:
        """Écritures différentes d'une même étiquette (« SkiDeFond » / « Ski de Fond »)"""
        counts = self.tag_counts()
        groups = defaultdict(set)
        for tag in counts:
            groups[_key(tag)].add(tag)
        # Dans chaque groupe, l'écriture la plus fréquente en premier
        return sorted(sorted(g, key=lambda t: (-counts[t], t)) for g in groups.values() if len(g) > 1)


def list_gpx(root: str) -> List[str]:
    """Fichiers GPX sous la racine (fichiers et dossiers cachés ignorés)"""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        found += [os.path.join(dirpath, f) for f in sorted(filenames)
                  if f.lower().endswith(".gpx") and not f.startswith(".")]
    return found


def make_plan(root: str, skip_years: bool = False, aliases: Optional[Dict[str, str]] = None,
              progress: Optional[Callable[[int, int, str], None]] = None) -> Plan:
    """Calcule les changements, sans rien écrire"""
    plan = Plan(root=os.path.abspath(root))
    files = list_gpx(plan.root)
    for i, path in enumerate(files):
        if progress:
            progress(i, len(files), path)
        from_name = tags_from_name(path, skip_years, aliases)
        if not from_name:
            plan.without_brackets += 1
            continue
        try:
            current = read_tags_fast(path)
        except Exception as e:
            plan.unreadable.append((path, f"{type(e).__name__}: {e}"))
            continue
        proposed = normalize_tags(current + from_name)
        if proposed == current:
            plan.unchanged += 1
        else:
            plan.changes.append(PlannedChange(path, current, proposed))
    return plan


def apply_plan(plan: Plan, progress: Optional[Callable[[int, int, str], None]] = None
               ) -> Tuple[int, List[Tuple[str, str]]]:
    """Écrit les étiquettes ; retourne (nombre de fichiers modifiés, [(chemin, erreur)])"""
    written, failures = 0, []
    for i, change in enumerate(plan.changes):
        if progress:
            progress(i, len(plan.changes), change.path)
        try:
            if write_tags(change.path, change.proposed):
                written += 1
        except (TagWriteError, OSError) as e:
            failures.append((change.path, str(e)))
    return written, failures


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Convertit les [crochets] des noms de fichiers en étiquettes")
    parser.add_argument("root", help="Dossier racine")
    parser.add_argument("--apply", action="store_true", help="Écrire les étiquettes (sinon : simulation)")
    parser.add_argument("--skip-years", action="store_true", help="Ne pas créer d'étiquette pour les années")
    parser.add_argument("--alias", action="append", default=[], metavar="ANCIEN=NOUVEAU",
                        help="Remplacer une étiquette par une autre (répétable)")
    args = parser.parse_args(argv)

    try:
        aliases = parse_aliases(args.alias)
    except ValueError as e:
        parser.error(str(e))

    def show(i, total, path):
        print(f"\r{i + 1}/{total} {os.path.basename(path)[-60:]:<60}", end="", file=sys.stderr, flush=True)

    def clear():
        print("\r" + " " * 80 + "\r", end="", file=sys.stderr)

    plan = make_plan(args.root, args.skip_years, aliases, progress=show)
    clear()

    for change in plan.changes:
        rel = os.path.relpath(change.path, plan.root)
        existing = f"  (déjà : {', '.join(change.current)})" if change.current else ""
        print(f"{rel}\n    + {', '.join(change.added)}{existing}")

    print(f"\n{len(plan.changes)} fichier(s) à étiqueter, {plan.unchanged} déjà à jour, "
          f"{plan.without_brackets} sans crochets, {len(plan.unreadable)} illisible(s).")
    for path, error in plan.unreadable:
        print(f"  illisible : {os.path.relpath(path, plan.root)} — {error}")
    counts = plan.tag_counts()
    if counts:
        print("\nÉtiquettes ajoutées : " + ", ".join(f"{t} ({n})" for t, n in counts.most_common()))
    for group in plan.variants():
        suggestion = " ".join(f'--alias "{other}={group[0]}"' for other in group[1:])
        print("Variantes d'une même étiquette : "
              + " / ".join(f"{t} ({counts[t]})" for t in group) + f"   → pour unifier : {suggestion}")

    if not args.apply:
        print("\nSimulation : aucun fichier modifié. Relancer avec --apply pour écrire.")
        return 0

    written, failures = apply_plan(plan, progress=show)
    clear()
    print(f"\n{written} fichier(s) modifié(s) (originaux sauvegardés dans les dossiers .gpx_originals).")
    for path, error in failures:
        print(f"  NON modifié : {os.path.relpath(path, plan.root)} — {error}")
    print("Pensez à rafraîchir l'index : python gpx_index.py refresh RACINE")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
