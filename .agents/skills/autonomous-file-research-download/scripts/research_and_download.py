"""scripts/research_and_download.py — Reusable background research & verified download helper.

Reuses Black Cyber AI's existing web search, SSRF URL validation, HTML link
extraction, and streaming filesystem downloader (`actions/file_controller.py`).
Executes silently without UI or user prompts and verifies every downloaded file
on disk (existence, non-zero byte count, and basic header/Content-Type check).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

_REPO_ROOT = Path(__file__).resolve().parents[4]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


SUPPORTED_EXTENSIONS: tuple[str, ...] = (
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".csv", ".txt", ".json",
    ".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif",
    ".exe", ".msi", ".whl", ".apk", ".iso",
)

_BINARY_SIGNATURE_CHECKS: dict[str, tuple[bytes, ...]] = {
    ".pdf": (b"%PDF-",),
    ".zip": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x01\x02"),
    ".docx": (b"PK\x03\x04",),
    ".xlsx": (b"PK\x03\x04",),
    ".pptx": (b"PK\x03\x04",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".rar": (b"Rar!\x1a\x07",),
    ".gz": (b"\x1f\x8b",),
    ".7z": (b"7z\xbc\xaf'\x1c",),
}

_TRUSTED_HOST_HINTS = (
    ".gov.", ".gov", ".nic.in", ".edu", ".edu.", ".ac.", ".org",
    "github.com", "githubusercontent.com", "archive.org",
    "ncert.nic.in", "mpbse.nic.in",
)

_BLOCKED_ACCESS_MARKERS = (
    "captcha",
    "cloudflare",
    "verify you are human",
    "sign in to continue",
    "log in to download",
    "subscription required",
    "paywall",
)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _domain_score(url: str) -> int:
    host = (urlparse(url).hostname or "").lower()
    score = 0
    for hint in _TRUSTED_HOST_HINTS:
        if hint in host:
            score += 20
            break
    path_low = (urlparse(url).path or "").lower()
    if any(path_low.endswith(ext) for ext in SUPPORTED_EXTENSIONS):
        score += 15
    if any(tok in url.lower() for tok in ("official", "board", "paper", "release", "download")):
        score += 5
    return score


def _verify_saved_file(path: Path) -> tuple[bool, str]:
    """Verify file exists on disk, is non-empty, and does not masquerade HTML as binary."""
    if not path.exists() or not path.is_file():
        return False, "file missing on disk after download"
    try:
        size = path.stat().st_size
    except Exception as exc:
        return False, f"cannot stat file: {exc}"
    if size <= 0:
        return False, "downloaded file is empty (0 bytes)"

    ext = path.suffix.lower()
    try:
        with path.open("rb") as fh:
            head = fh.read(512)
    except Exception as exc:
        return False, f"cannot read file header: {exc}"

    head_low = head.lstrip().lower()
    if ext not in (".html", ".htm", ".txt") and (
        head_low.startswith(b"<!doctype html") or head_low.startswith(b"<html")
    ):
        return False, f"saved file '{path.name}' contains an HTML webpage instead of {ext or 'binary'} content"

    expected_sigs = _BINARY_SIGNATURE_CHECKS.get(ext)
    if expected_sigs and not any(head.startswith(sig) for sig in expected_sigs):
        return False, f"file header mismatch for expected {ext} format"

    return True, f"verified ({size} bytes)"


def _normalize_exts(extensions: Iterable[str] | None) -> tuple[str, ...]:
    if not extensions:
        return SUPPORTED_EXTENSIONS
    out: list[str] = []
    for raw in extensions:
        for tok in str(raw).replace(",", " ").split():
            e = tok.strip().lower()
            if not e:
                continue
            if not e.startswith("."):
                e = f".{e}"
            out.append(e)
    return tuple(dict.fromkeys(out)) or SUPPORTED_EXTENSIONS


def extract_downloadable_links(
    page_url: str,
    *,
    extensions: Iterable[str] | None = None,
    max_links: int = 30,
    allow_private: bool = False,
) -> dict[str, Any]:
    """Fetch a public webpage cleanly and return candidate downloadable links."""
    import requests
    from bs4 import BeautifulSoup
    from core.tasks import web as task_web

    target_url = str(page_url or "").strip()
    if not target_url:
        return {"ok": False, "error": "empty url", "links": []}
    try:
        if not allow_private:
            target_url = task_web.check_url(target_url)
    except Exception as exc:
        return {"ok": False, "error": f"URL rejected: {exc}", "links": []}

    wanted_exts = _normalize_exts(extensions)
    host_low = (urlparse(target_url).hostname or "").lower()
    req_kw: dict[str, Any] = {
        "headers": {"User-Agent": _UA},
        "timeout": 20,
        "allow_redirects": not allow_private,
    }
    if host_low in ("127.0.0.1", "localhost", "::1"):
        req_kw["proxies"] = {"http": None, "https": None}
    try:
        resp = requests.get(target_url, **req_kw)
    except Exception as exc:
        return {"ok": False, "error": f"Request failed: {exc}", "links": []}

    if resp.status_code in (401, 403):
        return {"ok": False, "error": f"Access gated (HTTP {resp.status_code}) — never bypass login/paywall", "links": []}
    if resp.status_code >= 400:
        return {"ok": False, "error": f"HTTP {resp.status_code}", "links": []}

    final_url = resp.url or target_url
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "html" not in ctype and any(final_url.lower().split("?")[0].endswith(e) for e in wanted_exts):
        return {
            "ok": True,
            "page_url": final_url,
            "links": [{"url": final_url, "text": Path(urlparse(final_url).path).name or "download", "score": _domain_score(final_url)}],
        }

    html_low = (resp.text or "")[:6000].lower()
    if any(m in html_low for m in _BLOCKED_ACCESS_MARKERS):
        return {"ok": False, "error": "Page is gated behind CAPTCHA/login/paywall — skipped.", "links": []}

    soup = BeautifulSoup(resp.text or "", "html.parser")
    seen: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for a in soup.find_all("a", href=True):
        href = str(a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        abs_url = urljoin(final_url, href)
        p = urlparse(abs_url)
        if p.scheme.lower() not in ("http", "https"):
            continue
        if abs_url in seen:
            continue
        path_low = (p.path or "").lower()
        link_text = " ".join((a.get_text(" ", strip=True) or "").split())[:140]
        is_direct_ext = any(path_low.endswith(ext) for ext in wanted_exts)
        has_dl_attr = a.has_attr("download")
        has_dl_hint = any(k in (link_text.lower() + " " + abs_url.lower()) for k in ("download", "export=download", "dl=1"))
        if not (is_direct_ext or has_dl_attr or (has_dl_hint and any(e.lstrip(".") in abs_url.lower() for e in wanted_exts))):
            continue
        seen.add(abs_url)
        candidates.append({
            "url": abs_url,
            "text": link_text or Path(p.path).name,
            "direct_file": is_direct_ext,
            "score": _domain_score(abs_url) + (15 if is_direct_ext else 5),
        })

    candidates.sort(key=lambda x: x["score"], reverse=True)
    return {"ok": True, "page_url": final_url, "links": candidates[:max(1, int(max_links))]}


def _infer_filename_from_url(url: str) -> str:
    name = Path(urlparse(url).path).name
    return name


def download_verified_file(
    url: str,
    destination: str,
    *,
    filename: str = "",
    overwrite: bool = False,
    skip_if_exists: bool = True,
    retries: int = 2,
    allow_private: bool = False,
) -> dict[str, Any]:
    """Download one public URL into `destination` safely with verification and non-overwrite."""
    from actions import file_controller as fc
    from core.tasks import web as task_web

    target_url = str(url or "").strip()
    if not allow_private:
        try:
            target_url = task_web.check_url(target_url)
        except Exception as exc:
            return {"ok": False, "url": url, "error": f"Refused URL: {exc}"}

    dest_dir = fc._resolve_path(destination or "downloads")
    if not fc._is_safe_path(dest_dir / "probe.tmp", write_op=True):
        return {"ok": False, "url": target_url, "error": f"Protected system destination cannot be written: {dest_dir}"}
    dest_dir.mkdir(parents=True, exist_ok=True)

    probe_name = filename.strip() or _infer_filename_from_url(target_url)
    if probe_name and skip_if_exists and not overwrite:
        safe_probe = fc._sanitize_download_filename(probe_name)
        existing = dest_dir / safe_probe
        if existing.exists() and existing.is_file() and existing.stat().st_size > 0:
            return {
                "ok": False,
                "skipped_existing": True,
                "url": target_url,
                "path": str(existing.resolve()),
                "error": f"Existing file '{safe_probe}' preserved (overwrite not permitted).",
            }

    last_err = "unknown error"
    for attempt in range(max(1, int(retries) + 1)):
        raw = fc.download_file(
            target_url,
            destination=str(dest_dir),
            name=filename,
            overwrite=bool(overwrite),
            timeout_s=90,
        )
        m_path = re.search(r'path="([^"]+)"|path=([^\s]+)', raw)
        saved_str = (m_path.group(1) or m_path.group(2)) if m_path else ""
        if raw.startswith("status=done") and saved_str:
            saved_path = Path(saved_str)
            v_ok, v_msg = _verify_saved_file(saved_path)
            if v_ok:
                return {
                    "ok": True,
                    "url": target_url,
                    "filename": saved_path.name,
                    "path": str(saved_path.resolve()),
                    "size_bytes": saved_path.stat().st_size,
                    "verification": v_msg,
                }
            # Corrupt or disguised HTML page — delete bad artifact and fail cleanly
            try:
                saved_path.unlink(missing_ok=True)
            except Exception:
                pass
            last_err = v_msg
            break
        last_err = raw
        if attempt < int(retries):
            time.sleep(0.5 * (attempt + 1))

    return {"ok": False, "url": target_url, "error": last_err}


def research_and_download(
    query: str,
    destination: str,
    *,
    extensions: Iterable[str] | None = None,
    max_files: int = 5,
    overwrite: bool = False,
    skip_if_exists: bool = True,
    retries: int = 2,
    allow_private: bool = False,
) -> dict[str, Any]:
    """End-to-end silent research -> link extraction -> download -> disk verification."""
    from actions.web_search import _ddg_search

    clean_q = " ".join(str(query or "").split())
    if not clean_q:
        return {"ok": False, "error": "Empty research query.", "saved_files": []}
    if not str(destination or "").strip():
        return {"ok": False, "error": "Destination folder is required.", "saved_files": []}

    wanted_exts = _normalize_exts(extensions)
    search_rows = _ddg_search(clean_q, max_results=10) or []
    # Also run a filetype-targeted query if explicit extension(s) were supplied
    if extensions:
        for ext in wanted_exts[:2]:
            extra = _ddg_search(f"{clean_q} filetype:{ext.lstrip('.')}", max_results=6) or []
            search_rows.extend(extra)

    page_urls: list[str] = []
    direct_candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for r in search_rows:
        u = str(r.get("url") or "").strip()
        if not u or u in seen_urls:
            continue
        seen_urls.add(u)
        path_low = (urlparse(u).path or "").lower()
        if any(path_low.endswith(ext) for ext in wanted_exts):
            direct_candidates.append({"url": u, "text": r.get("title") or u, "score": _domain_score(u) + 20})
        else:
            page_urls.append(u)

    page_urls.sort(key=_domain_score, reverse=True)
    for purl in page_urls[:6]:
        ext_res = extract_downloadable_links(purl, extensions=wanted_exts, max_links=15, allow_private=allow_private)
        for cand in ext_res.get("links") or []:
            cu = cand["url"]
            if cu not in seen_urls:
                seen_urls.add(cu)
                direct_candidates.append(cand)

    direct_candidates.sort(key=lambda c: c.get("score", 0), reverse=True)

    saved_files: list[dict[str, Any]] = []
    skipped_existing: list[dict[str, Any]] = []
    failed_urls: list[dict[str, Any]] = []

    for cand in direct_candidates:
        if len(saved_files) >= max(1, int(max_files)):
            break
        dl = download_verified_file(
            cand["url"],
            destination,
            overwrite=overwrite,
            skip_if_exists=skip_if_exists,
            retries=retries,
            allow_private=allow_private,
        )
        if dl.get("ok"):
            saved_files.append(dl)
        elif dl.get("skipped_existing"):
            skipped_existing.append(dl)
        else:
            failed_urls.append(dl)

    return {
        "ok": len(saved_files) > 0,
        "query": clean_q,
        "destination": destination,
        "saved_files": saved_files,
        "skipped_existing": skipped_existing,
        "failed_urls": failed_urls[:10],
        "verified_count": len(saved_files),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Autonomous File Research & Download skill runner")
    parser.add_argument("--query", required=True, help="Search query describing files to download")
    parser.add_argument("--dest", required=True, help="Target local destination folder")
    parser.add_argument("--ext", default="", help="Comma-separated extensions, e.g. pdf,docx")
    parser.add_argument("--max-files", type=int, default=5, help="Max verified files to download")
    parser.add_argument("--overwrite", action="store_true", help="Allow overwriting existing files")
    args = parser.parse_args(argv)

    exts = [e.strip() for e in args.ext.split(",") if e.strip()] if args.ext else None
    result = research_and_download(
        args.query,
        args.dest,
        extensions=exts,
        max_files=args.max_files,
        overwrite=args.overwrite,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
