"""Tests de gpx_files — lancer avec : python -m unittest discover tests"""
import contextlib
import io
import os
import tempfile
import threading
import unittest
import unicodedata

import gpx_files
from gpx_files import (
    FileOperationError,
    create_folder,
    resolve_folder,
    save_upload,
    validate_gpx_filename,
    validate_name,
)
from gpx_index import GPXIndex
from gpx_tags import backup_path, read_tags
from tests.test_gpx_tags import GARMIN_11, OSMAND_11

GARMIN = GARMIN_11.encode("utf-8")


class TestNames(unittest.TestCase):
    def test_valid_names(self):
        self.assertEqual(validate_name("  Vélo d'été 2027 "), "Vélo d'été 2027")
        self.assertEqual(validate_name("[2026][Alpes] Roc du Vent.gpx"), "[2026][Alpes] Roc du Vent.gpx")
        nfd = unicodedata.normalize("NFD", "Été")  # Forme envoyée par macOS
        self.assertEqual(validate_name(nfd), unicodedata.normalize("NFC", "Été"))

    def test_invalid_names(self):
        for bad in ("", "   ", ".", "..", ".gpx_originals", ".cache", "a/b", "a\\b", "a:b", 'a"b',
                    "a<b", "a|b", "a?b", "a*b", "nul\x00", "tab\there", "fin.", "CON", "nul.gpx",
                    "COM1", "lpt9.txt", "é" * 150):
            with self.assertRaises(FileOperationError, msg=repr(bad)):
                validate_name(bad)

    def test_gpx_filename(self):
        self.assertEqual(validate_gpx_filename("C:\\fakepath\\Trace.GPX"), "Trace.GPX")
        self.assertEqual(validate_gpx_filename("dossier/trace.gpx"), "trace.gpx")
        for bad in ("trace.txt", ".gpx", "trace", "../", ".trace.gpx"):
            with self.assertRaises(FileOperationError, msg=bad):
                validate_gpx_filename(bad)


class FilesTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "GPX")
        os.makedirs(os.path.join(self.root, "Privé", "Vélo"))
        self.outside = os.path.join(self._tmp.name, "Ailleurs")
        os.makedirs(self.outside)

    def listing(self, *parts):
        return sorted(os.listdir(os.path.join(self.root, *parts)))


class TestResolveAndMkdir(FilesTestCase):
    def test_resolve(self):
        self.assertEqual(resolve_folder(self.root, "Privé/Vélo"),
                         os.path.realpath(os.path.join(self.root, "Privé", "Vélo")))
        for bad in ("../Ailleurs", "Privé/../../Ailleurs", ".gpx_originals", "Privé/.cache", "Inexistant"):
            with self.assertRaises(FileOperationError, msg=bad):
                resolve_folder(self.root, bad)

    def test_symlink_escape_refused(self):
        os.symlink(self.outside, os.path.join(self.root, "Lien"))
        with self.assertRaises(FileOperationError):
            resolve_folder(self.root, "Lien")
        with self.assertRaises(FileOperationError):
            save_upload(self.root, "Lien", "t.gpx", GARMIN)
        with self.assertRaises(FileOperationError):
            create_folder(self.root, "Lien/Nouveau")
        self.assertEqual(os.listdir(self.outside), [])

    def test_create_folder(self):
        path = create_folder(self.root, "Privé/Vélo/2027")
        self.assertTrue(os.path.isdir(path))
        with self.assertRaises(FileOperationError):
            create_folder(self.root, "Privé/Vélo/2027")           # Existe déjà
        with self.assertRaises(FileOperationError):
            create_folder(self.root, "Privé/Course/2027")         # Parent absent
        self.assertFalse(os.path.exists(os.path.join(self.root, "Privé", "Course")))
        create_folder(self.root, "Privé/Course/Trail 2027", parents=True)
        self.assertEqual(self.listing("Privé", "Course"), ["Trail 2027"])

    def test_create_folder_invalid(self):
        for bad in ("", "../Ailleurs", "Privé/../..", ".gpx_originals", "Privé/a:b", "Privé/CON", "Privé/fin."):
            with self.assertRaises(FileOperationError, msg=bad):
                create_folder(self.root, bad, parents=True)
        self.assertEqual(self.listing(), ["Privé"])
        self.assertEqual(self.listing("Privé"), ["Vélo"])
        self.assertEqual(os.listdir(self.outside), [])

    def test_file_with_folder_name(self):
        with open(os.path.join(self.root, "Privé", "Note"), "w") as f:
            f.write("x")
        with self.assertRaises(FileOperationError):
            create_folder(self.root, "Privé/Note")


class TestUpload(FilesTestCase):
    def test_saved_byte_for_byte(self):
        result = save_upload(self.root, "Privé/Vélo", "Sortie.gpx", GARMIN)
        self.assertEqual(result.name, "Sortie.gpx")
        self.assertFalse(result.renamed)
        self.assertEqual(result.tags, ["Vélo", "route"])
        with open(result.path, "rb") as f:
            self.assertEqual(f.read(), GARMIN)
        self.assertEqual(os.stat(result.path).st_mode & 0o777, 0o644)
        self.assertEqual(self.listing("Privé", "Vélo"), ["Sortie.gpx"])  # Pas de fichier temporaire

    def test_never_overwrites(self):
        existing = os.path.join(self.root, "Privé", "Vélo", "Sortie.gpx")
        with open(existing, "wb") as f:
            f.write(b"original")
        r2 = save_upload(self.root, "Privé/Vélo", "Sortie.gpx", GARMIN)
        r3 = save_upload(self.root, "Privé/Vélo", "Sortie.gpx", GARMIN)
        self.assertEqual((r2.name, r2.renamed, r3.name), ("Sortie (2).gpx", True, "Sortie (3).gpx"))
        with open(existing, "rb") as f:
            self.assertEqual(f.read(), b"original")

    def test_concurrent_uploads_get_distinct_names(self):
        results, errors = [], []

        def upload():
            try:
                results.append(save_upload(self.root, "Privé/Vélo", "Même nom.gpx", GARMIN).name)
            except Exception as e:  # pragma: no cover
                errors.append(e)
        threads = [threading.Thread(target=upload) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 8)
        for name in results:
            with open(os.path.join(self.root, "Privé", "Vélo", name), "rb") as f:
                self.assertEqual(f.read(), GARMIN)

    def test_tags_added_with_backup_of_upload(self):
        result = save_upload(self.root, "Privé/Vélo", "t.gpx", GARMIN, tags=["Alpes", "vélo"])
        self.assertEqual(result.tags, ["Vélo", "route", "Alpes"])
        self.assertIsNone(result.warning)
        self.assertEqual(read_tags(result.path), ["Vélo", "route", "Alpes"])
        with open(backup_path(result.path), "rb") as f:
            self.assertEqual(f.read(), GARMIN)  # Version envoyée conservée

    def test_waypoints_only_accepted(self):
        result = save_upload(self.root, "Privé", "points.gpx", OSMAND_11.encode())
        self.assertEqual((result.track_count, result.waypoint_count), (1, 1))

    def test_rejected_contents(self):
        bomb = (b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]>'
                b'<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><wpt lat="1" lon="2"><name>&lol2;</name></wpt></gpx>')
        empty_gpx = b'<?xml version="1.0"?><gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"></gpx>'
        cases = {
            "vide": b"",
            "pas du XML": b"PK\x03\x04 zip",
            "HTML": b"<html><body>x</body></html>",
            "XML cassé": GARMIN[:500],
            "entités": bomb,
            "GPX vide": empty_gpx,
            "latin-1": GARMIN_11.replace("UTF-8", "ISO-8859-1").encode("latin-1"),
        }
        for label, data in cases.items():
            with self.assertRaises(FileOperationError, msg=label):
                save_upload(self.root, "Privé/Vélo", "t.gpx", data)
        with self.assertRaises(FileOperationError):
            save_upload(self.root, "Privé/Vélo", "t.gpx", GARMIN, max_bytes=100)
        self.assertEqual(self.listing("Privé", "Vélo"), [])

    def test_rejected_names_and_folders(self):
        for folder, name in (("../Ailleurs", "t.gpx"), ("Privé", "t.txt"), ("Privé", ".t.gpx"),
                             ("Privé", "CON.gpx"), ("Inexistant", "t.gpx"), (".gpx_originals", "t.gpx")):
            with self.assertRaises(FileOperationError, msg=(folder, name)):
                save_upload(self.root, folder, name, GARMIN)
        self.assertEqual(os.listdir(self.outside), [])

    def test_upload_then_index(self):
        save_upload(self.root, "Privé/Vélo", "t.gpx", GARMIN, tags=["Alpes"])
        with GPXIndex(self.root, os.path.join(self._tmp.name, "i.sqlite")) as ix:
            report = ix.refresh()
            self.assertEqual(report.added, 1)
            self.assertEqual([r.name for r in ix.search(tags_all=["alpes"])], ["t.gpx"])

    def test_cli(self):
        src = os.path.join(self._tmp.name, "Envoi.gpx")
        with open(src, "wb") as f:
            f.write(GARMIN)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gpx_files.main(["mkdir", self.root, "Privé/Vélo/2027"]), 0)
            self.assertEqual(gpx_files.main(["upload", self.root, "Privé/Vélo/2027", src, src, "--tag", "Test"]), 0)
            self.assertEqual(gpx_files.main(["upload", self.root, "../Ailleurs", src]), 1)
        self.assertIn("Envoi (2).gpx (renommé", out.getvalue())
        self.assertEqual(self.listing("Privé", "Vélo", "2027"), [".gpx_originals", "Envoi (2).gpx", "Envoi.gpx"])


if __name__ == "__main__":
    unittest.main()
