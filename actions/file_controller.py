import hashlib
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

from core import outcome

try:
    import send2trash
    _SEND2TRASH = True
except ImportError:
    _SEND2TRASH = False

from core.undo import push_undo

_OS = platform.system()  # "Windows" | "Darwin" | "Linux"

# Undo keeps a file's previous contents in memory so `write` can be reversed.
# Above this size it does not — a 200 MB log would sit in RAM for the rest of
# the session to protect an edit nobody is going to take back.
_UNDO_CONTENT_LIMIT = 1_000_000


def _undo_move(src: Path, dst: Path):
    """Reverse of a move: put it back where it came from."""
    def _fn():
        if not dst.exists():
            return f"'{dst.name}' is no longer there — nothing moved back."
        src.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dst), str(src))
        return f"'{src.name}' is back in {src.parent.name}/."
    return _fn


def _undo_create(target: Path):
    """Reverse of a create: remove what we made — and only if we still made it.

    Deliberately refuses to touch a directory that has since been filled: the
    undo for 'create a folder' is not 'delete whatever ended up in it'."""
    def _fn():
        if not target.exists():
            return f"'{target.name}' is already gone."
        if target.is_dir():
            if any(target.iterdir()):
                return (f"'{target.name}' is not empty any more — "
                        f"leaving it alone rather than deleting your files.")
            target.rmdir()
        else:
            target.unlink()
        return f"Removed '{target.name}'."
    return _fn


def _undo_write(target: Path, previous: str | None):
    """Reverse of a write: restore the old contents, or remove a file that did
    not exist before the write created it."""
    def _fn():
        if previous is None:
            if target.exists():
                target.unlink()
                return f"Removed '{target.name}' — it did not exist before."
            return f"'{target.name}' is already gone."
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(previous, encoding="utf-8")
        return f"Restored the previous contents of '{target.name}'."
    return _fn


def _restore_from_trash(original: Path) -> str:
    """Best-effort undelete.

    delete_file uses send2trash, which is the right call: the file lands in the
    Recycle Bin / Trash where the person can also find it themselves. Getting it
    back out again is shell work and only reliable on Windows, where pywin32 is
    already a dependency. Everywhere else this says where the file is instead of
    pretending it failed — the file is not lost either way."""
    if _OS == "Windows":
        try:
            import win32com.client
            shell = win32com.client.Dispatch("Shell.Application")
            bin_folder = shell.NameSpace(10)      # ssfBITBUCKET
            for item in bin_folder.Items():
                if str(bin_folder.GetDetailsOf(item, 1)).strip().lower() == \
                        str(original.parent).strip().lower():
                    if str(item.Name).strip().lower() == original.name.strip().lower():
                        item.InvokeVerb("UNDELETE")
                        return f"'{original.name}' restored from the Recycle Bin."
        except Exception as e:
            print(f"[file] Recycle Bin restore failed: {e}")
    return (f"'{original.name}' is in the Recycle Bin — I could not pull it back "
            f"automatically, but it is there and can be restored by hand.")


def _protected_system_roots() -> list[Path]:
    """Core OS directories that must never be overwritten or deleted automatically."""
    if _OS == "Windows":
        windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
        sys_drive = Path(os.environ.get("SystemDrive", "C:") + "\\")
        return [
            windir,
            sys_drive / "Program Files",
            sys_drive / "Program Files (x86)",
            sys_drive / "ProgramData" / "Microsoft",
            sys_drive / "Recovery",
            sys_drive / "System Volume Information",
            sys_drive / "$Recycle.Bin",
        ]
    return [
        Path("/System"), Path("/usr"), Path("/bin"), Path("/sbin"),
        Path("/lib"), Path("/lib64"), Path("/etc"), Path("/boot"),
        Path("/dev"), Path("/proc"), Path("/sys"),
    ]


def _is_bare_drive_root(resolved: Path) -> bool:
    return resolved.parent == resolved


def _is_safe_path(target: Path, *, write_op: bool = False) -> bool:
    """Permit normal user operations across local drives/folders while protecting OS cores."""
    try:
        raw_str = str(target)
        if raw_str.startswith("\\\\.\\") or raw_str.startswith("\\\\?\\GLOBALROOT"):
            return False
        resolved = target.resolve()
        if write_op and _is_bare_drive_root(resolved):
            return False
        for sys_root in _protected_system_roots():
            try:
                sr = sys_root.resolve()
                if resolved == sr or resolved.is_relative_to(sr):
                    return False if write_op or resolved == sr else True
            except Exception:
                continue
        return True
    except Exception:
        return False

def _get_desktop() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DESKTOP_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Desktop"

def _get_downloads() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DOWNLOAD_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Downloads"

def _get_documents() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_DOCUMENTS_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Documents"

def _get_pictures() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_PICTURES_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Pictures"

def _get_music() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_MUSIC_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Music"

def _get_videos() -> Path:
    if _OS == "Linux":
        xdg = os.environ.get("XDG_VIDEOS_DIR", "")
        if xdg and Path(xdg).exists():
            return Path(xdg)
    return Path.home() / "Videos"


def _resolve_path(raw: str) -> Path:
    shortcuts: dict[str, Path] = {
        "desktop":   _get_desktop(),
        "downloads": _get_downloads(),
        "documents": _get_documents(),
        "pictures":  _get_pictures(),
        "music":     _get_music(),
        "videos":    _get_videos(),
        "home":      Path.home(),
    }
    raw   = raw.strip().strip('"').strip("'")
    lower = raw.lower()
    if lower in shortcuts:
        return shortcuts[lower]

    # "desktop/notes/a.md" and "desktop\notes\a.md" — a shortcut followed by a
    # sub-path.  Without this branch the whole string falls through to the
    # relative-path return below and is resolved against the process CWD instead
    # of the real Desktop: an "Access denied" when the project lives outside the
    # home directory, or — worse — a silent write into a stray "desktop" folder
    # inside the project when it lives inside it.
    head, sep, rest = raw.replace("\\", "/").partition("/")
    if sep and head.lower() in shortcuts:
        rest = rest.strip("/")
        return shortcuts[head.lower()] / rest if rest else shortcuts[head.lower()]

    return Path(raw).expanduser()

def _format_size(b: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} TB"

def _safe_trash(target: Path) -> str:

    if not _SEND2TRASH:
        return (
            "send2trash is not installed. "
            "Run: pip install send2trash — "
            "Permanent deletion is disabled for safety."
        )
    send2trash.send2trash(str(target))
    return f"Moved to Trash: {target.name}"


def list_files(path: str = "desktop", show_hidden: bool = False) -> str:
    try:
        target = _resolve_path(path)
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Path not found: {target}"
        if not target.is_dir():
            return f"Not a directory: {target}"

        items = []
        for item in sorted(target.iterdir()):
            if not show_hidden and item.name.startswith("."):
                continue
            if item.is_dir():
                items.append(f"📁 {item.name}/")
            else:
                size = _format_size(item.stat().st_size)
                items.append(f"📄 {item.name} ({size})")

        if not items:
            return f"Directory is empty: {target.name}/"

        return f"Contents of {target.name}/ ({len(items)} items):\n" + "\n".join(items)

    except PermissionError:
        return f"Permission denied: {path}"
    except Exception as e:
        return f"Error listing files: {e}"


def open_folder(path: str = "downloads", name: str = "") -> str:
    """Open any local user/drive folder in the OS file manager."""
    try:
        base = _resolve_path(path or "downloads")
        target = (base / name) if name else base
        if not _is_safe_path(target, write_op=False):
            return outcome.failed("open_folder", f"protected system path: {target}", path=str(target))
        if not target.exists():
            return outcome.failed("open_folder", f"folder not found: {target}", path=str(target))
        if not target.is_dir():
            return outcome.failed("open_folder", f"not a directory: {target}", path=str(target))

        if _OS == "Windows":
            os.startfile(str(target))
        elif _OS == "Darwin":
            subprocess.Popen(["open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return outcome.done("open_folder", folder=target.name, path=str(target), verified=True)
    except Exception as e:
        return outcome.failed("open_folder", f"could not open folder: {e}", path=path)


def create_file(path: str, name: str = "", content: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        target.parent.mkdir(parents=True, exist_ok=True)
        existed = target.exists()
        previous = None
        if existed:
            try:
                previous = target.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                previous = None
        target.write_text(content, encoding="utf-8")
        push_undo(f"created {target.name}",
                  _undo_write(target, previous) if existed else _undo_create(target))
        return f"File created: {target.name}"
    except Exception as e:
        return f"Could not create file: {e}"


def create_folder(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        already = target.exists()
        target.mkdir(parents=True, exist_ok=True)
        # Only offer to undo a folder we actually made. "mkdir -p" on something
        # that was already there is not a change, and undoing it would delete a
        # directory the user has had for years.
        if not already:
            push_undo(f"created folder {target.name}", _undo_create(target))
        return f"Folder created: {target.name}"
    except Exception as e:
        return f"Could not create folder: {e}"


def delete_file(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"

        # Safe-directory check — protect critical user folders
        protected = {
            _get_desktop(), _get_downloads(), _get_documents(),
            _get_pictures(), _get_music(), _get_videos(), Path.home()
        }
        if target.resolve() in {p.resolve() for p in protected}:
            return f"Protected directory, cannot delete: {target.name}"

        original = target.resolve()
        result   = _safe_trash(target)
        if result.startswith("Moved to Trash"):
            push_undo(f"deleted {original.name}",
                      lambda p=original: _restore_from_trash(p))
        return result

    except PermissionError:
        return f"Permission denied: {path}"
    except Exception as e:
        return f"Could not delete: {e}"


def move_file(path: str, name: str = "", destination: str = "") -> str:
    try:
        base   = _resolve_path(path)
        src    = (base / name) if name else base
        dst    = _resolve_path(destination) if destination else None

        if not src.exists():
            return f"Source not found: {src.name}"
        if dst is None:
            return "No destination specified."
        if not _is_safe_path(src, write_op=True):
            return f"Protected system path (source): {src}"
        if not _is_safe_path(dst, write_op=True):
            return f"Protected system path (destination): {dst}"

        if dst.is_dir():
            dst = dst / src.name

        dst.parent.mkdir(parents=True, exist_ok=True)
        origin = src.resolve()
        shutil.move(str(src), str(dst))
        push_undo(f"moved {origin.name} to {dst.parent.name}/",
                  _undo_move(origin, dst.resolve()))
        return f"Moved: {src.name} → {dst.parent.name}/"

    except Exception as e:
        return f"Could not move: {e}"


def copy_file(path: str, name: str = "", destination: str = "") -> str:
    try:
        base = _resolve_path(path)
        src  = (base / name) if name else base
        dst  = _resolve_path(destination) if destination else None

        if not src.exists():
            return f"Source not found: {src.name}"
        if dst is None:
            return "No destination specified."
        if not _is_safe_path(src, write_op=True):
            return f"Protected system path (source): {src}"
        if not _is_safe_path(dst, write_op=True):
            return f"Protected system path (destination): {dst}"

        if dst.is_dir():
            dst = dst / src.name

        dst.parent.mkdir(parents=True, exist_ok=True)

        if src.is_dir():
            shutil.copytree(str(src), str(dst), dirs_exist_ok=True)
        else:
            shutil.copy2(str(src), str(dst))

        # The undo for a copy is deleting the copy — never the original.
        _copy = dst.resolve()
        def _undo_copy():
            if not _copy.exists():
                return f"The copy '{_copy.name}' is already gone."
            if _copy.is_dir():
                shutil.rmtree(_copy)
            else:
                _copy.unlink()
            return f"Removed the copy in {_copy.parent.name}/."
        push_undo(f"copied {src.name} to {dst.parent.name}/", _undo_copy)

        return f"Copied: {src.name} → {dst.parent.name}/"

    except Exception as e:
        return f"Could not copy: {e}"


def rename_file(path: str, name: str = "", new_name: str = "") -> str:
    try:
        base     = _resolve_path(path)
        target   = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"
        if not new_name:
            return "No new name provided."

        new_path = target.parent / new_name
        if new_path.exists():
            return f"A file named '{new_name}' already exists here."

        old_path = target.resolve()
        target.rename(new_path)
        push_undo(f"renamed {old_path.name} to {new_name}",
                  _undo_move(old_path, new_path.resolve()))
        return f"Renamed: {target.name} → {new_name}"

    except Exception as e:
        return f"Could not rename: {e}"


def read_file(path: str, name: str = "", max_chars: int = 4000) -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"File not found: {target.name}"
        if not target.is_file():
            return f"Not a file: {target.name}"

        content = target.read_text(encoding="utf-8", errors="ignore")
        if len(content) > max_chars:
            content = content[:max_chars] + f"\n\n[Truncated — {len(content)} total chars]"
        return content

    except Exception as e:
        return f"Could not read file: {e}"


def write_file(path: str, name: str = "", content: str = "",
               append: bool = False) -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        target.parent.mkdir(parents=True, exist_ok=True)

        # Snapshot before writing. None means "did not exist", which is a
        # different undo (delete it) from "existed and had this in it".
        previous: str | None = None
        undoable = True
        if target.exists():
            try:
                if target.stat().st_size > _UNDO_CONTENT_LIMIT:
                    undoable = False       # too large to hold in memory
                else:
                    previous = target.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                undoable = False           # binary, locked, unreadable

        mode = "a" if append else "w"
        with open(target, mode, encoding="utf-8") as f:
            f.write(content)

        action = "Appended to" if append else "Written to"
        if undoable:
            push_undo(f"wrote to {target.name}", _undo_write(target, previous))
            return f"{action}: {target.name}"
        return (f"{action}: {target.name}. "
                f"(Too large to keep a copy of the old contents, so this one "
                f"cannot be undone.)")
    except Exception as e:
        return f"Could not write file: {e}"


def find_files(name: str = "", extension: str = "",
               path: str = "home", max_results: int = 20) -> str:
    try:
        search_path = _resolve_path(path)
        if not _is_safe_path(search_path):
            return f"Access denied: {search_path}"
        if not search_path.exists():
            return f"Search path not found: {path}"

        results    = []
        dir_count  = 0
        max_dirs   = 500  # performance + safety limit

        for item in search_path.rglob("*"):
            if item.is_dir():
                dir_count += 1
                if dir_count > max_dirs:
                    break
                continue
            if not item.is_file():
                continue
            if extension and item.suffix.lower() != extension.lower():
                continue
            if name and name.lower() not in item.name.lower():
                continue
            size = _format_size(item.stat().st_size)
            results.append(f"📄 {item.name} ({size}) — {item.parent}")
            if len(results) >= max_results:
                break

        if not results:
            query = name or extension or "files"
            return f"No {query} found in {search_path.name}/"

        return f"Found {len(results)} file(s):\n" + "\n".join(results)

    except Exception as e:
        return f"Search error: {e}"


def get_largest_files(path: str = "downloads", count: int = 10) -> str:
    count = min(count, 50)  # maksimum 50
    try:
        search_path = _resolve_path(path)
        if not _is_safe_path(search_path):
            return f"Access denied: {search_path}"
        if not search_path.exists():
            return f"Path not found: {path}"

        files = []
        for item in search_path.rglob("*"):
            if item.is_file():
                try:
                    files.append((item.stat().st_size, item))
                except Exception:
                    continue

        files.sort(reverse=True)
        top = files[:count]

        if not top:
            return "No files found."

        lines = [f"Top {len(top)} largest files in {search_path.name}/:"]
        for size, f in top:
            lines.append(f"  {_format_size(size):>10}  {f.name}  ({f.parent})")

        return "\n".join(lines)

    except Exception as e:
        return f"Error: {e}"


def get_disk_usage(path: str = "home") -> str:
    try:
        target = _resolve_path(path)
        usage  = shutil.disk_usage(target)
        pct    = usage.used / usage.total * 100
        return (
            f"Disk usage ({target}):\n"
            f"  Total : {_format_size(usage.total)}\n"
            f"  Used  : {_format_size(usage.used)} ({pct:.1f}%)\n"
            f"  Free  : {_format_size(usage.free)}"
        )
    except Exception as e:
        return f"Could not get disk usage: {e}"


def organize_desktop() -> str:
    type_map = {
        "Images":    {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".ico", ".heic"},
        "Documents": {".pdf", ".doc", ".docx", ".txt", ".xls", ".xlsx",
                      ".ppt", ".pptx", ".csv", ".odt", ".ods", ".odp"},
        "Videos":    {".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv", ".webm", ".m4v"},
        "Music":     {".mp3", ".wav", ".flac", ".aac", ".ogg", ".wma", ".m4a"},
        "Archives":  {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"},
        "Code":      {".py", ".js", ".ts", ".html", ".css", ".json", ".xml",
                      ".cpp", ".java", ".cs", ".go", ".rs", ".sh"},
    }

    desktop = _get_desktop()
    moved, skipped = [], []
    journal: list[tuple[Path, Path]] = []   # (where it was, where it went)

    try:
        for item in desktop.iterdir():
            # Leave folders, hidden files and organize-folders untouched
            if item.is_dir() or item.name.startswith("."):
                continue
            if item.name in {k for k in type_map}:
                continue

            ext        = item.suffix.lower()
            target_dir = desktop / "Others"
            for folder, exts in type_map.items():
                if ext in exts:
                    target_dir = desktop / folder
                    break

            target_dir.mkdir(exist_ok=True)
            new_path = target_dir / item.name

            if new_path.exists():
                skipped.append(item.name)
                continue

            origin = item.resolve()
            shutil.move(str(item), str(new_path))
            journal.append((origin, new_path.resolve()))
            moved.append(f"{item.name} → {target_dir.name}/")

        # One command, dozens of moves — so one undo that reverses all of them.
        # Without this, "organize my desktop" is the single least reversible
        # thing the assistant can do to a person's files, and it was completely
        # ungated.
        if journal:
            def _undo_organize(entries=tuple(journal)):
                restored = 0
                for origin, moved_to in entries:
                    try:
                        if moved_to.exists():
                            origin.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(moved_to), str(origin))
                            restored += 1
                    except Exception as e:
                        print(f"[file] undo organize: {moved_to.name}: {e}")
                # Clear away the folders we created, but only while they are
                # empty — anything the user put in since stays.
                for folder in {m.parent for _o, m in entries}:
                    try:
                        if folder.exists() and folder.is_dir() and not any(folder.iterdir()):
                            folder.rmdir()
                    except Exception:
                        pass
                return f"{restored} file(s) put back on the desktop."
            push_undo(f"organized the desktop ({len(journal)} files)", _undo_organize)

        result = f"Desktop organized: {len(moved)} files moved."
        if moved:
            preview = moved[:8]
            result += "\n" + "\n".join(preview)
            if len(moved) > 8:
                result += f"\n... and {len(moved) - 8} more."
        if skipped:
            result += f"\n{len(skipped)} file(s) skipped (name conflict)."
        return result

    except Exception as e:
        return f"Could not organize desktop: {e}"


def get_file_info(path: str, name: str = "") -> str:
    try:
        base   = _resolve_path(path)
        target = (base / name) if name else base
        if not _is_safe_path(target):
            return f"Access denied: {target}"
        if not target.exists():
            return f"Not found: {target.name}"

        stat = target.stat()
        info = {
            "Name":      target.name,
            "Type":      "Folder" if target.is_dir() else "File",
            "Size":      _format_size(stat.st_size),
            "Location":  str(target.parent),
            "Created":   datetime.fromtimestamp(stat.st_ctime).strftime("%Y-%m-%d %H:%M"),
            "Modified":  datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            "Extension": target.suffix or "—",
        }
        return "\n".join(f"  {k}: {v}" for k, v in info.items())

    except Exception as e:
        return f"Could not get file info: {e}"


# ── Online File Downloads & General File Transfer / Archive Helpers ───────────

_DOWNLOAD_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _sanitize_download_filename(name: str, fallback_ext: str = "") -> str:
    raw = urllib.parse.unquote(str(name or "").strip())
    raw = os.path.basename(raw.replace("\\", "/"))
    raw = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw).strip(" .")
    if not raw or raw in (".", ".."):
        raw = f"download_{int(datetime.now().timestamp())}"
    if fallback_ext and "." not in Path(raw).name:
        ext = fallback_ext if fallback_ext.startswith(".") else f".{fallback_ext}"
        raw = f"{raw}{ext}"
    return raw[:180]


def _normalize_download_url(url: str) -> str:
    u = str(url or "").strip()
    if not u:
        return ""
    parsed = urllib.parse.urlparse(u)
    host = (parsed.hostname or "").lower()
    # Google Drive share link -> direct download URL
    m_gd = re.search(r"/file/d/([a-zA-Z0-9_-]+)", parsed.path or "")
    if "drive.google.com" in host and m_gd:
        return f"https://drive.google.com/uc?export=download&id={m_gd.group(1)}"
    # Dropbox ?dl=0 -> ?dl=1
    if "dropbox.com" in host:
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        qs["dl"] = ["1"]
        return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(qs, doseq=True)))
    return u


def _filename_from_cd(header_val: str) -> str:
    if not header_val:
        return ""
    m_ext = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')?([^;\r\n]+)", header_val)
    if m_ext:
        return m_ext.group(1).strip().strip('"').strip("'")
    m_std = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)', header_val)
    if m_std:
        return (m_std.group(1) or m_std.group(2) or "").strip().strip('"').strip("'")
    return ""


def _unique_dest_path(folder: Path, filename: str, overwrite: bool) -> Path:
    candidate = folder / filename
    if overwrite or not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    idx = 1
    while candidate.exists():
        candidate = folder / f"{stem} ({idx}){suffix}"
        idx += 1
    return candidate


def download_file(
    url: str,
    destination: str = "downloads",
    name: str = "",
    *,
    overwrite: bool = False,
    timeout_s: int = 120,
) -> str:
    """Download a file from any http(s) website or online source into a local folder."""
    raw_url = str(url or "").strip()
    if not raw_url:
        return outcome.failed("file_download", "No download URL was provided.")
    norm_url = _normalize_download_url(raw_url)
    parsed = urllib.parse.urlparse(norm_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return outcome.failed("file_download", f"Unsupported or invalid URL: {raw_url}")

    dest_dir = _resolve_path(destination or "downloads")
    if dest_dir.exists() and dest_dir.is_file():
        if not name:
            name = dest_dir.name
        dest_dir = dest_dir.parent
    if not _is_safe_path(dest_dir / "probe.tmp", write_op=True):
        return outcome.failed("file_download", f"Protected system destination cannot be written: {dest_dir}")

    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return outcome.failed("file_download", f"Could not create destination folder '{dest_dir}': {exc}")

    req = urllib.request.Request(
        norm_url,
        headers={"User-Agent": _DOWNLOAD_UA, "Accept": "*/*"},
        method="GET",
    )
    tmp_path: Path | None = None
    _host = (parsed.hostname or "").lower()
    _open_fn = (
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        if _host in ("127.0.0.1", "localhost", "::1")
        else urllib.request.urlopen
    )
    try:
        with _open_fn(req, timeout=max(5, int(timeout_s or 120))) as resp:
            status = getattr(resp, "status", 200) or 200
            if int(status) >= 400:
                return outcome.failed("file_download", f"HTTP {status} error fetching {norm_url}")
            final_url = resp.geturl() or norm_url
            cd = resp.headers.get("Content-Disposition", "") if getattr(resp, "headers", None) else ""
            ctype = (resp.headers.get("Content-Type", "") if getattr(resp, "headers", None) else "").split(";")[0].strip()

            chosen_name = name.strip()
            if not chosen_name:
                chosen_name = _filename_from_cd(cd)
            if not chosen_name:
                url_path_name = Path(urllib.parse.urlparse(final_url).path).name
                if url_path_name:
                    chosen_name = url_path_name
            guessed_ext = mimetypes.guess_extension(ctype) if ctype and ctype != "application/octet-stream" else ""
            safe_name = _sanitize_download_filename(chosen_name, fallback_ext=guessed_ext or "")

            final_path = _unique_dest_path(dest_dir, safe_name, overwrite=overwrite)
            tmp_path = dest_dir / f".{safe_name}.{os.getpid()}.part"

            digest = hashlib.sha256()
            total_bytes = 0
            with open(tmp_path, "wb") as out_f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out_f.write(chunk)
                    digest.update(chunk)
                    total_bytes += len(chunk)

            if total_bytes == 0:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
                return outcome.failed("file_download", f"Remote URL returned 0 bytes: {final_url}")

            os.replace(tmp_path, final_path)
            tmp_path = None

            saved_resolved = final_path.resolve()
            push_undo(f"downloaded {saved_resolved.name}", _undo_create(saved_resolved))
            return outcome.done(
                "file_download",
                url=final_url,
                filename=saved_resolved.name,
                path=str(saved_resolved),
                folder=str(saved_resolved.parent),
                size_bytes=total_bytes,
                size_human=_format_size(total_bytes),
                content_type=ctype or "application/octet-stream",
                sha256=digest.hexdigest(),
                verified=saved_resolved.exists() and saved_resolved.stat().st_size == total_bytes,
            )
    except urllib.error.HTTPError as exc:
        return outcome.failed("file_download", f"HTTP {exc.code} downloading {norm_url}: {exc.reason}")
    except Exception as exc:
        return outcome.failed("file_download", f"Download failed for {norm_url}: {exc}")
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass


def transfer_files(
    path: str,
    destination: str = "",
    *,
    name: str = "",
    extension: str = "",
    pattern: str = "",
    mode: str = "copy",
    overwrite: bool = False,
) -> str:
    """Copy or move single files, matched files (by extension/glob), or entire folders."""
    src_base = _resolve_path(path)
    src = (src_base / name) if name else src_base
    if not _is_safe_path(src, write_op=(mode == "move")):
        return outcome.failed("file_transfer", f"Protected system source path: {src}")
    if not destination:
        return outcome.failed("file_transfer", "No destination folder specified.")
    dst_dir = _resolve_path(destination)
    if not _is_safe_path(dst_dir, write_op=True):
        return outcome.failed("file_transfer", f"Protected system destination path: {dst_dir}")
    if not src.exists():
        return outcome.failed("file_transfer", f"Source does not exist: {src}")

    op_mode = str(mode or "copy").strip().lower()
    if op_mode not in ("copy", "move"):
        op_mode = "copy"

    # Single file or folder transfer when no filter specified
    if not extension and not pattern:
        if op_mode == "move":
            msg = move_file(str(src), destination=str(dst_dir))
            ok = msg.startswith("Moved:")
            return outcome.done("file_transfer", mode="move", detail=msg, destination=str(dst_dir), verified=ok) if ok else outcome.failed("file_transfer", msg)
        msg = copy_file(str(src), destination=str(dst_dir))
        ok = msg.startswith("Copied:")
        return outcome.done("file_transfer", mode="copy", detail=msg, destination=str(dst_dir), verified=ok) if ok else outcome.failed("file_transfer", msg)

    # Filtered batch transfer from source directory
    if not src.is_dir():
        return outcome.failed("file_transfer", f"Source must be a directory for extension/pattern filtering: {src}")
    dst_dir.mkdir(parents=True, exist_ok=True)
    ext_norm = extension.lower().strip()
    if ext_norm and not ext_norm.startswith("."):
        ext_norm = f".{ext_norm}"
    glob_pat = pattern.strip() or "*"

    transferred = 0
    bytes_total = 0
    for item in sorted(src.glob(glob_pat)):
        if not item.is_file():
            continue
        if ext_norm and item.suffix.lower() != ext_norm:
            continue
        target_file = _unique_dest_path(dst_dir, item.name, overwrite=overwrite)
        if op_mode == "move":
            shutil.move(str(item), str(target_file))
        else:
            shutil.copy2(str(item), str(target_file))
        transferred += 1
        try:
            bytes_total += target_file.stat().st_size
        except Exception:
            pass

    if transferred == 0:
        return outcome.failed("file_transfer", f"No matching files found in {src}")
    return outcome.done(
        "file_transfer",
        mode=op_mode,
        files_transferred=transferred,
        total_size=_format_size(bytes_total),
        source=str(src),
        destination=str(dst_dir),
        verified=True,
    )


def extract_archive(path: str, name: str = "", destination: str = "") -> str:
    """Safely extract a .zip archive into a local folder with Zip-Slip protection."""
    base = _resolve_path(path)
    src = (base / name) if name else base
    if not _is_safe_path(src, write_op=False):
        return outcome.failed("extract_archive", f"Protected source path: {src}")
    if not src.exists() or not src.is_file():
        return outcome.failed("extract_archive", f"Archive not found: {src}")
    if not zipfile.is_zipfile(src):
        return outcome.failed("extract_archive", f"Only valid .zip archives are supported right now: {src.name}")

    dest_dir = _resolve_path(destination) if destination else (src.parent / src.stem)
    if not _is_safe_path(dest_dir, write_op=True):
        return outcome.failed("extract_archive", f"Protected destination path: {dest_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()

    extracted = 0
    try:
        with zipfile.ZipFile(src, "r") as zf:
            for member in zf.infolist():
                out_path = (dest_resolved / member.filename).resolve()
                if out_path != dest_resolved and not out_path.is_relative_to(dest_resolved):
                    return outcome.failed("extract_archive", f"Blocked unsafe archive path traversal entry: {member.filename}")
                if member.is_dir():
                    out_path.mkdir(parents=True, exist_ok=True)
                    continue
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as zsrc, open(out_path, "wb") as zdst:
                    shutil.copyfileobj(zsrc, zdst)
                extracted += 1
        return outcome.done(
            "extract_archive",
            archive=src.name,
            destination=str(dest_resolved),
            files_extracted=extracted,
            verified=True,
        )
    except Exception as exc:
        return outcome.failed("extract_archive", f"Could not extract {src.name}: {exc}")


def compress_path(path: str, name: str = "", destination: str = "", new_name: str = "") -> str:
    """Compress a file or folder into a .zip archive inside a local destination folder."""
    base = _resolve_path(path)
    src = (base / name) if name else base
    if not _is_safe_path(src, write_op=False):
        return outcome.failed("compress_path", f"Protected source path: {src}")
    if not src.exists():
        return outcome.failed("compress_path", f"Source not found: {src}")

    zip_name = _sanitize_download_filename(new_name or f"{src.stem}.zip", fallback_ext=".zip")
    if not zip_name.lower().endswith(".zip"):
        zip_name += ".zip"
    if destination:
        dst_path = _resolve_path(destination)
        if dst_path.suffix.lower() == ".zip":
            archive_path = dst_path
        else:
            archive_path = dst_path / zip_name
    else:
        archive_path = src.parent / zip_name

    if not _is_safe_path(archive_path, write_op=True):
        return outcome.failed("compress_path", f"Protected archive destination: {archive_path}")

    archive_path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    try:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if src.is_file():
                zf.write(src, arcname=src.name)
                count = 1
            else:
                for item in src.rglob("*"):
                    if item.is_file():
                        zf.write(item, arcname=str(item.relative_to(src.parent)))
                        count += 1
        push_undo(f"compressed {archive_path.name}", _undo_create(archive_path.resolve()))
        return outcome.done(
            "compress_path",
            archive=str(archive_path.resolve()),
            files_archived=count,
            size=_format_size(archive_path.stat().st_size),
            verified=archive_path.exists(),
        )
    except Exception as exc:
        return outcome.failed("compress_path", f"Could not create zip archive: {exc}")

def file_controller(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    action = params.get("action", "").lower().strip()
    path   = params.get("path", "desktop")
    name   = params.get("name", "")

    if player:
        print(f"[File] {action} {name or path}")  # terminal, not the HUD

    try:
        if action == "list":
            return list_files(path)

        elif action in ("open_folder", "open"):
            return open_folder(path, name=name)

        elif action == "create_file":
            return create_file(path, name=name, content=params.get("content", ""))

        elif action == "create_folder":
            return create_folder(path, name=name)

        elif action == "delete":
            return delete_file(path, name=name)

        elif action == "move":
            return move_file(path, name=name, destination=params.get("destination", ""))

        elif action == "copy":
            return copy_file(path, name=name, destination=params.get("destination", ""))

        elif action == "rename":
            return rename_file(path, name=name, new_name=params.get("new_name", ""))

        elif action == "read":
            return read_file(path, name=name)

        elif action == "write":
            return write_file(
                path, name=name,
                content=params.get("content", ""),
                append=params.get("append", False)
            )

        elif action == "find":
            return find_files(
                name=name or params.get("name", ""),
                extension=params.get("extension", ""),
                path=path,
                max_results=min(int(params.get("max_results", 20)), 50),
            )

        elif action == "largest":
            return get_largest_files(
                path=path,
                count=int(params.get("count", 10)),
            )

        elif action == "disk_usage":
            return get_disk_usage(path)

        elif action == "organize_desktop":
            return organize_desktop()

        elif action == "info":
            return get_file_info(path, name=name)

        elif action in ("download", "download_url", "fetch_url", "save_url"):
            return download_file(
                url=params.get("url") or params.get("source") or "",
                destination=params.get("destination") or params.get("path") or "downloads",
                name=name or params.get("new_name", ""),
                overwrite=bool(params.get("overwrite", False)),
                timeout_s=int(params.get("timeout", 120) or 120),
            )

        elif action in ("transfer", "transfer_files"):
            return transfer_files(
                path=path,
                destination=params.get("destination", ""),
                name=name,
                extension=params.get("extension", ""),
                pattern=params.get("pattern", ""),
                mode=params.get("mode", "copy"),
                overwrite=bool(params.get("overwrite", False)),
            )

        elif action in ("extract", "unzip"):
            return extract_archive(
                path=path,
                name=name,
                destination=params.get("destination", ""),
            )

        elif action in ("compress", "zip"):
            return compress_path(
                path=path,
                name=name,
                destination=params.get("destination", ""),
                new_name=params.get("new_name", ""),
            )

        else:
            return f"Unknown action: '{action}'"

    except Exception as e:
        return f"File controller error ({action}): {e}"


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "file_controller",
    "description": (
        "Authorized local file manager, file transfer engine, and universal online downloader. "
        "Download files from ANY HTTP/HTTPS website or online source and save them into any local folder "
        "(action='download', url=..., destination=..., name=...). Also performs all normal file transfer "
        "and folder management across local drives and user folders (Desktop, Downloads, Documents, "
        "custom paths like D:\\Projects): open_folder, list, create_file, create_folder, move, copy, "
        "transfer, rename, read, write, find, largest, disk_usage, organize_desktop, info, extract (unzip), "
        "compress (zip), and delete (to Recycle Bin)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "download | transfer | extract | compress | open_folder | list | create_file | "
                    "create_folder | delete | move | copy | rename | read | write | find | largest | "
                    "disk_usage | organize_desktop | info"
                )
            },
            "url": {
                "type": "STRING",
                "description": "Website or direct online file URL to download from (http/https)"
            },
            "path": {
                "type": "STRING",
                "description": "Local file/folder path or shortcut: desktop, downloads, documents, pictures, music, videos, home, or any local drive path"
            },
            "destination": {
                "type": "STRING",
                "description": "Destination local folder path for download, move, copy, transfer, extract, or compress"
            },
            "new_name": {
                "type": "STRING",
                "description": "New name for rename or output archive name"
            },
            "content": {
                "type": "STRING",
                "description": "Content for create_file/write"
            },
            "name": {
                "type": "STRING",
                "description": "File name to create, target, download as, or search for"
            },
            "extension": {
                "type": "STRING",
                "description": "File extension to search or batch-transfer (e.g. .pdf)"
            },
            "pattern": {
                "type": "STRING",
                "description": "Optional filename glob pattern for transfer (e.g. *.pdf)"
            },
            "mode": {
                "type": "STRING",
                "description": "Transfer mode: copy | move (default copy)"
            },
            "overwrite": {
                "type": "BOOLEAN",
                "description": "Overwrite existing file when downloading/transferring (default false)"
            },
            "count": {
                "type": "INTEGER",
                "description": "Number of results for largest"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": file_controller,
}
