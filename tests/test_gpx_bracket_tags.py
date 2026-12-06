"""Tests de gpx_bracket_tags et de read_tags_fast — lancer avec : python -m unittest discover tests"""
import contextlib
import io
import os
import tempfile
import unittest

import gpx_bracket_tags as bt
from gpx_tags import backup_path, read_tags, read_tags_fast, write_tags
from tests.test_gpx_tags import EMPTY_METADATA, GARMIN_11, GPX_10, ONE_LINE_NO_METADATA, OSMAND_11

TRACK = ('<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="t" '
         'xmlns="http://www.topografix.com/GPX/1/1">\n  <metadata>\n    <name>x</name>\n  </metadata>\n'
         '  <trk><trkseg><trkpt lat="45" lon="6"><ele>100</ele></trkpt></trkseg></trk>\n</gpx>\n')


class TestTagsFromName(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(bt.tags_from_name("/a/[2026][Alpes][Beaufortain][ViaFerrata] Roc du Vent.gpx"),
                         ["2026", "Alpes", "Beaufortain", "ViaFerrata"])

    def test_no_brackets_empty_and_duplicates(self):
        self.assertEqual(bt.tags_from_name("Lacs de Plitvitce - matin.gpx"), [])
        self.assertEqual(bt.tags_from_name("[][ Alpes ][alpes] x.gpx"), ["Alpes"])

    def test_skip_years_and_aliases(self):
        aliases = bt.parse_aliases(["Ski de Fond=SkiDeFond", "idf=Ile-de-France"])
        self.assertEqual(bt.tags_from_name("[2025][Ski de fond][IdF] x.gpx", skip_years=True, aliases=aliases),
                         ["SkiDeFond", "Ile-de-France"])
        with self.assertRaises(ValueError):
            bt.parse_aliases(["sans signe égal"])


class TestReadTagsFast(unittest.TestCase):
    def test_same_result_as_read_tags(self):
        with tempfile.TemporaryDirectory() as d:
            for i, content in enumerate([OSMAND_11, GARMIN_11, GPX_10, EMPTY_METADATA, ONE_LINE_NO_METADATA, TRACK]):
                path = os.path.join(d, f"{i}.gpx")
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
                self.assertEqual(read_tags_fast(path), read_tags(path), content[:80])
                write_tags(path, ["Un", "Deux & trois"])
                self.assertEqual(read_tags_fast(path), ["Un", "Deux & trois"])


class TestPlanAndApply(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.files = {}
        for rel, content in {
            "Ski/[2025][Saint-Moritz][SkiDeFond] Lac.gpx": TRACK,
            "Ski/[2023][Ski de Fond] Bessans.gpx": TRACK,
            "Velo/[2024][Route] Pyrénées.gpx": GARMIN_11,          # a déjà « Vélo, route »
            "Velo/Sans crochets.gpx": TRACK,
            "Velo/.gpx_originals/[X] caché.gpx": TRACK,
            "Velo/._[Mac] x.gpx": "binaire",
        }.items():
            path = os.path.join(self.root, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            self.files[rel] = path

    def snapshot(self):
        result = {}
        for dirpath, _, names in os.walk(self.root):
            for n in names:
                p = os.path.join(dirpath, n)
                with open(p, "rb") as f:
                    result[p] = f.read()
        return result

    def test_plan_writes_nothing(self):
        before = self.snapshot()
        plan = bt.make_plan(self.root)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(plan.changes), 3)
        self.assertEqual(plan.without_brackets, 1)
        by_name = {os.path.basename(c.path): c for c in plan.changes}
        pyr = by_name["[2024][Route] Pyrénées.gpx"]
        self.assertEqual(pyr.current, ["Vélo", "route"])
        self.assertEqual(pyr.proposed, ["Vélo", "route", "2024"])  # « Route » existe déjà (casse ignorée)
        self.assertEqual(pyr.added, ["2024"])
        self.assertEqual(plan.variants(), [["Ski de Fond", "SkiDeFond"]])

    def test_apply_then_idempotent(self):
        plan = bt.make_plan(self.root, aliases=bt.parse_aliases(["Ski de Fond=SkiDeFond"]))
        self.assertEqual(plan.variants(), [])
        written, failures = bt.apply_plan(plan)
        self.assertEqual((written, failures), (3, []))
        lac = self.files["Ski/[2025][Saint-Moritz][SkiDeFond] Lac.gpx"]
        self.assertEqual(read_tags(lac), ["2025", "Saint-Moritz", "SkiDeFond"])
        self.assertEqual(read_tags(self.files["Ski/[2023][Ski de Fond] Bessans.gpx"]), ["2023", "SkiDeFond"])
        self.assertTrue(os.path.exists(backup_path(lac)))
        # Fichier sans crochets, fichiers cachés : intacts
        with open(self.files["Velo/Sans crochets.gpx"], encoding="utf-8") as f:
            self.assertEqual(f.read(), TRACK)
        # Second passage : plus rien à faire
        again = bt.make_plan(self.root, aliases=bt.parse_aliases(["Ski de Fond=SkiDeFond"]))
        self.assertEqual((len(again.changes), again.unchanged), (0, 3))

    def test_cli_dry_run_and_apply(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bt.main([self.root]), 0)
        self.assertIn("Simulation : aucun fichier modifié", out.getvalue())
        self.assertIn('--alias "SkiDeFond=Ski de Fond"', out.getvalue())
        self.assertEqual(read_tags(self.files["Ski/[2023][Ski de Fond] Bessans.gpx"]), [])

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bt.main([self.root, "--apply", "--skip-years"]), 0)
        self.assertEqual(read_tags(self.files["Ski/[2023][Ski de Fond] Bessans.gpx"]), ["Ski de Fond"])


if __name__ == "__main__":
    unittest.main()
