"""Read and rewrite the text of PSD type layers.

``psd_tools`` exposes the flattened text of a type layer as read-only, but the
EngineData block that psd2svg lays out can be patched in place: the plain text
lives in ``EngineDict/Editor/Text`` and the per-character styling in the
``StyleRun``/``ParagraphRun`` run-length arrays.

Only the text is replaced; font, size, colour, tracking, alignment and the
layer transform are kept, so a re-conversion draws the edited string exactly
where Photoshop put the original one. Runs are rebuilt character by character
from the old styling, which keeps multi-colour / multi-size spans intact as
long as the text keeps a similar length.
"""

from __future__ import annotations

import logging
from typing import Iterator

from psd_tools.api.layers import TypeLayer

from psd2svg.core.typesetting import RunLengthIndex, TypeSetting

logger = logging.getLogger("psd2svg.textpatch")

MAX_TEXT_LENGTH = 5000


def _argb_to_hex(color: tuple[float, float, float, float]) -> str:
    """Convert an ARGB tuple with 0-1 components to ``#rrggbb``."""
    _alpha, red, green, blue = color
    return "#{:02x}{:02x}{:02x}".format(
        *(max(0, min(255, round(component * 255))) for component in (red, green, blue))
    )


def _setting(layer: TypeLayer) -> TypeSetting | None:
    try:
        return TypeSetting(layer._data)
    except Exception:  # noqa: BLE001 - malformed/unsupported type layers
        logger.debug("No EngineData for text layer %r", layer.name, exc_info=True)
        return None


def _layer_path(layer: TypeLayer) -> str:
    names = [layer.name]
    parent = layer.parent
    while parent is not None and parent.parent is not None:
        names.append(parent.name)
        parent = parent.parent
    return "/".join(reversed(names))


def iter_text_layers(psd) -> Iterator[tuple[int, TypeLayer, TypeSetting]]:
    """Yield ``(index, layer, setting)`` for every type layer of ``psd``.

    ``index`` counts *all* type layers, including ones whose EngineData cannot
    be parsed, so it stays stable across calls for the same document.
    """
    index = -1
    for layer in psd.descendants():
        if not isinstance(layer, TypeLayer):
            continue
        index += 1
        setting = _setting(layer)
        if setting is None:
            continue
        yield index, layer, setting


def describe_text_layers(psd, font_status: dict[str, dict] | None = None) -> list[dict]:
    """Summarise the text layers of ``psd`` for the editing UI.

    ``font_status`` maps a PostScript name to ``{"family": ..., "available":
    bool, "imported": bool}``; layers whose font is only a fallback get
    ``font_available: False`` so the UI can flag them.
    """
    layers: list[dict] = []
    for index, layer, setting in iter_text_layers(psd):
        try:
            first_style = None
            first_span_text = ""
            for paragraph in setting:
                for span in paragraph:
                    if span.text.strip("\r\n"):
                        first_style = span.style
                        first_span_text = span.text
                        break
                if first_style is not None:
                    break
            font_name = None
            font_family = None
            font_size = None
            color = None
            fonts_used: list[str] = []
            if first_style is not None:
                try:
                    font_name = setting.get_postscript_name(first_style.font)
                except Exception:  # noqa: BLE001 - font index out of range
                    font_name = None
                if font_name:
                    font_family = font_name.split("-")[0]
                font_size = round(first_style.font_size, 2)
                color = (
                    _argb_to_hex(first_style.fill_color)
                    if first_style.fill_flag
                    else None
                )

            # A layer can mix fonts across its spans; report them all so the UI
            # can warn about a missing one even in the second half of a line.
            for paragraph in setting:
                for span in paragraph:
                    if not span.text.strip("\r\n"):
                        continue
                    try:
                        name = setting.get_postscript_name(span.style.font)
                    except Exception:  # noqa: BLE001
                        name = None
                    if name and name not in fonts_used:
                        fonts_used.append(name)

            status = [
                (font_status or {}).get(name) or {"available": False, "imported": False}
                for name in fonts_used
            ]
            left, top, right, bottom = layer.bbox
            layers.append(
                {
                    "index": index,
                    "name": layer.name,
                    "path": _layer_path(layer),
                    "text": setting.text.replace("\r\n", "\n")
                    .replace("\r", "\n")
                    .rstrip("\n"),
                    "characters": len(setting.text.rstrip("\r")),
                    "font": font_name,
                    "font_family": font_family,
                    "font_size": font_size,
                    "color": color,
                    "fonts": fonts_used,
                    "font_available": bool(fonts_used)
                    and all(s.get("available") for s in status),
                    "missing_fonts": [
                        name
                        for name, s in zip(fonts_used, status)
                        if not s.get("available")
                    ],
                    "bbox": [left, top, right, bottom],
                    "left": left,
                    "top": top,
                    "width": max(0, right - left),
                    "height": max(0, bottom - top),
                    "visible": bool(layer.visible),
                    "sample": first_span_text.strip("\r\n")[:40],
                }
            )
        except Exception:  # noqa: BLE001 - never let one layer break the list
            logger.warning(
                "Could not describe text layer %r", layer.name, exc_info=True
            )
    return layers


def _rebuild_style_runs(run, old_text: str, new_text: str) -> None:
    """Rescale a ``StyleRun`` block to the new text length.

    Every character keeps the styling it had at the same position in the old
    text, so only the boundaries of the style changes move. Extra characters
    inherit the styling of the last old character; consecutive characters with
    the same style are merged back into one run.
    """
    styles = list(run.get("RunArray") or [])
    lengths = [int(length) for length in (run.get("RunLengthArray") or [])]
    if not styles:
        return
    if not lengths:
        run["RunLengthArray"] = [len(new_text)]
        run["RunArray"] = [styles[0]]
        return

    index = RunLengthIndex(lengths, total_length=len(old_text) or 1)
    last_position = max(0, len(old_text) - 1)
    new_lengths: list[int] = []
    new_styles: list[int] = []
    for position in range(len(new_text)):
        style_index = min(index(min(position, last_position)), len(styles) - 1)
        if not new_styles or new_styles[-1] != style_index:
            new_styles.append(style_index)
            new_lengths.append(0)
        new_lengths[-1] += 1

    if not new_lengths:  # empty text: keep one empty run of the first style
        new_lengths = [0]
        new_styles = [0]

    run["RunLengthArray"] = new_lengths
    run["RunArray"] = [styles[style_index] for style_index in new_styles]


def _split_paragraphs(text: str) -> list[str]:
    """Split text into Photoshop paragraphs, keeping the trailing carriage return."""
    paragraphs: list[str] = []
    start = 0
    for position, character in enumerate(text):
        if character == "\r":
            paragraphs.append(text[start : position + 1])
            start = position + 1
    if start < len(text):
        paragraphs.append(text[start:])
    return paragraphs


def _rebuild_paragraph_runs(run, old_text: str, new_text: str) -> None:
    """Rescale a ``ParagraphRun`` block to the new paragraph count.

    Each paragraph of the new text keeps the paragraph style of the paragraph at
    the same ordinal in the old text; extra paragraphs reuse the last style. One
    run per paragraph is required: psd2svg emits a ``<tspan>`` per paragraph run.
    """
    styles = list(run.get("RunArray") or [])
    if not styles:
        return
    paragraphs = _split_paragraphs(new_text)
    if not paragraphs:
        run["RunLengthArray"] = [0]
        run["RunArray"] = [styles[0]]
        return
    new_styles = [min(ordinal, len(styles) - 1) for ordinal in range(len(paragraphs))]
    run["RunLengthArray"] = [len(paragraph) for paragraph in paragraphs]
    run["RunArray"] = [styles[style_index] for style_index in new_styles]


def set_layer_text(layer: TypeLayer, setting: TypeSetting, new_text: str) -> None:
    """Replace the text of ``layer`` in place, keeping its styling."""
    text = new_text.replace("\r\n", "\n").replace("\n", "\r")
    if text and not text.endswith("\r"):
        text += "\r"
    old_text = setting.text
    engine = setting.engine_dict
    engine["Editor"]["Text"].value = text
    style_run = engine.get("StyleRun")
    if style_run is not None:
        _rebuild_style_runs(style_run, old_text, text)
    paragraph_run = engine.get("ParagraphRun")
    if paragraph_run is not None:
        _rebuild_paragraph_runs(paragraph_run, old_text, text)
    # Keep the legacy Photoshop text block in sync; some readers use it and
    # ``psd_tools``' own ``layer.text`` reads it.
    try:
        legacy = layer._data.text_data.get(b"Txt ")
        if legacy is not None:
            legacy.value = text
    except Exception:  # noqa: BLE001 - block is optional
        logger.debug("Could not update the legacy text block", exc_info=True)


def apply_text_edits(psd, edits: dict[str, str]) -> list[int]:
    """Apply ``{layer_index: new_text}`` to ``psd`` and return the changed indexes."""
    changed: list[int] = []
    for index, layer, setting in iter_text_layers(psd):
        key = str(index)
        if key not in edits:
            continue
        text = edits[key]
        if not isinstance(text, str):
            continue
        if len(text) > MAX_TEXT_LENGTH:
            raise ValueError(
                f"Text of layer {layer.name!r} is longer than {MAX_TEXT_LENGTH}"
            )
        try:
            set_layer_text(layer, setting, text)
            changed.append(index)
        except Exception as exc:  # noqa: BLE001 - report which layer failed
            raise ValueError(
                f"Could not update text layer {layer.name!r}: {exc}"
            ) from exc
    return changed
