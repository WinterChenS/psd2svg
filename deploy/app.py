"""Minimal web UI / HTTP API for psd2svg.

Upload a PSD (or a URL to one), convert it to SVG with psd2svg, preview it in the
browser, and download SVG or PNG. Results live under ``/data/jobs/<uuid>/`` and
are cleaned up after a configurable TTL.

CPU-bound work runs in a one-process worker pool (see ``worker.py``) because
psd2svg's timeout handling relies on SIGALRM, which is only available in the
main thread of the main interpreter.

Large uploads are streamed straight to disk instead of going through a form
parser: the request body is read from ``request.stream()`` and parsed with
python-multipart's callbacks, so there is no per-part size limit from Starlette
(1 MB by default) and no extra copy in memory or in a spooled temp file.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from concurrent.futures import ProcessPoolExecutor
from contextlib import asynccontextmanager
from multiprocessing import get_context
from pathlib import Path
from urllib.parse import unquote_plus, urlparse
from urllib.request import Request as URLRequest
from urllib.request import urlopen

import fonts
import python_multipart as multipart
import worker
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
)
from python_multipart.multipart import parse_options_header
from starlette.datastructures import UploadFile as StarletteUploadFile

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("psd2svg.web")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

DATA_DIR = Path(os.environ.get("PSD2SVG_DATA_DIR", "/data"))
JOBS_DIR = DATA_DIR / "jobs"

# 0 (the default) means "no limit"; the psd2svg / psd-tools budgets and the
# container memory limit still apply.
MAX_UPLOAD_BYTES = int(
    float(os.environ.get("PSD2SVG_MAX_UPLOAD_MB", "0")) * 1024 * 1024
)
MAX_URL_BYTES = int(float(os.environ.get("PSD2SVG_MAX_URL_MB", "0")) * 1024 * 1024)
JOB_TTL_SECONDS = int(float(os.environ.get("PSD2SVG_JOB_TTL_HOURS", "24")) * 3600)
MAX_JOBS = int(os.environ.get("PSD2SVG_MAX_JOBS", "200"))
MAX_DPI = int(os.environ.get("PSD2SVG_MAX_DPI", "600"))
WORKERS = max(1, int(os.environ.get("PSD2SVG_WORKERS", "1")))

TEXT_WRAPPING_MODES = {"none", "foreignobject"}
IMAGE_FORMATS = {"webp", "png", "jpeg"}
FONT_FORMATS = {"woff2", "woff", "ttf", "otf"}
PSD_SUFFIXES = {".psd", ".psb"}

TEXT_EDIT_MAX_LAYERS = 300
TEXT_EDIT_MAX_LENGTH = 5000

# Font uploads arrive as a multipart body; cap the whole request generously
# enough for a CJK collection while still refusing runaway bodies.
MAX_FONT_UPLOAD_BYTES = int(
    float(os.environ.get("PSD2SVG_MAX_FONT_MB", "64")) * 1024 * 1024
)

_SWEEP_LOCK = threading.Lock()
_last_sweep = 0.0
_executor: ProcessPoolExecutor | None = None


# --------------------------------------------------------------------------- #
# Job helpers
# --------------------------------------------------------------------------- #
def _safe_stem(name: str) -> str:
    stem = Path(name or "output").stem or "output"
    # Keep unicode (Starlette encodes it as RFC 5987 filename*), drop path and
    # control characters that could confuse Content-Disposition.
    stem = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]+', "_", stem).strip(" .")
    return stem[:80] or "output"


def _job_dir(job_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise HTTPException(status_code=400, detail="Invalid job id")
    path = JOBS_DIR / job_id
    if not path.is_dir():
        raise HTTPException(status_code=404, detail="Job not found")
    return path


def _read_meta(job_dir: Path) -> dict:
    meta_path = job_dir / "meta.json"
    if not meta_path.is_file():
        raise HTTPException(status_code=404, detail="Job metadata not found")
    return json.loads(meta_path.read_text(encoding="utf-8"))


def _write_meta(job_dir: Path, meta: dict) -> None:
    (job_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _executor_or_503() -> ProcessPoolExecutor:
    if _executor is None:
        raise HTTPException(status_code=503, detail="Converter is not ready yet")
    return _executor


def _trim(message: object, limit: int = 600) -> str:
    """Keep error details readable; pydantic-style messages can be enormous."""
    text = str(message)
    return text if len(text) <= limit else text[:limit] + " …"


def _human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num) < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def _sweep_jobs(force: bool = False) -> None:
    """Delete expired jobs and enforce MAX_JOBS. Cheap; called opportunistically."""
    global _last_sweep
    now = time.time()
    with _SWEEP_LOCK:
        if not force and now - _last_sweep < 300:
            return
        _last_sweep = now

    if not JOBS_DIR.is_dir():
        return

    for path in [p for p in JOBS_DIR.iterdir() if p.is_dir()]:
        try:
            if now - path.stat().st_mtime > JOB_TTL_SECONDS:
                shutil.rmtree(path, ignore_errors=True)
        except FileNotFoundError:
            pass

    entries = [p for p in JOBS_DIR.iterdir() if p.is_dir()]
    if len(entries) > MAX_JOBS:
        entries.sort(key=lambda p: p.stat().st_mtime)
        for path in entries[: len(entries) - MAX_JOBS]:
            shutil.rmtree(path, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Uploads
# --------------------------------------------------------------------------- #
class _StreamingMultipart:
    """Collect small text fields and write file parts straight to disk.

    Starlette's form parser caps every part at 1 MB and spools files to a
    temporary file first; this writes the PSD directly to its destination and
    only refuses a file once it exceeds the (optional) upload limit.
    """

    def __init__(self, max_file_bytes: int = 0, file_dest: Path | None = None):
        self.max_file_bytes = max_file_bytes
        self.file_dest = file_dest
        self.fields: dict[str, str] = {}
        self.filename: str | None = None
        self.file_size = 0
        self.file_written = False

        self._headers: dict[bytes, bytes] = {}
        self._header_name = bytearray()
        self._header_value = bytearray()
        self._field_name: str | None = None
        self._field_value = bytearray()
        self._file = None
        self._charset = "utf-8"

    # -- callbacks -------------------------------------------------------- #
    def on_part_begin(self) -> None:
        self._headers = {}
        self._header_name = bytearray()
        self._header_value = bytearray()
        self._field_name = None
        self._field_value = bytearray()
        self._file = None

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_name += data[start:end]

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._header_value += data[start:end]

    def on_header_end(self) -> None:
        self._headers[bytes(self._header_name).lower()] = bytes(self._header_value)
        self._header_name = bytearray()
        self._header_value = bytearray()

    def on_headers_finished(self) -> None:
        _, options = parse_options_header(self._headers.get(b"content-disposition"))
        name = options.get(b"name")
        if name is None:
            return
        self._field_name = name.decode("latin-1")

        if b"filename" in options:
            self.filename = options[b"filename"].decode(self._charset)
            if self.file_dest is None:
                return
            self._file = open(self.file_dest, "wb")  # noqa: SIM115

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        chunk = data[start:end]
        if self._file is not None:
            self.file_size += len(chunk)
            if self.max_file_bytes and self.file_size > self.max_file_bytes:
                raise ValueError(
                    f"上传文件超过上限 {_human_size(self.max_file_bytes)}，"
                    "请调整 PSD2SVG_MAX_UPLOAD_MB"
                )
            self._file.write(chunk)
        elif self._field_name is not None and self.filename is None:
            if len(self._field_value) < 64 * 1024:
                self._field_value += chunk

    def on_part_end(self) -> None:
        if self._field_name is not None and self.filename is None:
            self.fields[self._field_name] = unquote_plus(
                self._field_value.decode("latin-1")
            )
        if self._file is not None:
            self._file.close()
            self._file = None
            self.file_written = True

    def callbacks(self) -> dict:
        return {
            "on_part_begin": self.on_part_begin,
            "on_part_data": self.on_part_data,
            "on_part_end": self.on_part_end,
            "on_header_field": self.on_header_field,
            "on_header_value": self.on_header_value,
            "on_header_end": self.on_header_end,
            "on_headers_finished": self.on_headers_finished,
        }

    def abort(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


async def _receive_multipart(
    request: Request, dest: Path, max_bytes: int = 0
) -> _StreamingMultipart:
    """Parse a multipart body, streaming the single file part to ``dest``."""
    content_type = request.headers.get("content-type", "")
    _, params = parse_options_header(content_type.encode("latin-1"))
    boundary = params.get(b"boundary")
    if boundary is None:
        raise HTTPException(status_code=400, detail="Missing multipart boundary")
    charset = params.get(b"charset")
    collector = _StreamingMultipart(max_file_bytes=max_bytes, file_dest=dest)
    if charset:
        try:
            collector._charset = codecs.lookup(charset.decode("latin-1")).name
        except LookupError:
            collector._charset = "latin-1"

    parser = multipart.MultipartParser(boundary, collector.callbacks())
    try:
        async for chunk in request.stream():
            parser.write(chunk)
        parser.finalize()
    except ValueError as exc:
        collector.abort()
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except Exception as exc:
        collector.abort()
        raise HTTPException(
            status_code=400, detail=f"Invalid multipart data: {exc}"
        ) from exc

    if not collector.file_written or not dest.is_file() or dest.stat().st_size == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    return collector


async def _save_upload(upload: UploadFile, dest: Path) -> int:
    total = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = await upload.read(4 * 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if MAX_UPLOAD_BYTES and total > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"Upload exceeds limit of {_human_size(MAX_UPLOAD_BYTES)}"
                        ),
                    )
                out.write(chunk)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    if total == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    return total


def _download_from_url(url: str, dest: Path) -> int:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(
            status_code=400, detail="Only http/https URLs are supported"
        )

    total = 0
    try:
        req = URLRequest(url, headers={"User-Agent": "psd2svg-web/0.15.0"})
        with urlopen(req, timeout=60) as resp, dest.open("wb") as out:  # noqa: S310
            length = resp.headers.get("Content-Length")
            if length and MAX_URL_BYTES and int(length) > MAX_URL_BYTES:
                raise HTTPException(status_code=413, detail="Remote file is too large")
            while True:
                chunk = resp.read(4 * 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if MAX_URL_BYTES and total > MAX_URL_BYTES:
                    raise HTTPException(
                        status_code=413, detail="Remote file is too large"
                    )
                out.write(chunk)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    except Exception as exc:  # network errors etc.
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Download failed: {exc}") from exc
    if total == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Remote file is empty")
    return total


def _looks_like_form(request: Request) -> bool:
    """Distinguish a real form body from a PSD sent with curl's default type.

    ``curl --data-binary @file.psd`` labels the body
    ``application/x-www-form-urlencoded``; a genuine form with a source_url or
    options is only a few hundred bytes, so anything larger is the file itself.
    """
    length = request.headers.get("content-length")
    try:
        return length is None or int(length) <= 64 * 1024
    except ValueError:
        return True


def _validate_psd(path: Path) -> None:
    """Reject obvious non-PSD uploads with a clear 400 instead of a 500."""
    with path.open("rb") as fh:
        if fh.read(4) != b"8BPS":
            raise HTTPException(
                status_code=400,
                detail="Not a valid PSD/PSB file (missing 8BPS signature)",
            )


# --------------------------------------------------------------------------- #
# Application
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(_: FastAPI):
    global _executor
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    _sweep_jobs(force=True)
    # "spawn" avoids inheriting locks/threads from the server process.
    _executor = ProcessPoolExecutor(
        max_workers=WORKERS, mp_context=get_context("spawn")
    )
    logger.info(
        "psd2svg web ready (data dir: %s, upload limit: %s, workers: %d)",
        DATA_DIR,
        _human_size(MAX_UPLOAD_BYTES) if MAX_UPLOAD_BYTES else "unlimited",
        WORKERS,
    )
    try:
        yield
    finally:
        _executor.shutdown(wait=False, cancel_futures=True)


app = FastAPI(
    title="psd2svg web",
    version="0.15.0",
    description="Upload a PSD and convert it to SVG with psd2svg.",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok", "workers": WORKERS}


@app.get("/api/config")
def config() -> dict:
    return {
        "max_upload_mb": MAX_UPLOAD_BYTES / (1024 * 1024) or None,
        "job_ttl_hours": JOB_TTL_SECONDS / 3600,
        "max_dpi": MAX_DPI,
        "workers": WORKERS,
        "version": app.version,
        "max_font_mb": MAX_FONT_UPLOAD_BYTES / (1024 * 1024) or None,
        "font_dir": str(fonts.FONT_DIR),
    }


# --------------------------------------------------------------------------- #
# Fonts
# --------------------------------------------------------------------------- #
@app.get("/api/fonts")
def list_fonts() -> dict:
    """Every font imported through the UI, grouped by upload folder."""
    return {
        **fonts.stats(),
        "system_fonts": fonts.system_font_count(),
        "fonts": fonts.list_fonts(),
        "folders": fonts.folders(),
    }


@app.post("/api/fonts")
async def upload_font(request: Request) -> JSONResponse:
    """Install uploaded fonts into the fontconfig system directory.

    Two body shapes are accepted:

    * multipart/form-data with ``file`` parts. A folder upload sends each file's
      relative path in the ``path`` field (in the same order as ``file``), so
      the server recreates the directory tree; without it the browser only sends
      the bare filename and everything lands flat.
    * a raw body with ``?name=sub/dir/font.ttf``.

    Fontconfig scans its directory recursively, so sub-folders are supported and
    every installed file takes effect.
    """
    if not fonts.font_dir_writable():
        raise HTTPException(
            status_code=500,
            detail=f"字体目录不可写：{fonts.FONT_DIR}（请检查卷挂载权限）",
        )

    content_type = request.headers.get("content-type", "")
    uploads: list[tuple[str, bytes]] = []

    if content_type.startswith("multipart/form-data"):
        try:
            form = await request.form()
        except Exception as exc:  # noqa: BLE001 - malformed body
            raise HTTPException(
                status_code=400, detail=f"无效的上传数据：{exc}"
            ) from exc

        # Relative paths may arrive in parallel with the files, one per file, in
        # submission order (see the folder upload in index.html).
        paths: list[str] = []
        files: list[tuple[str, bytes]] = []
        for key, value in form.multi_items():
            # ``request.form()`` hands back Starlette's UploadFile, which is not
            # the FastAPI subclass.
            if isinstance(value, (UploadFile, StarletteUploadFile)):
                data = await value.read(MAX_FONT_UPLOAD_BYTES + 1)
                files.append((value.filename or "font", data))
            elif key == "path" and isinstance(value, str):
                paths.append(value)

        # Pair by position only when the counts line up; otherwise renaming the
        # pairing would put a file in the wrong folder.
        paired = len(paths) == len(files)
        for index, (name, data) in enumerate(files):
            relative = paths[index] if paired and paths[index] else name
            uploads.append((relative, data))
    else:
        name = request.query_params.get("name") or request.headers.get("x-filename")
        if not name:
            raise HTTPException(
                status_code=400, detail="请提供 multipart 文件，或带上 ?name=字体名.ttf"
            )
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_FONT_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"字体文件超过上限 {MAX_FONT_UPLOAD_BYTES // (1024 * 1024)} MB"
                    ),
                )
        uploads.append((name, bytes(body)))

    if not uploads:
        raise HTTPException(status_code=400, detail="没有收到字体文件")
    if len(uploads) > fonts.MAX_BATCH_FILES:
        raise HTTPException(
            status_code=413,
            detail=f"一次最多 {fonts.MAX_BATCH_FILES} 个字体文件",
        )

    oversized = [
        {"name": name, "error": f"超过上限 {MAX_FONT_UPLOAD_BYTES // (1024 * 1024)} MB"}
        for name, data in uploads
        if len(data) > MAX_FONT_UPLOAD_BYTES
    ]
    accepted = [(n, d) for n, d in uploads if len(d) <= MAX_FONT_UPLOAD_BYTES]

    installed: list[dict] = []
    errors: list[dict] = list(oversized)
    if accepted:
        # Parsing + fc-cache are blocking; keep the event loop free. The batch
        # installs every file and refreshes the font cache only once.
        loop = asyncio.get_running_loop()
        installed, batch_errors = await loop.run_in_executor(
            None, fonts.install_batch, accepted
        )
        errors.extend(
            {"name": e["name"], "error": _trim(e["error"])} for e in batch_errors
        )

    if not installed and errors:
        raise HTTPException(status_code=400, detail=errors[0]["error"])

    logger.info("Installed %d font(s), %d failed", len(installed), len(errors))
    return JSONResponse(
        {
            "installed": installed,
            "errors": errors,
            "fonts": fonts.list_fonts(),
            "folders": fonts.folders(),
            "system_fonts": fonts.system_font_count(),
            **fonts.stats(),
        }
    )


@app.delete("/api/fonts/folder")
async def delete_font_folder(path: str = "") -> dict:
    """Delete every font imported into one folder."""
    folder = path or "."
    loop = asyncio.get_running_loop()
    deleted = await loop.run_in_executor(None, fonts.delete_folder, folder)
    if not deleted:
        raise HTTPException(status_code=404, detail="该目录下没有导入的字体")
    return {
        "deleted": deleted,
        "folder": folder,
        "fonts": fonts.list_fonts(),
        "folders": fonts.folders(),
        "system_fonts": fonts.system_font_count(),
        **fonts.stats(),
    }


@app.delete("/api/fonts/{font_id}")
async def delete_font(font_id: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{16}", font_id):
        raise HTTPException(status_code=400, detail="Invalid font id")
    loop = asyncio.get_running_loop()
    removed = await loop.run_in_executor(None, fonts.delete_font, font_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Font not found")
    return {
        "deleted": font_id,
        "fonts": fonts.list_fonts(),
        "folders": fonts.folders(),
        "system_fonts": fonts.system_font_count(),
        **fonts.stats(),
    }


@app.post("/api/convert")
async def convert(request: Request) -> JSONResponse:
    content_type = request.headers.get("content-type", "")

    _sweep_jobs()
    executor = _executor_or_503()

    job_id = uuid.uuid4().hex
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=False)
    completed = False

    try:
        input_path = job_dir / "input.psd"
        name = "input.psd"
        # Query string carries conversion options for raw-body and URL uploads;
        # multipart/form fields (if any) take precedence over it.
        fields: dict[str, str] = {k: v for k, v in request.query_params.items()}

        if content_type.startswith("multipart/form-data"):
            collector = await _receive_multipart(request, input_path, MAX_UPLOAD_BYTES)
            fields.update(collector.fields)
            name = fields.get("display_name") or collector.filename or name
        elif content_type.startswith(
            "application/x-www-form-urlencoded"
        ) and _looks_like_form(request):
            form = await request.form()
            fields.update({k: str(v) for k, v in form.items()})
            source_url = fields.get("source_url")
            if not source_url:
                raise HTTPException(
                    status_code=400,
                    detail="Provide a file upload or a source_url",
                )
            name = (
                fields.get("display_name")
                or Path(urlparse(source_url).path).name
                or name
            )
            await asyncio.get_running_loop().run_in_executor(
                None, _download_from_url, source_url, input_path
            )
        elif request.headers.get("x-source-url") or request.query_params.get(
            "source_url"
        ):
            source_url = (
                request.headers.get("x-source-url")
                or request.query_params["source_url"]
            )
            name = Path(urlparse(source_url).path).name or name
            await asyncio.get_running_loop().run_in_executor(
                None, _download_from_url, source_url, input_path
            )
        else:
            # Raw body (?name=... or X-Filename): stream it straight to disk.
            name = (
                request.query_params.get("name")
                or request.headers.get("x-filename")
                or name
            )
            total = 0
            try:
                with input_path.open("wb") as out:
                    async for chunk in request.stream():
                        total += len(chunk)
                        if MAX_UPLOAD_BYTES and total > MAX_UPLOAD_BYTES:
                            raise HTTPException(
                                status_code=413,
                                detail=(
                                    "Upload exceeds limit of "
                                    f"{_human_size(MAX_UPLOAD_BYTES)}"
                                ),
                            )
                        out.write(chunk)
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(
                    status_code=400, detail=f"Could not read body: {exc}"
                ) from exc
            if total == 0:
                raise HTTPException(status_code=400, detail="Uploaded file is empty")

        if fields.get("source_url") and not input_path.exists():
            name = Path(urlparse(fields["source_url"]).path).name or name

        if name and Path(name).suffix.lower() not in PSD_SUFFIXES:
            logger.warning("Unexpected file extension for job %s: %r", job_id, name)
        _validate_psd(input_path)

        opts = _parse_options(fields)

        meta = {
            "id": job_id,
            "name": name,
            "stem": _safe_stem(name),
            "input_size": input_path.stat().st_size,
            "created": time.time(),
            "options": opts,
        }
        _write_meta(job_dir, meta)

        loop = asyncio.get_running_loop()
        try:
            stats = await loop.run_in_executor(
                executor, worker.convert_job, str(input_path), str(job_dir), opts
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_trim(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504, detail=f"Conversion timed out: {exc}"
            ) from exc
        except MemoryError as exc:
            raise HTTPException(
                status_code=507,
                detail="Out of memory while converting; raise PSD2SVG_MEM_LIMIT "
                "or lower PSD2SVG_MAX_TOTAL_PIXELS",
            ) from exc
        except Exception as exc:
            logger.exception("Conversion failed for job %s", job_id)
            raise HTTPException(
                status_code=500, detail=f"Conversion failed: {_trim(exc)}"
            ) from exc

        meta.update(stats)
        meta["text_layers_original"] = stats.get("text_layers") or []
        _write_meta(job_dir, meta)
        completed = True

        return JSONResponse(_job_payload(meta))
    finally:
        if not completed:
            shutil.rmtree(job_dir, ignore_errors=True)


def _parse_options(fields: dict[str, str]) -> dict:
    def flag(key: str, default: bool) -> bool:
        raw = fields.get(key)
        if raw is None:
            return default
        return str(raw).strip().lower() in {"1", "true", "on", "yes"}

    font_format = (fields.get("font_format") or "woff2").strip().lower()
    image_format = (fields.get("image_format") or "webp").strip().lower()
    text_wrapping = (fields.get("text_wrapping") or "none").strip().lower()

    if font_format not in FONT_FORMATS:
        raise HTTPException(
            status_code=400, detail=f"font_format must be one of {sorted(FONT_FORMATS)}"
        )
    if image_format not in IMAGE_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"image_format must be one of {sorted(IMAGE_FORMATS)}",
        )
    if text_wrapping not in TEXT_WRAPPING_MODES:
        raise HTTPException(
            status_code=400, detail="text_wrapping must be 'none' or 'foreignobject'"
        )

    try:
        offset = float(fields.get("letter_spacing_offset") or 0.0)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="letter_spacing_offset must be a number"
        ) from exc
    if not (-10.0 <= offset <= 10.0):
        raise HTTPException(
            status_code=400, detail="letter_spacing_offset out of range"
        )

    return {
        "enable_text": flag("enable_text", True),
        "enable_live_shapes": flag("enable_live_shapes", True),
        "enable_title": flag("enable_title", False),
        "enable_class": flag("enable_class", False),
        "include_hidden_layers": flag("include_hidden_layers", False),
        "crop_layers_to_canvas": flag("crop_layers_to_canvas", False),
        "embed_fonts": flag("embed_fonts", False),
        "font_format": font_format,
        "image_format": image_format,
        "letter_spacing_offset": offset,
        "text_wrapping": text_wrapping,
    }


def _job_payload(meta: dict) -> dict:
    job_id = meta["id"]
    return {
        "job": meta,
        "svg_url": f"/api/jobs/{job_id}/svg",
        "download_svg_url": f"/api/jobs/{job_id}/download/svg",
        "download_bundle_url": f"/api/jobs/{job_id}/download/zip",
        "png_url": f"/api/jobs/{job_id}/png",
        "text_url": f"/api/jobs/{job_id}/text",
        "render_url": f"/api/jobs/{job_id}/render",
    }


@app.post("/api/jobs/{job_id}/render")
async def job_render(job_id: str) -> JSONResponse:
    """Re-convert a job from the PSD already stored for it.

    This is what "re-render" needs after importing fonts: the upload, the
    options and any applied text edits are reused, so the browser never has to
    send the file again.
    """
    job_dir = _job_dir(job_id)
    meta = _read_meta(job_dir)
    input_path = job_dir / "input.psd"
    if not input_path.is_file():
        raise HTTPException(
            status_code=410,
            detail="这个任务的原 PSD 已被清理，请重新上传转换",
        )

    opts = meta.get("options") or {}
    edits = meta.get("text_edits") or None
    executor = _executor_or_503()
    loop = asyncio.get_running_loop()
    try:
        stats = await loop.run_in_executor(
            executor,
            worker.convert_job,
            str(input_path),
            str(job_dir),
            opts,
            edits,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_trim(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504, detail=f"Re-conversion timed out: {exc}"
        ) from exc
    except MemoryError as exc:
        raise HTTPException(
            status_code=507,
            detail="Out of memory while re-converting; raise PSD2SVG_MEM_LIMIT",
        ) from exc
    except Exception as exc:
        logger.exception("Re-render failed for job %s", job_id)
        raise HTTPException(
            status_code=500, detail=f"Re-conversion failed: {_trim(exc)}"
        ) from exc

    meta.update(stats)
    meta["updated"] = time.time()
    meta["renders"] = int(meta.get("renders") or 0) + 1
    if "text_layers_original" not in meta:
        meta["text_layers_original"] = stats.get("text_layers") or []
    _write_meta(job_dir, meta)
    logger.info("Job %s: re-rendered with the current fonts/options", job_id)
    return JSONResponse(_job_payload(meta))


@app.get("/api/jobs/{job_id}/meta")
def job_meta(job_id: str) -> dict:
    return _read_meta(_job_dir(job_id))


def _parse_text_edits(payload: object) -> dict[str, str]:
    """Validate a ``{"layers": [{"index": n, "text": str}, ...]}`` body."""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    layers = payload.get("layers")
    if not isinstance(layers, list):
        raise HTTPException(status_code=400, detail="'layers' must be a list")
    if len(layers) > TEXT_EDIT_MAX_LAYERS:
        raise HTTPException(
            status_code=400,
            detail=f"Too many text layers (max {TEXT_EDIT_MAX_LAYERS})",
        )
    edits: dict[str, str] = {}
    for item in layers:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Each layer must be an object")
        index = item.get("index")
        text = item.get("text")
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            raise HTTPException(
                status_code=400,
                detail="Each layer needs a non-negative integer 'index'",
            )
        if not isinstance(text, str):
            raise HTTPException(
                status_code=400, detail="Each layer needs a string 'text'"
            )
        if len(text) > TEXT_EDIT_MAX_LENGTH:
            raise HTTPException(
                status_code=400,
                detail=f"Text is longer than {TEXT_EDIT_MAX_LENGTH} characters",
            )
        if not text.strip():
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Text of layer {index} is empty; "
                    "remove the layer in Photoshop instead"
                ),
            )
        edits[str(index)] = text
    return edits


@app.get("/api/jobs/{job_id}/text")
def job_text_layers(job_id: str) -> dict:
    """List the text layers of a job, with their current (edited) content."""
    meta = _read_meta(_job_dir(job_id))
    return {
        "job": meta.get("id"),
        "text_layers": meta.get("text_layers") or [],
        "text_layers_original": meta.get("text_layers_original") or [],
        "edited": bool(meta.get("text_edits")),
    }


@app.post("/api/jobs/{job_id}/text")
async def job_text_edit(job_id: str, request: Request) -> JSONResponse:
    """Replace the text of the listed layers and re-convert the document.

    The request replaces the previous edit set: send every layer whose text
    differs from the original PSD (send ``{"layers": []}`` to undo everything).
    """
    job_dir = _job_dir(job_id)
    meta = _read_meta(job_dir)
    try:
        payload = await request.json()
    except Exception as exc:  # noqa: BLE001 - malformed body
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    edits = _parse_text_edits(payload)

    input_path = job_dir / "input.psd"
    if not input_path.is_file():
        raise HTTPException(
            status_code=410,
            detail="The original PSD of this job is no longer stored; convert it again",
        )

    executor = _executor_or_503()
    loop = asyncio.get_running_loop()
    try:
        stats = await loop.run_in_executor(
            executor,
            worker.convert_job,
            str(input_path),
            str(job_dir),
            meta["options"],
            edits,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_trim(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504, detail=f"Re-conversion timed out: {exc}"
        ) from exc
    except MemoryError as exc:
        raise HTTPException(
            status_code=507,
            detail="Out of memory while re-converting; raise PSD2SVG_MEM_LIMIT",
        ) from exc
    except Exception as exc:
        logger.exception("Text edit failed for job %s", job_id)
        raise HTTPException(
            status_code=500, detail=f"Re-conversion failed: {_trim(exc)}"
        ) from exc

    meta.update(stats)
    meta["text_edits"] = edits
    meta["updated"] = time.time()
    if "text_layers_original" not in meta:
        meta["text_layers_original"] = stats.get("text_layers") or []
    _write_meta(job_dir, meta)
    logger.info("Job %s: updated %d text layer(s)", job_id, len(edits))
    return JSONResponse(_job_payload(meta))


def _svg_file(job_dir: Path, embedded: bool) -> Path:
    """Single-file SVG when available, otherwise the one with external bitmaps."""
    embedded_path = job_dir / "output.embedded.svg"
    if embedded and embedded_path.is_file():
        return embedded_path
    svg_path = job_dir / "output.svg"
    if not svg_path.is_file():
        raise HTTPException(status_code=404, detail="SVG not found")
    return svg_path


@app.get("/api/jobs/{job_id}/svg")
def job_svg(job_id: str, embedded: bool = False) -> FileResponse:
    job_dir = _job_dir(job_id)
    meta = _read_meta(job_dir)
    return FileResponse(
        _svg_file(job_dir, embedded),
        media_type="image/svg+xml",
        filename=f"{meta.get('stem', 'output')}.svg",
        content_disposition_type="inline",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/jobs/{job_id}/download/svg")
def job_svg_download(job_id: str, embedded: bool = False) -> FileResponse:
    job_dir = _job_dir(job_id)
    meta = _read_meta(job_dir)
    return FileResponse(
        _svg_file(job_dir, embedded),
        media_type="image/svg+xml",
        filename=f"{meta.get('stem', 'output')}.svg",
        content_disposition_type="attachment",
    )


@app.get("/api/jobs/{job_id}/download/zip")
def job_zip(job_id: str) -> FileResponse:
    """SVG plus its external bitmaps, for documents too big to inline."""
    job_dir = _job_dir(job_id)
    meta = _read_meta(job_dir)
    svg_path = job_dir / "output.svg"
    if not svg_path.is_file():
        raise HTTPException(status_code=404, detail="SVG not found")

    zip_path = job_dir / "output.zip"
    if not zip_path.is_file():
        tmp_path = job_dir / "output.zip.part"
        stem = meta.get("stem", "output")
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
            zf.write(svg_path, f"{stem}.svg")
            images_dir = job_dir / "images"
            if images_dir.is_dir():
                for path in sorted(images_dir.iterdir()):
                    if path.is_file():
                        zf.write(path, f"images/{path.name}")
        tmp_path.replace(zip_path)
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=f"{meta.get('stem', 'output')}.zip",
        content_disposition_type="attachment",
    )


@app.get("/api/jobs/{job_id}/png")
async def job_png(
    job_id: str, dpi: int = 0, download: bool = False, source: str = "svg"
) -> FileResponse:
    """Rasterize the job.

    ``source=svg`` (default) renders our reconstructed SVG - the same picture the
    SVG download shows, and the only one that reflects imported fonts, text edits
    and options. ``source=psd`` returns the flattened composite Photoshop stored
    in the PSD, i.e. the PSD pixel for pixel, at the cost of ignoring every edit.
    """
    if dpi < 0 or dpi > MAX_DPI:
        raise HTTPException(
            status_code=400, detail=f"dpi must be between 0 and {MAX_DPI}"
        )
    if source not in ("svg", "psd"):
        raise HTTPException(status_code=400, detail="source must be 'svg' or 'psd'")
    job_dir = _job_dir(job_id)
    meta = _read_meta(job_dir)

    if source == "psd":
        name = "psd.png" if dpi in (0, 96) else f"psd-{dpi}.png"
        png_path = job_dir / name
        if not (png_path.is_file() and png_path.stat().st_size > 0):
            executor = _executor_or_503()
            loop = asyncio.get_running_loop()
            try:
                info = await loop.run_in_executor(
                    executor, worker.render_psd_composite, str(job_dir), dpi
                )
                png_path = job_dir / info["path"]
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=_trim(exc)) from exc
            except Exception as exc:  # noqa: BLE001
                logger.exception("PSD composite export failed for job %s", job_id)
                raise HTTPException(
                    status_code=500, detail=f"PSD 合成图导出失败：{_trim(exc)}"
                ) from exc
        suffix = "" if dpi in (0, 96) else f"@{dpi}dpi"
        return FileResponse(
            png_path,
            media_type="image/png",
            filename=f"{meta.get('stem', 'output')}-psd{suffix}.png",
            content_disposition_type="attachment" if download else "inline",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    if not (job_dir / "output.svg").is_file():
        raise HTTPException(status_code=404, detail="SVG not found")

    # PNGs cached by an older renderer can be missing external bitmaps.
    if meta.get("render_version") != worker.RENDER_VERSION:
        for stale in job_dir.glob("preview*.png"):
            stale.unlink(missing_ok=True)
        meta["render_version"] = worker.RENDER_VERSION
        _write_meta(job_dir, meta)

    name = "preview.png" if dpi in (0, 96) else f"preview-{dpi}.png"
    png_path = job_dir / name
    if not (png_path.is_file() and png_path.stat().st_size > 0):
        executor = _executor_or_503()
        loop = asyncio.get_running_loop()
        try:
            info = await loop.run_in_executor(
                executor, worker.render_png, str(job_dir), dpi
            )
            name = info["path"]
            png_path = job_dir / name
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_trim(exc)) from exc
        except MemoryError as exc:
            raise HTTPException(
                status_code=507,
                detail="Out of memory while rasterizing; lower the DPI or raise "
                "PSD2SVG_MEM_LIMIT",
            ) from exc
        except Exception as exc:
            logger.exception("Rasterize failed for job %s", job_id)
            raise HTTPException(
                status_code=500, detail=f"Rasterization failed: {_trim(exc)}"
            ) from exc

    suffix = "" if dpi in (0, 96) else f"@{dpi}dpi"
    return FileResponse(
        png_path,
        media_type="image/png",
        filename=f"{meta.get('stem', 'output')}{suffix}.png",
        content_disposition_type="attachment" if download else "inline",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/jobs/{job_id}/images/{image_name}")
def job_image(job_id: str, image_name: str) -> FileResponse:
    """Serve an external bitmap referenced by the non-embedded SVG."""
    job_dir = _job_dir(job_id)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", image_name):
        raise HTTPException(status_code=400, detail="Invalid image name")
    path = job_dir / "images" / image_name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Image not found")
    media_type = "image/png" if image_name.lower().endswith(".png") else "image/webp"
    return FileResponse(
        path, media_type=media_type, headers={"Cache-Control": "private, max-age=3600"}
    )


@app.delete("/api/jobs/{job_id}")
def job_delete(job_id: str) -> dict:
    job_dir = _job_dir(job_id)
    shutil.rmtree(job_dir, ignore_errors=True)
    return {"deleted": job_id}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app:app",
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )
