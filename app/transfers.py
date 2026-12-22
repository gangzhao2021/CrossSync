"""Upload routes: resumable chunked uploads and single-request stream uploads."""
import asyncio
import hashlib
import os
import re
import shutil
import threading
import time
import uuid
from urllib.parse import unquote
from contextlib import asynccontextmanager
from typing import Dict, Optional

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse

from . import events, transfer_log
from .checksums import record_checksum
from .common import (
    area_rel_path,
    discard_files,
    open_folder_if_requested,
    run_io,
    wants_checksum,
)
from .config import area_dir, settings
from .media_time import apply_original_time
from .uploader import (
    AssemblyResult,
    UploadMeta,
    UploadStore,
    release_reserved_path,
    reserve_unique_path_nested,
    sanitize_rel_path,
)
from .utils import file_fingerprint, legacy_file_fingerprint

router = APIRouter()
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
# Request bodies arrive in ~64 KB blocks; batching them into 1 MB writes means
# one worker-thread hop per megabyte instead of sixteen.
WRITE_BATCH_BYTES = 1024 * 1024

upload_store = UploadStore(os.path.join(settings.temp_dir, "uploads"))
upload_slots = asyncio.Semaphore(settings.max_server_uploads)
capacity_lock = threading.RLock()
stream_reservations: Dict[str, tuple] = {}


@asynccontextmanager
async def upload_activity(upload_id, generation):
    entering = asyncio.create_task(asyncio.to_thread(upload_store.begin_activity, upload_id, generation))
    try:
        await asyncio.shield(entering)
        yield
    finally:
        try:
            await entering
        except Exception:
            pass
        else:
            await run_io(upload_store.end_activity, upload_id)


def disk_device(path):
    return os.stat(path).st_dev


def check_upload_capacity(size, target_dir, chunk_size=0, *, stream=False):
    """Reserve conservatively per volume, including cross-volume final copies.

    Existing session sizes are intentionally not credited for sparse allocation.
    This can reject early, but never assumes truncate() reserved physical space.
    Call under capacity_lock before creating a session or stream reservation.
    """
    requirements = {}
    directories = {}

    def add(path, amount):
        device = disk_device(path)
        directories[device] = path
        requirements[device] = requirements.get(device, 0) + amount
        return device

    def reserve(file_size, destination, chunk, is_stream):
        temp_device = add(settings.temp_dir, file_size)
        dest_device = disk_device(destination)
        if dest_device != temp_device or (not is_stream and not settings.direct_upload_assembly):
            add(destination, file_size)
        if not is_stream:
            add(settings.temp_dir, min(file_size, chunk * settings.max_server_uploads))

    for sid in upload_store.active_sessions():
        try:
            meta = upload_store.get_meta(sid)
        except HTTPException as exc:
            if exc.status_code == 404:
                continue
            raise
        reserve(meta.size, meta.destination_dir(), meta.chunk_size, False)
    for file_size, destination in stream_reservations.values():
        reserve(file_size, destination, 0, True)
    reserve(size, target_dir, chunk_size, stream)
    for device, amount in requirements.items():
        if amount + settings.min_free_space_reserve > shutil.disk_usage(directories[device]).free:
            raise HTTPException(status_code=507, detail="not enough free disk space for upload and temporary files")


def record_saved_file(area: str, rel_path: str, full_path: str, sha: Optional[str], new_file: bool = True) -> Optional[dict]:
    """Remember a file CrossSync saved, and its checksum when one was computed."""
    if new_file:
        try:
            transfer_log.record_transfer(area, full_path, sha)
        except OSError:
            pass
    if not sha:
        return None
    try:
        return record_checksum(area, rel_path, full_path, sha)
    except Exception:
        return None


async def receive_into(sink, request: Request, limit: int, sha256, too_large: str) -> int:
    """Stream the request body into an open binary file; returns the byte count."""
    total = 0
    pending = bytearray()
    async for block in request.stream():
        if not block:
            continue
        total += len(block)
        if 0 <= limit < total:
            raise HTTPException(status_code=400, detail=too_large)
        if sha256:
            sha256.update(block)
        pending += block
        if len(pending) >= WRITE_BATCH_BYTES:
            await run_io(sink.write, bytes(pending))
            pending.clear()
    if pending:
        await run_io(sink.write, bytes(pending))
    return total


async def drain(request: Request) -> None:
    async for _ in request.stream():
        pass


def wants_finish(request: Request) -> bool:
    return request.query_params.get("finish") in {"1", "true", "yes"}


@router.post("/api/duplicates")
async def check_duplicate(payload: dict = Body(...)):
    """Ask before uploading whether the computer already has this file.

    Without sha256: is a duplicate possible at all (a saved file of the same
    size)? The phone only hashes the file when it is. With sha256: the saved
    file with exactly those bytes, so the phone can skip the upload.
    """
    answer = await run_io(duplicate_answer, payload)
    if answer.get("duplicate"):
        # Published here, on the event loop: the event queues are not thread-safe.
        events.publish("received", area=answer["area"], path=answer["path"], size=answer["size"],
                       duplicate=True, upload_id=None)
    return JSONResponse(answer)


def duplicate_answer(payload) -> dict:
    try:
        target = payload.get("target", "downloads")
        size = int(payload["size"])
        sha = str(payload.get("sha256") or "").lower()
        if target not in ("downloads", "outbox") or size < 0 or (sha and not SHA256_HEX.match(sha)):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="invalid payload")
    if not settings.skip_duplicates or size == 0:
        return {"enabled": settings.skip_duplicates, "possible": False, "duplicate": False}
    base_dir = area_dir(target)
    if not sha:
        return {"enabled": True, "possible": transfer_log.has_same_size(target, base_dir, size), "duplicate": False}
    path = transfer_log.find_by_sha(target, base_dir, size, sha)
    if not path:
        return {"enabled": True, "possible": True, "duplicate": False}
    rel_path = area_rel_path(path, base_dir)
    return {"enabled": True, "possible": True, "duplicate": True, "path": rel_path, "saved": path,
            "sha256": sha, "area": target, "size": size}


@router.post("/api/init-upload")
async def init_upload(payload: dict = Body(...)):
    return await run_io(initialize_upload, payload)


def initialize_upload(payload):
    try:
        name = sanitize_rel_path(payload["name"])
        size = int(payload["size"])
        raw_chunk_size = payload.get("chunk_size")
        chunk_size = int(settings.default_chunk_size if raw_chunk_size is None else raw_chunk_size)
        last_modified = payload.get("last_modified")
        target = payload.get("target", "downloads")
        try:
            last_modified = int(last_modified) if last_modified not in (None, "") else None
        except (TypeError, ValueError):
            last_modified = None  # Only a hint; never reject an upload over it.
        client_id = str(payload.get("client_id") or "")
        resume_key = str(payload.get("resume_key") or "")
        sample = str(payload.get("sample_signature") or "").lower()
        sample = sample if SHA256_HEX.match(sample) else None
        if target not in ("downloads", "outbox"):
            raise ValueError("invalid target")
        if size < 0 or size > settings.max_file_size:
            raise ValueError("invalid size")
        if not settings.min_chunk_size <= chunk_size <= settings.max_chunk_size:
            raise ValueError("invalid chunk size")
        if len(client_id) > 128 or len(resume_key) > 512:
            raise ValueError("invalid resume identity")
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid payload")

    if payload.get("adaptive_chunks"):
        minimum = (size + settings.max_chunks_per_file - 1) // settings.max_chunks_per_file
        if minimum > chunk_size:
            chunk_size = min(settings.max_chunk_size, 1 << (minimum - 1).bit_length())
    total_chunks = (size + chunk_size - 1) // chunk_size
    if total_chunks > settings.max_chunks_per_file:
        raise HTTPException(status_code=413, detail="too many chunks")
    fingerprint = file_fingerprint(name, size, last_modified, client_id, resume_key)
    # Serialize lookup + allocation, but never hold the disk budget lock while
    # checking the contents of a large upload.
    with capacity_lock:
        existing = upload_store.find_by_fingerprint(fingerprint, target=target)
        if not existing and resume_key:
            legacy = legacy_file_fingerprint(name, size, last_modified, client_id, resume_key)
            existing = upload_store.find_by_fingerprint(legacy, target=target)
        if not existing and sample:
            existing = upload_store.find_unfinished_by_sample(target, size, sample)
        if not existing:
            return create_upload(name, size, chunk_size, target, fingerprint, total_chunks, last_modified, sample)

    resumed = resume_upload(existing.upload_id, fingerprint, sample, payload)
    if resumed is not None:
        return resumed
    with capacity_lock:
        return create_upload(name, size, chunk_size, target, fingerprint, total_chunks, last_modified, sample)


def create_upload(name, size, chunk_size, target, fingerprint, total_chunks, last_modified, sample):
    if len(upload_store.active_sessions()) >= settings.max_active_uploads:
        raise HTTPException(status_code=503, detail="too many active uploads")
    target_dir = area_dir(target)
    check_upload_capacity(size, target_dir, chunk_size)

    upload_id = uuid.uuid4().hex
    meta = UploadMeta(
        upload_id=upload_id,
        name=name,
        size=size,
        chunk_size=chunk_size,
        target=target,
        fingerprint=fingerprint,
        total_chunks=total_chunks,
        received={},
        target_dir=target_dir,
        last_modified=last_modified,
        sample_signature=sample,
    )
    upload_store.init_session(meta)
    return JSONResponse({
        "resumed": False,
        "upload_id": upload_id,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "missing": list(range(total_chunks)),
    })


def resume_upload(upload_id, fingerprint, sample, payload):
    with upload_store.session_lock(upload_id):
        try:
            existing = upload_store.get_meta(upload_id)
        except HTTPException as exc:
            if exc.status_code == 404:
                return None
            raise
        if existing.sample_signature != sample:
            return None
        # A head/tail sample covers all bytes only up to 128 KiB.
        requires_proof = bool(sample and existing.size > 128 * 1024)
        if requires_proof:
            try:
                match = upload_store.resume_proof(existing, payload)
            except OSError:
                return None
            if isinstance(match, dict):
                return JSONResponse(match)
            if not match:
                return None
        completed = upload_store.completion(upload_id)
        if completed and not completed.is_intact(existing.size):
            upload_store.remove_session(upload_id)
            return None
        if settings.direct_upload_assembly and not completed and not os.path.isfile(upload_store.payload_path(upload_id)):
            upload_store.remove_session(upload_id)
            return None
        if requires_proof or existing.fingerprint != fingerprint:
            # Late chunks from the previous selection must not enter the new one.
            if requires_proof:
                existing.generation += 1
            existing.fingerprint = fingerprint
            upload_store.update_meta(existing)
        upload_store.touch(upload_id)
        return JSONResponse({
            "resumed": True,
            "upload_id": upload_id,
            "generation": existing.generation,
            "chunk_size": existing.chunk_size,
            "total_chunks": existing.total_chunks,
            "missing": upload_store.missing_chunks(upload_id),
        })


async def upload_chunk(upload_id: str, chunk_index: int, request: Request):
    async with upload_slots:
        async with upload_activity(upload_id, request.query_params.get("generation")):
            return await _upload_chunk(upload_id, chunk_index, request)


@router.put("/api/upload/{upload_id}/{chunk_index}")
async def upload_chunk_route(upload_id: str, chunk_index: int, request: Request):
    return await upload_chunk(upload_id, chunk_index, request)


async def _upload_chunk(upload_id: str, chunk_index: int, request: Request):
    meta = await run_io(upload_store.get_meta, upload_id)
    if chunk_index < 0 or chunk_index >= meta.total_chunks:
        raise HTTPException(status_code=400, detail="chunk index out of range")

    # Allow last chunk to be smaller
    expected = meta.chunk_size
    if chunk_index == meta.total_chunks - 1:
        expected = meta.size - meta.chunk_size * (meta.total_chunks - 1)

    if await run_io(upload_store.chunk_done, upload_id, chunk_index):
        await drain(request)  # A retry of a chunk that already landed.
    else:
        await receive_chunk(upload_id, chunk_index, request, meta, expected)

    body = {"ok": True, "idx": chunk_index}
    # Single-chunk files (most photos) finish in the same request: one round
    # trip instead of two after init.
    if wants_finish(request) and not await run_io(upload_store.missing_chunks, upload_id):
        body["finished"] = await finish_result(upload_id, request)
    return JSONResponse(body)


async def receive_chunk(upload_id: str, chunk_index: int, request: Request, meta, expected: int) -> None:
    hdr = request.headers.get("x-sha256")
    sha256 = hashlib.sha256() if hdr else None
    offset = meta.chunk_size * chunk_index
    direct = settings.direct_upload_assembly and upload_store.claim_chunk(upload_id, chunk_index)
    staged = settings.direct_upload_assembly and not direct
    temp_path = None
    try:
        if direct:
            sink = await run_io(upload_store.open_payload_writer, upload_id, offset)
        else:
            temp_path = upload_store.chunk_temp_path(upload_id, chunk_index)
            sink = await run_io(open, temp_path, "wb", buffering=0)
        try:
            total = await receive_into(sink, request, expected, sha256, f"chunk too large: more than {expected} bytes")
        finally:
            await run_io(sink.close)
        if sha256 and sha256.hexdigest().lower() != hdr.lower():
            raise HTTPException(status_code=400, detail="chunk checksum mismatch")
        if total != expected:
            raise HTTPException(status_code=400, detail=f"chunk size mismatch {total} != {expected}")

        if direct:
            # Bytes are already in place; a missing marker means "not received".
            await run_io(upload_store.mark_chunk, upload_id, chunk_index)
            return
        if staged:
            # Another request is writing this chunk in place: wait for it, then
            # commit only if it did not succeed.
            while not upload_store.claim_chunk(upload_id, chunk_index):
                await asyncio.sleep(0.05)
            direct = True
        await run_io(
            upload_store.commit_streamed_chunk,
            upload_id,
            chunk_index,
            temp_path,
            expected_size=expected,
            offset=offset,
            direct=settings.direct_upload_assembly,
        )
    except (asyncio.CancelledError, HTTPException):
        raise
    except Exception as exc:
        raise HTTPException(status_code=499, detail=f"upload interrupted: {exc}")
    finally:
        if temp_path:
            discard_files(temp_path)
        if direct:
            upload_store.release_chunk(upload_id, chunk_index)


@router.get("/api/upload/{upload_id}/status")
async def upload_status(upload_id: str):
    missing = await run_io(upload_store.missing_chunks, upload_id)
    return JSONResponse({"missing": missing})


@router.delete("/api/upload/{upload_id}")
async def cancel_upload(upload_id: str, generation: Optional[int] = None):
    try:
        await run_io(upload_store.cancel_generation, upload_id, generation)
    except HTTPException as exc:
        if exc.status_code == 404:
            return JSONResponse({"ok": True, "removed": False})
        raise
    return JSONResponse({"ok": True, "removed": True})


def release_stream_capacity(reservation_id):
    with capacity_lock:
        stream_reservations.pop(reservation_id, None)


def reserve_stream_capacity(reservation_id, size, target_dir):
    with capacity_lock:
        check_upload_capacity(size, target_dir, stream=True)
        stream_reservations[reservation_id] = (size, target_dir)


def publish_stream(temp_path, final_temp_path, final_path):
    try:
        os.replace(temp_path, final_path)
    except OSError:
        with open(temp_path, "rb") as src, open(final_temp_path, "wb") as out:
            shutil.copyfileobj(src, out, length=1024 * 1024)
        os.replace(final_temp_path, final_path)
        os.remove(temp_path)


async def upload_stream(request: Request):
    reservation_id = uuid.uuid4().hex
    async with upload_slots:
        try:
            return await _upload_stream(request, reservation_id)
        finally:
            await run_io(release_stream_capacity, reservation_id)


@router.post("/api/upload-stream")
async def upload_stream_route(request: Request):
    return await upload_stream(request)


EXTENSION_BY_TYPE = {
    "image/heic": ".heic", "image/heif": ".heif", "image/jpeg": ".jpg", "image/png": ".png",
    "image/gif": ".gif", "image/webp": ".webp", "video/quicktime": ".mov", "video/mp4": ".mp4",
    "application/pdf": ".pdf", "text/plain": ".txt", "application/zip": ".zip",
}


def stream_file_name(request: Request) -> str:
    """The name to save a stream upload under.

    iPhone Shortcuts can send a file as the raw request body but often without
    a usable name, or a name without an extension (a photo is just "IMG_1234").
    Missing names get a timestamp, missing extensions come from Content-Type.
    """
    name = request.query_params.get("name") or unquote(request.headers.get("x-file-name") or "")
    name = name.strip()
    if not name:
        name = time.strftime("来自 iPhone %Y-%m-%d %H-%M-%S")
    extension = os.path.splitext(name)[1]
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,5}", extension) or extension[1:].isdigit():
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        name += EXTENSION_BY_TYPE.get(content_type, "")
    return name


async def _upload_stream(request: Request, reservation_id: str):
    name = stream_file_name(request)
    target = request.query_params.get("target", "downloads")
    if target not in ("downloads", "outbox"):
        raise HTTPException(status_code=400, detail="invalid stream upload request")
    try:
        # Shortcuts cannot easily send the size; the request length is the same thing.
        expected_size = int(request.query_params.get("size") or request.headers.get("x-file-size")
                            or request.headers.get("content-length") or "")
    except ValueError:
        raise HTTPException(status_code=400, detail="valid file size is required")
    if expected_size < 0 or expected_size > settings.max_file_size:
        raise HTTPException(status_code=413, detail="file is too large")

    compute_checksum = wants_checksum(request, settings.record_upload_checksums)
    target_dir = area_dir(target)
    await run_io(reserve_stream_capacity, reservation_id, expected_size, target_dir)
    try:
        rel = sanitize_rel_path(name)
        final_path = reserve_unique_path_nested(target_dir, rel)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    stream_dir = os.path.join(settings.temp_dir, "streams")
    os.makedirs(stream_dir, exist_ok=True)
    temp_path = os.path.join(stream_dir, f"{uuid.uuid4().hex}.uploading")
    final_temp_path = f"{final_path}.streaming-{uuid.uuid4().hex}.tmp"

    sha256 = hashlib.sha256() if compute_checksum else None

    try:
        out = await run_io(open, temp_path, "wb", buffering=0)
        try:
            total = await receive_into(out, request, expected_size, sha256, "stream upload too large")
        finally:
            await run_io(out.close)
        if expected_size >= 0 and total != expected_size:
            raise HTTPException(status_code=400, detail=f"stream size mismatch {total} != {expected_size}")

        await run_io(publish_stream, temp_path, final_temp_path, final_path)
    except (asyncio.CancelledError, HTTPException):
        discard_files(temp_path, final_temp_path)
        release_reserved_path(final_path)
        raise
    except Exception as exc:
        discard_files(temp_path, final_temp_path)
        release_reserved_path(final_path)
        raise HTTPException(status_code=499, detail=f"stream upload interrupted: {exc}")

    rel_path = area_rel_path(final_path, target_dir)
    sha = sha256.hexdigest() if sha256 else None
    # Before recording: the transfer log remembers the file's modified time.
    await run_io(apply_original_time, final_path, request.query_params.get("last_modified"))
    checksum_info = await run_io(record_saved_file, target, rel_path, final_path, sha)
    open_folder_if_requested(request, final_path)
    release_reserved_path(final_path)
    events.publish("received", area=target, path=rel_path, size=total, duplicate=False, upload_id=None)
    return JSONResponse({
        "saved": final_path,
        "path": rel_path,
        "area": target,
        "sha256": sha,
        "checksum": checksum_info,
        "streamed": True,
        "size": total,
    })


@router.post("/api/finish-upload/{upload_id}")
async def finish_upload(upload_id: str, request: Request):
    async with upload_slots:
        async with upload_activity(upload_id, request.query_params.get("generation")):
            return await _finish_upload(upload_id, request)


async def _finish_upload(upload_id: str, request: Request):
    return JSONResponse(await finish_result(upload_id, request))


async def finish_result(upload_id: str, request: Request) -> dict:
    meta = await run_io(upload_store.get_meta, upload_id)
    compute_checksum = wants_checksum(request, settings.record_upload_checksums)
    find_duplicate = None
    if settings.skip_duplicates:
        def find_duplicate(upload_meta, payload):
            return transfer_log.find_duplicate(upload_meta.target, upload_meta.destination_dir(), upload_meta.size, payload)

    def finalize(saved):
        # This runs once under the session lock, before the receipt becomes visible.
        if not saved.duplicate:
            apply_original_time(saved.path, meta.last_modified)
        rel = area_rel_path(saved.path, meta.destination_dir())
        saved.checksum = record_saved_file(meta.target, rel, saved.path, saved.sha256, not saved.duplicate)
        if saved.sha256 and settings.write_sha256_sidecar:
            try:
                with open(saved.path + ".sha256", "w", encoding="utf-8") as f:
                    f.write(f"{saved.sha256}  {os.path.basename(saved.path)}\n")
            except OSError:
                pass

    result: AssemblyResult = await run_io(
        upload_store.assemble, upload_id, compute_sha256=compute_checksum,
        find_duplicate=find_duplicate, finalize=finalize,
    )
    rel_path = area_rel_path(result.path, meta.destination_dir())
    checksum_info = result.checksum
    open_folder_if_requested(request, result.path)
    # Retried finishes repeat the event; pages ignore upload ids they have seen.
    events.publish(
        "received", area=meta.target, path=rel_path, size=meta.size,
        duplicate=result.duplicate, upload_id=str(upload_id).lower(),
    )
    return {
        "saved": result.path,
        "path": rel_path,
        "area": meta.target,
        "sha256": result.sha256,
        "checksum": checksum_info,
        "duplicate": result.duplicate,
    }
