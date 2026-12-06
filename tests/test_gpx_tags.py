"""Tests de gpx_tags — lancer avec : python -m unittest discover tests"""
import os
import re
import tempfile
import unittest
from unittest import mock

import gpx_tags
from gpx_core import GPXLibrary, build_tree
from gpx_tags import (
    TagWriteError,
    add_tags,
    backup_path,
    normalize_tags,
    read_tags,
    remove_tags,
    write_tags,
)

OSMAND_11 = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<gpx version="1.1" creator="OsmAnd~ 4.6" xmlns="http://www.topografix.com/GPX/1/1" xmlns:osmand="https://osmand.net" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <metadata>
    <name>Tour du lac</name>
    <time>2025-07-01T08:00:00Z</time>
  </metadata>
  <wpt lat="45.1" lon="3.1">
    <name>Chez Paul</name>
    <extensions>
      <osmand:icon>restaurants</osmand:icon>
      <osmand:color>#ff0000</osmand:color>
    </extensions>
  </wpt>
  <trk>
    <name>Tour</name>
    <trkseg>
      <trkpt lat="45.0" lon="3.0"><ele>100.5</ele><time>2025-07-01T08:00:00Z</time></trkpt>
      <trkpt lat="45.001" lon="3.001"><ele>101</ele><time>2025-07-01T08:01:00Z</time></trkpt>
    </trkseg>
  </trk>
  <extensions>
    <osmand:show_arrows>false</osmand:show_arrows>
  </extensions>
</gpx>
"""

GARMIN_11 = """<?xml version="1.0" encoding="UTF-8"?>
<gpx creator="Garmin Connect" version="1.1"
  xsi:schemaLocation="http://www.topografix.com/GPX/1/1 http://www.topografix.com/GPX/11.xsd"
  xmlns:ns3="http://www.garmin.com/xmlschemas/TrackPointExtension/v1"
  xmlns="http://www.topografix.com/GPX/1/1"
  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <!-- <metadata><keywords>leurre</keywords></metadata> -->
  <metadata>
    <link href="connect.garmin.com"><text>Garmin Connect</text></link>
    <time>2025-08-02T06:12:00.000Z</time>
    <keywords>Vélo, route</keywords>
    <bounds minlat="45" minlon="3" maxlat="45.01" maxlon="3.01"/>
    <extensions><keywords>pas celui-ci</keywords></extensions>
  </metadata>
  <trk>
    <name>Sortie vélo</name>
    <type>cycling</type>
    <trkseg>
      <trkpt lat="45.0" lon="3.0"><ele>400.2</ele><time>2025-08-02T06:12:00.000Z</time>
        <extensions><ns3:TrackPointExtension><ns3:hr>132</ns3:hr><ns3:cad>85</ns3:cad></ns3:TrackPointExtension></extensions>
      </trkpt>
      <trkpt lat="45.01" lon="3.01"><ele>410</ele><time>2025-08-02T06:15:00.000Z</time>
        <extensions><ns3:TrackPointExtension><ns3:hr>140</ns3:hr></ns3:TrackPointExtension></extensions>
      </trkpt>
    </trkseg>
  </trk>
</gpx>
"""

METADATA_WITH_BOUNDS = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="x" xmlns="http://www.topografix.com/GPX/1/1">
  <metadata>
    <name>N</name>
    <bounds minlat="45" minlon="3" maxlat="45.01" maxlon="3.01"/>
  </metadata>
  <trk><trkseg><trkpt lat="45" lon="3"/><trkpt lat="45.01" lon="3.01"/></trkseg></trk>
</gpx>
"""

EMPTY_METADATA = ('<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="x" '
                  'xmlns="http://www.topografix.com/GPX/1/1"><metadata/><wpt lat="1" lon="2"/></gpx>')

ONE_LINE_NO_METADATA = ('<?xml version="1.0" encoding="UTF-8"?><gpx version="1.1" creator="x" '
                        'xmlns="http://www.topografix.com/GPX/1/1"><wpt lat="1" lon="2"><name>A</name></wpt></gpx>')

GPX_10 = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.0" creator="vieux" xmlns="http://www.topografix.com/GPX/1/0">
  <name>Ancien</name>
  <time>2010-01-01T00:00:00Z</time>
  <bounds minlat="45" minlon="3" maxlat="45.01" maxlon="3.01"/>
  <trk><trkseg><trkpt lat="45" lon="3"><ele>10</ele></trkpt></trkseg></trk>
</gpx>
"""

PREFIXED = """<?xml version="1.0" encoding="UTF-8"?>
<g:gpx version="1.1" creator="x" xmlns:g="http://www.topografix.com/GPX/1/1">
  <g:metadata>
    <g:name>Préfixé</g:name>
  </g:metadata>
  <g:wpt lat="1" lon="2"/>
</g:gpx>
"""

KEYWORDS = r"<keywords>[^<]*</keywords>|<keywords/>"
METADATA = r"</?metadata>|<metadata/>"


def strip_elements(text: str, pattern: str) -> str:
    """Retire les éléments donnés : lignes entières s'ils sont seuls sur leur ligne, sinon en place"""
    text = re.sub(rf"^[ \t]*(?:{pattern})[ \t]*\r?\n", "", text, flags=re.MULTILINE)
    return re.sub(pattern, "", text)


class TagsTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def make(self, content, name="trace.gpx", raw=None):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(raw if raw is not None else content.encode("utf-8"))
        return path

    def read(self, path) -> bytes:
        with open(path, "rb") as f:
            return f.read()

    def assert_only_keywords_changed(self, before: bytes, after: bytes, allow_metadata=False):
        """Une fois les <keywords> retirés des deux versions, elles doivent être identiques
        octet pour octet (ou à l'espacement entre balises près si <metadata> a été créé)."""
        a, b = before.decode("utf-8"), after.decode("utf-8")
        a, b = strip_elements(a, KEYWORDS), strip_elements(b, KEYWORDS)
        if allow_metadata:
            a, b = strip_elements(a, METADATA), strip_elements(b, METADATA)
            a, b = re.sub(r">\s+<", "><", a), re.sub(r">\s+<", "><", b)
        self.assertEqual(a, b)


class TestNormalize(unittest.TestCase):
    def test_split_strip_dedupe(self):
        self.assertEqual(normalize_tags(["rando, Alpes", "  alpes ", "", "Lac  d'Annecy", "Rando"]),
                         ["rando", "Alpes", "Lac d'Annecy"])


class TestWrite(TagsTestCase):
    def check_roundtrip(self, content, tags=("randonnée", "Alpes & Jura", "<test>"), allow_metadata=False):
        path = self.make(content)
        before = self.read(path)
        self.assertTrue(write_tags(path, tags))
        after = self.read(path)
        self.assertEqual(read_tags(path), list(tags))
        self.assert_only_keywords_changed(before, after, allow_metadata)
        # L'original est sauvegardé à l'identique
        self.assertEqual(self.read(backup_path(path)), before)
        return path, before

    def test_osmand_insert_in_existing_metadata(self):
        path, _ = self.check_roundtrip(OSMAND_11)
        self.assertIn("    <keywords>randonnée, Alpes &amp; Jura, &lt;test&gt;</keywords>\n  </metadata>",
                      self.read(path).decode())

    def test_garmin_replace_existing_keywords(self):
        path = self.make(GARMIN_11)
        self.assertEqual(read_tags(path), ["Vélo", "route"])
        before = self.read(path)
        write_tags(path, ["Vélo", "triathlon"])
        after = self.read(path).decode()
        self.assertIn("<keywords>Vélo, triathlon</keywords>", after)
        self.assertIn("<!-- <metadata><keywords>leurre</keywords></metadata> -->", after)
        self.assertIn("<extensions><keywords>pas celui-ci</keywords></extensions>", after)
        self.assert_only_keywords_changed(before, after.encode())

    def test_insert_before_bounds(self):
        path, _ = self.check_roundtrip(METADATA_WITH_BOUNDS)
        text = self.read(path).decode()
        self.assertLess(text.index("<keywords>"), text.index("<bounds"))

    def test_empty_metadata_element(self):
        self.check_roundtrip(EMPTY_METADATA, allow_metadata=True)

    def test_no_metadata_one_line(self):
        path, _ = self.check_roundtrip(ONE_LINE_NO_METADATA, allow_metadata=True)
        text = self.read(path).decode()
        self.assertLess(text.index("<metadata>"), text.index("<wpt"))

    def test_gpx_10(self):
        path, _ = self.check_roundtrip(GPX_10)
        text = self.read(path).decode()
        self.assertLess(text.index("<time>"), text.index("<keywords>"))
        self.assertLess(text.index("<keywords>"), text.index("<bounds"))
        self.assertNotIn("<metadata>", text)


    def test_bom_and_crlf_preserved(self):
        raw = b"\xef\xbb\xbf" + OSMAND_11.replace("\n", "\r\n").encode("utf-8")
        path = self.make(None, raw=raw)
        write_tags(path, ["a"])
        after = self.read(path)
        self.assertTrue(after.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\n", after.replace(b"\r\n", b""))
        self.assert_only_keywords_changed(raw, after)

    def test_remove_all_tags(self):
        path = self.make(GARMIN_11)
        before = self.read(path)
        self.assertTrue(write_tags(path, []))
        self.assertEqual(read_tags(path), [])
        self.assert_only_keywords_changed(before, self.read(path))

    def test_add_and_remove(self):
        path = self.make(GARMIN_11)
        add_tags(path, ["Alpes", "vélo"])
        self.assertEqual(read_tags(path), ["Vélo", "route", "Alpes"])
        remove_tags(path, ["ROUTE"])
        self.assertEqual(read_tags(path), ["Vélo", "Alpes"])

    def test_no_change_no_write(self):
        path = self.make(GARMIN_11)
        mtime = os.stat(path).st_mtime_ns
        self.assertFalse(write_tags(path, ["Vélo", " route ", "vélo"]))
        self.assertEqual(os.stat(path).st_mtime_ns, mtime)
        self.assertFalse(os.path.exists(backup_path(path)))

    def test_backup_never_overwritten(self):
        path = self.make(OSMAND_11)
        original = self.read(path)
        write_tags(path, ["a"])
        write_tags(path, ["b"])
        self.assertEqual(self.read(backup_path(path)), original)
        self.assertEqual(read_tags(path), ["b"])

    def test_no_temp_files_left(self):
        path = self.make(OSMAND_11)
        write_tags(path, ["a"])
        self.assertEqual(sorted(os.listdir(self.dir)), [".gpx_originals", "trace.gpx"])


class TestRefusals(TagsTestCase):
    def assert_refused_untouched(self, path, tags=("a",)):
        before = self.read(path)
        with self.assertRaises(TagWriteError):
            write_tags(path, tags)
        self.assertEqual(self.read(path), before)
        self.assertFalse(os.path.exists(backup_path(path)))
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])

    def test_latin1_refused(self):
        content = OSMAND_11.replace("encoding='UTF-8'", "encoding='ISO-8859-1'").replace("Chez Paul", "Café")
        path = self.make(None, raw=content.encode("latin-1"))
        self.assert_refused_untouched(path)

    def test_not_gpx(self):
        self.assert_refused_untouched(self.make("<html><body/></html>"))

    def test_metadata_not_first(self):
        content = ONE_LINE_NO_METADATA.replace("</gpx>", "<metadata><name>x</name></metadata></gpx>")
        self.assert_refused_untouched(self.make(content))

    def test_verification_failure_leaves_file_untouched(self):
        path = self.make(GARMIN_11)
        # Simule un bug du calcul de la modification qui toucherait à un point de la trace
        with mock.patch.object(gpx_tags, "_compute_edit",
                               return_value=(GARMIN_11.index('lat="45.01"') + 5,
                                             GARMIN_11.index('lat="45.01"') + 10, '45.02')):
            self.assert_refused_untouched(path)

    def test_prefixed_namespace_refused(self):
        # gpxpy ne sait pas lire ces fichiers : la vérification finale refuse l'écriture
        self.assert_refused_untouched(self.make(PREFIXED))

    def test_concurrent_modification_detected(self):
        path = self.make(GARMIN_11)
        modified_elsewhere = GARMIN_11.replace("Sortie vélo", "Sortie vélo modifiée").encode()

        def other_program_writes(*args):
            with open(path, "wb") as f:  # Un autre programme modifie le fichier pendant l'opération
                f.write(modified_elsewhere)

        with mock.patch.object(gpx_tags, "_backup_original", side_effect=other_program_writes):
            with self.assertRaises(TagWriteError):
                write_tags(path, ["x"])
        self.assertEqual(self.read(path), modified_elsewhere)  # Sa modification n'est pas écrasée
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])


class TestIntegration(TagsTestCase):
    def test_library_reads_tags_and_tree_hides_backups(self):
        path = self.make(GARMIN_11)
        write_tags(path, ["triathlon", "Alpes"])

        lib = GPXLibrary()
        lib.load_folders([self.dir])
        self.assertEqual(len(lib.tracks), 1)  # La sauvegarde n'est pas chargée
        self.assertEqual(lib.tracks[0].tags, ["triathlon", "Alpes"])

        tree = build_tree(self.dir)
        self.assertEqual(tree["gpx_count"], 1)
        self.assertEqual(tree["children"], [])

    def test_cli(self):
        path = self.make(OSMAND_11)
        with mock.patch("sys.stdout"):
            self.assertEqual(gpx_tags.main(["add", path, "rando,", "Alpes"]), 0)
        self.assertEqual(read_tags(path), ["rando", "Alpes"])
        with mock.patch("sys.stderr"):
            self.assertEqual(gpx_tags.main(["set", self.make("pas du xml", name="x.gpx"), "a"]), 1)


if __name__ == "__main__":
    unittest.main()
