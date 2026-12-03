# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""Sheet lens: turns a PDF page or an image, or a region of one, into a picture.

Engineering records are drawn as much as written: plans, sections, schedules
laid out as graphics, scanned stamps. The lens renders in the harness (PyMuPDF,
Pillow), so it works whatever the task container has installed, and returns an
image small enough to send to the model plus the facts needed to measure from
it: source size, region shown, and scale.

Coordinates: `region` is `[left, top, right, bottom]`, either as fractions of
the page (all values <= 1) or in source units (pixels for images, points for
PDF pages).
"""

from __future__ import annotations

import base64
import io
import os
from typing import Any

MAX_SIDE = int(os.environ.get("PLUMB_VIEW_PX", "1568"))
MAX_BYTES = 1_400_000  # above this a PNG is re-encoded as JPEG
MAX_SOURCE_PIXELS = 250_000_000
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp"}


class LensError(ValueError):
  """The file cannot be shown; the message tells the model what to do instead."""


def _region(region: Any, width: float, height: float) -> tuple[float, float, float, float]:
  """Returns the region in source units, clamped to the page."""
  if not region:
    return 0.0, 0.0, float(width), float(height)
  try:
    x0, y0, x1, y1 = (float(v) for v in region)
  except (TypeError, ValueError):
    raise LensError("region is [left, top, right, bottom]") from None
  if max(x0, y0, x1, y1) <= 1.0:
    x0, x1, y0, y1 = x0 * width, x1 * width, y0 * height, y1 * height
  x0, x1 = sorted((max(0.0, min(width, x0)), max(0.0, min(width, x1))))
  y0, y1 = sorted((max(0.0, min(height, y0)), max(0.0, min(height, y1))))
  if x1 - x0 < 1 or y1 - y0 < 1:
    raise LensError("region is empty; give [left, top, right, bottom] with right > left and bottom > top")
  return x0, y0, x1, y1


def _grid(image: Any, box: tuple[float, float, float, float], unit: str) -> Any:
  """Draws labelled gridlines in source coordinates over `image`."""
  from PIL import ImageDraw, ImageFont  # pylint: disable=import-outside-toplevel

  x0, y0, x1, y1 = box
  draw = ImageDraw.Draw(image)
  try:
    font = ImageFont.load_default(size=13)
  except TypeError:  # an older Pillow
    font = ImageFont.load_default()

  def steps(lo: float, hi: float) -> list[float]:
    span = hi - lo
    raw = span / 8
    mag = 10 ** max(0, len(str(int(raw))) - 1) if raw >= 1 else 1
    step = next((m * mag for m in (1, 2, 5, 10) if m * mag >= raw), mag * 10)
    first = (int(lo // step) + 1) * step
    out, v = [], first
    while v < hi:
      out.append(v)
      v += step
    return out

  sx, sy = image.width / (x1 - x0), image.height / (y1 - y0)
  for v in steps(x0, x1):
    px = int((v - x0) * sx)
    draw.line([(px, 0), (px, image.height)], fill=(230, 30, 30), width=1)
    draw.text((px + 2, 2), f"{v:g}", fill=(200, 0, 0), font=font)
  for v in steps(y0, y1):
    py = int((v - y0) * sy)
    draw.line([(0, py), (image.width, py)], fill=(30, 30, 230), width=1)
    draw.text((2, py + 2), f"{v:g}", fill=(0, 0, 200), font=font)
  return image


def _encode(image: Any) -> tuple[bytes, str]:
  """Encodes as PNG, or JPEG when the PNG would be too large to send."""
  if image.mode not in ("RGB", "L"):
    image = image.convert("RGB")
  buf = io.BytesIO()
  image.save(buf, "PNG", optimize=True)
  if buf.tell() <= MAX_BYTES:
    return buf.getvalue(), "image/png"
  for quality in (88, 75, 60):
    buf = io.BytesIO()
    image.convert("RGB").save(buf, "JPEG", quality=quality)
    if buf.tell() <= MAX_BYTES:
      break
  return buf.getvalue(), "image/jpeg"


def render(
    data: bytes, name: str, page: int = 1, region: Any = None, grid: bool = False
) -> tuple[bytes, str, str]:
  """Renders a PDF page or an image.

  Args:
    data: The file's bytes.
    name: Its name (the extension chooses the reader).
    page: 1-based page of a PDF, or frame of a multi-page image.
    region: Optional `[left, top, right, bottom]` to zoom into.
    grid: Whether to overlay gridlines labelled in source coordinates.

  Returns:
    `(image_bytes, mime_type, description)`.

  Raises:
    LensError: If the file cannot be rendered.
  """
  from PIL import Image  # pylint: disable=import-outside-toplevel

  Image.MAX_IMAGE_PIXELS = None  # the size is checked below, before anything is decoded
  ext = os.path.splitext(name)[1].lower()
  page = max(1, int(page or 1))
  if ext == ".pdf" or data[:5] == b"%PDF-":
    import pymupdf  # pylint: disable=import-outside-toplevel

    try:
      doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:  # pylint: disable=broad-except
      raise LensError(f"cannot open as a PDF: {exc}") from None
    if doc.needs_pass:
      raise LensError("the PDF is password-protected")
    if page > doc.page_count:
      raise LensError(f"the PDF has {doc.page_count} page(s)")
    pg = doc[page - 1]
    width, height = pg.rect.width, pg.rect.height
    x0, y0, x1, y1 = _region(region, width, height)
    scale = min(MAX_SIDE / max(x1 - x0, y1 - y0), 8.0)
    clip = pymupdf.Rect(pg.rect.x0 + x0, pg.rect.y0 + y0, pg.rect.x0 + x1, pg.rect.y0 + y1)
    pix = pg.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    words = " ".join(pg.get_text("text", clip=clip).split())
    described = (
        f"page {page} of {doc.page_count}; page size {width:.0f} x {height:.0f} pt"
        f" ({width / 72:.1f} x {height / 72:.1f} in); showing [{x0:.0f}, {y0:.0f}, {x1:.0f}, {y1:.0f}] pt at"
        f" {scale * 72:.0f} dpi ({scale:.2f} image px per pt)"
    )
    if words:
      described += f"\ntext layer in this region: {words[:1200]}{' ...' if len(words) > 1200 else ''}"
    else:
      described += "\n(no text layer in this region: it is drawn or scanned)"
    unit = "pt"
    doc.close()
  elif ext in IMAGE_EXT or ext == "":
    try:
      source = Image.open(io.BytesIO(data))
      frames = getattr(source, "n_frames", 1)
      if page > frames:
        raise LensError(f"the image has {frames} frame(s)")
      if frames > 1:
        source.seek(page - 1)
      width, height = source.size
      if width * height > MAX_SOURCE_PIXELS:
        raise LensError(
            f"the image is {width} x {height} px, too large to open here; with bash, save a reduced copy or cut out"
            " the part you need (PIL or ImageMagick in the container), then view that file"
        )
      x0, y0, x1, y1 = _region(region, width, height)
      box = (int(x0), int(y0), int(round(x1)), int(round(y1)))
      span = max(box[2] - box[0], box[3] - box[1], 1)
      # shrink to fit; enlarge small crops (up to 3x) so fine print is legible
      scale = min(MAX_SIDE / span, 3.0) if span < MAX_SIDE else MAX_SIDE / span
      if abs(scale - 1.0) <= 0.02:
        scale = 1.0
      target = (max(1, round((box[2] - box[0]) * scale)), max(1, round((box[3] - box[1]) * scale)))
      if box == (0, 0, width, height):
        if source.format == "JPEG":
          source.draft("RGB", target)  # the decoder scales down while reading: no full-size bitmap
        image = source
      else:
        image = source.crop(box)
      # Keep large sheets at one byte per pixel until they are small: a bilevel A0 scan is a few kB on disk
      # and gigabytes as RGB.
      if image.mode in ("1", "I;16", "I", "F", "LA"):
        image = image.convert("L")
      elif image.mode not in ("RGB", "L"):
        if image.width * image.height > 40_000_000:
          near = 2 * MAX_SIDE / max(image.size)
          image = image.resize((max(1, round(image.width * near)), max(1, round(image.height * near))), Image.NEAREST)
        image = image.convert("RGB")
    except LensError:
      raise
    except Exception as exc:  # pylint: disable=broad-except
      raise LensError(f"cannot open as an image: {exc}") from None
    if image.size != target:
      image = image.resize(target, Image.LANCZOS)
    described = (
        f"image {width} x {height} px{f', frame {page} of {frames}' if frames > 1 else ''}; showing"
        f" [{x0:.0f}, {y0:.0f}, {x1:.0f}, {y1:.0f}] px at {scale:.2f} image px per source px"
    )
    unit = "px"
  else:
    raise LensError(
        f"view shows PDF pages and images, not {ext} files; convert it first with bash (for example LibreOffice"
        " headless to PDF) and view the result"
    )
  if grid:
    image = _grid(image.convert("RGB"), (x0, y0, x1, y1), unit)
    described += f"\ngridlines are labelled in source {unit} (red: x, blue: y)"
  payload, mime = _encode(image)
  return payload, mime, described


def data_uri(payload: bytes, mime: str) -> str:
  return f"data:{mime};base64,{base64.b64encode(payload).decode()}"
