import asyncio
import errno
import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request

import app.main as main
from app import common, library, metadb, transfer_log, transfers
from app.config import settings
from app.uploader import UploadStore


class ChunkRequest:
    def __init__(self, data, ready=None, release=None):
        self.data = data
        self.headers = {"x-sha256": hashlib.sha256(data).hexdigest()}
        self.query_params = {}
        self.ready = ready
        self.release = release

    async def stream(self):
        yield self.data
        if self.ready:
            self.ready.set()
        if self.release:
            await self.release.wait()


def finish_request():
    return Request({"type": "http", "query_string": b"checksum=1", "headers": []})


class UploadReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = self.stack.enter_context(tempfile.TemporaryDirectory(prefix="crosssync-regression-"))
        self.addCleanup(metadb.close_all)  # Release the database before the folder is removed.
        self.destination = os.path.join(root, "downloads")
        self.temp = os.path.join(root, "temp")
        self.metadata = os.path.join(root, "metadata")
        for path in (self.destination, self.temp, self.metadata):
            os.makedirs(path)
        for key, value in {
            "downloads_dir": self.destination, "outbox_dir": self.destination,
            "temp_dir": self.temp, "metadata_dir": self.metadata,
            "min_chunk_size": 1, "min_free_space_reserve": 0,
            "direct_upload_assembly": True, "write_sha256_sidecar": False,
        }.items():
            self.stack.enter_context(patch.object(settings, key, value))
        self.store = UploadStore(os.path.join(self.temp, "uploads"))
        self.stack.enter_context(patch.object(transfers, "upload_store", self.store))
        self.stack.enter_context(patch.object(transfers, "upload_slots", asyncio.Semaphore(8)))
        self.stack.enter_context(patch.object(transfers, "stream_reservations", {}))
        self.payload = {"name": "sample.bin", "size": 8, "chunk_size": 4,
                        "client_id": "test", "resume_key": "asset"}

    async def initialize(self, **overrides):
        return json.loads((await transfers.init_upload({**self.payload, **overrides})).body)

    async def test_concurrent_finish_and_reselection_reuse_persisted_receipt(self):
        initialized = await self.initialize()
        sid = initialized["upload_id"]
        await asyncio.gather(transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd")),
                             transfers.upload_chunk(sid, 1, ChunkRequest(b"efgh")))
        receipts = await asyncio.gather(transfers.finish_upload(sid, finish_request()),
                                        transfers.finish_upload(sid, finish_request()))
        first, second = [json.loads(r.body) for r in receipts]
        self.assertEqual(first["saved"], second["saved"])
        self.assertEqual(first["sha256"], hashlib.sha256(b"abcdefgh").hexdigest())
        self.assertEqual(os.listdir(self.destination), ["sample.bin"])
        self.assertEqual(self.store.reserved_bytes(), 0)
        # Simulate a server restart after the success response was lost.
        restarted = UploadStore(self.store.base_dir)
        with patch.object(transfers, "upload_store", restarted):
            retry = json.loads((await transfers.finish_upload(sid, finish_request())).body)
            reselected = await self.initialize()
        self.assertEqual(retry["saved"], first["saved"])
        self.assertEqual(reselected["upload_id"], sid)
        self.assertEqual(reselected["missing"], [])
        os.remove(first["saved"])
        self.assertNotEqual((await self.initialize())["upload_id"], sid)

    async def test_concurrent_duplicate_chunks_never_write_the_same_bytes_at_once(self):
        sid = (await self.initialize(size=4))["upload_id"]
        ready_a, ready_b, release_a, release_b = [asyncio.Event() for _ in range(4)]
        first = asyncio.create_task(transfers.upload_chunk(sid, 0, ChunkRequest(b"aaaa", ready_a, release_a)))
        second = asyncio.create_task(transfers.upload_chunk(sid, 0, ChunkRequest(b"bbbb", ready_b, release_b)))
        await asyncio.wait_for(asyncio.gather(ready_a.wait(), ready_b.wait()), 5)
        # The first request writes in place; only the racing duplicate is staged.
        staging = [p for p in os.listdir(self.store.session_dir(sid)) if p.endswith(".uploading")]
        self.assertEqual(len(staging), 1)
        # Let the duplicate finish first: it must wait for the in-place writer.
        release_b.set()
        await asyncio.sleep(0.2)
        self.assertFalse(second.done())
        release_a.set()
        await first
        await second
        self.assertFalse(any(p.endswith(".uploading") for p in os.listdir(self.store.session_dir(sid))))
        receipt = json.loads((await transfers.finish_upload(sid, finish_request())).body)
        with open(receipt["saved"], "rb") as f:
            self.assertEqual(f.read(), b"aaaa")
        self.assertEqual(receipt["sha256"], hashlib.sha256(b"aaaa").hexdigest())

    async def test_cancellation_prevents_inflight_chunk_commit(self):
        sid = (await self.initialize(size=4))["upload_id"]
        ready, release = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd", ready, release)))
        await asyncio.wait_for(ready.wait(), 5)
        await transfers.cancel_upload(sid.upper())
        release.set()
        with self.assertRaises(HTTPException) as caught:
            await task
        self.assertEqual(caught.exception.status_code, 409)
        self.assertFalse(os.path.exists(self.store.session_dir(sid)))
        self.assertEqual(os.listdir(self.destination), [])

    async def test_cleanup_uses_activity_and_never_removes_live_upload(self):
        sid = (await self.initialize(size=4))["upload_id"]
        ready, release = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd", ready, release)))
        await asyncio.wait_for(ready.wait(), 5)
        old = time.time() - settings.temp_ttl_seconds - 100
        os.utime(self.store.meta_path(sid), (old, old))
        self.store.cleanup_expired()
        self.assertTrue(os.path.exists(self.store.meta_path(sid)))
        release.set()
        await task
        self.store.cleanup_expired()
        self.assertTrue(os.path.exists(self.store.meta_path(sid)))
        self.store.cleanup_expired(time.time() + settings.temp_ttl_seconds + 1)
        self.assertFalse(os.path.exists(self.store.session_dir(sid)))

    async def test_cross_volume_temp_space_is_checked(self):
        with patch.object(transfers, "disk_device", side_effect=lambda p: 1 if p == self.temp else 2), patch.object(
            transfers.shutil, "disk_usage", side_effect=lambda p: SimpleNamespace(free=3 if p == self.temp else 1000)
        ):
            with self.assertRaises(HTTPException) as caught:
                await self.initialize(size=4)
        self.assertEqual(caught.exception.status_code, 507)
        self.assertEqual(self.store.list_sessions(), [])

    async def test_stream_reservations_share_disk_budget(self):
        with patch.object(transfers.shutil, "disk_usage", return_value=SimpleNamespace(free=10)):
            transfers.reserve_stream_capacity("one", 6, self.destination)
            with self.assertRaises(HTTPException):
                transfers.reserve_stream_capacity("two", 6, self.destination)
            transfers.release_stream_capacity("one")
            transfers.reserve_stream_capacity("two", 6, self.destination)
            transfers.release_stream_capacity("two")
        self.assertEqual(transfers.stream_reservations, {})

    async def test_incomplete_outputs_are_not_listed_downloaded_or_cleared(self):
        for name in ("video.mov.assembling-review.tmp", "video.mov.streaming-review.tmp"):
            full = os.path.join(self.destination, name)
            with open(full, "wb") as f:
                f.write(b"partial")
            self.assertEqual(list(library.iter_files_within(self.destination)), [])
            with self.assertRaises(HTTPException) as caught:
                await library.download_area_file("downloads", name)
            self.assertEqual(caught.exception.status_code, 404)
        await library.api_delete(host_request(), {"area": "downloads", "clear": True})
        self.assertEqual(len(os.listdir(self.destination)), 2)

    async def test_bad_checksum_does_not_create_completed_chunk(self):
        sid = (await self.initialize(size=4))["upload_id"]
        request = ChunkRequest(b"abcd")
        request.headers["x-sha256"] = "0" * 64
        with self.assertRaises(HTTPException):
            await transfers.upload_chunk(sid, 0, request)
        self.assertEqual(self.store.missing_chunks(sid), [0])
        self.assertFalse(any(p.endswith(".uploading") for p in os.listdir(self.store.session_dir(sid))))

    async def test_buffered_assembly_still_resumes_and_finishes(self):
        with patch.object(settings, "direct_upload_assembly", False):
            sid = (await self.initialize())["upload_id"]
            await transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd"))
            self.assertEqual((await self.initialize())["missing"], [1])
            await transfers.upload_chunk(sid, 1, ChunkRequest(b"efgh"))
            receipt = json.loads((await transfers.finish_upload(sid, finish_request())).body)
        with open(receipt["saved"], "rb") as f:
            self.assertEqual(f.read(), b"abcdefgh")

    async def test_slow_commit_does_not_block_other_requests(self):
        sid = (await self.initialize(size=4))["upload_id"]
        entered, release = threading.Event(), threading.Event()
        original = self.store.mark_chunk

        def slow_commit(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test failed to release commit")
            return original(*args, **kwargs)

        with patch.object(self.store, "mark_chunk", side_effect=slow_commit):
            task = asyncio.create_task(transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd")))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                response = await asyncio.wait_for(main.healthz(), 1)
                self.assertTrue(json.loads(response.body)["ok"])
                self.assertFalse(task.done())
            finally:
                release.set()
                await task

    async def test_disconnected_finish_still_leaves_retryable_receipt(self):
        sid = (await self.initialize(size=4))["upload_id"]
        await transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd"))
        entered, release = threading.Event(), threading.Event()
        original = self.store.assemble

        def slow_assemble(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test failed to release assembly")
            return original(*args, **kwargs)

        with patch.object(self.store, "assemble", side_effect=slow_assemble):
            task = asyncio.create_task(transfers.finish_upload(sid, finish_request()))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                task.cancel()
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        receipt = json.loads((await transfers.finish_upload(sid, finish_request())).body)
        self.assertEqual(receipt["path"], "sample.bin")
        self.assertEqual(os.listdir(self.destination), ["sample.bin"])

    async def test_stream_upload_releases_capacity_on_success_and_failure(self):
        good = ChunkRequest(b"abcd")
        good.query_params = {"name": "stream.bin", "size": "4", "checksum": "1"}
        receipt = json.loads((await transfers.upload_stream(good)).body)
        with open(receipt["saved"], "rb") as f:
            self.assertEqual(f.read(), b"abcd")
        self.assertEqual(transfers.stream_reservations, {})
        bad = ChunkRequest(b"too long")
        bad.query_params = {"name": "bad.bin", "size": "4"}
        with self.assertRaises(HTTPException):
            await transfers.upload_stream(bad)
        self.assertEqual(transfers.stream_reservations, {})
        self.assertFalse(os.path.exists(os.path.join(self.destination, "bad.bin")))

    async def test_cross_volume_assembly_falls_back_to_hidden_copy(self):
        sid = (await self.initialize(size=4))["upload_id"]
        await transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd"))
        replace = os.replace
        copied = []

        def cross_volume_replace(source, destination):
            if source == self.store.payload_path(sid):
                raise OSError(errno.EXDEV, "simulated cross-device move")
            if ".assembling-" in source:
                copied.append(source)
                self.assertTrue(common.is_hidden_transfer_file(os.path.basename(source)))
            return replace(source, destination)

        with patch.object(os, "replace", side_effect=cross_volume_replace):
            receipt = json.loads((await transfers.finish_upload(sid, finish_request())).body)
        self.assertEqual(len(copied), 1)
        with open(receipt["saved"], "rb") as f:
            self.assertEqual(f.read(), b"abcd")
        self.assertEqual(os.listdir(self.destination), ["sample.bin"])

    async def test_receipts_do_not_require_directory_scans_on_new_uploads(self):
        sid = (await self.initialize(size=0))["upload_id"]
        await transfers.finish_upload(sid, finish_request())
        restarted = UploadStore(self.store.base_dir)
        with patch.object(transfers, "upload_store", restarted), patch.object(
            restarted, "list_sessions", side_effect=AssertionError("unexpected directory scan")
        ):
            self.assertEqual((await self.initialize(size=0))["upload_id"], sid)
            second = await self.initialize(name="second.bin", resume_key="second", size=0)
            self.assertNotEqual(second["upload_id"], sid)

    async def upload_whole(self, name, data, chunk_size=4):
        # A fresh resume key per call: a later backup, not a resume of the same selection.
        resume_key = f"{name}-{os.urandom(4).hex()}"
        sid = (await self.initialize(name=name, size=len(data), chunk_size=chunk_size, resume_key=resume_key))["upload_id"]
        for idx in range(0, max(1, -(-len(data) // chunk_size))):
            await transfers.upload_chunk(sid, idx, ChunkRequest(data[idx * chunk_size:(idx + 1) * chunk_size]))
        return json.loads((await transfers.finish_upload(sid, Request({"type": "http", "query_string": b"", "headers": []}))).body)

    async def test_resending_the_same_bytes_keeps_one_file(self):
        first = await self.upload_whole("IMG_0001.HEIC", b"abcdefgh")
        again = await self.upload_whole("IMG_0001 copy.HEIC", b"abcdefgh")
        self.assertFalse(first["duplicate"])
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["saved"], first["saved"])
        self.assertEqual(again["path"], "IMG_0001.HEIC")
        self.assertEqual(os.listdir(self.destination), ["IMG_0001.HEIC"])
        self.assertFalse(any(name.endswith("payload.bin") for _, _, names in os.walk(self.temp) for name in names))

    async def test_finished_uploads_announce_themselves_to_open_pages(self):
        with patch.object(transfers.events, "publish") as publish:
            first = await self.upload_whole("IMG_1.HEIC", b"abcdefgh")
            await self.upload_whole("IMG_1 again.HEIC", b"abcdefgh")
        kinds = [(call.args[0], call.kwargs["path"], call.kwargs["duplicate"]) for call in publish.call_args_list]
        self.assertEqual(kinds, [("received", "IMG_1.HEIC", False), ("received", "IMG_1.HEIC", True)])
        self.assertEqual(publish.call_args_list[0].kwargs["area"], "downloads")
        self.assertTrue(publish.call_args_list[0].kwargs["upload_id"])
        self.assertTrue(first["saved"])

    async def test_saved_file_keeps_the_phone_file_time(self):
        sid = (await self.initialize(name="notes.txt", size=8, last_modified=1_600_000_000_000))["upload_id"]
        for idx in range(2):
            await transfers.upload_chunk(sid, idx, ChunkRequest(b"abcdefgh"[idx * 4:(idx + 1) * 4]))
        saved = json.loads((await transfers.finish_upload(sid, finish_request())).body)["saved"]
        self.assertEqual(os.path.getmtime(saved), 1_600_000_000)
        # Recorded after the time was set, so the same bytes are still recognised.
        again = await self.upload_whole("notes copy.txt", b"abcdefgh")
        self.assertTrue(again["duplicate"])

    async def ask_duplicate(self, **payload):
        return json.loads((await transfers.check_duplicate({"target": "downloads", **payload})).body)

    async def test_phone_can_skip_uploading_a_file_the_computer_already_has(self):
        first = await self.upload_whole("IMG_2.HEIC", b"abcdefgh")
        self.assertTrue((await self.ask_duplicate(size=8))["possible"])
        self.assertFalse((await self.ask_duplicate(size=9))["possible"])  # No saved file of that size: no hashing.

        with patch.object(transfers.events, "publish") as publish:
            found = await self.ask_duplicate(size=8, sha256=hashlib.sha256(b"abcdefgh").hexdigest())
        self.assertTrue(found["duplicate"])
        self.assertEqual((found["path"], found["saved"]), ("IMG_2.HEIC", first["saved"]))
        self.assertTrue(publish.call_args.kwargs["duplicate"])  # The computer still announces it.

        other = await self.ask_duplicate(size=8, sha256=hashlib.sha256(b"ABCDEFGH").hexdigest())
        self.assertFalse(other["duplicate"])
        self.assertEqual(os.listdir(self.destination), ["IMG_2.HEIC"])

    async def test_duplicate_questions_respect_the_setting_and_reject_bad_input(self):
        await self.upload_whole("a.jpg", b"abcdefgh")
        with patch.object(settings, "skip_duplicates", False):
            self.assertFalse((await self.ask_duplicate(size=8))["possible"])
        for bad in ({"size": "x"}, {"size": 8, "sha256": "not-a-hash"}, {"size": 8, "target": "elsewhere"}, {}):
            with self.assertRaises(HTTPException):
                await self.ask_duplicate(**bad)

    async def test_equal_samples_need_matching_chunks_across_selections(self):
        n = 256 * 1024
        first = b"0" * 65536 + b"a" * (n - 65536)
        changed = b"0" * 65536 + b"b" * (n - 65536)
        sample = hashlib.sha256(b"0" * 131072).hexdigest()
        args = dict(size=2*n, chunk_size=n, sample_signature=sample, verify_resume=True)
        sid = (await self.initialize(**args))["upload_id"]
        await transfers.upload_chunk(sid, 0, ChunkRequest(first))
        for key in ("asset", "other-browser"):
            probe = await self.initialize(**args, resume_key=key)
            self.assertEqual(probe["verify"], [0])
            self.assertEqual(probe["candidate"], sid)
        resumed = await self.initialize(**args, candidate=sid, proof={"0": hashlib.sha256(first).hexdigest()})
        self.assertEqual(resumed["missing"], [1])
        with self.assertRaises(HTTPException) as stale:
            await transfers.upload_chunk(sid, 1, ChunkRequest(b"0" * n))
        self.assertEqual(stale.exception.status_code, 409)
        fresh = await self.initialize(**args, candidate=sid, proof={"0": hashlib.sha256(changed).hexdigest()})
        self.assertNotEqual(fresh["upload_id"], sid)
        self.assertEqual(fresh["missing"], [0, 1])
        self.assertEqual(self.store.missing_chunks(sid), [1])
        current = ChunkRequest(b"0" * n)
        current.query_params["generation"] = str(resumed["generation"])
        await transfers.upload_chunk(sid, 1, current)
        self.assertEqual(self.store.missing_chunks(sid), [])
        finish = Request({"type": "http", "query_string": b"generation=1&checksum=1", "headers": []})
        result = json.loads((await transfers.finish_upload(sid, finish)).body)
        self.assertEqual(result["sha256"], hashlib.sha256(first + b"0"*n).hexdigest())

    async def test_receipt_rejects_equal_size_edit_without_reclaiming_file(self):
        sid = (await self.initialize(size=4, last_modified=1650000000000))["upload_id"]
        await transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd"))
        saved = json.loads((await transfers.finish_upload(sid, finish_request())).body)["saved"]
        with open(saved, "wb") as f:
            f.write(b"edIt")
        os.utime(saved, (1700000000, 1700000000))
        with self.assertRaises(HTTPException) as caught:
            await transfers.finish_upload(sid, finish_request())
        self.assertEqual(caught.exception.status_code, 410)
        self.assertFalse((await self.initialize(size=4))["resumed"])
        self.assertEqual(os.stat(saved).st_mtime, 1700000000)
        self.assertFalse(transfer_log.owned_files("downloads", self.destination))

    async def test_adaptive_chunks_cover_desktop_limit_without_allocating_files(self):
        chunk = 8 * 1024**2
        with patch.object(transfers, "check_upload_capacity"), patch.object(self.store, "init_session"):
            for size in (10000*chunk, 10001*chunk, 100*1024**3):
                result = await self.initialize(size=size, chunk_size=chunk, adaptive_chunks=True)
                self.assertLessEqual(result["total_chunks"], 10000)
                self.assertEqual(result["chunk_size"], chunk if size == 10000*chunk else 2*chunk)
        initial = await self.initialize()
        resumed = await self.initialize(chunk_size=8, adaptive_chunks=True)
        self.assertEqual(resumed["upload_id"], initial["upload_id"])
        self.assertEqual(resumed["chunk_size"], 4)

    async def test_forgotten_upload_resumes_by_content_sample(self):
        sample = hashlib.sha256(b"head+tail").hexdigest()
        first = await self.initialize(resume_key="first-selection", sample_signature=sample)
        await transfers.upload_chunk(first["upload_id"], 0, ChunkRequest(b"abcd"))
        # Site data cleared: a new resume key, but the same content.
        again = await self.initialize(resume_key="after-clearing", sample_signature=sample)
        self.assertTrue(again["resumed"])
        self.assertEqual(again["upload_id"], first["upload_id"])
        self.assertEqual(again["missing"], [1])
        # Different content of the same size starts fresh.
        other = await self.initialize(resume_key="other", sample_signature=hashlib.sha256(b"x").hexdigest())
        self.assertFalse(other["resumed"])

    async def test_same_size_but_different_bytes_are_both_saved(self):
        await self.upload_whole("a.jpg", b"abcdefgh")
        other = await self.upload_whole("b.jpg", b"ABCDEFGH")
        self.assertFalse(other["duplicate"])
        self.assertEqual(sorted(os.listdir(self.destination)), ["a.jpg", "b.jpg"])

    async def test_a_file_edited_since_it_was_saved_is_not_treated_as_a_duplicate(self):
        first = await self.upload_whole("a.jpg", b"abcdefgh")
        os.utime(first["saved"], (1_600_000_000, 1_600_000_000))
        again = await self.upload_whole("a.jpg", b"abcdefgh")
        self.assertFalse(again["duplicate"])
        self.assertEqual(sorted(os.listdir(self.destination)), ["a (1).jpg", "a.jpg"])

    async def test_duplicate_detection_can_be_turned_off(self):
        with patch.object(settings, "skip_duplicates", False):
            await self.upload_whole("a.jpg", b"abcdefgh")
            again = await self.upload_whole("a.jpg", b"abcdefgh")
        self.assertFalse(again["duplicate"])
        self.assertEqual(len(os.listdir(self.destination)), 2)

    async def test_chunks_are_written_once_in_place(self):
        with patch.object(self.store, "chunk_temp_path", side_effect=AssertionError("staged a chunk")):
            sid = (await self.initialize())["upload_id"]
            await transfers.upload_chunk(sid, 1, ChunkRequest(b"efgh"))
            await transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd"))
            receipt = json.loads((await transfers.finish_upload(sid, finish_request())).body)
        with open(receipt["saved"], "rb") as f:
            self.assertEqual(f.read(), b"abcdefgh")

    async def test_rejected_in_place_chunk_is_rewritten_on_retry(self):
        sid = (await self.initialize())["upload_id"]
        await transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd"))
        bad = ChunkRequest(b"XXXX")
        bad.headers["x-sha256"] = hashlib.sha256(b"efgh").hexdigest()
        with self.assertRaises(HTTPException):
            await transfers.upload_chunk(sid, 1, bad)
        self.assertEqual(self.store.missing_chunks(sid), [1])
        await transfers.upload_chunk(sid, 1, ChunkRequest(b"efgh"))
        receipt = json.loads((await transfers.finish_upload(sid, finish_request())).body)
        with open(receipt["saved"], "rb") as f:
            self.assertEqual(f.read(), b"abcdefgh")

    async def test_single_chunk_file_finishes_in_the_chunk_request(self):
        sid = (await self.initialize(size=4))["upload_id"]
        request = ChunkRequest(b"abcd")
        request.query_params = {"finish": "1", "checksum": "1"}
        body = json.loads((await transfers.upload_chunk(sid, 0, request)).body)
        self.assertEqual(body["finished"]["path"], "sample.bin")
        self.assertEqual(body["finished"]["sha256"], hashlib.sha256(b"abcd").hexdigest())
        # A retried request after a lost response returns the same file.
        retry = ChunkRequest(b"abcd")
        retry.query_params = {"finish": "1"}
        again = json.loads((await transfers.upload_chunk(sid, 0, retry)).body)
        self.assertEqual(again["finished"]["saved"], body["finished"]["saved"])
        self.assertEqual(os.listdir(self.destination), ["sample.bin"])

    async def test_finish_flag_waits_for_missing_chunks(self):
        sid = (await self.initialize())["upload_id"]
        request = ChunkRequest(b"abcd")
        request.query_params = {"finish": "1"}
        body = json.loads((await transfers.upload_chunk(sid, 0, request)).body)
        self.assertNotIn("finished", body)

    async def test_body_blocks_are_batched_into_large_writes(self):
        class Body:
            async def stream(self):
                for _ in range(48):
                    yield b"x" * 65536

        class Sink:
            writes = []

            def write(self, data):
                self.writes.append(len(data))

        sink = Sink()
        total = await transfers.receive_into(sink, Body(), -1, None, "too large")
        self.assertEqual(total, 48 * 65536)
        self.assertEqual(sum(sink.writes), total)
        self.assertLessEqual(len(sink.writes), 3)

    async def test_aliased_destination_reports_area_relative_paths(self):
        # A receive folder reached through a junction, symlink or 8.3 short name
        # must still report "sample.bin", not "../../<resolved path>/sample.bin".
        alias = make_directory_alias(self.destination)
        if alias is None:
            self.skipTest("cannot create a directory alias on this system")
        self.stack.enter_context(patch.object(settings, "downloads_dir", alias))

        sid = (await self.initialize(size=4))["upload_id"]
        await transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd"))
        receipt = json.loads((await transfers.finish_upload(sid, finish_request())).body)
        self.assertEqual(receipt["path"], "sample.bin")

        stream = ChunkRequest(b"wxyz")
        stream.query_params = {"name": "nested/stream.bin", "size": "4", "checksum": "1"}
        self.assertEqual(json.loads((await transfers.upload_stream(stream)).body)["path"], "nested/stream.bin")

        zip_request = Request({"type": "http", "query_string": b"paths=sample.bin&paths=nested/stream.bin", "headers": []})
        archive = await read_zip(await library.download_area_zip("downloads", zip_request))
        self.assertEqual(sorted(archive.namelist()), ["nested/stream.bin", "sample.bin"])

    async def test_zip_download_streams_without_temporary_archive(self):
        os.makedirs(os.path.join(self.destination, "album"))
        payloads = {"a.jpg": os.urandom(3 * 1024 * 1024 + 5), "album/b.mov": b"movie", "empty.txt": b""}
        for rel, data in payloads.items():
            with open(os.path.join(self.destination, rel), "wb") as f:
                f.write(data)
        response = await library.download_area_zip("downloads", Request({"type": "http", "query_string": b"", "headers": []}))
        self.assertIn("attachment;", response.headers["content-disposition"])
        archive = await read_zip(response)
        self.assertEqual({name: archive.read(name) for name in archive.namelist()}, payloads)
        self.assertEqual(os.listdir(self.temp), ["uploads"])

    async def test_invalid_legacy_digest_cannot_restore_ownership(self):
        sid = (await self.initialize(size=4))["upload_id"]
        await transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd"))
        saved = json.loads((await transfers.finish_upload(sid, finish_request())).body)["saved"]
        receipt = os.path.join(self.store.session_dir(sid), "completed.json")
        with open(receipt, "w", encoding="utf-8") as f:
            json.dump({"result": f"{saved}|sha256:{'ab' * 32}"}, f)
        with self.assertRaises(HTTPException) as caught:
            await transfers.finish_upload(sid, finish_request())
        self.assertEqual(caught.exception.status_code, 410)

    async def test_legacy_string_receipts_still_resume(self):
        sid = (await self.initialize(size=4))["upload_id"]
        await transfers.upload_chunk(sid, 0, ChunkRequest(b"abcd"))
        saved = json.loads((await transfers.finish_upload(sid, finish_request())).body)["saved"]
        receipt = os.path.join(self.store.session_dir(sid), "completed.json")
        with open(receipt, "w", encoding="utf-8") as f:
            json.dump({"result": f"{saved}|sha256:{hashlib.sha256(b'abcd').hexdigest()}"}, f)
        retried = json.loads((await transfers.finish_upload(sid, finish_request())).body)
        self.assertEqual((retried["saved"], retried["sha256"]), (saved, hashlib.sha256(b"abcd").hexdigest()))


class SafeDeleteTests(unittest.IsolatedAsyncioTestCase):
    """The receive folder may be a personal folder, so deletes must be conservative."""

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = self.stack.enter_context(tempfile.TemporaryDirectory(prefix="crosssync-delete-"))
        self.addCleanup(metadb.close_all)
        self.folder = os.path.join(root, "Pictures")
        self.metadata = os.path.join(root, "metadata")
        os.makedirs(self.folder)
        for key, value in {"downloads_dir": self.folder, "metadata_dir": self.metadata}.items():
            self.stack.enter_context(patch.object(settings, key, value))
        self.trashed = []

        def fake_trash(path):
            # Paths arrive resolved (Windows CI temp dirs use 8.3 short names), so resolve the base too.
            self.trashed.append(os.path.relpath(path, os.path.realpath(self.folder)).replace(os.sep, "/"))
            os.remove(path)

        self.stack.enter_context(patch.object(library, "move_to_trash", side_effect=fake_trash))

    def write(self, rel, data=b"x"):
        full = os.path.join(self.folder, *rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data)
        return full

    def received(self, rel, data=b"x"):
        full = self.write(rel, data)
        transfer_log.record_transfer("downloads", full)
        return full

    async def test_clear_only_trashes_unchanged_files_crosssync_saved(self):
        self.write("family/holiday.jpg")
        self.write("notes.txt")
        os.makedirs(os.path.join(self.folder, "empty-but-mine"))
        self.received("IMG_0001.HEIC")
        self.received("batch/IMG_0002.HEIC")
        edited = self.received("IMG_0003.HEIC")
        with open(edited, "ab") as f:
            f.write(b" edited later")

        result = json.loads((await library.api_delete(host_request(), {"area": "downloads", "clear": True})).body)

        self.assertEqual(result["deleted"], 2)
        self.assertEqual(sorted(self.trashed), ["IMG_0001.HEIC", "batch/IMG_0002.HEIC"])
        remaining = sorted(
            os.path.relpath(os.path.join(r, n), self.folder).replace(os.sep, "/")
            for r, ds, fs in os.walk(self.folder) for n in fs + ds
        )
        self.assertEqual(remaining, ["IMG_0003.HEIC", "empty-but-mine", "family", "family/holiday.jpg", "notes.txt"])
        self.assertEqual(transfer_log.owned_files("downloads", self.folder), [])

    async def test_clear_is_refused_from_lan_devices(self):
        self.received("IMG_0001.HEIC")
        with self.assertRaises(HTTPException) as caught:
            await library.api_delete(host_request("192.0.2.40"), {"area": "downloads", "clear": True})
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(self.trashed, [])

    async def test_selected_delete_uses_trash_and_keeps_unrelated_empty_folders(self):
        os.makedirs(os.path.join(self.folder, "keep-empty"))
        self.write("trip/day1/a.jpg")
        self.write("trip/day1/a.jpg.sha256", b"0" * 64)
        result = json.loads((await library.api_delete(host_request("192.0.2.40"), {
            "area": "downloads", "paths": ["trip/day1/a.jpg", "../outside.txt", "missing.jpg"],
        })).body)
        self.assertEqual((result["deleted"], result["failed"]), (1, []))
        self.assertEqual(self.trashed, ["trip/day1/a.jpg", "trip/day1/a.jpg.sha256"])
        self.assertEqual(os.listdir(self.folder), ["keep-empty"])

    async def test_trash_failures_are_reported_not_hidden(self):
        self.write("locked.jpg")
        with patch.object(library, "move_to_trash", side_effect=OSError("in use")):
            result = json.loads((await library.api_delete(host_request(), {"area": "downloads", "paths": ["locked.jpg"]})).body)
        self.assertEqual((result["ok"], result["deleted"], result["failed"]), (False, 0, ["locked.jpg"]))
        self.assertTrue(os.path.exists(os.path.join(self.folder, "locked.jpg")))


def host_request(client="127.0.0.1"):
    return Request({"type": "http", "query_string": b"", "headers": [], "client": (client, 50000)})


async def read_zip(response):
    body = b"".join([chunk async for chunk in response.body_iterator])
    return zipfile.ZipFile(io.BytesIO(body))


def make_directory_alias(path):
    """Return another spelling of ``path`` that resolves to it, or None."""
    alias = f"{path}-alias"
    if os.name == "nt":
        try:
            import _winapi
            _winapi.CreateJunction(path, alias)  # needs no special privileges
        except (ImportError, AttributeError, OSError):
            return None
    else:
        try:
            os.symlink(path, alias, target_is_directory=True)
        except OSError:
            return None
    return alias


if __name__ == "__main__":
    unittest.main()
