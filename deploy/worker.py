"""CPU-bound psd2svg work, executed in a separate process.

psd2svg's timeout handling uses ``signal.SIGALRM``, which only works in the main
thread of the main interpreter. Running conversions here (one process per
worker) keeps the web server's event loop responsive and lets the timeout work.

Design notes for very large PSDs (multi-GB):

* Layer bitmaps are written next to the SVG under ``images/`` and referenced by
  relative ``href``. Base64-embedding them would multiply the SVG size (and the
  peak memory) by ~1.37x on top of the already-decoded bitmaps.
* A second, single-file SVG that inlines the bitmaps is produced only while the
  payload stays small (``PSD2SVG_EMBED_THRESHOLD_MB``).
* Preview PNGs are rendered straight from the SVG on disk with resvg, so a huge
  document never has to be converted again just to look at it.
"""

from __future__ import annotations

import base64
import glob
import importlib.util
import logging
import math
import mimetypes
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import fonts
import resvg_py
import textpatch
from PIL import Image
from psd_tools import PSDImage

from psd2svg import ResourceLimits, SVGDocument
from psd2svg.core.typesetting import TextWrappingMode

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("psd2svg.worker")

TEXT_WRAPPING_MODES = {
    "none": TextWrappingMode.NONE,
    "foreignobject": TextWrappingMode.FOREIGN_OBJECT,
}

# WebP cannot encode beyond this dimension; fall back to PNG for huge layers.
WEBP_MAX_DIMENSION = 16383

# Bump whenever rasterization changes in a way that invalidates cached PNGs
# (e.g. the resources_dir fix that made external bitmaps show up).
RENDER_VERSION = 2

# A single-file SVG is only produced while the bitmaps stay under this size.
EMBED_THRESHOLD_BYTES = int(
    float(os.environ.get("PSD2SVG_EMBED_THRESHOLD_MB", "24")) * 1024 * 1024
)

# Preview PNGs are capped at this many pixels on the longest side.
PREVIEW_MAX_PX = max(256, int(os.environ.get("PSD2SVG_PREVIEW_MAX_PX", "2400")))

# Render an eager PNG at conversion time only for documents up to this area.
EAGER_PREVIEW_PIXELS = int(
    os.environ.get("PSD2SVG_EAGER_PREVIEW_PIXELS", str(24 * 1024 * 1024))
)

# Bitmaps placed inside <mask> elements are rasterized once per mask by resvg and
# are the most expensive part of a PNG preview (a deck-sized PSD can spend minutes
# there). Documents whose mask bitmaps exceed this area get their preview rendered
# on demand instead of blocking the conversion.
EAGER_PREVIEW_MASK_PIXELS = int(
    float(os.environ.get("PSD2SVG_EAGER_PREVIEW_MASK_MP", "48")) * 1024 * 1024
)

_FONT_URL_RE = re.compile(r'src:\s*url\(["\']?file://([^"\')]+)["\']?\)')
# Matches both the SVG 2 ``href`` and the SVG 1.1 ``xlink:href`` spelling.
_HREF_RE = re.compile(r'(?:(xlink:)?href)="(images/[^"]+)"')
_FONT_EXTENSIONS = {".ttf", ".otf", ".woff", ".woff2", ".ttc"}

# ``mimetypes`` in python:3.12-slim does not know WebP, and an embedded bitmap
# with ``application/octet-stream`` is rejected by some SVG consumers.
_IMAGE_MIME = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}


# --------------------------------------------------------------------------- #
# Conversion
# --------------------------------------------------------------------------- #
def _limits() -> ResourceLimits:
    return ResourceLimits.default()


def font_status(postscript_names: list[str]) -> dict[str, dict]:
    """Which of the PSD's fonts this server can actually draw (for the UI)."""
    try:
        return fonts.resolve_families(postscript_names)
    except Exception:  # noqa: BLE001 - a font probe must never break a conversion
        logger.debug("Font status probe failed", exc_info=True)
        return {}


def requested_postscript_names(psd) -> list[str]:
    """Every PostScript name the document's type layers ask for."""
    names: list[str] = []
    for _index, _layer, setting in textpatch.iter_text_layers(psd):
        try:
            for paragraph in setting:
                for span in paragraph:
                    if not span.text.strip("\r\n"):
                        continue
                    name = setting.get_postscript_name(span.style.font)
                    if name and name not in names:
                        names.append(name)
        except Exception:  # noqa: BLE001
            continue
    return names


def build_document(
    input_path: str, opts: dict, text_edits: dict[str, str] | None = None
) -> tuple[SVGDocument, PSDImage]:
    limits = _limits()
    if limits.is_file_size_limited():
        size = os.path.getsize(input_path)
        if size > limits.max_file_size:
            raise ValueError(
                f"File size {size} bytes exceeds limit {limits.max_file_size} bytes "
                "(PSD2SVG_MAX_FILE_SIZE)"
            )
    psd = PSDImage.open(input_path)
    if text_edits:
        changed = textpatch.apply_text_edits(psd, text_edits)
        missing = set(text_edits) - {str(index) for index in changed}
        if missing:
            raise ValueError("Text layer(s) not found: " + ", ".join(sorted(missing)))
    doc = SVGDocument.from_psd(
        psd,
        enable_text=opts["enable_text"],
        enable_live_shapes=opts["enable_live_shapes"],
        enable_title=opts["enable_title"],
        enable_class=opts["enable_class"],
        include_hidden_layers=opts["include_hidden_layers"],
        crop_layers_to_canvas=opts["crop_layers_to_canvas"],
        text_letter_spacing_offset=opts["letter_spacing_offset"],
        text_wrapping_mode=TEXT_WRAPPING_MODES[opts["text_wrapping"]],
        # Fonts the user imported through the web UI take priority over the
        # built-in static mapping, so a PSD's PostScript names resolve to the
        # real families instead of falling back to a generic sans.
        font_mapping=fonts.font_mapping() or None,
        resource_limits=limits,
    )
    return doc, psd


def _pick_image_format(doc: SVGDocument, requested: str) -> tuple[str, str | None]:
    """Downgrade webp to png when a bitmap is larger than WebP can encode."""
    if requested != "webp":
        return requested, None
    widest = max(
        (max(image.width, image.height) for image in doc.images.values()), default=0
    )
    if widest > WEBP_MAX_DIMENSION:
        return "png", (
            f"位图最大边 {widest}px 超过 WebP 上限 {WEBP_MAX_DIMENSION}px，"
            "本次输出自动改用 PNG"
        )
    return requested, None


def _write_embedded_variant(svg_path: str, out_path: str) -> int | None:
    """Inline the external bitmaps into one SVG file, if they are small enough."""
    with open(svg_path, encoding="utf-8") as fh:
        svg_text = fh.read()

    refs = sorted({match.group(2) for match in _HREF_RE.finditer(svg_text)})
    if not refs:
        return None

    base = os.path.dirname(svg_path)
    total = 0
    payloads: dict[str, str] = {}
    for ref in refs:
        path = os.path.join(base, ref)
        if not os.path.isfile(path):
            return None
        total += os.path.getsize(path)
        if total > EMBED_THRESHOLD_BYTES:
            return None
        suffix = os.path.splitext(path)[1].lower()
        mime = (
            _IMAGE_MIME.get(suffix)
            or mimetypes.guess_type(path)[0]
            or "application/octet-stream"
        )
        with open(path, "rb") as fh:
            payloads[ref] = f"data:{mime};base64," + base64.b64encode(fh.read()).decode(
                "ascii"
            )

    def repl(match: re.Match[str]) -> str:
        attribute = match.group(1) or ""
        return f'{attribute}href="{payloads.get(match.group(2), match.group(2))}"'

    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(_HREF_RE.sub(repl, svg_text))
    return os.path.getsize(out_path)


def _dir_size(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _mask_bitmap_pixels(svg_path: str) -> int:
    """Total area of bitmaps drawn inside ``<mask>`` elements."""
    try:
        root = ET.parse(svg_path).getroot()
    except (OSError, ET.ParseError):
        return 0

    def size(value: str | None) -> float:
        try:
            return abs(float(value)) if value else 0.0
        except ValueError:
            return 0.0

    total = 0.0
    for mask in root.iter():
        if mask.tag.rsplit("}", 1)[-1] != "mask":
            continue
        for node in mask.iter():
            if node.tag.rsplit("}", 1)[-1] != "image":
                continue
            total += size(node.get("width")) * size(node.get("height"))
    return int(total)


def convert_job(
    input_path: str,
    job_dir: str,
    opts: dict,
    text_edits: dict[str, str] | None = None,
) -> dict:
    """Convert a PSD to SVG with external bitmaps, plus a small embedded variant.

    ``text_edits`` maps a text layer index (as returned in ``text_layers``) to new
    text; the layer keeps its font, size, colour and position.
    """
    started = time.time()
    doc, psd = build_document(input_path, opts, text_edits)
    text_layers = textpatch.describe_text_layers(
        psd, font_status(requested_postscript_names(psd))
    )

    # A re-conversion (text edit) must not keep previews or archives that were
    # rendered from the previous SVG, nor a stale single-file variant when the
    # new one turns out to be too big to embed.
    for stale in glob.glob(os.path.join(job_dir, "preview*.png")) + [
        os.path.join(job_dir, "output.zip"),
        os.path.join(job_dir, "output.embedded.svg"),
    ]:
        try:
            os.remove(stale)
        except OSError:
            pass

    svg_path = os.path.join(job_dir, "output.svg")
    image_format, note = _pick_image_format(doc, opts["image_format"])

    doc.save(
        svg_path,
        embed_images=False,
        image_prefix="images/img",
        embed_fonts=opts["embed_fonts"],
        font_format=opts["font_format"],
        image_format=image_format,
    )

    # Release decoded bitmaps before rendering anything else.
    doc.images.clear()

    stats: dict = {
        "elapsed": round(time.time() - started, 2),
        "svg_size": os.path.getsize(svg_path),
        "png_size": None,
        "embedded_svg_size": None,
        "image_format": image_format,
        "note": note,
        "width": psd.width,
        "height": psd.height,
        "layers": len(psd),
        "images_size": _dir_size(os.path.join(job_dir, "images")),
        "text_layers": text_layers,
        "render_version": RENDER_VERSION,
    }

    embedded_path = os.path.join(job_dir, "output.embedded.svg")
    try:
        stats["embedded_svg_size"] = _write_embedded_variant(svg_path, embedded_path)
    except Exception:
        logger.exception("Building the embedded SVG variant failed")

    # Eager preview only where it is cheap; bigger documents render on demand.
    if psd.width * psd.height <= EAGER_PREVIEW_PIXELS:
        mask_pixels = _mask_bitmap_pixels(svg_path)
        # The mask cost only applies to resvg; a chromium render handles these
        # in seconds.
        uses_resvg = RASTERIZER != "browser" or not _browser_available()
        if uses_resvg and mask_pixels > EAGER_PREVIEW_MASK_PIXELS:
            logger.info(
                "Skipping the eager preview: %d mask bitmap pixels exceed the budget",
                mask_pixels,
            )
        else:
            try:
                info = render_png(job_dir, dpi=0)
                stats["png_size"] = info["size"]
            except Exception:
                logger.exception("Eager PNG preview failed")

    stats["elapsed"] = round(time.time() - started, 2)
    return stats


# --------------------------------------------------------------------------- #
# Rasterization straight from the SVG on disk
#
# Renderer selection: "browser" (headless Chrome via Playwright) or "resvg".
#
# resvg has a pathological case that a deck-sized PSD hits constantly: a bitmap
# drawn through a <mask> is rasterized at its *own* pixel size for every masked
# element, so 116 masks over 79 tall bitmaps turn a 0.4 s page into a 5-minute
# render (measured: 280 s for a 1700x800 canvas, and CPU pegged at 100%).
# Chrome renders the same document in ~3 s and matches the browser preview, so
# it is the default whenever Playwright + Chromium are installed.
RASTERIZER = os.environ.get("PSD2SVG_RASTERIZER", "browser").strip().lower()

# Above this many mask-bitmap pixels resvg is not even attempted: it would take
# minutes for no benefit. Set to 0 to always allow it.
RESVG_MASK_PIXELS_LIMIT = int(
    float(os.environ.get("PSD2SVG_RESVG_MASK_MP", "8")) * 1024 * 1024
)

_PLAYWRIGHT = None
_BROWSER = None  # reused across renders inside one worker process


def _browser_available() -> bool:
    return importlib.util.find_spec("playwright") is not None


def _get_browser():
    """Lazily start (and reuse) a headless Chromium instance."""
    global _PLAYWRIGHT, _BROWSER
    if _BROWSER is not None and _BROWSER.is_connected():
        return _BROWSER

    # playwright is an optional dependency (the ``browser`` extra).
    from playwright.sync_api import sync_playwright  # noqa: PLC0415

    if _PLAYWRIGHT is None:
        _PLAYWRIGHT = sync_playwright().start()
    _BROWSER = _PLAYWRIGHT.chromium.launch(
        args=[
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--hide-scrollbars",
        ]
    )
    return _BROWSER


def render_png_with_browser(
    svg_path: str, width: int, height: int, out_path: str
) -> None:
    """Screenshot the SVG at exactly ``width`` x ``height`` CSS pixels."""
    browser = _get_browser()
    page = browser.new_page(
        viewport={"width": max(1, width), "height": max(1, height)},
        device_scale_factor=1,
    )
    try:
        # Loading the file directly keeps ``images/*.webp`` resolving against
        # the job directory and keeps the page off the network.
        page.goto(Path(svg_path).resolve().as_uri(), wait_until="load", timeout=120_000)
        # A standalone SVG document has no <head>, so there is nothing to
        # inject a stylesheet into; Chrome already renders the root element at
        # the viewport size with no page margin.
        page.screenshot(
            path=out_path,
            omit_background=True,
            type="png",
            clip={
                "x": 0,
                "y": 0,
                "width": max(1, width),
                "height": max(1, height),
            },
        )
    finally:
        page.close()


def _svg_size(path: str) -> tuple[float, float] | None:
    """CSS pixel size of the root <svg>, following the viewBox when needed."""
    try:
        with open(path, "rb") as fh:
            root = ET.parse(fh).getroot()
    except (OSError, ET.ParseError):
        return None

    def length(value: str | None, reference: float | None) -> float | None:
        if not value:
            return None
        match = re.match(r"\s*(-?[\d.]+)\s*(px|pt|pc|in|cm|mm|%)?\s*$", value)
        if not match:
            return None
        number = float(match.group(1))
        unit = match.group(2) or "px"
        factors = {
            "px": 1.0,
            "pt": 96 / 72,
            "pc": 16.0,
            "in": 96.0,
            "cm": 96 / 2.54,
            "mm": 96 / 25.4,
        }
        if unit == "%":
            return None if reference is None else number * reference / 100
        return number * factors[unit]

    viewbox = None
    raw_viewbox = root.get("viewBox")
    if raw_viewbox:
        parts = raw_viewbox.replace(",", " ").split()
        if len(parts) == 4:
            try:
                vb_w, vb_h = float(parts[2]), float(parts[3])
            except ValueError:
                vb_w = vb_h = 0.0
            if vb_w > 0 and vb_h > 0:
                viewbox = (vb_w, vb_h)

    ref_w, ref_h = viewbox if viewbox else (None, None)
    width = length(root.get("width"), ref_w)
    height = length(root.get("height"), ref_h)
    if width is None and height is None:
        return viewbox
    if width is None and height is not None and viewbox:
        return height * viewbox[0] / viewbox[1], height
    if height is None and width is not None and viewbox:
        return width, width * viewbox[1] / viewbox[0]
    if width and height:
        return width, height
    return viewbox


def _font_files(svg_path: str) -> list[str]:
    """Font files referenced by @font-face rules in the saved SVG."""
    try:
        with open(svg_path, encoding="utf-8", errors="ignore") as fh:
            head = fh.read(2 * 1024 * 1024)
    except OSError:
        return []
    found = []
    for path in _FONT_URL_RE.findall(head):
        if os.path.splitext(path)[1].lower() in _FONT_EXTENSIONS and os.path.isfile(
            path
        ):
            found.append(path)
    return found


def render_psd_composite(job_dir: str, dpi: int = 0) -> dict:
    """PNG straight from the composite Photoshop stored inside the PSD.

    This is *not* our reconstruction: it is the flattened image Photoshop wrote
    when the file was saved, so it matches the PSD pixel for pixel. The trade-off
    is that nothing is re-rendered, so it cannot reflect imported fonts, text
    edits or option changes - use the default SVG rasterizer for that.
    """
    started = time.time()
    path = os.path.join(job_dir, "input.psd")
    if not os.path.isfile(path):
        raise ValueError("PSD not found")
    psd = PSDImage.open(path)
    image = psd.topil()
    if image is None:
        raise ValueError("这个 PSD 没有保存合成图，无法按原样导出")

    image = image.convert("RGBA")
    if dpi and dpi > 0 and dpi != 96:
        factor = dpi / 96.0
        size = (
            max(1, round(image.width * factor)),
            max(1, round(image.height * factor)),
        )
        limit = _limits().max_output_pixels
        if limit and size[0] * size[1] > limit:
            factor = math.sqrt(limit / (image.width * image.height))
            size = (
                max(1, round(image.width * factor)),
                max(1, round(image.height * factor)),
            )
        image = image.resize(size, Image.LANCZOS)

    name = "psd.png" if dpi in (0, 96) else f"psd-{dpi}.png"
    out_path = os.path.join(job_dir, name)
    image.save(out_path, "PNG", optimize=False)
    return {
        "path": name,
        "size": os.path.getsize(out_path),
        "width": image.width,
        "height": image.height,
        "renderer": "psd",
        "elapsed": round(time.time() - started, 2),
    }


def render_png(job_dir: str, dpi: int = 0, max_pixels: int | None = None) -> dict:
    """Rasterize ``job_dir/output.svg`` into ``job_dir/preview*.png``.

    ``dpi=0`` fits the longest side to ``PSD2SVG_PREVIEW_MAX_PX`` so a huge
    document still yields a usable preview. Any explicit dpi is honoured but
    clamped to the output pixel cap.
    """
    started = time.time()
    svg_path = os.path.join(job_dir, "output.svg")
    if not os.path.isfile(svg_path):
        raise ValueError("SVG not found")

    if max_pixels is None:
        max_pixels = _limits().max_output_pixels or (2**28)

    css = _svg_size(svg_path) or (0.0, 0.0)
    css_w, css_h = css
    if css_w <= 0 or css_h <= 0:
        raise ValueError("Cannot determine SVG dimensions")

    if dpi <= 0:
        scale = min(1.0, PREVIEW_MAX_PX / max(css_w, css_h))
        name = "preview.png"
    else:
        scale = dpi / 96.0
        name = f"preview-{dpi}.png"

    width = max(1, round(css_w * scale))
    height = max(1, round(css_h * scale))
    if width * height > max_pixels:
        factor = math.sqrt(max_pixels / (width * height))
        width = max(1, round(width * factor))
        height = max(1, round(height * factor))

    # resvg resolves relative ``href``s (``images/img01.webp``) against the
    # current working directory, not against the SVG file. Without this the
    # rasterized PNG silently drops every external bitmap, which is exactly the
    # difference between the browser preview and the exported PNG.
    renderer = RASTERIZER
    mask_pixels = _mask_bitmap_pixels(svg_path)
    if renderer == "browser" and not _browser_available():
        logger.warning(
            "Playwright is not installed; falling back to resvg. Large masked "
            "documents will render slowly."
        )
        renderer = "resvg"
    if (
        renderer == "resvg"
        and RESVG_MASK_PIXELS_LIMIT
        and mask_pixels > RESVG_MASK_PIXELS_LIMIT
    ):
        raise ValueError(
            "resvg 渲染这个文档极慢（遮罩里的位图 "
            f"{mask_pixels / (1024 * 1024):.0f} MP），请改用浏览器渲染器："
            "PSD2SVG_RASTERIZER=browser 并安装 Playwright"
        )

    out_path = os.path.join(job_dir, name)
    if renderer == "browser":
        render_png_with_browser(svg_path, width, height, out_path)
    else:
        png_bytes = resvg_py.svg_to_bytes(
            svg_path=svg_path,
            width=width,
            resources_dir=os.path.dirname(os.path.abspath(svg_path)),
            font_files=_font_files(svg_path) or None,
        )
        # resvg already returns RGBA PNG; write the bytes as they are instead of
        # decoding and re-encoding (a 300 DPI render of a big PSD is hundreds of
        # megapixels, which PIL refuses to decode by default).
        with open(out_path, "wb") as fh:
            fh.write(png_bytes)

    return {
        "path": name,
        "size": os.path.getsize(out_path),
        "width": width,
        "height": height,
        "renderer": renderer,
        "elapsed": round(time.time() - started, 2),
    }
