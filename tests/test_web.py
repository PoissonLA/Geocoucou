"""Tests de l'interface web (Flask) — lancer avec : python -m unittest discover tests"""
import hashlib
import io
import json
import os
import re
import tempfile
import unittest

import web.accounts
from gpx_tags import backup_path, read_tags
from tests.test_gpx_index import ALPS, FLAT, WAYPOINTS_ONLY, track_gpx
from web import create_app
from web.accounts import AccountStore

PASSWORD = "s3cret-pass"
web.accounts.BCRYPT_ROUNDS = 4  # Tests rapides


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class WebTestCase(unittest.TestCase):
    local = False

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "GPX")
        os.makedirs(self.root)
        self.write("Montagne/Alpes/col.gpx", ALPS)
        self.write("Velo/plat.gpx", FLAT)
        self.write("Public/points.gpx", WAYPOINTS_ONLY)
        self.write("Public/Rando/balade.gpx", track_gpx(
            [(44.0, 3.0, 500, None), (44.01, 3.0, 520, None)], name="Balade", tags="Randonnée"))
        self.write("Privé/marie/sortie.gpx", track_gpx(
            [(46.0, 4.0, 300, None), (46.02, 4.0, 350, None)], tags="Marie, Vélo"))
        self.write("Privé/marie/Vacances/plage.gpx", FLAT)
        self.write("Privé/paul/secret.gpx", FLAT.replace("Vélo", "Paul"))
        self.auth = os.path.join(self._tmp.name, "config.yaml")
        with open(self.auth, "w", encoding="utf-8") as f:
            f.write("cookie:\n  key: test-key\n  name: c\n  expiry_days: 3\n")
        self.accounts_db = os.path.join(self._tmp.name, "accounts.sqlite")
        with AccountStore(self.accounts_db) as store:
            for username, folder, admin in (("LAP", "Privé/LA", True), ("marie", "Privé/marie", False),
                                             ("paul", "Privé/paul", False)):
                store.create(username, folder, name=username.capitalize(), is_admin=admin,
                             password=PASSWORD, must_change=False)
        self.app = create_app(self.root, local=self.local, auth_config=self.auth,
                              db_path=os.path.join(self._tmp.name, "index.sqlite"),
                              accounts_db=self.accounts_db, refresh_on_start=False, testing=True)
        self.library = self.app.extensions["geocoucou_library"]
        self.library.refresh()
        self.client = self.app.test_client()

    def write(self, rel, content):
        path = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def path(self, rel):
        return os.path.join(self.root, *rel.split("/"))

    def csrf(self):
        self.client.get("/partials/tree")
        with self.client.session_transaction() as s:
            return s["_csrf"]

    def post(self, url, data=None, **kwargs):
        return self.client.post(url, data=data or {}, headers={"X-CSRF-Token": self.csrf()}, **kwargs)

    def login(self, password=PASSWORD, username="LAP"):
        return self.client.post("/login", data={"username": username, "password": password,
                                                "_csrf": self.csrf()})

    def results(self, query=""):
        html = self.client.get("/partials/results" + query).get_data(as_text=True)
        data = re.search(r'<script type="application/json" id="results-data">(.*?)</script>', html, re.S)
        return {r["name"]: r for r in json.loads(data.group(1))}

    def file_id(self, rel):
        with self.library.open_index() as idx:
            return idx.get(rel).id


class AnonymousAccessTest(WebTestCase):
    def test_index_page(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("map-config", html)
        self.assertNotIn("Ajouter des traces", html)
        self.assertIn("Content-Security-Policy", resp.headers)
        self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
        # Indispensable pour les tuiles OpenStreetMap (refusées sans Referer)
        self.assertEqual(resp.headers["Referrer-Policy"], "strict-origin-when-cross-origin")

    def test_only_public_files_listed(self):
        self.assertEqual(set(self.results()), {"points.gpx", "balade.gpx"})
        self.assertEqual(set(self.results("?q=col")), set())

    def test_private_file_not_reachable(self):
        private = self.file_id("Montagne/Alpes/col.gpx")
        for url in (f"/partials/files/{private}", f"/files/{private}/download",
                    f"/api/files/{private}/profile"):
            self.assertEqual(self.client.get(url).status_code, 404, url)
        self.assertEqual(self.client.get(f"/api/geometry?ids={private}").get_json(), {})

    def test_public_file_reachable(self):
        public = self.file_id("Public/Rando/balade.gpx")
        resp = self.client.get(f"/files/{public}/download")
        self.assertEqual(resp.status_code, 200)
        with open(self.path("Public/Rando/balade.gpx"), "rb") as f:
            self.assertEqual(resp.data, f.read())
        resp.close()
        geometry = self.client.get(f"/api/geometry?ids={public}").get_json()
        self.assertEqual(len(geometry[str(public)]["tracks"]), 1)
        profile = self.client.get(f"/api/files/{public}/profile").get_json()
        self.assertEqual(profile["elevations"], [500, 520])
        self.assertEqual(len(profile["coords"]), 2)
        detail = self.client.get(f"/partials/files/{public}").get_data(as_text=True)
        self.assertNotIn("Étiquettes</h3>", detail)  # Pas de modification sans connexion

    def test_tree_and_tags_limited_to_public(self):
        tree = self.client.get("/partials/tree").get_data(as_text=True)
        self.assertIn('value="Public/Rando"', tree)
        self.assertNotIn("Montagne", tree)
        tags = self.client.get("/partials/tags").get_data(as_text=True)
        self.assertIn("Randonnée", tags)
        self.assertNotIn("Alpes", tags)

    def test_title_is_file_name(self):
        # Le <name> interne (ex. identifiant « 4_6050… » d'OpenTracks) ne remplace pas le nom du fichier
        self.assertEqual(self.results()["balade.gpx"]["title"], "balade")
        detail = self.client.get(f"/partials/files/{self.file_id('Public/Rando/balade.gpx')}").get_data(as_text=True)
        self.assertIn("<h2>balade</h2>", detail)
        self.assertIn("Nom interne</dt><dd>Balade", detail)

    def test_waypoint_emoji(self):
        public = self.file_id("Public/points.gpx")
        wpts = self.client.get(f"/api/geometry?ids={public}").get_json()[str(public)]["waypoints"]
        self.assertEqual([w["name"] for w in wpts], ["Pic", "Refuge"])
        self.assertTrue(all(w["emoji"] for w in wpts))

    def test_write_actions_forbidden(self):
        public = self.file_id("Public/points.gpx")
        for url in ("/actions/upload", "/actions/mkdir", "/actions/refresh",
                    f"/actions/files/{public}/tags", f"/actions/files/{public}/publish"):
            self.assertEqual(self.post(url).status_code, 403, url)

    def test_csrf_required(self):
        self.login()
        resp = self.client.post("/actions/mkdir", data={"parent": "", "name": "X"})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/actions/mkdir", data={"parent": "", "name": "X"},
                                headers={"X-CSRF-Token": "faux"})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(os.path.exists(self.path("X")))

    def test_too_many_geometry_ids(self):
        ids = ",".join(str(i) for i in range(400))
        self.assertEqual(self.client.get(f"/api/geometry?ids={ids}").status_code, 400)
        self.assertEqual(self.client.get("/api/geometry?ids=abc").status_code, 400)


class LoginTest(WebTestCase):
    def test_wrong_password(self):
        resp = self.login("mauvais")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(set(self.results()), {"points.gpx", "balade.gpx"})

    def test_unknown_user(self):
        self.assertEqual(self.login(username="inconnu").status_code, 401)

    def test_login_and_logout(self):
        resp = self.login()
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(set(self.results()), {"points.gpx", "balade.gpx", "col.gpx", "plat.gpx", "sortie.gpx", "plage.gpx", "secret.gpx"})
        self.assertIn("Lap", self.client.get("/").get_data(as_text=True))
        self.post("/logout")
        self.assertEqual(set(self.results()), {"points.gpx", "balade.gpx"})

    def test_username_case_insensitive(self):
        self.assertEqual(self.login(username="lap").status_code, 302)

    def test_throttle(self):
        for _ in range(5):
            self.login("mauvais")
        resp = self.login()  # Bon mot de passe, mais trop d'échecs
        self.assertEqual(resp.status_code, 401)
        self.assertIn("Trop de tentatives", resp.get_data(as_text=True))

    def test_session_rotated(self):
        before = self.csrf()
        self.login()
        self.assertNotEqual(before, self.csrf())


class FiltersTest(WebTestCase):
    def setUp(self):
        super().setUp()
        self.login()

    def test_tags(self):
        self.assertEqual(set(self.results("?tag=randonnee")), {"col.gpx", "balade.gpx"})
        self.assertEqual(set(self.results("?tag=Randonnée&tag=Alpes")), {"col.gpx"})
        self.assertEqual(set(self.results("?tag=Alpes&tag=Vélo&tag_mode=any")),
                         {"col.gpx", "plat.gpx", "sortie.gpx", "plage.gpx"})

    def test_folders_and_criteria(self):
        self.assertEqual(set(self.results("?folder=Velo&folder=Public")), {"plat.gpx", "points.gpx"})
        self.assertEqual(set(self.results("?min_km=5")), {"col.gpx"})
        self.assertEqual(set(self.results("?min_gain=500")), {"col.gpx"})
        self.assertEqual(set(self.results("?date_from=2024-07-01&date_to=2024-07-31")), {"col.gpx"})
        self.assertEqual(set(self.results("?q=belle")), {"col.gpx"})

    def test_invalid_values_ignored(self):
        self.assertEqual(len(self.results("?min_km=abc&date_from=hier&order=drop")), 7)
        self.assertEqual(len(self.results("?min_km=nan")), 7)
        # Dossiers hors de la racine ignorés (et non une erreur)
        self.assertEqual(len(self.results("?folder=/etc")), 7)
        self.assertEqual(len(self.results("?folder=../x")), 7)

    def test_texts_escaped(self):
        self.write("Velo/xss.gpx", track_gpx([(48.0, 2.0, 1, None), (48.01, 2.0, 1, None)],
                                             name="&lt;script&gt;alert(1)&lt;/script&gt;"))
        self.library.refresh()
        html = self.client.get("/partials/results").get_data(as_text=True)
        self.assertNotIn("<script>alert", html)
        detail = self.client.get(f"/partials/files/{self.file_id('Velo/xss.gpx')}").get_data(as_text=True)
        self.assertNotIn("<script>alert", detail)
        self.assertIn("&lt;script&gt;", detail)


class WriteActionsTest(WebTestCase):
    def setUp(self):
        super().setUp()
        self.login()

    def test_upload(self):
        data = FLAT.encode()
        resp = self.post("/actions/upload", data={
            "folder": "Velo", "tags": "Bretagne, Vélo",
            "files": [(io.BytesIO(data), "nouveau.gpx"),
                      (io.BytesIO(b"pas du xml"), "mauvais.gpx")]},
            content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("nouveau.gpx", html)
        self.assertIn("mauvais.gpx", html)
        self.assertIn("library-changed", resp.headers.get("HX-Trigger", ""))
        self.assertEqual(read_tags(self.path("Velo/nouveau.gpx")), ["Vélo", "Bretagne"])
        with open(backup_path(self.path("Velo/nouveau.gpx")), "rb") as f:
            self.assertEqual(f.read(), data)  # Version envoyée conservée telle quelle
        self.assertFalse(os.path.exists(self.path("Velo/mauvais.gpx")))
        self.assertIn("nouveau.gpx", self.results())  # Index déjà à jour

    def test_upload_never_overwrites(self):
        before = sha(self.path("Velo/plat.gpx"))
        resp = self.post("/actions/upload", data={
            "folder": "Velo", "files": [(io.BytesIO(ALPS.encode()), "plat.gpx")]},
            content_type="multipart/form-data")
        self.assertIn("plat (2).gpx", resp.get_data(as_text=True))
        self.assertEqual(sha(self.path("Velo/plat.gpx")), before)

    def test_upload_outside_root_refused(self):
        resp = self.post("/actions/upload", data={
            "folder": "../", "files": [(io.BytesIO(FLAT.encode()), "x.gpx")]},
            content_type="multipart/form-data")
        self.assertIn("msg error", resp.get_data(as_text=True))
        self.assertFalse(os.path.exists(os.path.join(self._tmp.name, "x.gpx")))

    def test_mkdir(self):
        resp = self.post("/actions/mkdir", data={"parent": "Velo", "name": "2027"})
        self.assertIn("Dossier créé", resp.get_data(as_text=True))
        self.assertTrue(os.path.isdir(self.path("Velo/2027")))
        self.assertIn('value="Velo/2027"', self.client.get("/partials/tree").get_data(as_text=True))
        for parent, name in (("", ".cache"), ("", "a/b"), ("../..", "x"), ("", "CON"), ("Velo", "2027")):
            resp = self.post("/actions/mkdir", data={"parent": parent, "name": name})
            self.assertIn("msg error", resp.get_data(as_text=True), (parent, name))
        self.assertFalse(os.path.exists(self.path(".cache")))

    def test_set_tags(self):
        rel = "Montagne/Alpes/col.gpx"
        old_id = self.file_id(rel)
        original = sha(self.path(rel))
        resp = self.post(f"/actions/files/{old_id}/tags", data={"tags": "Randonnée, Alpes, Été"})
        trigger = json.loads(resp.headers["HX-Trigger"])["library-changed"]
        self.assertEqual(read_tags(self.path(rel)), ["Randonnée", "Alpes", "Été"])
        self.assertEqual(sha(backup_path(self.path(rel))), original)
        self.assertEqual(trigger["file_id"], self.file_id(rel))
        self.assertIn("col.gpx", self.results("?tag=ete"))
        # Même valeur : rien n'est réécrit
        resp = self.post(f"/actions/files/{trigger['file_id']}/tags", data={"tags": "Randonnée, Alpes, Été"})
        self.assertIn("Aucun changement", resp.get_data(as_text=True))

    def test_publish_preview_then_publish(self):
        rel = "Montagne/Alpes/col.gpx"
        file_id, original = self.file_id(rel), sha(self.path(rel))
        resp = self.post(f"/actions/files/{file_id}/publish", data={"to": "Alpes", "mode": "preview",
                                                                    "keep_description": "1"})
        html = resp.get_data(as_text=True)
        self.assertIn("Aperçu", html)
        self.assertIn("Belle montée au col", html)  # Texte publié à relire
        self.assertFalse(os.path.exists(self.path("Public/Alpes/col.gpx")))

        resp = self.post(f"/actions/files/{file_id}/publish", data={"to": "Alpes", "mode": "publish"})
        self.assertIn("Publié", resp.get_data(as_text=True))
        published = self.path("Public/Alpes/col.gpx")
        with open(published, encoding="utf-8") as f:
            content = f.read()
        self.assertIn('creator="Geocoucou"', content)
        self.assertNotIn("<time>", content)
        self.assertNotIn("Belle montée", content)  # Description non gardée
        self.assertEqual(sha(self.path(rel)), original)
        self.assertIn("col.gpx", self.results("?folder=Public/Alpes"))

        # Deuxième publication : refusée sans « remplacer »
        resp = self.post(f"/actions/files/{file_id}/publish", data={"to": "Alpes", "mode": "publish"})
        self.assertIn("existe déjà", resp.get_data(as_text=True))

    def test_publish_cannot_escape_public(self):
        file_id = self.file_id("Velo/plat.gpx")
        for data in ({"to": "../Velo", "mode": "publish"}, {"name": "../../x.gpx", "mode": "publish"}):
            resp = self.post(f"/actions/files/{file_id}/publish", data=data)
            self.assertIn("msg error", resp.get_data(as_text=True), data)

    def test_refresh_and_status(self):
        self.write("Velo/ajout.gpx", FLAT)
        resp = self.post("/actions/refresh")
        self.assertEqual(resp.status_code, 200)
        self.library.refresh()  # Attend la fin du rafraîchissement lancé en arrière-plan
        self.assertIn("ajout.gpx", self.results())
        status = self.client.get("/partials/status?was_running=1")
        self.assertIn("library-changed", status.headers.get("HX-Trigger", ""))
        self.assertIn("8 traces", status.get_data(as_text=True))

    def test_errors_listed(self):
        self.write("Velo/casse.gpx", "<gpx><trk>")
        self.library.refresh()
        html = self.client.get("/partials/errors").get_data(as_text=True)
        self.assertIn("Velo/casse.gpx", html)


class LocalModeTest(WebTestCase):
    local = True

    def test_full_access_without_login(self):
        self.assertEqual(len(self.results()), 7)
        self.assertIn("Ajouter des traces", self.client.get("/").get_data(as_text=True))
        self.assertEqual(self.client.get("/login").status_code, 302)
        resp = self.post("/actions/mkdir", data={"parent": "", "name": "Neuf"})
        self.assertIn("Dossier créé", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
