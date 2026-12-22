import hashlib
import json
import os
import shutil
import threading
import unicodedata
import uuid
import time
from functools import wraps
from typing import Dict, List, Optional
from dataclasses import dataclass, asdict
from fastapi import HTTPException

from .checksums import sha256_file
from .config import area_dir, settings
from .utils import safe_join


_path_reservation_lock = threading.Lock()
_reserved_paths: set[str] = set()
_windows_reserved_names = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def session_locked(method):
    @wraps(method)
    def guarded(self, upload_id, *args, **kwargs):
        with self.session_lock(upload_id):
            return method(self, str(upload_id).lower(), *args, **kwargs)
    return guarded


@dataclass
class UploadMeta:
    upload_id: str
    name: str
    size: int
    chunk_size: int
    target: str  # downloads | outbox
    fingerprint: str
    total_chunks: int
    received: Dict[str, int]  # chunk_index -> size (string keys for JSON)
    target_dir: Optional[str] = None
    # The phone's file time in milliseconds, used when the file has no capture time.
    last_modified: Optional[int] = None
    # SHA-256 of the first and last 64 KB, to find this upload again by content.
    sample_signature: Optional[str] = None
    generation: int = 0

    def destination_dir(self) -> str:
        return self.target_dir or area_dir(self.target)

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @staticmethod
    def from_file(path: str) -> "UploadMeta":
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return UploadMeta(**data)


@dataclass
class AssemblyResult:
    """Where a completed upload was saved, persisted as the session receipt."""

    path: str
    sha256: Optional[str] = None
    # True when the bytes matched a file CrossSync already saved, so no copy was made.
    duplicate: bool = False

    mtime_ns: Optional[int] = None
    file_id: Optional[int] = None
    checksum: Optional[dict] = None

    def is_intact(self, expected_size: int) -> bool:
        try:
            stat = os.stat(self.path)
            if stat.st_size != expected_size or not os.path.isfile(self.path):
                return False
            if self.mtime_ns is not None:
                if (stat.st_mtime_ns, stat.st_ino) != (self.mtime_ns, self.file_id):
                    return False
            elif not self.sha256:
                return False  # Legacy receipt without proof of the saved version.
            return not self.sha256 or sha256_file(self.path) == self.sha256
        except OSError:
            return False

    @staticmethod
    def from_receipt(data: dict) -> "AssemblyResult":
        if "path" in data:
            return AssemblyResult(**data)
        # Receipts written before this format stored "path|sha256:<hex>".
        path, _, sha = str(data["result"]).partition("|sha256:")
        return AssemblyResult(path=path, sha256=sha or None)


class UploadStore:
    def __init__(self, base_dir: str):
        self.base_dir = base_dir
        os.makedirs(self.base_dir, exist_ok=True)
        self._locks = [threading.RLock() for _ in range(128)]
        self._active: Dict[str, int] = {}
        self._cancelled: set[str] = set()
        self._activity_lock = threading.RLock()
        self._index_lock = threading.RLock()
        self._fingerprints: Dict[tuple, str] = {}
        self._session_keys: Dict[str, tuple] = {}
        self._samples: Dict[str, tuple] = {}  # upload_id -> (target, size, sample_signature)
        self._unfinished: set[str] = set()
        self._writing: set = set()
        for sid in self.list_sessions():
            try:
                self._index_meta(self.get_meta(sid))
            except (HTTPException, OSError, ValueError, TypeError):
                continue

    def _index_meta(self, meta: UploadMeta) -> None:
        key = (meta.fingerprint, meta.target)
        completed = self.completion(meta.upload_id)
        with self._index_lock:
            previous = self._session_keys.get(meta.upload_id)
            if previous and self._fingerprints.get(previous) == meta.upload_id:
                self._fingerprints.pop(previous, None)
            self._session_keys[meta.upload_id] = key
            self._fingerprints[key] = meta.upload_id
            if meta.sample_signature:
                self._samples[meta.upload_id] = (meta.target, meta.size, meta.sample_signature)
            if completed:
                self._unfinished.discard(meta.upload_id)
            else:
                self._unfinished.add(meta.upload_id)

    def _forget(self, upload_id: str) -> None:
        with self._index_lock:
            key = self._session_keys.pop(upload_id, None)
            if key and self._fingerprints.get(key) == upload_id:
                self._fingerprints.pop(key, None)
            self._samples.pop(upload_id, None)
            self._unfinished.discard(upload_id)

    def session_lock(self, upload_id: str):
        self.session_dir(upload_id)  # Validate before using any session state.
        return self._locks[int(upload_id, 16) % len(self._locks)]

    def check_generation(self, upload_id, generation):
        if str(self.get_meta(upload_id).generation) != str(generation or 0):
            raise HTTPException(status_code=409, detail="upload resumed by another selection")

    @session_locked
    def cancel_generation(self, upload_id, generation):
        self.check_generation(upload_id, generation)
        self.remove_session(upload_id)

    @session_locked
    def begin_activity(self, upload_id: str, generation=None) -> None:
        self.check_generation(upload_id, generation)
        with self._activity_lock:
            if upload_id in self._cancelled:
                raise HTTPException(status_code=409, detail="upload cancelled")
            self._active[upload_id] = self._active.get(upload_id, 0) + 1
        self.touch(upload_id)

    @session_locked
    def end_activity(self, upload_id: str) -> None:
        with self._activity_lock:
            remaining = self._active.get(upload_id, 1) - 1
            if remaining:
                self._active[upload_id] = remaining
            else:
                self._active.pop(upload_id, None)
                if upload_id in self._cancelled:
                    self._cancelled.discard(upload_id)
                    shutil.rmtree(self.session_dir(upload_id), ignore_errors=True)
                    self._forget(upload_id)

    def touch(self, upload_id: str) -> None:
        os.utime(self.meta_path(upload_id), None)

    def completion(self, upload_id: str) -> Optional["AssemblyResult"]:
        try:
            with open(os.path.join(self.session_dir(upload_id), "completed.json"), encoding="utf-8") as f:
                return AssemblyResult.from_receipt(json.load(f))
        except FileNotFoundError:
            return None

    def active_sessions(self) -> List[str]:
        with self._index_lock:
            return list(self._unfinished)

    def cleanup_expired(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        for sid in self.list_sessions():
            try:
                lock = self.session_lock(sid)
                if not lock.acquire(blocking=False):
                    continue
                try:
                    with self._activity_lock:
                        active = self._active.get(sid, 0)
                    activity_path = self.meta_path(sid)
                    if not os.path.exists(activity_path):
                        activity_path = self.session_dir(sid)
                    if not active and now - os.path.getmtime(activity_path) > settings.temp_ttl_seconds:
                        self.remove_session(sid)
                finally:
                    lock.release()
            except (OSError, HTTPException):
                continue

    def session_dir(self, upload_id: str) -> str:
        try:
            normalized = uuid.UUID(upload_id).hex
        except (ValueError, AttributeError, TypeError):
            raise HTTPException(status_code=400, detail="invalid upload id")
        if normalized != str(upload_id).lower():
            raise HTTPException(status_code=400, detail="invalid upload id")
        return safe_join(self.base_dir, normalized)

    def meta_path(self, upload_id: str) -> str:
        return os.path.join(self.session_dir(upload_id), "meta.json")

    def chunk_path(self, upload_id: str, idx: int) -> str:
        return os.path.join(self.session_dir(upload_id), f"{idx:08d}.part")

    def payload_path(self, upload_id: str) -> str:
        return os.path.join(self.session_dir(upload_id), "payload.bin")

    def list_sessions(self) -> List[str]:
        try:
            return [d for d in os.listdir(self.base_dir) if os.path.isdir(os.path.join(self.base_dir, d))]
        except FileNotFoundError:
            return []

    @session_locked
    def remove_session(self, upload_id: str) -> None:
        with self._activity_lock:
            if self._active.get(upload_id, 0):
                self._cancelled.add(upload_id)
                return
        shutil.rmtree(self.session_dir(upload_id), ignore_errors=True)
        self._forget(upload_id)

    def find_by_fingerprint(self, fingerprint: str, target: Optional[str] = None) -> Optional[UploadMeta]:
        with self._index_lock:
            sid = self._fingerprints.get((fingerprint, target)) if target else next(
                (sid for key, sid in self._fingerprints.items() if key[0] == fingerprint), None
            )
        if sid is None:
            return None
        try:
            return self.get_meta(sid)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            self._forget(sid)
            return None

    def find_unfinished_by_sample(self, target: str, size: int, sample: str) -> Optional[UploadMeta]:
        wanted = (target, size, sample)
        with self._index_lock:
            sid = next((sid for sid, key in self._samples.items() if key == wanted and sid in self._unfinished), None)
        if sid is None:
            return None
        try:
            return self.get_meta(sid)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            self._forget(sid)
            return None

    def resume_proof(self, meta, payload):
        """Called under the session lock. Never share a live writer with a new selection."""
        sid = meta.upload_id
        with self._activity_lock:
            if self._active.get(sid) or sid in self._cancelled:
                return False
        completed = self.completion(sid)
        missing = set(self.missing_chunks(sid))
        indices = [i for i in range(meta.total_chunks) if i not in missing]
        if not indices:
            return False  # No progress to recover. Do not share a pending writer.
        proof = payload.get("proof")
        if proof is None and payload.get("verify_resume"):
            return {"verify": indices, "chunk_size": meta.chunk_size, "candidate": sid}
        if payload.get("candidate") != sid or not isinstance(proof, dict):
            return False
        for i in indices:
            offset = meta.chunk_size * i
            length = min(meta.chunk_size, meta.size - offset)
            if completed or settings.direct_upload_assembly:
                path = completed.path if completed else self.payload_path(sid)
                with open(path, "rb") as src:
                    src.seek(offset)
                    block = src.read(length)
                if len(block) != length:
                    return False
                digest = hashlib.sha256(block).hexdigest()
            else:
                digest = sha256_file(self.chunk_path(sid, i))
            if proof.get(str(i)) != digest:
                return False
        return True

    def reserved_bytes(self) -> int:
        total = 0
        for sid in self.active_sessions():
            try:
                total += max(0, self.get_meta(sid).size)
            except Exception:
                continue
        return total

    def init_session(self, meta: UploadMeta) -> None:
        sd = self.session_dir(meta.upload_id)
        os.makedirs(sd, exist_ok=True)
        try:
            self.update_meta(meta)
            if settings.direct_upload_assembly:
                with open(self.payload_path(meta.upload_id), "wb") as f:
                    f.truncate(meta.size)
        except BaseException:
            self.remove_session(meta.upload_id)
            raise

    def update_meta(self, meta: UploadMeta) -> None:
        with self.session_lock(meta.upload_id):
            path = self.meta_path(meta.upload_id)
            temp = f"{path}.{uuid.uuid4().hex}.tmp"
            with open(temp, "w", encoding="utf-8") as f:
                f.write(meta.to_json())
            os.replace(temp, path)
            self._index_meta(meta)

    # --- Direct chunk writes -------------------------------------------------
    # A chunk is normally streamed straight into payload.bin at its offset, so
    # each byte hits the disk once. Only a request that races another upload
    # of the same chunk is staged in a temp file and committed after it.

    @session_locked
    def chunk_done(self, upload_id: str, idx: int) -> bool:
        return bool(self.completion(upload_id)) or os.path.isfile(self.chunk_path(upload_id, idx))

    def claim_chunk(self, upload_id: str, idx: int) -> bool:
        """Reserve the right to write chunk idx in place; False if another request holds it."""
        key = (str(upload_id).lower(), idx)
        with self._activity_lock:
            if key in self._writing:
                return False
            self._writing.add(key)
            return True

    def release_chunk(self, upload_id: str, idx: int) -> None:
        with self._activity_lock:
            self._writing.discard((str(upload_id).lower(), idx))

    @session_locked
    def open_payload_writer(self, upload_id: str, offset: int):
        """Open payload.bin (creating it if needed) positioned at offset; the caller closes it."""
        if not os.path.isdir(self.session_dir(upload_id)):
            raise HTTPException(status_code=404, detail="upload not found")
        payload = self.payload_path(upload_id)
        if not os.path.isfile(payload):
            with open(payload, "wb") as f:
                f.truncate(self.get_meta(upload_id).size)
        handle = open(payload, "r+b", buffering=0)
        handle.seek(offset)
        return handle

    @session_locked
    def mark_chunk(self, upload_id: str, idx: int) -> None:
        """Record that chunk idx was written in place and verified."""
        if not os.path.isdir(self.session_dir(upload_id)):
            raise HTTPException(status_code=404, detail="upload not found")
        with self._activity_lock:
            if upload_id in self._cancelled:
                raise HTTPException(status_code=409, detail="upload cancelled")
        with open(self.chunk_path(upload_id, idx), "wb") as marker:
            marker.write(b"ok")
        self.touch(upload_id)

    def chunk_temp_path(self, upload_id: str, idx: int) -> str:
        return os.path.join(self.session_dir(upload_id), f"{idx:08d}.{uuid.uuid4().hex}.uploading")

    @session_locked
    def commit_streamed_chunk(self, upload_id: str, idx: int, temp_path: str, expected_size: Optional[int] = None, offset: int = 0, direct: bool = False):
        sd = self.session_dir(upload_id)
        if not os.path.isdir(sd):
            raise HTTPException(status_code=404, detail="upload not found")
        with self._activity_lock:
            if upload_id in self._cancelled:
                raise HTTPException(status_code=409, detail="upload cancelled")
        if expected_size is not None and os.path.getsize(temp_path) != expected_size:
            try:
                os.remove(temp_path)
            except Exception:
                pass
            raise HTTPException(status_code=400, detail="chunk size mismatch")
        if self.completion(upload_id) or os.path.isfile(self.chunk_path(upload_id, idx)):
            os.remove(temp_path)
            self.touch(upload_id)
            return
        if direct:
            payload = self.payload_path(upload_id)
            if not os.path.isfile(payload):
                meta = self.get_meta(upload_id)
                with open(payload, "wb") as f:
                    f.truncate(meta.size)
            with open(temp_path, "rb") as src, open(payload, "r+b") as out:
                out.seek(offset)
                shutil.copyfileobj(src, out, length=1024 * 1024)
            with open(self.chunk_path(upload_id, idx), "wb") as marker:
                marker.write(b"ok")
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass
            self.touch(upload_id)
            return
        os.replace(temp_path, self.chunk_path(upload_id, idx))
        self.touch(upload_id)

    def get_meta(self, upload_id: str) -> UploadMeta:
        mp = self.meta_path(upload_id)
        if not os.path.isfile(mp):
            raise HTTPException(status_code=404, detail="upload not found")
        return UploadMeta.from_file(mp)

    @session_locked
    def assemble(self, upload_id: str, compute_sha256: bool = True, find_duplicate=None, finalize=None) -> "AssemblyResult":
        """Move the received payload into place and write the receipt.

        find_duplicate(meta, payload_path) may return (existing_path, sha256)
        for an identical file already received; the payload is then dropped
        and the receipt points at the existing file.
        """
        meta = self.get_meta(upload_id)
        with self._activity_lock:
            if upload_id in self._cancelled:
                raise HTTPException(status_code=409, detail="upload cancelled")
        completed = self.completion(upload_id)
        if completed:
            if not completed.is_intact(meta.size):
                raise HTTPException(status_code=410, detail="completed file is no longer available")
            self.touch(upload_id)
            return completed
        target_dir = meta.destination_dir()
        os.makedirs(target_dir, exist_ok=True)
        chunk_paths = []
        for idx in range(meta.total_chunks):
            cp = self.chunk_path(upload_id, idx)
            if not os.path.isfile(cp):
                raise HTTPException(status_code=400, detail=f"missing chunk {idx}")
            chunk_paths.append(cp)

        payload = self.payload_path(upload_id)
        if find_duplicate and settings.direct_upload_assembly and os.path.isfile(payload):
            match = find_duplicate(meta, payload)
            if match:
                existing, sha = match
                os.remove(payload)
                return self._record_completion(upload_id, AssemblyResult(existing, sha, duplicate=True), chunk_paths, finalize)

        final_path = reserve_unique_path_nested(target_dir, meta.name)
        try:
            sha = self._assemble_to_path(
                upload_id,
                meta,
                chunk_paths,
                final_path,
                compute_sha256=compute_sha256,
            )
            return self._record_completion(upload_id, AssemblyResult(path=final_path, sha256=sha), chunk_paths, finalize)
        finally:
            release_reserved_path(final_path)

    def _record_completion(self, upload_id: str, result: "AssemblyResult", chunk_paths: List[str], finalize) -> "AssemblyResult":
        if finalize:
            finalize(result)
        stat = os.stat(result.path)
        result.mtime_ns, result.file_id = stat.st_mtime_ns, stat.st_ino
        receipt = os.path.join(self.session_dir(upload_id), "completed.json")
        # The atomic rename keeps the receipt consistent. It is not fsynced:
        # losing it in a power cut only means the file is uploaded again.
        with open(receipt + ".tmp", "w", encoding="utf-8") as f:
            json.dump(asdict(result), f)
        os.replace(receipt + ".tmp", receipt)
        with self._index_lock:
            self._unfinished.discard(upload_id)
        self.touch(upload_id)
        for cp in chunk_paths:
            try:
                os.remove(cp)
            except FileNotFoundError:
                pass
        return result

    def _assemble_to_path(
        self,
        upload_id: str,
        meta: UploadMeta,
        chunk_paths: List[str],
        final_path: str,
        *,
        compute_sha256: bool,
    ) -> Optional[str]:
        """Move or copy the payload to final_path and return its SHA-256 if requested."""
        sha = None
        payload_path = self.payload_path(upload_id)
        if settings.direct_upload_assembly and not os.path.isfile(payload_path):
            raise HTTPException(status_code=409, detail="upload payload is unavailable")
        if settings.direct_upload_assembly and os.path.isfile(payload_path):
            if os.path.getsize(payload_path) != meta.size:
                raise HTTPException(status_code=400, detail="assembled payload size mismatch")
            if compute_sha256:
                sha256 = hashlib.sha256()
                with open(payload_path, "rb") as f:
                    while True:
                        buf = f.read(1024 * 1024)
                        if not buf:
                            break
                        sha256.update(buf)
                sha = sha256.hexdigest()
            temp_path = f"{final_path}.assembling-{upload_id}.tmp"
            try:
                try:
                    os.replace(payload_path, final_path)
                except OSError:
                    with open(payload_path, "rb") as src, open(temp_path, "wb") as out:
                        shutil.copyfileobj(src, out, length=1024 * 1024)
                    os.replace(temp_path, final_path)
                    try:
                        os.remove(payload_path)
                    except FileNotFoundError:
                        pass
            except Exception:
                try:
                    os.remove(temp_path)
                except FileNotFoundError:
                    pass
                except Exception:
                    pass
                raise
            return sha

        sha256 = hashlib.sha256() if compute_sha256 else None
        temp_path = f"{final_path}.assembling-{upload_id}.tmp"
        try:
            # Assemble into a temp file first so an interrupted or invalid upload
            # never exposes a partial final file in the transfer list.
            with open(temp_path, "wb") as out:
                for cp in chunk_paths:
                    with open(cp, "rb") as cf:
                        while True:
                            buf = cf.read(1024 * 1024)
                            if not buf:
                                break
                            if sha256:
                                sha256.update(buf)
                            out.write(buf)
            if os.path.getsize(temp_path) != meta.size:
                raise HTTPException(status_code=400, detail="assembled payload size mismatch")
            os.replace(temp_path, final_path)
            if sha256:
                sha = sha256.hexdigest()
        except Exception:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass
            except Exception:
                pass
            raise

        return sha

    @session_locked
    def missing_chunks(self, upload_id: str) -> List[int]:
        meta = self.get_meta(upload_id)
        if self.completion(upload_id):
            return []
        missing = []
        for idx in range(meta.total_chunks):
            if not os.path.isfile(self.chunk_path(upload_id, idx)):
                missing.append(idx)
        return missing


def reserve_unique_path_nested(base_dir: str, rel_path: str) -> str:
    rel = sanitize_rel_path(rel_path)
    base_real = os.path.realpath(os.path.abspath(base_dir))
    full = safe_join(base_real, rel)
    parent = os.path.dirname(full)
    os.makedirs(parent, exist_ok=True)
    name = os.path.basename(full)
    stem, ext = os.path.splitext(name)

    with _path_reservation_lock:
        index = 0
        while True:
            candidate_name = name if index == 0 else f"{stem} ({index}){ext}"
            candidate = safe_join(base_real, os.path.relpath(os.path.join(parent, candidate_name), base_real))
            key = os.path.normcase(os.path.abspath(candidate))
            if not os.path.exists(candidate) and key not in _reserved_paths:
                _reserved_paths.add(key)
                return candidate
            index += 1


def release_reserved_path(path: str) -> None:
    key = os.path.normcase(os.path.abspath(path))
    with _path_reservation_lock:
        _reserved_paths.discard(key)


def sanitize_rel_path(rel_path: str) -> str:
    if not isinstance(rel_path, str):
        raise ValueError("invalid file name")
    rel = unicodedata.normalize("NFKC", rel_path).replace("\\", "/")
    if len(rel) > 1024 or rel.startswith("/"):
        raise ValueError("invalid file name")

    parts = []
    for p in rel.split('/'):
        if p in ('', '.'):
            continue
        if p == '..':
            raise ValueError("parent paths are not allowed")
        if len(p) > 255 or p.endswith((" ", ".")):
            raise ValueError("invalid file name")
        if ':' in p or any(ord(ch) < 32 for ch in p):
            raise ValueError("invalid file name")
        if p.split('.', 1)[0].upper() in _windows_reserved_names:
            raise ValueError("reserved Windows file name")
        if p.lower() == ".crosssync":
            raise ValueError("reserved CrossSync path")
        parts.append(p)
    normalized = '/'.join(parts)
    if not normalized or normalized.lower().endswith(".sha256"):
        raise ValueError("invalid file name")
    return normalized
