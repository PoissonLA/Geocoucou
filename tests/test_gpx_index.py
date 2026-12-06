"""Tests de gpx_index — lancer avec : python -m unittest discover tests"""
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import gpx_index
from gpx_core import GPXLibrary
from gpx_index import GPXIndex, default_index_path, fold
from gpx_tags import write_tags

HEADER = ('<?xml version="1.0" encoding="UTF-8"?>\n'
          '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">\n')


def track_gpx(points, name=None, tags=None, desc=None, extra=""):
    """points : liste de (lat, lon, ele, 'AAAA-MM-JJTHH:MM:SSZ' ou None)"""
    meta = ""
    if name or tags or desc:
        meta = "<metadata>"
        meta += f"<name>{name}</name>" if name else ""
        meta += f"<desc>{desc}</desc>" if desc else ""
        meta += f"<keywords>{tags}</keywords>" if tags else ""
        meta += "</metadata>\n"
    pts = "".join(
        f'<trkpt lat="{lat}" lon="{lon}">' + (f"<ele>{ele}</ele>" if ele is not None else "")
        + (f"<time>{t}</time>" if t else "") + "</trkpt>"
        for lat, lon, ele, t in points)
    return HEADER + meta + extra + f"<trk><trkseg>{pts}</trkseg></trk></gpx>"


# Trace de ~11 km vers le nord, montée de 100 à 900 m puis descente à 700 m
ALPS = track_gpx([(45.0, 6.0, 100, "2024-07-14T06:00:00Z"), (45.05, 6.0, 900, "2024-07-14T09:00:00Z"),
                  (45.1, 6.0, 700, "2024-07-14T10:30:00Z")], name="Col", tags="Randonnée, Alpes",
                 desc="Belle montée au col")
# Trace de ~2,2 km plate, sans date
FLAT = track_gpx([(48.0, 2.0, 50, None), (48.02, 2.0, 50, None)], tags="Vélo")
WAYPOINTS_ONLY = (HEADER + '<wpt lat="43.5" lon="1.4"><name>Pic</name><sym>Summit</sym></wpt>'
                  '<wpt lat="43.6" lon="1.5"><name>Refuge</name></wpt></gpx>')


class IndexTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self._tmp.name, "GPX")
        os.makedirs(self.root)
        self.db = os.path.join(self._tmp.name, "index.sqlite")
        self.write("Montagne/Alpes/col.gpx", ALPS)
        self.write("Velo/plat.gpx", FLAT)
        self.write("Public/points.gpx", WAYPOINTS_ONLY)
        self.write("racine.gpx", FLAT.replace("Vélo", "Divers"))
        self.index = GPXIndex(self.root, self.db)
        self.addCleanup(self.index.close)
        self.addCleanup(self._tmp.cleanup)

    def write(self, rel, content, mtime=None):
        path = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def paths(self, records):
        return sorted(r.path for r in records)


class TestRefresh(IndexTestCase):
    def test_initial_refresh(self):
        report = self.index.refresh()
        self.assertEqual((report.added, report.updated, report.removed, report.unchanged), (4, 0, 0, 0))
        self.assertEqual(report.errors, [])
        self.assertEqual(self.index.info()["files"], 4)

    def test_incremental(self):
        self.index.refresh()
        report = self.index.refresh()
        self.assertEqual((report.added, report.updated, report.removed, report.unchanged), (0, 0, 0, 4))

        with mock.patch.object(gpx_index, "parse_gpx_file", wraps=gpx_index.parse_gpx_file) as spy:
            self.write("Velo/plat.gpx", FLAT.replace("Vélo", "Vélo, Gravel"), mtime=time.time() + 5)
            self.write("Velo/nouveau.gpx", FLAT)
            os.remove(os.path.join(self.root, "racine.gpx"))
            report = self.index.refresh()
        self.assertEqual((report.added, report.updated, report.removed, report.unchanged), (1, 1, 1, 2))
        self.assertEqual(spy.call_count, 2)  # Seuls les fichiers nouveaux ou modifiés sont relus
        self.assertEqual(self.index.get("Velo/plat.gpx").tags, ["Vélo", "Gravel"])
        self.assertIsNone(self.index.get("racine.gpx"))

    def test_full_refresh_reparses_everything(self):
        self.index.refresh()
        report = self.index.refresh(full=True)
        self.assertEqual((report.updated, report.unchanged), (4, 0))

    def test_unreadable_file_recorded_once(self):
        self.write("casse.gpx", "<gpx><trk>")
        report = self.index.refresh()
        self.assertEqual([p for p, _ in report.errors], ["casse.gpx"])
        self.assertEqual([p for p, _ in self.index.errors()], ["casse.gpx"])
        self.assertNotIn("casse.gpx", self.paths(self.index.search()))
        # Pas relu tant qu'il n'a pas changé
        self.assertEqual(self.index.refresh().errors, [])

    def test_hidden_files_and_backups_ignored(self):
        self.write(".gpx_originals/x.gpx", FLAT)
        self.write("Velo/.gpx_originals/plat.gpx.orig", FLAT)
        self.write("Velo/._plat.gpx", "binaire")
        self.index.refresh()
        self.assertEqual(self.index.info()["files"], 4)

    def test_tag_write_then_refresh(self):
        self.index.refresh()
        write_tags(os.path.join(self.root, "Velo", "plat.gpx"), ["Vélo", "Bretagne"])
        report = self.index.refresh()
        self.assertEqual(report.updated, 1)
        self.assertEqual(self.paths(self.index.search(tags_all=["bretagne"])), ["Velo/plat.gpx"])
        self.assertEqual(self.index.info()["files"], 4)  # La sauvegarde .gpx_originals n'est pas indexée

    def test_schema_upgrade_rebuilds(self):
        self.index.refresh()
        self.index.close()
        with mock.patch.object(gpx_index, "SCHEMA_VERSION", gpx_index.SCHEMA_VERSION + 1):
            index = GPXIndex(self.root, self.db)
            self.assertEqual(index.info()["files"], 0)
            self.assertEqual(index.refresh().added, 4)
            index.close()
        self.index = GPXIndex(self.root, self.db)  # Pour le nettoyage

    def test_db_of_other_root_refused(self):
        self.index.refresh()
        other = os.path.join(self._tmp.name, "Autre")
        os.makedirs(other)
        with self.assertRaises(ValueError):
            GPXIndex(other, self.db)

    def test_gpx_files_never_modified(self):
        before = {}
        for dirpath, _, names in os.walk(self.root):
            for n in names:
                p = os.path.join(dirpath, n)
                with open(p, "rb") as f:
                    before[p] = (f.read(), os.stat(p).st_mtime_ns)
        self.index.refresh()
        self.index.refresh(full=True)
        for p, (content, mtime) in before.items():
            with open(p, "rb") as f:
                self.assertEqual(f.read(), content)
            self.assertEqual(os.stat(p).st_mtime_ns, mtime)


class TestRecords(IndexTestCase):
    def setUp(self):
        super().setUp()
        self.index.refresh()

    def test_aggregates(self):
        r = self.index.get(os.path.join(self.root, "Montagne", "Alpes", "col.gpx"))
        self.assertEqual(r.folder, "Montagne/Alpes")
        self.assertEqual(r.gpx_name, "Col")
        self.assertEqual(r.tags, ["Randonnée", "Alpes"])
        self.assertAlmostEqual(r.length_km, 11.1, delta=0.2)
        self.assertAlmostEqual(r.elevation_gain_m, 800)
        self.assertAlmostEqual(r.elevation_loss_m, 200)
        self.assertEqual((r.min_elevation, r.max_elevation), (100, 900))
        self.assertEqual((r.start_time, r.end_time), ("2024-07-14T06:00:00Z", "2024-07-14T10:30:00Z"))
        self.assertEqual(r.duration_s, 4.5 * 3600)
        self.assertEqual(r.bounds, (45.0, 6.0, 45.1, 6.0))
        self.assertEqual((r.track_count, r.waypoint_count, r.point_count), (1, 0, 3))
        self.assertFalse(r.is_public)

    def test_waypoints_only_file(self):
        r = self.index.get("Public/points.gpx")
        self.assertTrue(r.is_public)
        self.assertEqual((r.track_count, r.waypoint_count), (0, 2))
        self.assertIsNone(r.length_m)
        self.assertEqual(r.bounds, (43.5, 1.4, 43.6, 1.5))

    def test_timezone_normalized_to_utc(self):
        self.write("tz.gpx", track_gpx([(45, 6, 1, "2024-07-14T08:00:00+02:00"),
                                        (45.01, 6, 1, "2024-07-14T09:00:00+02:00")]))
        self.index.refresh()
        self.assertEqual(self.index.get("tz.gpx").start_time, "2024-07-14T06:00:00Z")


class TestSearch(IndexTestCase):
    def setUp(self):
        super().setUp()
        self.index.refresh()

    def test_tags_ignore_case_and_accents(self):
        self.assertEqual(self.paths(self.index.search(tags_all=["randonnee"])), ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(tags_all=["ALPES", "Randonnée"])),
                         ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(tags_all=["Alpes", "Vélo"])), [])
        self.assertEqual(self.paths(self.index.search(tags_any=["alpes", "velo"])),
                         ["Montagne/Alpes/col.gpx", "Velo/plat.gpx"])

    def test_folders_exact_and_under(self):
        self.assertEqual(self.paths(self.index.search(folders=["Montagne"])), [])
        self.assertEqual(self.paths(self.index.search(under="Montagne")), ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(folders=[os.path.join(self.root, "Montagne", "Alpes")])),
                         ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(folders=[self.root])), ["racine.gpx"])
        self.assertEqual(self.paths(self.index.search(folders=[])), [])

    def test_under_does_not_match_sibling_prefix(self):
        self.write("Montagne2/x.gpx", FLAT)
        self.write("Mont_agne%/y.gpx", FLAT)
        self.index.refresh()
        self.assertEqual(self.paths(self.index.search(under="Montagne")), ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(under="Mont_agne%")), ["Mont_agne%/y.gpx"])

    def test_numeric_filters(self):
        self.assertEqual(self.paths(self.index.search(min_km=5)), ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(max_km=5)), ["Velo/plat.gpx", "racine.gpx"])
        self.assertEqual(self.paths(self.index.search(min_gain=500)), ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(min_elevation=800)), ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(max_gain=10)), ["Velo/plat.gpx", "racine.gpx"])

    def test_dates(self):
        self.assertEqual(self.paths(self.index.search(date_from="2024-07-14", date_to="2024-07-14")),
                         ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(date_from="2024-07-15")), [])

    def test_bbox_and_public(self):
        alps_box = (44.5, 5.5, 45.5, 6.5)
        self.assertEqual(self.paths(self.index.search(bbox=alps_box)), ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(public_only=True)), ["Public/points.gpx"])

    def test_text(self):
        self.assertEqual(self.paths(self.index.search(text="montee col")), ["Montagne/Alpes/col.gpx"])
        self.assertEqual(self.paths(self.index.search(text="VELO")), ["Velo/plat.gpx"])
        self.write("[2026][Lac Chambon] Trail.gpx", FLAT)
        self.write("Place du marché.gpx", FLAT)
        self.index.refresh()
        self.assertEqual(self.paths(self.index.search(text="lac")), ["[2026][Lac Chambon] Trail.gpx"])
        self.assertEqual(self.paths(self.index.search(text="chamb 2026")), ["[2026][Lac Chambon] Trail.gpx"])

    def test_with_tracks_and_order(self):
        self.assertEqual(self.paths(self.index.search(with_tracks=False)), ["Public/points.gpx"])
        ordered = [r.path for r in self.index.search(order="length", with_tracks=True)]
        self.assertEqual(ordered[0], "Montagne/Alpes/col.gpx")
        with self.assertRaises(ValueError):
            self.index.search(order="n'importe quoi")

    def test_all_tags_and_counts(self):
        self.write("Velo/autre.gpx", FLAT.replace("Vélo", "velo"))
        self.index.refresh()
        tags = dict(self.index.all_tags())
        self.assertEqual(tags["Vélo"] if "Vélo" in tags else tags["velo"], 2)
        self.assertEqual(self.index.folder_counts()["Velo"], 2)

    def test_load_library(self):
        lib = GPXLibrary()
        self.index.load_library(lib, self.index.search(under="Montagne") + self.index.search(public_only=True))
        self.assertEqual(len(lib.tracks), 1)
        self.assertEqual(len(lib.waypoints), 2)
        track = lib.tracks[0]
        self.assertEqual(track.file_path, os.path.join(self.root, "Montagne", "Alpes", "col.gpx"))
        self.assertEqual(track.tags, ["Randonnée", "Alpes"])
        self.assertEqual(track.geometry[0], (45.0, 6.0))
        self.assertEqual(lib.waypoints[0].icon, "Summit")
        self.assertEqual(lib.track_files(), [track.file_path])


class TestMisc(unittest.TestCase):
    def test_fold(self):
        self.assertEqual(fold("Électrique Vélo ÇA"), "electrique velo ca")

    def test_default_path_outside_tree(self):
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": "/donnees"}, clear=False):
            os.environ.pop("GPX_INDEX_PATH", None)
            path = default_index_path("/mnt/c/Users/moi/GPX")
        self.assertTrue(path.startswith("/donnees/geocoucou/index-GPX-"))
        with mock.patch.dict(os.environ, {"GPX_INDEX_PATH": "/ailleurs/x.sqlite"}):
            self.assertEqual(default_index_path("/x"), "/ailleurs/x.sqlite")

    def test_concurrent_indexes_on_same_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "r")
            os.makedirs(root)
            with open(os.path.join(root, "a.gpx"), "w") as f:
                f.write(FLAT)
            db = os.path.join(tmp, "i.sqlite")
            a, b = GPXIndex(root, db), GPXIndex(root, db)
            try:
                a.refresh(full=True)
                b.refresh(full=True)
                a.refresh(full=True)
                self.assertEqual(len(a.search()), 1)
                self.assertEqual(len(b.search()), 1)
            finally:
                a.close()
                b.close()


if __name__ == "__main__":
    unittest.main()
