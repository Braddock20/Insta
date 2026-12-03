"""Status posts.

A status is one line of text — "Shipping today", "Back on Monday" — that
the business wants on Instagram without opening the app. The bot draws it
onto a card and publishes it.

The card is 1080x1920, the shape of a story. The background is the
template image when one is configured and a brand gradient when it is not.
The text is wrapped and centred, with the handle along the bottom.

No font package is needed: Pillow ships one, so a slim container without
any fonts still renders a readable card. Emoji do not appear in the
bundled font — point status.font at a font that has them.
"""

from __future__ import annotations

import time
from pathlib import Path

from . import log

log = log.get(__name__)

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover - Pillow comes with instagrapi
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]


def hex_color(value: str, fallback=(255, 255, 255)) -> tuple[int, int, int]:
    """A hex colour as a tuple. Anything unreadable falls back."""
    text = str(value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        return fallback
    try:
        return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
    except ValueError:
        return fallback


class StatusPoster:
    """Draws a status onto a card and publishes it."""

    def __init__(self, client, cfg, store=None, guardrails=None, risk=None):
        self.client = client
        self.cfg = cfg
        self.store = store
        self.guardrails = guardrails
        self.risk = risk

    # ------------------------------------------------------------- settings
    def _num(self, path: str, default: float) -> float:
        try:
            return float(self.cfg.get(path, default) or default)
        except (TypeError, ValueError):
            return default

    def _font(self, size: int):
        """A font at the given size.

        The bundled Pillow font is the fallback, so the card renders on a
        container that has no fonts installed at all.
        """
        path = str(self.cfg.get("status.font", "") or "").strip()
        if path and Path(path).expanduser().is_file():
            try:
                return ImageFont.truetype(str(Path(path).expanduser()), int(size))
            except Exception as exc:  # noqa: BLE001
                log.warning("could not load the font %s: %s", path, exc)
        try:
            return ImageFont.load_default(size=int(size))
        except TypeError:
            return ImageFont.load_default()

    def _folder(self) -> Path:
        folder = str(self.cfg.get("status.folder", "state/status") or "state/status")
        root = getattr(self.cfg, "root", None)
        path = Path(folder).expanduser()
        if not path.is_absolute() and root is not None:
            path = Path(root) / path
        return path

    # -------------------------------------------------------------- drawing
    def _background(self, width: int, height: int, template: str = "") -> "Image.Image":
        """The card background: the template image, or a brand gradient."""
        candidate = Path(str(template)).expanduser() if template else None
        if candidate is None or not candidate.is_file():
            configured = str(self.cfg.get("status.template", "") or "").strip()
            if configured:
                candidate = Path(configured).expanduser()
                if not candidate.is_absolute():
                    root = getattr(self.cfg, "root", None)
                    if root is not None:
                        candidate = Path(root) / candidate

        if candidate is not None and candidate.is_file():
            try:
                image = Image.open(candidate).convert("RGB")
                src_w, src_h = image.size
                scale = max(width / max(1, src_w), height / max(1, src_h))
                resized = image.resize(
                    (max(1, int(src_w * scale)), max(1, int(src_h * scale))),
                    Image.LANCZOS,
                )
                left = (resized.width - width) // 2
                top = (resized.height - height) // 2
                return resized.crop((left, top, left + width, top + height))
            except Exception as exc:  # noqa: BLE001
                log.warning("could not use the status template %s: %s", candidate, exc)

        top_color = hex_color(self.cfg.get("status.bg", "#111827"), (17, 24, 39))
        bottom_color = hex_color(self.cfg.get("status.bg2", "#1f2937"), (31, 41, 55))
        image = Image.new("RGB", (width, height), top_color)
        draw = ImageDraw.Draw(image)
        for y in range(height):
            ratio = y / max(1, height - 1)
            draw.line(
                [(0, y), (width, y)],
                fill=tuple(
                    int(top_color[i] + (bottom_color[i] - top_color[i]) * ratio)
                    for i in range(3)
                ),
            )
        return image

    def _wrap(self, draw, text: str, font, max_width: int) -> list[str]:
        """Break the text into lines that fit the width."""
        lines: list[str] = []
        for paragraph in str(text or "").splitlines() or [""]:
            words = paragraph.split()
            if not words:
                lines.append("")
                continue
            current = ""
            for word in words:
                candidate = f"{current} {word}".strip()
                if not current or draw.textlength(candidate, font=font) <= max_width:
                    current = candidate
                else:
                    lines.append(current)
                    current = word
            lines.append(current)
        return lines

    def _fit(self, draw, text: str, max_width: int, max_height: int):
        """The largest font size at which the text still fits."""
        biggest = int(self._num("status.max_font_size", 92))
        smallest = int(self._num("status.min_font_size", 28))
        font = self._font(smallest)
        lines = self._wrap(draw, text, font, max_width)
        line_height = smallest
        for size in range(biggest, smallest - 1, -4):
            font = self._font(size)
            lines = self._wrap(draw, text, font, max_width)
            try:
                bbox = font.getbbox("Ag")
                line_height = int((bbox[3] - bbox[1]) * 1.45) or size
            except Exception:  # noqa: BLE001
                line_height = int(size * 1.45)
            if len(lines) * line_height <= max_height:
                break
        return font, lines, line_height

    def render(self, text: str, template: str = "") -> Path:
        """Draw the status text onto a card and return the file path."""
        if Image is None:
            raise RuntimeError("Pillow is not installed, so the card cannot be drawn")

        width = int(self._num("status.width", 1080))
        height = int(self._num("status.height", 1920))
        margin = int(width * 0.09)

        image = self._background(width, height, template)
        draw = ImageDraw.Draw(image)
        font, lines, line_height = self._fit(
            draw, text, width - margin * 2, height - margin * 3
        )

        colour = hex_color(self.cfg.get("status.fg", "#ffffff"), (255, 255, 255))
        total = len(lines) * line_height
        y = max(margin, (height - total) // 2)
        for line in lines:
            span = draw.textlength(line, font=font)
            draw.text(((width - span) / 2, y), line, font=font, fill=colour)
            y += line_height

        footer = str(self.cfg.get("status.footer", "") or "").strip()
        if footer:
            accent = hex_color(self.cfg.get("status.accent", "#f59e0b"), (245, 158, 11))
            ffont = self._font(max(20, int(width * 0.042)))
            span = draw.textlength(footer, font=ffont)
            draw.text(
                ((width - span) / 2, height - margin - int(width * 0.03)),
                footer,
                font=ffont,
                fill=accent,
            )

        folder = self._folder()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"status-{int(time.time())}.jpg"
        image.save(path, "JPEG", quality=92)
        self._trim(folder)
        return path

    def _trim(self, folder: Path, keep: int = 50) -> None:
        """Keep the card folder small — it is a work area, not a gallery."""
        try:
            files = sorted(folder.glob("status-*.jpg"))
            for old in files[:-keep]:
                old.unlink()
        except Exception as exc:  # noqa: BLE001
            log.debug("could not trim the status folder: %s", exc)

    # ------------------------------------------------------------ publishing
    def publish(self, text: str, target: str = "", caption: str = "") -> dict:
        """Render the status and publish it.

        The target is "story" (the default), "feed" or "both". A story is
        what a status usually is: it lives for a day and needs no caption.
        """
        text = " ".join(str(text or "").split())
        if not text:
            return {"error": "there is no text to post"}

        target = str(target or self.cfg.get("status.target", "story") or "story").lower()
        if target not in ("story", "feed", "both"):
            target = "story"

        caption = caption or str(self.cfg.get("status.caption", "") or "")
        path = self.render(text)
        result: dict = {
            "path": str(path),
            "text": text,
            "target": target,
            "story": "",
            "feed": "",
            "error": "",
        }

        if self.guardrails is not None:
            decision = self.guardrails.check_action("status_post", target=path.name)
            if not decision.allowed:
                result["error"] = decision.reason
                return result

        if self.risk is not None:
            decision = self.risk.check_visible("status_post", target=path.name)
            if not decision.allowed:
                result["error"] = decision.reason
                return result

        if target in ("story", "both"):
            try:
                pk = self.client.publish_story(str(path), caption)
                result["story"] = str(pk or "")
            except Exception as exc:  # noqa: BLE001
                result["error"] = f"the story upload failed: {exc}"
                log.warning("the story upload failed: %s", exc)

        if target in ("feed", "both") and not result["error"]:
            try:
                media = self.client.publish_photo(str(path), caption)
                result["feed"] = media.url if media else ""
            except Exception as exc:  # noqa: BLE001
                result["error"] = f"the post upload failed: {exc}"
                log.warning("the post upload failed: %s", exc)

        if result["story"] or result["feed"]:
            if self.guardrails is not None:
                self.guardrails.record_action(
                    "status_post", target=path.name, detail=target
                )
            if self.risk is not None:
                self.risk.record_visible("status_post", target=path.name, detail=target)
        elif not result["error"]:
            result["error"] = "the upload failed"

        return result
