"""Tests de gpx_core — lancer avec : python -m unittest discover tests"""
import csv
import json
import os
import tempfile
import unittest
from unittest import mock

import gpx_core
from gpx_core import (
    GPXLibrary,
    build_tree,
    compute_elevation_profile,
    elevation_gain,
    elevation_stats,
    emoji_for_icon,
    list_gpx_files,
    simplify_line,
    write_csv,
)

GPX_HEADER = ('<?xml version="1.0" encoding="UTF-8"?>\n'
              '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1" '
              'xmlns:osmand="https://osmand.net">\n')


def trkpts(points):
    return "".join(f'<trkpt lat="{lat}" lon="{lon}"><ele>{ele}</ele></trkpt>' for lat, lon, ele in points)


def write_gpx(path, body):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(GPX_HEADER + body + "</gpx>")


SIMPLE_TRACK = "<trk><trkseg>" + trkpts([(45.0, 3.0, 100), (45.001, 3.0, 110), (45.002, 3.0, 105)]) + "</trkseg></trk>"


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()


class TestListAndLoad(TempDirTestCase):
    def test_no_duplicates_when_parent_and_child_selected(self):
        parent = os.path.join(self.root, "parent")
        child = os.path.join(parent, "enfant")
        write_gpx(os.path.join(parent, "a.gpx"), SIMPLE_TRACK)
        write_gpx(os.path.join(child, "b.gpx"), SIMPLE_TRACK)

        # La sélection de l'arborescence contient le parent ET l'enfant
        files = list_gpx_files([parent, child, child])
        self.assertEqual(len(files), 2)

        lib = GPXLibrary()
        lib.load_folders([parent, child])
        self.assertEqual(len(lib.tracks), 2)

    def test_hidden_files_ignored(self):
        write_gpx(os.path.join(self.root, "a.gpx"), SIMPLE_TRACK)
        with open(os.path.join(self.root, "._a.gpx"), "wb") as f:
            f.write(b"\x00\x05\x16\x07Mac OS X")
        self.assertEqual([os.path.basename(f) for f in list_gpx_files([self.root])], ["a.gpx"])
        self.assertEqual(build_tree(self.root)["gpx_count"], 1)

    def test_unselected_child_is_ignored(self):
        parent = os.path.join(self.root, "parent")
        write_gpx(os.path.join(parent, "a.gpx"), SIMPLE_TRACK)
        write_gpx(os.path.join(parent, "enfant", "b.gpx"), SIMPLE_TRACK)
        self.assertEqual([os.path.basename(f) for f in list_gpx_files([parent])], ["a.gpx"])

    def test_multi_segment_track_stats_are_per_segment(self):
        seg1 = trkpts([(45.0, 3.0, 100), (45.01, 3.0, 200)])
        seg2 = trkpts([(46.0, 3.0, 500), (46.001, 3.0, 510)])
        path = os.path.join(self.root, "multi.gpx")
        write_gpx(path, f"<trk><trkseg>{seg1}</trkseg><trkseg>{seg2}</trkseg></trk>")

        lib = GPXLibrary()
        lib.load_file(path)
        self.assertEqual(len(lib.tracks), 2)
        first, second = lib.tracks
        self.assertGreater(first.length, second.length * 5)
        self.assertAlmostEqual(first.elevation_gain, 100)
        self.assertAlmostEqual(second.elevation_gain, 10)
        self.assertEqual(lib.track_files(), [path])

    def test_waypoint_osmand_icon_and_description(self):
        path = os.path.join(self.root, "wpt.gpx")
        write_gpx(path, '<wpt lat="45.1" lon="3.1"><name>Chez Paul</name><desc>Bon</desc><sym>Flag</sym>'
                        '<extensions><osmand:icon>restaurants</osmand:icon></extensions></wpt>')
        lib = GPXLibrary()
        lib.load_file(path)
        wpt = lib.waypoints[0]
        self.assertEqual(wpt.icon, "restaurants")
        self.assertEqual(wpt.description, "Bon")
        self.assertEqual((wpt.lat, wpt.lon), (45.1, 3.1))

    def test_waypoint_falls_back_to_sym(self):
        path = os.path.join(self.root, "wpt.gpx")
        write_gpx(path, '<wpt lat="45.1" lon="3.1"><name>X</name><sym>Flag</sym></wpt>')
        lib = GPXLibrary()
        lib.load_file(path)
        self.assertEqual(lib.waypoints[0].icon, "Flag")

    def test_invalid_file_is_skipped(self):
        path = os.path.join(self.root, "broken.gpx")
        with open(path, "w") as f:
            f.write("pas du xml")
        lib = GPXLibrary()
        with self.assertLogs("gpx_core", level="ERROR"):
            lib.load_folders([self.root])
        self.assertTrue(lib.is_empty())

    def test_progress_callback(self):
        write_gpx(os.path.join(self.root, "a.gpx"), SIMPLE_TRACK)
        write_gpx(os.path.join(self.root, "b.gpx"), SIMPLE_TRACK)
        calls = []
        GPXLibrary().load_folders([self.root], progress=lambda i, n, p: calls.append((i, n)))
        self.assertEqual(calls, [(0, 2), (1, 2)])


class TestProfile(TempDirTestCase):
    def test_multi_segment_profile_is_aligned(self):
        seg1 = trkpts([(45.0, 3.0, 100), (45.01, 3.0, 150)])
        seg2 = trkpts([(45.02, 3.0, 120), (45.03, 3.0, 180)])
        path = os.path.join(self.root, "p.gpx")
        write_gpx(path, f"<trk><trkseg>{seg1}</trkseg><trkseg>{seg2}</trkseg></trk>")

        profile = compute_elevation_profile(path)
        self.assertEqual(len(profile.distances_km), len(profile.elevations))
        self.assertEqual(len(profile.elevations), 4)
        # L'écart entre les deux segments n'est pas compté
        self.assertAlmostEqual(profile.distances_km[2], profile.distances_km[1])
        self.assertAlmostEqual(profile.total_distance_km, 2 * 1.112, delta=0.01)
        self.assertEqual(profile.min_elevation, 100)
        self.assertEqual(profile.max_elevation, 180)
        self.assertAlmostEqual(profile.elevation_gain, 50 + 60)

    def test_points_without_elevation(self):
        path = os.path.join(self.root, "noele.gpx")
        write_gpx(path, '<trk><trkseg><trkpt lat="45" lon="3"/><trkpt lat="45.01" lon="3"/></trkseg></trk>')
        profile = compute_elevation_profile(path)
        self.assertFalse(profile.has_data)
        self.assertIsNone(profile.min_elevation)
        self.assertGreater(profile.total_distance_km, 1)


class TestSimplify(unittest.TestCase):
    def test_straight_line_reduced_to_ends(self):
        coords = [(45.0 + i * 0.0001, 3.0) for i in range(1000)]
        self.assertEqual(simplify_line(coords), [coords[0], coords[-1]])

    def test_corner_kept(self):
        leg1 = [(45.0 + i * 0.0001, 3.0) for i in range(100)]
        leg2 = [(45.0099, 3.0 + i * 0.0001) for i in range(1, 100)]
        result = simplify_line(leg1 + leg2)
        self.assertEqual(len(result), 3)
        self.assertIn(leg1[-1], result)

    def test_long_track_no_recursion_error(self):
        import math
        # Trace longue où beaucoup de points sont conservés
        coords = [(45 + 0.01 * math.sin(i / 10), 3 + i * 0.0005) for i in range(10_000)]
        result = simplify_line(coords)
        self.assertLess(len(result), len(coords))
        self.assertEqual(result[0], coords[0])
        self.assertEqual(result[-1], coords[-1])

    def test_loop(self):
        coords = [(45.0, 3.0), (45.01, 3.0), (45.01, 3.01), (45.0, 3.0)]
        self.assertEqual(len(simplify_line(coords)), 4)


class TestElevationGain(unittest.TestCase):
    def test_ignores_none(self):
        self.assertEqual(elevation_gain([100, None, 110, 105, None, 120]), 25)

    def test_noise_is_ignored(self):
        # Palier bruité de ±2 m : aucun dénivelé ; en brut, 2 m à chaque oscillation
        noisy_flat = [100, 102, 99, 101, 98, 102, 100] * 10
        self.assertEqual(elevation_gain(noisy_flat), 0)
        self.assertEqual(elevation_gain(noisy_flat, threshold_m=0), 80)

    def test_real_climb_counted_despite_noise(self):
        climb = [100 + i + (2 if i % 2 else -2) for i in range(0, 401)]  # +400 m avec bruit ±2 m
        gain, loss, lowest, highest = elevation_stats(climb)
        self.assertAlmostEqual(gain, 400, delta=10)
        self.assertLess(loss, 10)
        self.assertEqual((lowest, highest), (98, 501))  # Min et max mesurés, non lissés

    def test_small_variations_below_threshold(self):
        self.assertEqual(elevation_stats([100, 104, 100, 104]), (0, 0, 100, 104))
        self.assertEqual(elevation_stats([100, 104, 100, 104], threshold_m=0)[:2], (8, 4))


class TestTree(TempDirTestCase):
    def test_counts_are_recursive(self):
        write_gpx(os.path.join(self.root, "a.gpx"), SIMPLE_TRACK)
        write_gpx(os.path.join(self.root, "x", "b.gpx"), SIMPLE_TRACK)
        write_gpx(os.path.join(self.root, "x", "y", "c.gpx"), SIMPLE_TRACK)
        os.makedirs(os.path.join(self.root, "vide"))

        tree = build_tree(self.root)
        self.assertEqual(tree["gpx_count"], 3)
        children = {c["name"]: c for c in tree["children"]}
        self.assertEqual(children["x"]["gpx_count"], 2)
        self.assertEqual(children["x"]["children"][0]["gpx_count"], 1)
        self.assertEqual(children["vide"]["gpx_count"], 0)


class TestIcons(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.mapping_path = os.path.join(self.root, "icons.json")
        with open(self.mapping_path, "w", encoding="utf-8") as f:
            json.dump({"restaurant": "🍽️", "cascade": "🏞️"}, f)
        patcher = mock.patch.dict(os.environ, {"ICON_MAPPING_FILE": self.mapping_path})
        patcher.start()
        self.addCleanup(patcher.stop)
        gpx_core._load_icon_mapping_cached.cache_clear()

    def test_icon_then_name_then_default(self):
        self.assertEqual(emoji_for_icon("restaurants"), "🍽️")
        self.assertEqual(emoji_for_icon(None, "La Cascade du Saut"), "🏞️")
        self.assertEqual(emoji_for_icon("inconnu", "Rien"), "📍")

    def test_mapping_read_once(self):
        with mock.patch("builtins.open", wraps=open) as spy:
            for _ in range(50):
                emoji_for_icon("restaurant")
        reads = [c for c in spy.call_args_list if c.args and c.args[0] == self.mapping_path]
        self.assertLessEqual(len(reads), 1)


class TestCsv(TempDirTestCase):
    def test_keywords_with_commas_stay_in_one_column(self):
        path = os.path.join(self.root, "Puy, Dôme", "rando.gpx")
        write_gpx(path, SIMPLE_TRACK + '<wpt lat="45.1" lon="3.1"><name>Col, sommet</name></wpt>')
        lib = GPXLibrary()
        lib.load_file(path)

        out = os.path.join(self.root, "out.csv")
        write_csv(out, lib)
        with open(out, encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], gpx_core.CSV_HEADER)
        self.assertTrue(all(len(r) == len(gpx_core.CSV_HEADER) for r in rows))
        self.assertEqual(rows[2][0], "Col, sommet")


if __name__ == "__main__":
    unittest.main()
