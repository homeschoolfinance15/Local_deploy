"""GGUF upload (SPEC §8.4): the browser sends the file to boxd, which writes it to
``data/uploads/`` while hashing it, then hands it to the engine (``create_from_file``) in an
install job. The file is deleted when the job ends, and leftovers at startup.

One upload at a time: the file sits on disk twice (here and in the engine's store) until the
job ends, so the disk must hold twice its size plus a reserve.
"""

import asyncio
import hashlib
import logging
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

log = logging.getLogger("boxd.models")

UPLOAD_DIR = "uploads"
GGUF_MAGIC = b"GGUF"
DISK_RESERVE_BYTES = 2 * 1024**3  # left free after both copies
WRITE_CHUNK = 4 * 1024**2


class UploadError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def upload_dir(data_dir: Path) -> Path:
    return data_dir / UPLOAD_DIR


def clear_leftovers(data_dir: Path) -> None:
    """Files from uploads a crash or restart interrupted."""
    folder = upload_dir(data_dir)
    if not folder.is_dir():
        return
    for p in folder.iterdir():
        if p.is_file():
            log.info("removing interrupted upload %s", p.name)
            p.unlink(missing_ok=True)


def disk_needed(size: int) -> int:
    return 2 * size + DISK_RESERVE_BYTES


async def receive(stream: AsyncIterator[bytes], data_dir: Path, length: int) -> tuple[Path, str]:
    """Write exactly ``length`` bytes of a GGUF file to the uploads folder. Returns the path
    and ``sha256:<hex>``. Raises UploadError (the partial file is removed), or whatever
    the stream raises (client gone)."""
    folder = upload_dir(data_dir)
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex}.gguf"
    sha = hashlib.sha256()
    received = 0
    buf = bytearray()
    f = await asyncio.to_thread(path.open, "xb")

    def flush(data: bytes) -> None:
        sha.update(data)
        f.write(data)

    try:
        async for chunk in stream:
            if received == 0 and len(buf) < len(GGUF_MAGIC):
                head = bytes(buf) + chunk
                if len(head) >= len(GGUF_MAGIC) and not head.startswith(GGUF_MAGIC):
                    raise UploadError(400, "That isn't a GGUF model file.")
            buf += chunk
            if received + len(buf) > length:
                raise UploadError(400, "The upload is larger than announced.")
            if len(buf) >= WRITE_CHUNK:
                data, buf = bytes(buf), bytearray()
                await asyncio.to_thread(flush, data)
                received += len(data)
        if buf:
            data = bytes(buf)
            await asyncio.to_thread(flush, data)
            received += len(data)
        if received != length:
            raise UploadError(400, "The upload stopped before the whole file arrived.")
        if length < len(GGUF_MAGIC):
            raise UploadError(400, "That isn't a GGUF model file.")
    except BaseException:
        await asyncio.to_thread(f.close)
        path.unlink(missing_ok=True)
        raise
    await asyncio.to_thread(f.close)
    return path, f"sha256:{sha.hexdigest()}"
