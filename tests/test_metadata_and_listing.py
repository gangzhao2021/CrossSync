import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from app import checksums, library, metadb, transfer_log
from app.config import load_env_overrides, set_temp_dir, settings


class TempMetadataTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(metadb.close_all)  # Release the database before the folder is removed.
        self.root = folder.name
        self.metadata = os.path.join(self.root, "meta")
        self.files = os.path.join(self.root, "files")
        os.makedirs(self.metadata)
        os.makedirs(self.files)
        for key, value in {"metadata_dir": self.metadata, "downloads_dir": self.files}.items():
            patcher = patch.object(settings, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def make(self, name, mtime):
        path = os.path.join(self.files, name)
        with open(path, "wb") as f:
            f.write(name.encode())
        os.utime(path, (mtime, mtime))
        return path


class LegacyMetadataMigrationTests(TempMetadataTestCase):
    def test_json_stores_are_imported_once_and_retired(self):
        photo = self.make("a.jpg", 1_700_000_000)
        stat = os.stat(photo)
        with open(os.path.join(self.metadata, "checksums.json"), "w", encoding="utf-8") as f:
            json.dump({"downloads:a.jpg": {"sha256": "ab" * 32, "size": stat.st_size, "mtime": int(stat.st_mtime)}}, f)
        with open(os.path.join(self.metadata, "transfers.json"), "w", encoding="utf-8") as f:
            json.dump({os.path.normcase(os.path.realpath(photo)): {
                "area": "downloads", "path": os.path.realpath(photo), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            }}, f)

        self.assertEqual(checksums.checksum_snapshot("downloads")["downloads:a.jpg"]["sha256"], "ab" * 32)
        self.assertEqual(transfer_log.owned_files("downloads", self.files), [os.path.realpath(photo)])
        names = sorted(os.listdir(self.metadata))
        self.assertIn(metadb.DB_FILE, names)
        self.assertIn("checksums.json.migrated", names)
        self.assertIn("transfers.json.migrated", names)
        self.assertNotIn("checksums.json", names)

    def test_databases_from_before_duplicate_detection_gain_the_hash_column(self):
        import sqlite3
        old = sqlite3.connect(os.path.join(self.metadata, metadb.DB_FILE))
        old.execute("CREATE TABLE transfers (key TEXT PRIMARY KEY, area TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL)")
        old.commit()
        old.close()
        photo = self.make("a.jpg", 1_700_000_000)
        transfer_log.record_transfer("downloads", photo, "ef" * 32)
        with metadb.connect() as conn:
            self.assertEqual(conn.execute("SELECT sha256 FROM transfers").fetchone()[0], "ef" * 32)

    def test_area_snapshot_and_deletes_are_scoped(self):
        for area in ("downloads", "outbox"):
            path = self.make(f"{area}.bin", 1_700_000_000)
            checksums.record_checksum(area, f"{area}.bin", path, "cd" * 32)
        self.assertEqual(list(checksums.checksum_snapshot("downloads")), ["downloads:downloads.bin"])
        checksums.delete_checksums("downloads")
        self.assertEqual(list(checksums.checksum_snapshot()), ["outbox:outbox.bin"])


class RecentListTests(TempMetadataTestCase):
    def test_recent_transfer_order_is_independent_of_capture_time(self):
        with patch("app.transfer_log.time.time_ns", return_value=1700000000000000000):
            for name, stamp in [("a.jpg", 1600000000), ("z.jpg", 1500000000)]:
                transfer_log.record_transfer("downloads", self.make(name, stamp))
        with patch.object(library, "checksums_for_paths", wraps=checksums.checksums_for_paths) as lookup:
            files, total = library.list_files(self.files, "downloads", 1)
            lookup.assert_called_once_with("downloads", ["z.jpg"])
        self.assertEqual((total, files[0]["mtime"]), (2, 1500000000))
        self.assertGreater(files[0]["received_at"], 1700000000)
        original = files[0]["version"]
        self.make("z.jpg", 1700000001)
        self.assertNotEqual(library.list_files(self.files, "downloads", 1)[0][0]["version"], original)

    def test_pruning_releases_lock_and_preserves_replacement(self):
        import concurrent.futures
        path = self.make("again.txt", 1600000000)
        transfer_log.record_transfer("downloads", path)
        exists = os.path.exists
        def probe(name):
            if name != path:
                return exists(name)
            pool.submit(transfer_log.record_transfer, "downloads", path).result(timeout=3)
            return False
        with concurrent.futures.ThreadPoolExecutor() as pool, patch("os.path.exists", side_effect=probe):
            transfer_log.prune_missing()
        self.assertTrue(transfer_log.owned_files("downloads", self.files))

    def test_limit_returns_newest_files_and_total(self):
        for i in range(30):
            self.make(f"IMG_{i:03d}.jpg", 1_700_000_000 + i)
        payload = json.loads(asyncio.run(library.list_area("downloads", limit=5)).body)
        self.assertEqual([f["path"] for f in payload["files"]], [f"IMG_{i:03d}.jpg" for i in range(29, 24, -1)])
        self.assertEqual(payload["total"], 30)
        self.assertTrue(payload["truncated"])

    def test_no_limit_lists_everything(self):
        for i in range(3):
            self.make(f"f{i}.txt", 1_700_000_000 + i)
        payload = json.loads(asyncio.run(library.list_area("downloads")).body)
        self.assertEqual((len(payload["files"]), payload["total"], payload["truncated"]), (3, 3, False))


class TempDirOverrideTests(unittest.TestCase):
    def test_env_var_moves_upload_sessions(self):
        # load_env_overrides touches several global settings; restore them all afterwards.
        saved = {key: getattr(settings, key) for key in (
            "temp_dir", "metadata_dir", "access_token", "downloads_dir", "outbox_dir", "display_name",
        )}
        self.addCleanup(lambda: [setattr(settings, key, value) for key, value in saved.items()])
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {"CROSSSYNC_TEMP_DIR": os.path.join(folder, "fast-temp")}):
            settings.metadata_dir = folder
            load_env_overrides()
            self.assertEqual(settings.temp_dir, os.path.join(folder, "fast-temp"))

    def test_saved_temp_dir_is_used_and_env_var_still_wins(self):
        saved = {key: getattr(settings, key) for key in (
            "temp_dir", "metadata_dir", "access_token", "downloads_dir", "outbox_dir", "display_name",
        )}
        self.addCleanup(lambda: [setattr(settings, key, value) for key, value in saved.items()])
        with tempfile.TemporaryDirectory() as folder:
            settings.metadata_dir = folder
            chosen = set_temp_dir(os.path.join(folder, "ssd-temp"))
            self.assertTrue(os.path.isdir(chosen))
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CROSSSYNC_TEMP_DIR", None)
                load_env_overrides()
            self.assertEqual(settings.temp_dir, chosen)
            with patch.dict(os.environ, {"CROSSSYNC_TEMP_DIR": os.path.join(folder, "override")}):
                load_env_overrides()
            self.assertEqual(settings.temp_dir, os.path.join(folder, "override"))


if __name__ == "__main__":
    unittest.main()
