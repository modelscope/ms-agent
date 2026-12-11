"""Project-scoped workspace files.

Real CRUD against the on-disk SDK workspace: listing, read/write, move, delete,
binary-safe upload, raw byte serving, and a streamed zip of the tree (or of one
folder in it).
"""

import os
from functools import partial
from secrets import token_hex
from typing import BinaryIO
from urllib.parse import quote

import anyio
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.datastructures import MutableHeaders
from starlette.types import Receive, Scope, Send

from app.core.envelope import EnvelopeRoute
from app.core.filetypes import raw_headers
from app.schemas.workspace import (
    WorkspaceFile,
    WorkspaceFileCreate,
    WorkspaceFileMove,
    WorkspaceFileUpdate,
)

router = APIRouter(
    prefix="/api/projects/{project_id}/workspace",
    tags=["workspace"],
    route_class=EnvelopeRoute,
)


@router.get("/files")
def list_files(project_id: str) -> list[WorkspaceFile]:
    from app.backends.ms_agent import workspace

    return workspace.list_files(project_id)


@router.post("/files", status_code=201)
def create_file(project_id: str, body: WorkspaceFileCreate) -> WorkspaceFile:
    from app.backends.ms_agent import workspace

    return workspace.create_file(project_id, body)


@router.post("/files/move")
def move_file(project_id: str, body: WorkspaceFileMove) -> WorkspaceFile:
    """Rename/move a file or folder. Folder moves rewrite every child path."""
    from app.backends.ms_agent import workspace

    return workspace.move_file(project_id, body.src, body.dst)


class _RawFileResponse(FileResponse):
    """Keep the secured inode while reusing FileResponse's range parsing."""

    def __init__(self, source: BinaryIO, ctype: str) -> None:
        self.source = source
        self._file = anyio.wrap_file(source)
        super().__init__("", media_type=ctype, stat_result=os.fstat(source.fileno()),
                         headers=raw_headers(ctype))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.source.close()

    async def _send_bytes(self, send: Send, start: int, end: int, *, multipart: bool = False) -> None:
        if start == end:
            await send({"type": "http.response.body", "body": b"", "more_body": multipart})
            return
        await self._file.seek(start)
        while start < end:
            chunk = await self._file.read(min(self.chunk_size, end - start))
            start += len(chunk)
            more = bool(chunk) and start < end
            await send({"type": "http.response.body", "body": chunk,
                        "more_body": multipart or more})
            if not chunk:
                return

    async def _handle_simple(self, send: Send, send_header_only: bool, send_pathsend: bool) -> None:
        await send({"type": "http.response.start", "status": self.status_code,
                    "headers": self.raw_headers})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        else:
            await self._send_bytes(send, 0, self.stat_result.st_size)

    async def _handle_single_range(self, send: Send, start: int, end: int,
                                   file_size: int, send_header_only: bool) -> None:
        headers = MutableHeaders(raw=list(self.raw_headers))
        headers["content-range"] = f"bytes {start}-{end - 1}/{file_size}"
        headers["content-length"] = str(end - start)
        await send({"type": "http.response.start", "status": 206, "headers": headers.raw})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        else:
            await self._send_bytes(send, start, end)

    async def _handle_multiple_ranges(self, send: Send, ranges: list[tuple[int, int]],
                                      file_size: int, send_header_only: bool) -> None:
        boundary = token_hex(13)
        length, header = self.generate_multipart(ranges, boundary, file_size, self.headers["content-type"])
        headers = MutableHeaders(raw=list(self.raw_headers))
        headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
        headers["content-length"] = str(length)
        await send({"type": "http.response.start", "status": 206, "headers": headers.raw})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        for start, end in ranges:
            await send({"type": "http.response.body", "body": header(start, end), "more_body": True})
            await self._send_bytes(send, start, end, multipart=True)
            await send({"type": "http.response.body", "body": b"\r\n", "more_body": True})
        await send({"type": "http.response.body", "body": f"--{boundary}--".encode("latin-1"),
                    "more_body": False})


@router.get("/raw/{file_path:path}")
def raw_file(project_id: str, file_path: str) -> Response:
    """Serve raw file bytes (for media preview / download). Not enveloped: the
    EnvelopeRoute only wraps JSON responses, so binary passes through as-is.

    Stream a securely opened descriptor in chunks. FileResponse would reopen a
    validated path later, permitting a symbolic-link swap across the boundary.

    The path is the URL TAIL (not `/files/<path>/raw`) so that a previewed HTML
    document resolves its own `./style.css` back into this route.
    """
    from app.backends.ms_agent import workspace

    source, ctype = workspace.raw_file(project_id, file_path)
    return _RawFileResponse(source, ctype)


# Before the `/files/{file_path:path}` catch-all in URL space but deliberately
# NOT under /files: a path segment there would be swallowed by that route.
@router.get("/archive")
def archive(project_id: str, path: str = "") -> StreamingResponse:
    """Stream a zip of the workspace, or of the folder at ``path``.

    The browser used to fetch every file and zip them itself -- one request per
    file, with the whole workspace and the finished archive both in tab memory.
    Compressing here is a CPU cost the client used to pay, so the level is tuned
    down accordingly (see workspace._ARCHIVE_LEVEL).

    No Content-Length: the archive is compressed as it is sent, so its size
    isn't known when the headers go out. Clients get an indeterminate progress
    indication in exchange for neither end buffering the whole thing.
    """
    from app.backends.ms_agent import workspace

    filename, chunks = workspace.archive(project_id, path)
    # RFC 6266/5987: the bare `filename` stays ASCII for old clients, with the
    # real (possibly non-ASCII) project name in `filename*`. The frontend names
    # the saved file itself; this is for anyone calling the endpoint directly.
    disposition = (f"attachment; filename=\"archive.zip\"; "
                   f"filename*=UTF-8''{quote(filename)}")
    return StreamingResponse(
        chunks,
        media_type="application/zip",
        headers={"Content-Disposition": disposition},
    )


@router.post("/files/upload", status_code=201)
async def upload_file(
    project_id: str,
    file: UploadFile = File(...),
    path: str | None = Form(None),
    dedup: bool = Form(False),
) -> WorkspaceFile:
    """Binary-safe upload via multipart/form-data. Raw bytes are written to disk
    unchanged. A same-path file is overwritten by default; with ``dedup`` (chat
    attachments into ``user_files/``) a same-named-but-different file is
    auto-suffixed and the returned ``path`` is the real, deduped location."""
    rel = (path or file.filename or "").strip()
    if not rel:
        raise HTTPException(422, "A file path is required.")
    data = await file.read()
    from app.backends.ms_agent import workspace
    from ms_agent.skill.management.io import complete_io

    # Keep lock waits off the event loop, and join the write even on cancellation.
    return await complete_io(partial(workspace.save_upload, project_id, rel, data, dedup=dedup))


@router.get("/files/{file_path:path}")
def get_file(project_id: str, file_path: str) -> WorkspaceFile:
    from app.backends.ms_agent import workspace

    return workspace.get_file(project_id, file_path)


@router.put("/files/{file_path:path}")
def update_file(project_id: str, file_path: str,
                body: WorkspaceFileUpdate) -> WorkspaceFile:
    from app.backends.ms_agent import workspace

    return workspace.update_file(project_id, file_path, body)


@router.delete("/files/{file_path:path}", status_code=204)
def delete_file(project_id: str, file_path: str) -> None:
    from app.backends.ms_agent import workspace

    return workspace.delete_file(project_id, file_path)
