"""Tests des comptes, droits, partages et liens secrets — python -m unittest discover tests"""
import io
import json
import os
import re
import tempfile
import unittest

from gpx_tags import read_tags
from tests.test_gpx_index import FLAT
from tests.test_web import PASSWORD, WebTestCase
from web.accounts import (AccountError, AccountStore, generate_password, validate_password,
                          validate_username)


class AccountStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = AccountStore(os.path.join(self._tmp.name, "a.sqlite"))
        self.addCleanup(self.store.close)

    def test_usernames(self):
        for ok in ("marie", "Paul2", "abc"):
            self.assertEqual(validate_username(ok), ok)
        for bad in ("ab", "jean pierre", "élodie", "a-b", "a_b", "x" * 33, "", "../x"):
            with self.assertRaises(AccountError, msg=bad):
                validate_username(bad)

    def test_unique_case_insensitive(self):
        self.store.create("Marie", "Privé/Marie")
        with self.assertRaises(AccountError):
            self.store.create("marie", "Privé/marie2")
        with self.assertRaises(AccountError):  # Dossier déjà attribué
            self.store.create("autre", "privé/marie")

    def test_generated_password(self):
        password = self.store.create("marie", "Privé/marie")
        self.assertRegex(password, r"^[A-Za-z2-9]{4}-[A-Za-z2-9]{4}-[A-Za-z2-9]{4}$")
        account = self.store.verify("MARIE", password)
        self.assertTrue(account.must_change_password)
        self.assertIsNone(self.store.verify("marie", "faux"))
        self.assertNotEqual(generate_password(), generate_password())

    def test_password_rules(self):
        with self.assertRaises(AccountError):
            validate_password("court")
        with self.assertRaises(AccountError):
            validate_password("é" * 40)  # 80 octets : au-delà de la limite de bcrypt

    def test_reset_and_disable(self):
        self.store.create("marie", "Privé/marie", password="ancien-mot-de-passe", must_change=False)
        account = self.store.get("marie")
        new = self.store.reset_password(account.id)
        self.assertIsNone(self.store.verify("marie", "ancien-mot-de-passe"))
        after = self.store.verify("marie", new)
        self.assertTrue(after.must_change_password)
        self.assertGreater(after.password_version, account.password_version)
        self.store.set_disabled(account.id, True)
        self.assertIsNone(self.store.verify("marie", new))

    def test_delete_cascades(self):
        self.store.create("marie", "Privé/marie")
        self.store.create("paul", "Privé/paul")
        marie = self.store.get("marie")
        self.store.share("Privé/marie", marie.id, "paul", can_write=False)
        self.store.create_link("folder", "Privé/marie", marie.id)
        self.store.delete(marie.id)
        self.assertEqual(self.store.all_shares(), [])
        self.assertEqual(self.store.all_links(), [])

    def test_link_reused(self):
        self.store.create("marie", "Privé/marie")
        marie = self.store.get("marie")
        a = self.store.create_link("file", "Privé/marie/x.gpx", marie.id)
        self.assertEqual(a, self.store.create_link("file", "Privé/marie/x.gpx", marie.id))
        self.assertGreaterEqual(len(a), 30)

    def test_import_config(self):
        import bcrypt
        from web.accounts import main
        config = os.path.join(self._tmp.name, "config.yaml")
        hashed = bcrypt.hashpw(b"mot-de-passe-actuel", bcrypt.gensalt(rounds=4)).decode()
        with open(config, "w") as f:
            f.write(f"credentials:\n  usernames:\n    LAP:\n      name: LA\n      password: '{hashed}'\n")
        self.store.close()
        main(["--db", self.store.db_path, "import-config", config, "--admin", "LAP", "--folder", "LAP=Privé/LA"])
        self.store = AccountStore(self.store.db_path)
        account = self.store.verify("LAP", "mot-de-passe-actuel")  # Même mot de passe qu'avant
        self.assertTrue(account.is_admin)
        self.assertEqual(account.folder, "Privé/LA")
        self.assertFalse(account.must_change_password)


class UserPermissionsTest(WebTestCase):
    """marie : Public + Privé/marie (lecture et écriture), rien d'autre"""

    def setUp(self):
        super().setUp()
        self.login(username="marie")

    def test_sees_public_and_own_folder_only(self):
        self.assertEqual(set(self.results()), {"points.gpx", "balade.gpx", "sortie.gpx", "plage.gpx"})
        for rel in ("Privé/paul/secret.gpx", "Montagne/Alpes/col.gpx"):
            file_id = self.file_id(rel)
            for url in (f"/partials/files/{file_id}", f"/files/{file_id}/download",
                        f"/api/files/{file_id}/profile"):
                self.assertEqual(self.client.get(url).status_code, 404, url)
            self.assertEqual(self.client.get(f"/api/geometry?ids={file_id}").get_json(), {})
        tags = self.client.get("/partials/tags").get_data(as_text=True)
        self.assertIn("Marie", tags)
        self.assertNotIn("Paul", tags)
        self.assertNotIn("Alpes", tags)

    def test_tree(self):
        tree = self.client.get("/partials/tree").get_data(as_text=True)
        self.assertIn('value="Privé/marie"', tree)
        self.assertIn('value="Public"', tree)
        self.assertNotIn("paul", tree)
        self.assertNotIn("Montagne", tree)
        self.assertNotIn('value="Privé"', tree)  # Simple conteneur, pas un filtre
        self.assertIn('data-writable="Privé/marie/Vacances"', tree)
        self.assertNotIn('data-writable="Public"', tree)

    def test_folder_filter_cannot_widen_scope(self):
        self.assertEqual(set(self.results("?folder=Privé/paul")), set())
        self.assertEqual(set(self.results("?folder=Privé/marie/../paul")),
                         {"points.gpx", "balade.gpx", "sortie.gpx", "plage.gpx"})  # Ignoré

    def upload(self, folder, name="nouveau.gpx"):
        return self.post("/actions/upload", data={"folder": folder, "files": [(io.BytesIO(FLAT.encode()), name)]},
                         content_type="multipart/form-data")

    def test_write_only_in_own_folder(self):
        self.assertIn("✅", self.upload("Privé/marie/Vacances").get_data(as_text=True))
        self.assertTrue(os.path.exists(self.path("Privé/marie/Vacances/nouveau.gpx")))
        for folder in ("Privé/paul", "Public", "", "Privé", "Privé/marie/../paul", "Privé/marie/..", "Privé/mari"):
            self.assertIn("msg error", self.upload(folder, "x.gpx").get_data(as_text=True), folder)
        self.assertFalse(os.path.exists(self.path("Privé/paul/x.gpx")))
        self.assertFalse(os.path.exists(self.path("Public/x.gpx")))
        resp = self.post("/actions/mkdir", data={"parent": "Privé/marie", "name": "2027"})
        self.assertIn("Dossier créé", resp.get_data(as_text=True))
        resp = self.post("/actions/mkdir", data={"parent": "Privé/paul", "name": "pirate"})
        self.assertIn("msg error", resp.get_data(as_text=True))
        self.assertFalse(os.path.exists(self.path("Privé/paul/pirate")))

    def test_tags(self):
        own = self.file_id("Privé/marie/sortie.gpx")
        resp = self.post(f"/actions/files/{own}/tags", data={"tags": "Marie, Vélo, Été"})
        self.assertIn("Étiquettes enregistrées", resp.get_data(as_text=True))
        self.assertEqual(read_tags(self.path("Privé/marie/sortie.gpx")), ["Marie", "Vélo", "Été"])
        public = self.file_id("Public/Rando/balade.gpx")
        self.assertEqual(self.post(f"/actions/files/{public}/tags", data={"tags": "x"}).status_code, 403)
        self.assertNotIn("Étiquettes</h3>", self.client.get(f"/partials/files/{public}").get_data(as_text=True))

    def test_publish_own_and_replace_rules(self):
        own = self.file_id("Privé/marie/sortie.gpx")
        resp = self.post(f"/actions/files/{own}/publish", data={"to": "Marie", "mode": "publish"})
        self.assertIn("Publié", resp.get_data(as_text=True))
        published = self.file_id("Public/Marie/sortie.gpx")
        # Elle peut modifier les étiquettes de sa publication et la remplacer…
        self.assertEqual(self.post(f"/actions/files/{published}/tags", data={"tags": "Été"}).status_code, 200)
        resp = self.post(f"/actions/files/{own}/publish", data={"to": "Marie", "mode": "publish", "replace": "1"})
        self.assertIn("Publié", resp.get_data(as_text=True))
        # …mais pas celle d'une autre personne
        self.logout_and_login("paul")
        paul = self.file_id("Privé/paul/secret.gpx")
        resp = self.post(f"/actions/files/{paul}/publish", data={"to": "Marie", "name": "sortie.gpx",
                                                                 "mode": "publish", "replace": "1"})
        self.assertIn("vos propres publications", resp.get_data(as_text=True))
        published = self.file_id("Public/Marie/sortie.gpx")
        self.assertEqual(self.post(f"/actions/files/{published}/tags", data={"tags": "x"}).status_code, 403)

    def test_cannot_publish_others(self):
        public = self.file_id("Public/points.gpx")
        self.assertEqual(self.post(f"/actions/files/{public}/publish", data={"mode": "publish"}).status_code, 403)

    def test_admin_pages_hidden(self):
        self.assertEqual(self.client.get("/admin/accounts").status_code, 404)
        self.assertEqual(self.post("/admin/accounts", data={"username": "pirate"}).status_code, 404)
        self.assertEqual(self.post("/actions/refresh").status_code, 403)
        self.assertNotIn('id="status"', self.client.get("/").get_data(as_text=True))

    def logout_and_login(self, username):
        self.post("/logout")
        self.login(username=username)


class SharingTest(WebTestCase):
    def share(self, folder, username, write=False):
        data = {"folder": folder, "username": username}
        if write:
            data["can_write"] = "1"
        return self.post("/account/shares", data=data)

    def switch(self, username):
        self.post("/logout")
        self.login(username=username)

    def test_read_share(self):
        self.login(username="marie")
        self.share("Privé/marie/Vacances", "paul")
        self.switch("paul")
        self.assertIn("plage.gpx", self.results())
        self.assertNotIn("sortie.gpx", self.results())  # Seulement le dossier partagé
        self.assertIn('value="Privé/marie/Vacances"', self.client.get("/partials/tree").get_data(as_text=True))
        plage = self.file_id("Privé/marie/Vacances/plage.gpx")
        self.assertEqual(self.client.get(f"/files/{plage}/download").status_code, 200)
        # Lecture seule : ni upload, ni étiquettes
        resp = self.post("/actions/upload", data={"folder": "Privé/marie/Vacances",
                                                  "files": [(io.BytesIO(FLAT.encode()), "p.gpx")]},
                         content_type="multipart/form-data")
        self.assertIn("msg error", resp.get_data(as_text=True))
        self.assertEqual(self.post(f"/actions/files/{plage}/tags", data={"tags": "x"}).status_code, 403)

    def test_write_share_and_revoke(self):
        self.login(username="marie")
        self.share("Privé/marie", "paul", write=True)
        self.switch("paul")
        resp = self.post("/actions/upload", data={"folder": "Privé/marie/Vacances",
                                                  "files": [(io.BytesIO(FLAT.encode()), "de-paul.gpx")]},
                         content_type="multipart/form-data")
        self.assertIn("✅", resp.get_data(as_text=True))
        # paul ne peut pas repartager le dossier de marie
        self.share("Privé/marie", "LAP")
        with AccountStore(self.accounts_db) as store:
            self.assertEqual([(s.folder, s.grantee) for s in store.all_shares()], [("Privé/marie", "paul")])
            share_id = store.all_shares()[0].id
        self.switch("marie")
        self.post(f"/account/shares/{share_id}/delete")
        self.switch("paul")
        self.assertNotIn("plage.gpx", self.results())

    def test_cannot_share_others_folder(self):
        self.login(username="marie")
        for folder in ("Privé/paul", "Public", "", "Privé", "Privé/marie/../paul"):
            self.share(folder, "paul")
        with AccountStore(self.accounts_db) as store:
            self.assertEqual(store.all_shares(), [])

    def test_unknown_grantee(self):
        self.login(username="marie")
        self.share("Privé/marie", "inconnu")
        self.assertIn("Compte inconnu", self.client.get("/account").get_data(as_text=True))


class LinksTest(WebTestCase):
    def test_file_link(self):
        self.login(username="marie")
        sortie = self.file_id("Privé/marie/sortie.gpx")
        html = self.post(f"/actions/files/{sortie}/link").get_data(as_text=True)
        url = re.search(r'value="(http[^"]+/s/[^"]+)"', html).group(1)
        token = url.rsplit("/", 1)[1]
        # Un autre navigateur, sans compte
        visitor = self.app.test_client()
        self.assertEqual(visitor.get(f"/s/{token}").status_code, 302)
        page = visitor.get("/").get_data(as_text=True)
        self.assertIn(f'"file_id": {sortie}', page)
        names = re.findall(r'"name": "([^"]+)"', visitor.get("/partials/results").get_data(as_text=True))
        self.assertEqual(set(names), {"points.gpx", "balade.gpx", "sortie.gpx"})
        self.assertEqual(visitor.get(f"/files/{sortie}/download").status_code, 200)
        plage = self.file_id("Privé/marie/Vacances/plage.gpx")
        self.assertEqual(visitor.get(f"/files/{plage}/download").status_code, 404)
        # Suppression du lien : l'accès disparaît, même dans la session déjà ouverte
        self.post(f"/account/links/{token}/delete")
        self.assertEqual(visitor.get(f"/files/{sortie}/download").status_code, 404)
        self.assertEqual(visitor.get(f"/s/{token}").status_code, 404)

    def test_folder_link(self):
        self.login(username="marie")
        self.post("/account/links", data={"folder": "Privé/marie/Vacances"})
        with AccountStore(self.accounts_db) as store:
            token = store.all_links()[0].token
        visitor = self.app.test_client()
        visitor.get(f"/s/{token}")
        page = visitor.get("/").get_data(as_text=True)
        config = json.loads(re.search(r'id="map-config">(.*?)</script>', page, re.S).group(1))
        self.assertEqual(config["initial"], {"folders": ["Privé/marie/Vacances"]})
        names = re.findall(r'"name": "([^"]+)"', visitor.get("/partials/results").get_data(as_text=True))
        self.assertIn("plage.gpx", names)
        self.assertNotIn("sortie.gpx", names)
        # Lecture seule
        with visitor.session_transaction() as s:
            csrf = s["_csrf"]
        resp = visitor.post("/actions/upload", headers={"X-CSRF-Token": csrf},
                            data={"folder": "Privé/marie/Vacances", "files": [(io.BytesIO(FLAT.encode()), "x.gpx")]},
                            content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 403)

    def test_cannot_link_others_files(self):
        self.login(username="marie")
        for rel in ("Privé/paul/secret.gpx", "Public/points.gpx"):
            self.assertIn(self.post(f"/actions/files/{self.file_id(rel)}/link").status_code, (403, 404), rel)
        self.post("/account/links", data={"folder": "Privé/paul"})
        with AccountStore(self.accounts_db) as store:
            self.assertEqual(store.all_links(), [])

    def test_invalid_link(self):
        self.assertEqual(self.client.get("/s/nimportequoi").status_code, 404)

    def test_disabled_owner_link_stops(self):
        self.login(username="marie")
        sortie = self.file_id("Privé/marie/sortie.gpx")
        token = re.search(r'/s/([^"]+)"', self.post(f"/actions/files/{sortie}/link").get_data(as_text=True)).group(1)
        with AccountStore(self.accounts_db) as store:
            store.set_disabled(store.get("marie").id, True)
        self.assertEqual(self.app.test_client().get(f"/s/{token}").status_code, 404)


class PasswordTest(WebTestCase):
    def test_change_password_logs_out_other_sessions(self):
        self.login(username="marie")
        other = self.app.test_client()
        other.get("/partials/tree")
        with other.session_transaction() as s:
            csrf = s["_csrf"]
        other.post("/login", data={"username": "marie", "password": PASSWORD, "_csrf": csrf})
        self.assertIn("sortie.gpx", other.get("/partials/results").get_data(as_text=True))

        resp = self.post("/account/password", data={"current": PASSWORD, "new": "nouveau-mot-2-passe",
                                                     "confirm": "nouveau-mot-2-passe"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("sortie.gpx", self.client.get("/partials/results").get_data(as_text=True))  # Celle-ci reste
        self.assertNotIn("sortie.gpx", other.get("/partials/results").get_data(as_text=True))   # L'autre non

    def test_change_password_errors(self):
        self.login(username="marie")
        for data, message in (({"current": "faux", "new": "x" * 12, "confirm": "x" * 12}, "incorrect"),
                              ({"current": PASSWORD, "new": "x" * 12, "confirm": "y" * 12}, "différents"),
                              ({"current": PASSWORD, "new": "court", "confirm": "court"}, "trop court")):
            resp = self.post("/account/password", data=data)
            self.assertEqual(resp.status_code, 400)
            self.assertIn(message, resp.get_data(as_text=True))


class AdminAccountsTest(WebTestCase):
    def setUp(self):
        super().setUp()
        self.login()  # LAP, administratrice

    def created_password(self, html):
        return re.search(r'id="pw" value="([^"]+)"', html).group(1)

    def test_create_account_and_first_login(self):
        resp = self.post("/admin/accounts", data={"username": "Lucie", "name": "Lucie D."})
        html = resp.get_data(as_text=True)
        password = self.created_password(html)
        self.assertTrue(os.path.isdir(self.path("Privé/Lucie")))
        # Dossier personnel d'un autre compte : masqué, même pour l'administratrice
        self.assertNotIn('value="Privé/Lucie"', self.client.get("/partials/tree").get_data(as_text=True))

        lucie = self.app.test_client()
        lucie.get("/partials/tree")
        with lucie.session_transaction() as s:
            csrf = s["_csrf"]
        resp = lucie.post("/login", data={"username": "lucie", "password": password, "_csrf": csrf})
        self.assertTrue(resp.headers["Location"].endswith("/account/password"))
        # Tant que le mot de passe n'est pas changé : rien d'autre
        self.assertEqual(lucie.get("/").status_code, 302)
        self.assertEqual(lucie.get("/partials/results", headers={"HX-Request": "true"}).status_code, 403)
        with lucie.session_transaction() as s:
            csrf = s["_csrf"]  # Renouvelé à la connexion
        resp = lucie.post("/account/password", data={"_csrf": csrf, "current": password,
                                                      "new": "le-mien-a-moi", "confirm": "le-mien-a-moi"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(lucie.get("/").status_code, 200)

    def test_invalid_or_duplicate_names(self):
        os.makedirs(self.path("Privé/ancien"))
        for name in ("ab", "avec espace", "élodie", "MARIE", "public", "Privé", "ANCIEN"):
            resp = self.post("/admin/accounts", data={"username": name})
            self.assertEqual(resp.status_code, 400, name)
        with AccountStore(self.accounts_db) as store:
            self.assertEqual(len(store.list()), 3)

    def test_reset_password(self):
        with AccountStore(self.accounts_db) as store:
            marie = store.get("marie")
        resp = self.post(f"/admin/accounts/{marie.id}/reset-password")
        password = self.created_password(resp.get_data(as_text=True))
        with AccountStore(self.accounts_db) as store:
            self.assertIsNone(store.verify("marie", PASSWORD))
            self.assertTrue(store.verify("marie", password).must_change_password)

    def test_disable_and_delete(self):
        marie_client = self.app.test_client()
        marie_client.get("/partials/tree")
        with marie_client.session_transaction() as s:
            csrf = s["_csrf"]
        marie_client.post("/login", data={"username": "marie", "password": PASSWORD, "_csrf": csrf})
        with AccountStore(self.accounts_db) as store:
            marie = store.get("marie")
        self.post(f"/admin/accounts/{marie.id}/disable")
        self.assertNotIn("sortie.gpx", marie_client.get("/partials/results").get_data(as_text=True))
        self.post(f"/admin/accounts/{marie.id}/delete", data={"confirm": "mauvais"})
        with AccountStore(self.accounts_db) as store:
            self.assertIsNotNone(store.get("marie"))
        self.post(f"/admin/accounts/{marie.id}/delete", data={"confirm": "marie"})
        with AccountStore(self.accounts_db) as store:
            self.assertIsNone(store.get("marie"))
        self.assertTrue(os.path.exists(self.path("Privé/marie/sortie.gpx")))  # Traces conservées

    def test_cannot_disable_self(self):
        with AccountStore(self.accounts_db) as store:
            me = store.get("LAP")
        self.post(f"/admin/accounts/{me.id}/disable")
        self.post(f"/admin/accounts/{me.id}/delete", data={"confirm": "LAP"})
        with AccountStore(self.accounts_db) as store:
            self.assertFalse(store.get("LAP").disabled)

    def test_admin_sees_everything_but_other_accounts_folders(self):
        self.write("Privé/LA/perso.gpx", FLAT)
        self.write("Privé/ancien/orphelin.gpx", FLAT)  # Dossier sans compte
        self.library.refresh()
        self.library.invalidate_tree()
        names = set(self.results())
        self.assertEqual(len(names), 6)  # 9 fichiers, moins ceux de marie (2) et de paul (1)
        self.assertFalse(names & {"sortie.gpx", "plage.gpx", "secret.gpx"})
        self.assertIn('id="status"', self.client.get("/").get_data(as_text=True))
        tree = self.client.get("/partials/tree").get_data(as_text=True)
        for hidden in ("marie", "paul", "Vacances"):
            self.assertNotIn(hidden, tree)
        for shown in ("Montagne", "LA", "ancien"):
            self.assertIn(shown, tree)
        node = next(n for n in self.library.tree(self.access_of("LAP")).walk() if n.rel == "Privé")
        self.assertEqual(node.count, 2)  # Sans les traces des dossiers masqués
        # Ni accès direct, ni géométries, ni écriture
        secret = self.file_id("Privé/paul/secret.gpx")
        self.assertEqual(self.client.get(f"/partials/files/{secret}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/geometry?ids={secret}").get_json(), {})
        access = self.access_of("LAP")
        self.assertFalse(access.can_write("Privé/marie"))
        self.assertFalse(access.owns("Privé/marie/sortie.gpx"))
        self.assertTrue(access.can_write("Privé/ancien") and access.owns("Privé/LA/perso.gpx"))

    def test_admin_sees_folders_shared_with_her(self):
        with AccountStore(self.accounts_db) as store:
            store.share("Privé/marie/Vacances", store.get("marie").id, "LAP", can_write=False)
        self.assertEqual(len(self.results()), 5)
        self.assertIn("plage.gpx", self.results())
        self.assertNotIn("sortie.gpx", self.results())
        tree = self.client.get("/partials/tree").get_data(as_text=True)
        self.assertIn("Vacances", tree)
        access = self.access_of("LAP")
        self.assertTrue(access.can_read_folder("Privé/marie/Vacances"))
        self.assertFalse(access.can_read_folder("Privé/marie"))
        self.assertFalse(access.can_write("Privé/marie/Vacances"))

    def access_of(self, username):
        from web.access import build_access
        with AccountStore(self.accounts_db) as store:
            return build_access(store, store.get(username), [])


if __name__ == "__main__":
    unittest.main()
