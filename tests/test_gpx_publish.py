"""Tests de gpx_publish et clean_gpx — lancer avec : python -m unittest discover tests"""
import contextlib
import io
import os
import tempfile
import unittest

import gpxpy

import clean_gpx
from gpx_index import GPXIndex
from gpx_publish import CREATOR, PublishError, PublishOptions, anonymize, main, publish
from tests.test_gpx_tags import GARMIN_11, OSMAND_11

SECRETS = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="SecretApp 2.0" xmlns="http://www.topografix.com/GPX/1/1"
     xmlns:x="http://example.com/secret" xmlns:osmand="https://osmand.net">
  <metadata>
    <name>Sortie</name><desc>Belle sortie</desc>
    <author><name>Marthe</name><email id="marthe" domain="exemple.fr"/></author>
    <copyright author="Marthe"><year>2025</year></copyright>
    <link href="https://connect.garmin.com/activity/123"><text>Activité</text></link>
    <time>2025-07-01T08:00:00Z</time>
    <keywords>Vélo, Alpes</keywords>
    <extensions><x:device>Montre n°42</x:device></extensions>
  </metadata>
  <wpt lat="45.0" lon="6.0"><time>2025-07-01T08:00:00Z</time><name>Maison</name><cmt>code portail 1234</cmt>
    <extensions><osmand:icon>special_house</osmand:icon><x:note>privé</x:note></extensions></wpt>
  <wpt lat="45.05" lon="6.0"><name>Col</name><desc>Vue</desc><sym>Summit</sym>
    <extensions><osmand:icon>natural_peak</osmand:icon><osmand:color>#ff0000</osmand:color></extensions></wpt>
  <trk><name>Tour</name><cmt>avec Paul</cmt><type>cycling</type>
    <trkseg>
""" + "".join(
    f'      <trkpt lat="{45 + i * 0.001:.3f}" lon="6.0"><ele>{100 + i}</ele><time>2025-07-01T08:{i % 60:02d}:00Z</time>'
    f'<sat>9</sat><hdop>1.2</hdop><extensions><x:hr>{120 + i}</x:hr></extensions></trkpt>\n'
    for i in range(101)) + """    </trkseg>
  </trk>
  <extensions><x:session>abc</x:session></extensions>
</gpx>
"""


def parse(text):
    return gpxpy.parse(text)


class TestAnonymize(unittest.TestCase):
    def test_whitelist(self):
        out, removed = anonymize(parse(SECRETS))
        xml = out.to_xml(version="1.1")
        for secret in ("Marthe", "exemple.fr", "garmin", "2025-07-01", "Montre", "code portail",
                       "privé", "abc", "x:hr", "<sat>", "<hdop>", "SecretApp", "avec Paul", "example.com"):
            self.assertNotIn(secret, xml, secret)
        self.assertIn(f'creator="{CREATOR}"', xml)
        reread = parse(xml)
        self.assertEqual((reread.name, reread.description, reread.keywords), ("Sortie", "Belle sortie", "Vélo, Alpes"))
        self.assertEqual(reread.tracks[0].type, "cycling")
        self.assertEqual(len(reread.tracks[0].segments[0].points), 101)
        self.assertEqual(reread.tracks[0].segments[0].points[5].elevation, 105)
        col = reread.waypoints[1]
        self.assertEqual((col.name, col.description, col.symbol), ("Col", "Vue", "Summit"))
        self.assertEqual(sorted((e.tag, e.text) for e in col.extensions),
                         [("{https://osmand.net}color", "#ff0000"), ("{https://osmand.net}icon", "natural_peak")])
        self.assertEqual(removed["horaires"], 102)
        self.assertEqual(removed["extensions de points (fréquence cardiaque, cadence, température…)"], 101)
        self.assertEqual(removed["auteur"], 1)

    def test_no_description_option(self):
        out, _ = anonymize(parse(SECRETS), PublishOptions(keep_description=False))
        xml = out.to_xml(version="1.1")
        self.assertNotIn("Belle sortie", xml)
        self.assertNotIn("<desc>", xml)

    def test_trim_ends_and_nearby_waypoints(self):
        out, removed = anonymize(parse(SECRETS), PublishOptions(trim_m=500))
        points = out.tracks[0].segments[0].points
        # Points espacés de ~111 m : on retire ceux à moins de 500 m de chaque extrémité
        self.assertEqual((points[0].latitude, points[-1].latitude), (45.005, 45.095))
        self.assertEqual([w.name for w in out.waypoints], ["Col"])  # « Maison » est au départ
        self.assertEqual(removed["waypoints proches des extrémités"], 1)

    def test_greenwich_meridian(self):
        # Longitudes très proches de 0 : écrites sans notation scientifique, vérification tolérante
        gpx = SECRETS.replace('lon="6.0"><ele>150', 'lon="-0.0000056158751249"><ele>150')
        out, _ = anonymize(parse(gpx))
        xml = out.to_xml(version="1.1")
        self.assertIn('lon="-0.0000056159"', xml)
        self.assertNotIn("e-0", xml)
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "Public"))
            src = os.path.join(d, "g.gpx")
            with open(src, "w", encoding="utf-8") as f:
                f.write(gpx)
            self.assertTrue(publish(src, d).written)

    def test_garmin_and_osmand_files(self):
        out, _ = anonymize(parse(GARMIN_11))
        xml = out.to_xml(version="1.1")
        self.assertNotIn("ns3:hr", xml)
        self.assertNotIn("connect.garmin.com", xml)
        out, _ = anonymize(parse(OSMAND_11))
        xml = out.to_xml(version="1.1")
        self.assertIn("<osmand:icon>restaurants</osmand:icon>", xml)
        self.assertNotIn("show_arrows", xml)


class TestPublish(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "GPX")
        os.makedirs(os.path.join(self.root, "Privé", "Vélo"))
        os.makedirs(os.path.join(self.root, "Public"))
        self.source = os.path.join(self.root, "Privé", "Vélo", "[2025] Tour.gpx")
        with open(self.source, "w", encoding="utf-8") as f:
            f.write(SECRETS)
        self.source_stat = os.stat(self.source)

    def tearDown(self):
        with open(self.source, encoding="utf-8") as f:
            self.assertEqual(f.read(), SECRETS)  # Original jamais modifié
        self.assertEqual(os.stat(self.source).st_mtime_ns, self.source_stat.st_mtime_ns)

    def test_publish_creates_copy_in_public(self):
        result = publish(self.source, self.root, to="Fait Maison/Cyclo")
        expected = os.path.join(self.root, "Public", "Fait Maison", "Cyclo", "[2025] Tour.gpx")
        self.assertEqual(result.destination, os.path.realpath(expected))
        self.assertTrue(result.written)
        with open(expected, encoding="utf-8") as f:
            self.assertNotIn("Marthe", f.read())
        self.assertEqual(os.stat(expected).st_mode & 0o044, 0o044)  # Lisible par les autres comptes
        self.assertEqual(result.kept_texts, ["Fichier : Belle sortie", "Waypoint « Col » : Vue"])
        self.assertEqual([n for n in os.listdir(os.path.dirname(expected))], ["[2025] Tour.gpx"])
        with GPXIndex(self.root, os.path.join(self._tmp.name, "index.sqlite")) as ix:
            ix.refresh()
            public = ix.search(public_only=True)
            self.assertEqual([r.name for r in public], ["[2025] Tour.gpx"])
            self.assertEqual(public[0].tags, ["Vélo", "Alpes"])
            self.assertIsNone(public[0].start_time)

    def test_never_overwrites_and_replace_rules(self):
        publish(self.source, self.root)
        with self.assertRaises(PublishError):
            publish(self.source, self.root)
        self.assertTrue(publish(self.source, self.root, replace=True).replaced)
        # Un fichier déposé à la main n'est jamais remplacé
        manual = os.path.join(self.root, "Public", "Manuel.gpx")
        with open(manual, "w", encoding="utf-8") as f:
            f.write(GARMIN_11)
        with self.assertRaises(PublishError):
            publish(self.source, self.root, name="Manuel.gpx", replace=True)
        with open(manual, encoding="utf-8") as f:
            self.assertEqual(f.read(), GARMIN_11)

    def test_destination_must_stay_in_public(self):
        for to, name in (("../Privé", None), ("a/../../Privé", None), (".gpx_originals", None),
                         ("", "../x.gpx"), ("", "x.txt"), ("", ".cache.gpx")):
            with self.assertRaises(PublishError, msg=(to, name)):
                publish(self.source, self.root, to=to, name=name)
        self.assertEqual(os.listdir(os.path.join(self.root, "Public")), [])

    def test_dry_run_and_too_short(self):
        result = publish(self.source, self.root, dry_run=True)
        self.assertFalse(result.written)
        self.assertIn("horaires", result.summary())
        with self.assertRaises(PublishError):
            publish(self.source, self.root, options=PublishOptions(trim_m=50_000))
        self.assertEqual(os.listdir(os.path.join(self.root, "Public")), [])

    def test_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main([self.source, "--root", self.root, "--to", "Vélo", "--trim", "300"]), 0)
        self.assertIn("Publié : Public/Vélo/[2025] Tour.gpx", out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main([self.source, "--root", self.root, "--to", "Vélo"]), 1)


class TestCleanGpx(unittest.TestCase):
    def test_wrapper(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "t.gpx")
            with open(src, "w", encoding="utf-8") as f:
                f.write(SECRETS)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(clean_gpx.clean_gpx_file(src))
                self.assertFalse(clean_gpx.clean_gpx_file(src))          # Sortie existante : refus
                self.assertTrue(clean_gpx.clean_gpx_file(src, overwrite=True))
                self.assertFalse(clean_gpx.clean_gpx_file(src, src, overwrite=True))  # Jamais sur l'original
            with open(os.path.join(d, "t_clean.gpx"), encoding="utf-8") as f:
                self.assertNotIn("Marthe", f.read())
            with open(src, encoding="utf-8") as f:
                self.assertEqual(f.read(), SECRETS)


if __name__ == "__main__":
    unittest.main()
