"""Bound multipart parsing to memory after the caller authenticates."""

from collections.abc import AsyncIterator

from fastapi import HTTPException, Request
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

MAX_CAPTURE_BYTES = 20 * 1024 * 1024
_MAX_FORM_BYTES = MAX_CAPTURE_BYTES + 64 * 1024


async def bounded_body(request: Request, limit: int) -> AsyncIterator[bytes]:
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail="upload too large")
        yield chunk


class _MemoryForm(MultiPartParser):
    spool_max_size = _MAX_FORM_BYTES
    # Starlette releases with the older attribute consult this name instead.
    max_file_size = _MAX_FORM_BYTES
    complete = False

    def on_end(self) -> None:
        self.complete = True

    async def parse(self):
        try:
            form = await super().parse()
            if not self.complete:
                raise MultiPartException("incomplete form")
            return form
        except BaseException:
            for file in self._files_to_close_on_error:
                file.close()
            raise


async def read_upload(request: Request) -> tuple[bytes, str, str, str]:
    content_type = request.headers.get("content-type", "").partition(";")[0]
    if content_type.strip().lower() != "multipart/form-data":
        raise HTTPException(status_code=400, detail="multipart upload required")
    parser = _MemoryForm(
        request.headers,
        bounded_body(request, _MAX_FORM_BYTES),
        max_files=1,
        max_fields=1,
        max_part_size=16 * 1024,
    )
    try:
        form = await parser.parse()
        try:
            file = form.get("file")
            note = form.get("note", "")
            if not isinstance(file, UploadFile) or not isinstance(note, str):
                raise HTTPException(status_code=400, detail="invalid upload")
            data = await file.read(MAX_CAPTURE_BYTES + 1)
            if len(data) > MAX_CAPTURE_BYTES:
                raise HTTPException(status_code=413, detail="upload too large")
            if not data:
                raise HTTPException(status_code=400, detail="empty upload")
            return data, file.filename or "file", file.content_type or "", note
        finally:
            await form.close()
    except (MultiPartException, MultipartParseError, ClientDisconnect):
        raise HTTPException(status_code=400, detail="invalid upload") from None
