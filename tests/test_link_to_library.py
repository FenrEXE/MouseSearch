"""Link to my library: adding a book someone else already downloaded to your own library."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as app_module
from accounts import store
from tests.test_accounts import AppAuthTestCase, PASSWORD, SAME_ORIGIN

HASH = "ab" * 20


class TorrentMamIdTests(unittest.TestCase):
    def test_comment_tag_and_nothing(self):
        mam_id = app_module.torrent_mam_id
        self.assertEqual(mam_id({"comment": "MID=4242"}), "4242")
        self.assertEqual(mam_id({"comment": "", "tags": "audiobook, MAM, mamid=777"}), "777")
        self.assertEqual(mam_id({"labels": ["MAM", "mamid=31"]}), "31")
        self.assertEqual(mam_id({"comment": "MID=1", "tags": "mamid=2"}), "1")  # MouseSearch's own wins
        self.assertEqual(mam_id({"tags": "mamid=abc, notmamid=5"}), "")
        self.assertEqual(mam_id(None), "")


class BookInLibraryTests(unittest.TestCase):
    def test_owner_link_and_admin_default(self):
        in_library = app_module.book_in_library_of
        fenr, princess = {"username": "fenr", "role": "user"}, {"username": "princess", "role": "user"}
        organized = {"status": "organized", "added_by": "fenr"}
        self.assertTrue(in_library(organized, fenr))
        self.assertFalse(in_library(organized, princess))
        self.assertTrue(in_library({**organized, "linked_for": {"princess": "/x"}}, princess))
        self.assertFalse(in_library({"status": "pending", "added_by": "fenr"}, fenr))
        with patch.object(app_module.accounts, "is_admin", side_effect=lambda a=None: (a or {}).get("role") == "admin"):
            self.assertTrue(in_library({"status": "organized"}, {"username": "admin", "role": "admin"}))
            self.assertFalse(in_library({"status": "organized"}, princess))
        self.assertFalse(in_library(organized, {"username": "guest", "guest": True}))
        self.assertFalse(in_library(None, fenr))


class LinkRouteTests(AppAuthTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        root = Path(self.tmp.name)
        self.downloads = root / "torrents" / "complete"
        self.book = self.downloads / "Project Hail Mary"
        self.book.mkdir(parents=True)
        (self.book / "Project Hail Mary.m4b").write_bytes(b"audio")
        (self.book / "cover.jpg").write_bytes(b"jpg")
        self.fenr_library = root / "Audiobooks"
        self.princess_library = root / "Princess" / "Audiobooks"
        self.app.config.update(
            ORGANIZED_PATH=str(self.fenr_library),
            DESTINATION_PATHS=[{"path": str(self.princess_library), "default_main_cat": "",
                                "default_torrent_category": ""}],
            REL_PATH_TEMPLATE="{Author}/{Title}", AUTO_ORGANIZE_USE_COPY=False, AUTO_ORGANIZE_SAVE_COVER=False,
            CATEGORY_OVERRIDES=[],
        )
        self.princess = self.add_user("princess", policy="unrestricted")
        store.set_download_defaults(self.princess["id"],
                                    {"13": {"category": "Princess", "destination": str(self.princess_library)}},
                                    destinations=app_module.destination_roots())
        self.torrent = {"hash": HASH, "name": self.book.name, "save_path": str(self.downloads), "progress": 1,
                        "comment": "MID=4242", "tags": ""}
        client = AsyncMock()
        client.get_torrents_with_metadata.side_effect = lambda: [dict(self.torrent)]
        client.get_torrent_info.side_effect = lambda h: dict(self.torrent)
        self.extra = [
            patch.object(app_module, "torrent_client", client),
            patch.object(app_module, "resolve_local_content_path", side_effect=lambda config, info: self.book),
            patch.object(app_module, "broadcast_toast", AsyncMock()),
        ]
        for p in self.extra:
            p.start()

    async def asyncTearDown(self):
        for p in reversed(self.extra):
            p.stop()
        await super().asyncTearDown()

    def downloaded_by_fenr(self, **extra):
        app_module.save_database({HASH: {"mid": "4242", "title": "Project Hail Mary", "author": "Andy Weir",
                                         "main_cat": "13", "status": "organized", "added_by": "fenr",
                                         "organized_to": str(self.fenr_library / "Andy Weir" / "Project Hail Mary"),
                                         **extra}})

    async def link(self, client, **body):
        return await client.post("/library/link", json={"mid": "4242", **body}, headers=SAME_ORIGIN)

    async def test_links_someone_elses_download_into_her_library(self):
        self.downloaded_by_fenr()
        client = await self.sign_in("princess", self.app.test_client())
        response = await self.link(client)
        body = await response.get_json()
        self.assertEqual(response.status_code, 200, body)
        linked = self.princess_library / "Andy Weir" / "Project Hail Mary" / "Project Hail Mary.m4b"
        self.assertTrue(linked.exists())
        # A hardlink: the same file on disk, no second copy.
        self.assertEqual(os.stat(linked).st_ino, os.stat(self.book / "Project Hail Mary.m4b").st_ino)
        self.assertFalse(self.fenr_library.exists())  # nothing written to anyone else's library
        saved = app_module.load_database()[HASH]
        self.assertEqual(saved["status"], "organized")  # the book's own status is left alone
        self.assertEqual(saved["added_by"], "fenr")
        self.assertIn("princess", saved["linked_for"])

        again = await (await self.link(client)).get_json()
        self.assertTrue(again.get("already"))

    async def test_book_another_tool_added_uses_the_search_result(self):
        self.torrent.update(comment="", tags="audiobook, MAM, mamid=4242")
        client = await self.sign_in("princess", self.app.test_client())
        response = await self.link(client, title="Project Hail Mary", author_info='{"1": "Andy Weir"}',
                                   main_cat="13", catname="Audiobooks - Science Fiction")
        self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
        self.assertTrue((self.princess_library / "Andy Weir" / "Project Hail Mary" / "Project Hail Mary.m4b").exists())
        saved = app_module.load_database()[HASH]
        self.assertEqual(saved["author"], "Andy Weir")
        self.assertEqual(saved["status"], "unknown")  # still never auto-organized for anyone

    async def test_refuses_while_downloading_or_missing(self):
        self.downloaded_by_fenr()
        client = await self.sign_in("princess", self.app.test_client())
        self.torrent["progress"] = 0.5
        self.assertEqual((await self.link(client)).status_code, 409)
        self.torrent.update(progress=1, comment="MID=9999")
        self.assertEqual((await self.link(client)).status_code, 404)
        self.assertFalse(self.princess_library.exists())

    async def test_never_overwrites_other_files(self):
        self.downloaded_by_fenr()
        folder = self.princess_library / "Andy Weir" / "Project Hail Mary"
        folder.mkdir(parents=True)
        (folder / "cover.jpg").write_bytes(b"someone else's cover")
        # A folder that already holds this book's own files is fine; a clash with other files is not.
        with patch.object(app_module, "organizing_into_own_folder", return_value=False):
            client = await self.sign_in("princess", self.app.test_client())
            response = await self.link(client)
        self.assertEqual(response.status_code, 400)
        self.assertEqual((folder / "cover.jpg").read_bytes(), b"someone else's cover")
        self.assertNotIn("linked_for", app_module.load_database()[HASH])

    async def test_needs_sign_in(self):
        self.downloaded_by_fenr()
        response = await self.link(self.app.test_client())
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
