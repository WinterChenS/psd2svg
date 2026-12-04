import base64
import io
import logging
import os

from PIL import Image

logger = logging.getLogger(__name__)


def encode_image(image: Image.Image, format: str = "WEBP") -> bytes:
    """Encode a PIL image to bytes in the specified format.

    For JPEG format, RGBA images are automatically converted to RGB with a
    white background.
    """
    # Convert RGBA to RGB for JPEG format (JPEG doesn't support alpha)
    if format.upper() == "JPEG" and image.mode == "RGBA":
        rgb_image = Image.new("RGB", image.size, (255, 255, 255))
        rgb_image.paste(image, mask=image.split()[3])  # Use alpha as mask
        image = rgb_image

    with io.BytesIO() as output:
        image.save(output, format=format.upper(), **_encode_options(format))
        return output.getvalue()


def _encode_options(format: str) -> dict:
    """Tune encoder effort for the webp/jpeg formats.

    WebP's default effort (method=4) spends most of a large document's
    conversion time for a few percent of size, and psd2svg waits for it
    synchronously. ``PSD2SVG_WEBP_EFFORT`` trades that back: 0-6 map to libwebp
    methods, higher values fall through to the library default.
    """
    name = format.upper()
    if name == "WEBP":
        effort = os.environ.get("PSD2SVG_WEBP_EFFORT", "0").strip()
        try:
            method = int(effort)
        except ValueError:
            return {}
        if 0 <= method <= 6:
            quality = os.environ.get("PSD2SVG_WEBP_QUALITY")
            options: dict = {"method": method}
            if quality:
                try:
                    options["quality"] = max(1, min(100, int(quality)))
                except ValueError:
                    pass
            return options
    return {}


def encode_data_uri(image: Image.Image, format: str = "WEBP") -> str:
    """Encode a PIL image as a base64 data URI.

    For JPEG format, RGBA images are automatically converted to RGB with a
    white background.
    """
    image_bytes = encode_image(image, format)
    base64_data = base64.b64encode(image_bytes).decode("utf-8")
    return f"data:image/{format.lower()};base64,{base64_data}"


def decode_image(data: bytes, mode: str | None = None) -> Image.Image:
    """Decode image data from bytes to a PIL image."""
    with io.BytesIO(data) as input:
        image = Image.open(input)
        image.load()
    if mode is not None:
        return image.convert(mode)
    return image


def decode_data_uri(data_uri: str, mode: str | None = None) -> Image.Image:
    """Decode a base64 data URI to a PIL image."""
    _, base64_data = data_uri.split(",", 1)
    data = base64.b64decode(base64_data)
    return decode_image(data, mode)


def save_image(image: Image.Image, filepath: str, image_format: str) -> None:
    """Save a PIL Image to file, with JPEG conversion if needed.

    Args:
        image: PIL Image to save.
        filepath: Output file path.
        image_format: Image format (e.g., 'JPEG', 'PNG', 'WEBP').

    Note:
        JPEG doesn't support alpha channel, so RGBA images are converted
        to RGB with a white background.
    """
    if image_format.upper() == "JPEG" and image.mode == "RGBA":
        # Create white background and paste image on it
        rgb_image = Image.new("RGB", image.size, (255, 255, 255))
        rgb_image.paste(image, mask=image.split()[3])  # Use alpha as mask
        rgb_image.save(filepath, format=image_format.upper())
    else:
        image.save(
            filepath, format=image_format.upper(), **_encode_options(image_format)
        )
