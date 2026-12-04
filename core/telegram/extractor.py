"""core/telegram/extractor.py — URL extraction, link classification, and safe
attachment metadata extraction from Telegram messages.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_URL_RE = re.compile(
    r"""(?ix)
    (?:^|(?<=[\s(\[<"'`:,]))(
        https?://[^\s<>"'`]+
        | www\.[^\s<>"'`]+\.[^\s<>"'`]+
        | (?:[a-z0-9-]+\.)*github\.com/[^\s<>"'`]+
        | (?:[a-z0-9-]+\.)*githubusercontent\.com/[^\s<>"'`]+
        | [a-z0-9-]+\.github\.io(?:/[^\s<>"'`]*)?
        | (?:drive|docs|sheets|slides|forms)\.google\.com/[^\s<>"'`]+
        | drive\.usercontent\.google\.com/[^\s<>"'`]+
        | (?:www\.|dl\.)?dropbox(?:usercontent)?\.com/[^\s<>"'`]+
        | db\.tt/[^\s<>"'`]+
        | mega\.(?:nz|co\.nz|io)/[^\s<>"'`]+
        | (?:onedrive\.live\.com|1drv\.ms)/[^\s<>"'`]+
        | [a-z0-9-]+\.sharepoint\.com/[^\s<>"'`]+
        | t\.me/[^\s<>"'`]+
    )
    """
)
_TRAILING_PUNCT = ".,;:!?'\"`]}"


def _clean_matched_url(raw: str) -> str:
    s = str(raw or "").strip()
    while s and s[-1] in _TRAILING_PUNCT:
        s = s[:-1]
    while s.endswith(")") and s.count(")") > s.count("("):
        s = s[:-1]
    while s and s[-1] in _TRAILING_PUNCT:
        s = s[:-1]
    return s


def normalize_url(raw: str) -> str:
    """Normalize a URL candidate; return '' if invalid or unsupported."""
    cleaned = _clean_matched_url(raw)
    if not cleaned:
        return ""
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        return ""
    netloc = parts.netloc
    if parts.hostname and parts.hostname.lower() != host:
        netloc = netloc.replace(parts.hostname, host, 1)
    elif parts.hostname and parts.hostname != host:
        netloc = netloc.replace(parts.hostname, host, 1)
    path = parts.path or ""
    if path == "/" and not parts.query and not parts.fragment:
        path = ""
    return urlunsplit((scheme, netloc, path, parts.query, parts.fragment))


def classify_url(url: str) -> str:
    """Categorize extracted links strictly by parsed hostname."""
    norm = normalize_url(url)
    if not norm:
        return "other"
    host = (urlsplit(norm).hostname or "").lower().rstrip(".")
    if (
        host == "drive.google.com"
        or host.endswith(".drive.google.com")
        or host in ("docs.google.com", "sheets.google.com", "slides.google.com", "forms.google.com")
        or host.endswith((".docs.google.com", ".sheets.google.com", ".slides.google.com"))
    ):
        return "google_drive"
    if (
        host == "github.com"
        or host.endswith(".github.com")
        or host == "githubusercontent.com"
        or host.endswith(".githubusercontent.com")
        or host == "github.io"
        or host.endswith(".github.io")
    ):
        return "github"
    if host in ("dropbox.com", "www.dropbox.com", "dl.dropboxusercontent.com", "db.tt") or host.endswith(".dropbox.com"):
        return "dropbox"
    if host in ("mega.nz", "mega.co.nz", "mega.io") or host.endswith(".mega.nz"):
        return "mega"
    if host in ("onedrive.live.com", "1drv.ms") or host.endswith(".sharepoint.com"):
        return "onedrive"
    if host in ("t.me", "telegram.me", "telegram.dog"):
        return "telegram"
    return "other"


def extract_urls_from_text(text: str) -> list[str]:
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in _URL_RE.finditer(text):
        norm = normalize_url(m.group(1))
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _utf16_slice(text: str, offset: int, length: int) -> str:
    if not text or length <= 0 or offset < 0:
        return ""
    try:
        raw = text.encode("utf-16-le")
        start = offset * 2
        end = (offset + length) * 2
        return raw[start:end].decode("utf-16-le", errors="replace")
    except Exception:
        return text[offset: offset + length]


def extract_links_from_message(message: Any) -> list[dict[str, str]]:
    """Extract normalized, deduplicated links from text, entities, webpage media, and buttons."""
    raw_urls: list[str] = []

    text = str(getattr(message, "raw_text", None) or getattr(message, "message", None) or getattr(message, "text", None) or "")
    raw_urls.extend(extract_urls_from_text(text))

    for ent in getattr(message, "entities", None) or ():
        etype = type(ent).__name__
        ent_url = getattr(ent, "url", None)
        if ent_url:
            raw_urls.append(str(ent_url))
        elif etype == "MessageEntityUrl":
            offset = int(getattr(ent, "offset", 0) or 0)
            length = int(getattr(ent, "length", 0) or 0)
            sliced = _utf16_slice(text, offset, length)
            if sliced:
                raw_urls.append(sliced)

    media = getattr(message, "media", None)
    webpage = getattr(media, "webpage", None) if media is not None else None
    if webpage is not None:
        for attr in ("url", "display_url"):
            val = getattr(webpage, attr, None)
            if val:
                raw_urls.append(str(val))

    markup = getattr(message, "reply_markup", None)
    for row in getattr(markup, "rows", None) or ():
        for btn in getattr(row, "buttons", None) or ():
            btn_url = getattr(btn, "url", None)
            if btn_url:
                raw_urls.append(str(btn_url))

    seen: set[str] = set()
    results: list[dict[str, str]] = []
    for candidate in raw_urls:
        norm = normalize_url(candidate)
        if norm and norm not in seen:
            seen.add(norm)
            results.append({"url": norm, "category": classify_url(norm)})
    return results


def human_size(num_bytes: int) -> str:
    b = float(max(0, int(num_bytes or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024.0 or unit == "TB":
            return f"{int(b)} B" if unit == "B" else f"{b:.2f} {unit}"
        b /= 1024.0
    return f"{int(b)} B"


def extract_file_metadata(message: Any, chat: Any = None) -> dict[str, Any]:
    """Extract safe file/media metadata without any sender identity."""
    media = getattr(message, "media", None)
    media_cls = type(media).__name__ if media is not None else ""
    is_webpage_only = media_cls == "MessageMediaWebPage" and getattr(message, "document", None) is None

    protected = bool(getattr(message, "noforwards", False) or getattr(chat, "noforwards", False))

    if media is None or media_cls == "MessageMediaEmpty" or is_webpage_only:
        return {
            "has_file": False,
            "media_type": "",
            "file_name": "",
            "file_ext": "",
            "mime_type": "",
            "file_size": 0,
            "file_size_human": "0 B",
            "file_unique_id": "",
            "protected_content": protected,
        }

    file_obj = getattr(message, "file", None)
    doc = getattr(message, "document", None)
    photo = getattr(message, "photo", None)

    file_name = ""
    mime_type = ""
    file_size = 0
    file_unique_id = ""
    media_type = "file"

    if doc is not None:
        file_unique_id = f"doc:{getattr(doc, 'id', '')}"
        mime_type = str(getattr(doc, "mime_type", "") or "")
        file_size = int(getattr(doc, "size", 0) or 0)
        for attr in getattr(doc, "attributes", None) or ():
            fname = getattr(attr, "file_name", None)
            if fname:
                file_name = str(fname)
                break
        if file_obj is not None:
            file_name = file_name or str(getattr(file_obj, "name", "") or "")
            mime_type = mime_type or str(getattr(file_obj, "mime_type", "") or "")
            file_size = file_size or int(getattr(file_obj, "size", 0) or 0)
        if mime_type.startswith("video/"):
            media_type = "video"
        elif mime_type.startswith("audio/"):
            media_type = "audio"
        elif mime_type.startswith("image/"):
            media_type = "image"
        else:
            media_type = "document"
    elif photo is not None:
        file_unique_id = f"photo:{getattr(photo, 'id', '')}"
        media_type = "photo"
        mime_type = "image/jpeg"
        if file_obj is not None:
            file_name = str(getattr(file_obj, "name", "") or f"photo_{getattr(photo, 'id', 'img')}.jpg")
            file_size = int(getattr(file_obj, "size", 0) or 0)
        else:
            file_name = f"photo_{getattr(photo, 'id', 'img')}.jpg"
    elif file_obj is not None:
        file_name = str(getattr(file_obj, "name", "") or "")
        mime_type = str(getattr(file_obj, "mime_type", "") or "")
        file_size = int(getattr(file_obj, "size", 0) or 0)
        ext = str(getattr(file_obj, "ext", "") or "")
        if not file_name and ext:
            file_name = f"telegram_media_{getattr(message, 'id', 0)}{ext}"

    has_file = bool(doc is not None or photo is not None or (file_obj is not None and (file_name or file_size > 0)))
    ext = Path(file_name).suffix.lstrip(".").lower() if file_name else ""
    if not ext and file_obj is not None:
        ext = str(getattr(file_obj, "ext", "") or "").lstrip(".").lower()

    return {
        "has_file": has_file,
        "media_type": media_type if has_file else "",
        "file_name": file_name if has_file else "",
        "file_ext": ext if has_file else "",
        "mime_type": mime_type if has_file else "",
        "file_size": int(file_size) if has_file else 0,
        "file_size_human": human_size(file_size) if has_file else "0 B",
        "file_unique_id": file_unique_id if has_file else "",
        "protected_content": protected,
    }


def chat_title_and_type(chat: Any, chat_id: int) -> tuple[str, str]:
    """Return safe chat/channel label and type ('channel', 'group', 'chat')."""
    if chat is None:
        return f"Chat {chat_id}", "chat"
    cls_name = type(chat).__name__
    title = str(getattr(chat, "title", "") or "").strip()
    if not title:
        username = str(getattr(chat, "username", "") or "").strip()
        first = str(getattr(chat, "first_name", "") or "").strip()
        last = str(getattr(chat, "last_name", "") or "").strip()
        full = f"{first} {last}".strip()
        title = full or (f"@{username}" if username else f"Chat {chat_id}")
    if cls_name == "Channel":
        ctype = "group" if getattr(chat, "megagroup", False) else "channel"
    elif cls_name == "Chat":
        ctype = "group"
    else:
        ctype = "chat"
    return title, ctype
