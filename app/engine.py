"""Auftragsregeln und rclone-Befehle für kDrive über WebDAV.

Infomaniak dokumentiert rclone mit dem WebDAV-Backend:
https://IDkDrive.connect.kdrive.infomaniak.com
vendor = other, Benutzer = E-Mail, Passwort = Anwendungspasswort.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from croniter import croniter

from app.remotes import resolve_synology_root

MODES = ("upload", "move", "mirror_up", "download", "mirror_down", "bisync")
EXISTING = ("overwrite", "newer", "skip", "version")
CONFLICTS = ("newer", "larger", "local", "remote", "both")
COMPARES = ("modtime", "checksum", "size")
DELETE_MODES = ("after", "during", "before")
SCHEDULE_TYPES = ("manual", "interval", "daily", "weekly", "cron")
RCLONE_EXAMPLE_PATH = "/boot/config/plugins/rclone/.rclone.conf"
RCLONE_EXAMPLE_REMOTE = "Infomaniak"
RCLONE_REMOTE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{0,80}$")
_RCLONE_PUBLIC_KEYS = frozenset({"type", "url", "vendor", "user"})
_RCLONE_SECRET_KEYS = frozenset({"pass", "password", "token", "bearer_token", "client_secret", "auth_token"})
WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")

MODE_TEXT = {
    "upload": "Neue und geänderte Dateien werden nach WebDAV kopiert. Am Ziel wird nichts gelöscht.",
    "move": "Dateien werden nach WebDAV übertragen und danach lokal gelöscht.",
    "mirror_up": "WebDAV wird an Unraid angeglichen. Dateien, die lokal fehlen, werden am Ziel gelöscht.",
    "download": "Neue und geänderte Dateien werden von WebDAV nach Unraid kopiert. Lokal wird nichts gelöscht.",
    "mirror_down": "Unraid wird an WebDAV angeglichen. Dateien, die am Ziel fehlen, werden lokal gelöscht.",
    "bisync": "Beide Seiten werden abgeglichen. Änderungen laufen in beide Richtungen.",
}
SHARE_MODE_TEXT = {
    "upload": "Dateien werden auf den anderen Share kopiert. Die Quelle bleibt.",
    "move": "Dateien werden auf den anderen Share verschoben.",
    "mirror_up": "Der Ziel-Share wird an die Quelle angeglichen. Dateien, die in der Quelle fehlen, werden am Ziel gelöscht.",
}
EXISTING_TEXT = {
    "overwrite": "Abweichende Dateien werden überschrieben.",
    "newer": "Es wird nur übertragen, wenn die Quelle neuer ist.",
    "skip": "Vorhandene Dateien bleiben unangetastet.",
    "version": "Vor dem Überschreiben wandert die alte Datei in den Versionsordner.",
}
CONFLICT_TEXT = {
    "newer": "Bei einem Konflikt gewinnt die neuere Datei. Die ältere bleibt unter einem eigenen Namen erhalten.",
    "larger": "Bei einem Konflikt gewinnt die grössere Datei. Die andere bleibt unter einem eigenen Namen erhalten.",
    "local": "Bei einem Konflikt gewinnt die Datei auf Unraid.",
    "remote": "Bei einem Konflikt gewinnt die Datei am WebDAV-Ziel.",
    "both": "Bei einem Konflikt bleiben beide Fassungen erhalten.",
}

SYSTEM_PATTERNS = (
    "**/.DS_Store",
    "**/Thumbs.db",
    "**/@eaDir/**",
    "**/*.partial",
    "**/*.tmp",
    "**/~$*",
    "**/*~",
    "**/.Trash-*/**",
    "**/#recycle/**",
    "appdata/infomaniak-sync/**",
)
HOST_SHARES = "/mnt/user"
HOST_CONFIG = "/mnt/user/appdata/infomaniak-sync"
HOST_RCLONE_CONFIG = "/boot/config/plugins/rclone/.rclone.conf"
HOST_SYNOLOGY = "/mnt/remotes"
SYNOLOGY_EXAMPLE = "/mnt/remotes"

DURATION = re.compile(r"^(\d+(\.\d+)?(ns|us|ms|s|m|h|d|w|M|y))+$")
SIZE = re.compile(r"^\d+(\.\d+)?([KkMmGgTtPpEe]i?)?[Bb]?$")
BANDWIDTH = re.compile(r"^[0-9A-Za-z:.,_\- ]{1,120}$")
DRIVE_ID = re.compile(r"^[0-9]{1,15}$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
STAMP_NAME = re.compile(r"^\d{8}-\d{6}$")
MIRROR_MODES = {"mirror_up", "mirror_down"}
MOVE_MODES = {"move"}
SHARE_MODES = ("upload", "move", "mirror_up")
_TYPE_TOKEN = re.compile(r"^\.?[A-Za-z0-9]{1,20}$")
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|ms|s|m|h|d|w|M|y)")
_DURATION_SEC = {
    "ns": 1e-9,
    "us": 1e-6,
    "ms": 0.001,
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
    "M": 2592000,
    "y": 31536000,
}


def blank_job() -> dict:
    return {
        "name": "",
        "enabled": True,
        "kdrive_enabled": True,
        "synology_enabled": False,
        "share_enabled": False,
        "synology_share": "",
        "rclone_remote": "",
        "mappings": [{"local": "", "remote": "", "synology": "", "share": ""}],
        "mode": "upload",
        "existing": "newer",
        "conflict": "newer",
        "version_dir": "_Versionen",
        "version_keep_days": 30,
        "compare": "modtime",
        "transfers": 4,
        "bandwidth": "",
        "min_age": "1m",
        "max_size": "",
        "exclude_system": True,
        "excludes": "",
        "include_types": "",
        "exclude_types": "",
        "share_prune_dirs": False,
        "live_watch": False,
        "live_watch_awake_only": False,
        "create_empty_dirs": True,
        "copy_links": False,
        "track_renames": False,
        "verbose": False,
        "delete_mode": "after",
        "max_delete": 50,
        "confirm_delete": False,
        "confirm_root": False,
        "ocr_pdf": False,
        "ocr_languages": "deu+eng",
        "schedule": {
            "type": "manual",
            "interval_minutes": 60,
            "time": "03:00",
            "weekday": 0,
            "cron": "0 3 * * *",
        },
    }


def target_cfg(job: dict, target: str) -> dict:
    """Art / Ersetzen / Konflikt für ein Ziel. Alte Jobs ohne Ziel-Felder nutzen mode/existing/conflict."""
    legacy_mode = str(job.get("mode") or "upload")
    legacy_existing = str(job.get("existing") or "newer")
    legacy_conflict = str(job.get("conflict") or "newer")
    if target == "kdrive":
        return {
            "mode": str(job.get("kdrive_mode") or legacy_mode),
            "existing": str(job.get("kdrive_existing") or legacy_existing),
            "conflict": str(job.get("kdrive_conflict") or legacy_conflict),
        }
    if target == "share":
        mode = str(job.get("share_mode") or "")
        if not mode:
            mode = "upload" if legacy_mode in {"bisync", "download", "mirror_down"} else legacy_mode
        if mode not in SHARE_MODES:
            mode = "upload"
        return {
            "mode": mode,
            "existing": str(job.get("share_existing") or legacy_existing),
            "conflict": "newer",
        }
    mode = str(job.get("synology_mode") or "")
    if not mode:
        mode = "upload" if legacy_mode == "bisync" else legacy_mode
    return {
        "mode": mode,
        "existing": str(job.get("synology_existing") or legacy_existing),
        "conflict": "newer",
    }


def any_mirror_mode(job: dict) -> bool:
    if job.get("kdrive_enabled", True) and target_cfg(job, "kdrive")["mode"] in MIRROR_MODES:
        return True
    if job.get("synology_enabled") and target_cfg(job, "synology")["mode"] in MIRROR_MODES:
        return True
    if job.get("share_enabled") and target_cfg(job, "share")["mode"] in MIRROR_MODES:
        return True
    return False


def any_move_mode(job: dict) -> bool:
    if job.get("kdrive_enabled", True) and target_cfg(job, "kdrive")["mode"] in MOVE_MODES:
        return True
    if job.get("synology_enabled") and target_cfg(job, "synology")["mode"] in MOVE_MODES:
        return True
    if job.get("share_enabled") and target_cfg(job, "share")["mode"] in MOVE_MODES:
        return True
    return False


def needs_delete_confirm(job: dict) -> bool:
    return any_mirror_mode(job) or any_move_mode(job)


def as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def clean_rel(value, *, label: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    if not text:
        return ""
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"{label}: «..» ist nicht erlaubt")
        if any(ord(ch) < 32 for ch in part):
            raise ValueError(f"{label} enthält ungültige Zeichen")
        parts.append(part)
    if not parts:
        return ""
    if len("/".join(parts)) > 1000:
        raise ValueError(f"{label} ist zu lang")
    return "/".join(parts)


def under_root(root: Path, rel: str, *, label: str = "Ordner", must_exist: bool = True) -> Path:
    base = root.resolve()
    target = base if not rel else (base / rel).resolve()
    try:
        if target != base:
            target.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"{label} liegt ausserhalb des erlaubten Pfads") from exc
    if must_exist and not target.is_dir():
        shown = rel or "/"
        raise ValueError(f"{label} nicht gefunden: {shown}")
    return target


def local_path(shares_root: Path, rel: str) -> Path:
    return under_root(shares_root, rel, label="Unraid-Ordner", must_exist=True)


def webdav_url(drive_id: str) -> str:
    return f"https://{drive_id}.connect.kdrive.infomaniak.com"


def is_kdrive_url(value: str) -> bool:
    raw = str(value or "").strip().rstrip("/")
    if DRIVE_ID.fullmatch(raw):
        return True
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    return bool(re.fullmatch(r"\d{1,15}\.connect\.kdrive\.infomaniak\.com", host))


def kdrive_target(value: str) -> tuple[str, str]:
    """kDrive-ID oder die url aus der rclone-Datei, zum Beispiel https://260259.connect.kdrive.infomaniak.com."""
    raw = str(value or "").strip().rstrip("/")
    if DRIVE_ID.fullmatch(raw):
        return raw, webdav_url(raw)
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    match = re.fullmatch(r"(\d{1,15})\.connect\.kdrive\.infomaniak\.com", host)
    if parts.scheme == "https" and match and parts.path in ("", "/"):
        drive_id = match.group(1)
        return drive_id, webdav_url(drive_id)
    raise ValueError(
        "Infomaniak-Adresse muss wie der url-Eintrag aussehen, "
        "zum Beispiel https://260259.connect.kdrive.infomaniak.com"
    )


def normalize_webdav_url(value: str) -> str:
    """Beliebige WebDAV-URL oder Infomaniak-Drive-ID → kanonische URL."""
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        raise ValueError("WebDAV-Adresse fehlt")
    if is_kdrive_url(raw):
        _drive_id, url = kdrive_target(raw)
        return url
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(
            "WebDAV-Adresse muss eine URL sein, zum Beispiel "
            "https://cloud.example.com/remote.php/dav/files/user"
        )
    host = parts.hostname
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path or "", parts.query, ""))


def _check_password(password: str | None) -> None:
    if password is None:
        return
    if any(ch in password for ch in "\r\n\x00"):
        raise ValueError("Passwort enthält ungültige Zeichen")
    if len(password) > 2000:
        raise ValueError("Passwort ist zu lang")


def validate_identity(drive_id: str, user: str, password: str | None) -> tuple[str, str]:
    drive_id, _url = kdrive_target(drive_id)
    user = str(user or "").strip()
    if not EMAIL.fullmatch(user) or len(user) > 200:
        raise ValueError("Benutzer muss die E-Mail des Infomaniak-Kontos sein, wie user in der rclone-Datei")
    _check_password(password)
    return drive_id, user


def validate_webdav_user(user: str, url: str = "", password: str | None = None) -> str:
    user = str(user or "").strip()
    if not user or len(user) > 200:
        raise ValueError("Benutzer fehlt oder ist ungültig")
    if any(ch in user for ch in "\r\n\x00"):
        raise ValueError("Benutzer enthält ungültige Zeichen")
    if is_kdrive_url(url) and not EMAIL.fullmatch(user):
        raise ValueError("Für Infomaniak muss der Benutzer die Konto-E-Mail sein")
    _check_password(password)
    return user


def annotate_webdav_remote(item: dict, *, managed: bool = False) -> dict:
    url = str(item.get("url") or "")
    return {
        **item,
        "managed": managed,
        "is_kdrive": is_kdrive_url(url),
        "kind": "kdrive" if is_kdrive_url(url) else "webdav",
    }


def render_rclone_conf(drive_id: str, user: str, obscured_pass: str | None = None) -> str:
    drive_id, user = validate_identity(drive_id, user, obscured_pass)
    lines = [
        "[kdrive]",
        "type = webdav",
        f"url = {webdav_url(drive_id)}",
        "vendor = other",
        f"user = {user}",
    ]
    if obscured_pass:
        lines.append(f"pass = {obscured_pass}")
    return "\n".join(lines) + "\n"


def render_remote_conf(name: str, url: str, user: str, obscured_pass: str, vendor: str = "other") -> str:
    if not RCLONE_REMOTE_NAME.fullmatch(name or ""):
        raise ValueError("rclone-Remote-Name ist ungültig (Buchstaben, Zahlen, ._@-)")
    url = normalize_webdav_url(url)
    user = validate_webdav_user(user, url=url, password=obscured_pass)
    if not obscured_pass:
        raise ValueError("pass fehlt im WebDAV-Eintrag")
    vendor = (vendor or "other").strip() or "other"
    if any(ch in vendor for ch in "\r\n") or len(vendor) > 40:
        vendor = "other"
    return (
        f"[{name}]\n"
        "type = webdav\n"
        f"url = {url}\n"
        f"vendor = {vendor}\n"
        f"user = {user}\n"
        f"pass = {obscured_pass}\n"
    )


def upsert_rclone_section(text: str, name: str, section_text: str) -> str:
    """Abschnitt ersetzen oder anhängen. section_text enthält die [name]-Zeile."""
    if not RCLONE_REMOTE_NAME.fullmatch(name or ""):
        raise ValueError("rclone-Remote-Name ist ungültig")
    cleaned = remove_rclone_section(text, name).rstrip()
    body = section_text.strip() + "\n"
    if cleaned:
        return cleaned + "\n\n" + body
    return body


def remove_rclone_section(text: str, name: str) -> str:
    if not name:
        return text or ""
    lines = (text or "").splitlines()
    out: list[str] = []
    skipping = False
    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]") and len(stripped) > 2:
            current = stripped[1:-1].strip()
            skipping = current == name
            if skipping:
                continue
        if skipping:
            continue
        out.append(raw)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + ("\n" if out else "")


def _public_url(url: str) -> str:
    if not url or "://" not in url:
        return url
    parts = urlsplit(url)
    if not parts.hostname:
        return ""
    host = parts.hostname
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, parts.query, ""))


def read_rclone_section(text: str, name: str) -> dict[str, str] | None:
    """Ein rclone-Abschnitt inklusive pass. Nur serverseitig verwenden."""
    current = ""
    data: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]") and len(line) > 2:
            if data is not None:
                break
            current = line[1:-1].strip()
            data = {} if current == name else None
            continue
        if data is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip().lower()] = value.strip().strip('"').strip("'")
    return data


def parse_rclone_remotes(text: str) -> list[dict]:
    """WebDAV- und andere Remotes ohne Passwörter oder Tokens."""
    current: dict | None = None
    found: list[dict] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]") and len(line) > 2:
            name = line[1:-1].strip()
            if RCLONE_REMOTE_NAME.fullmatch(name):
                current = {"name": name, "type": "", "url": "", "vendor": "", "user": ""}
                found.append(current)
            else:
                current = None
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().lower()
        if key in _RCLONE_SECRET_KEYS or key not in _RCLONE_PUBLIC_KEYS:
            continue
        current[key] = value.strip().strip('"').strip("'")
    for item in found:
        item["url"] = _public_url(item["url"])
    return found


def remote_spec(remote_name: str, path: str = "") -> str:
    if not RCLONE_REMOTE_NAME.fullmatch(remote_name or ""):
        raise ValueError("rclone-Remote ist ungültig")
    path = (path or "").strip("/")
    return f"{remote_name}:{path}" if path else f"{remote_name}:"


def is_oc_nodes(path: str) -> bool:
    """Nur für die Probelauf-Tabelle: Ordner .oc-nodes und Dateien darin."""
    parts = [part for part in str(path or "").replace("\\", "/").split("/") if part and part != "."]
    return any(part == ".oc-nodes" for part in parts)


def parse_file_types(value) -> list[str]:
    """«epub, .PDF» → ['epub', 'pdf']."""
    if isinstance(value, (list, tuple)):
        raw = " ".join(str(item) for item in value)
    else:
        raw = str(value or "")
    raw = raw.replace("\r", " ").replace("\n", " ")
    parts = [part.strip() for part in re.split(r"[\s,;]+", raw) if part.strip()]
    found: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not _TYPE_TOKEN.fullmatch(part):
            raise ValueError(f"Dateityp ungültig: {part}")
        ext = part.lower().lstrip(".")
        if ext in seen:
            continue
        seen.add(ext)
        found.append(ext)
    if len(found) > 40:
        raise ValueError("Höchstens 40 Dateitypen")
    return found


def format_file_types(value) -> str:
    return ", ".join(f".{ext}" for ext in parse_file_types(value))


def file_matches_job_types(filename: str, job: dict) -> bool:
    name = str(filename or "")
    suffix = Path(name).suffix.lower().lstrip(".")
    excluded = parse_file_types(job.get("exclude_types"))
    if suffix and suffix in excluded:
        return False
    included = parse_file_types(job.get("include_types"))
    if included and suffix not in included:
        return False
    return True


def _is_system_rel(parts: tuple[str, ...], name: str) -> bool:
    lowered = name.lower()
    if lowered in {".ds_store", "thumbs.db"}:
        return True
    if lowered.endswith((".partial", ".tmp")) or lowered.startswith("~$") or name.endswith("~"):
        return True
    return any(part == "@eaDir" or part == "#recycle" or part.startswith(".Trash-") for part in parts)


def iter_source_files(job: dict, shares_root: Path):
    """Quelldateien, die die Typfilter (und Systemfilter) des Auftrags erfüllen."""
    for mapping in job.get("mappings") or []:
        try:
            root = local_path(shares_root, mapping.get("local") or "")
        except ValueError:
            continue
        if not root.is_dir():
            continue
        try:
            paths = root.rglob("*")
        except OSError:
            continue
        count = 0
        for path in paths:
            count += 1
            if count > 20000:
                break
            if not path.is_file() or path.is_symlink():
                continue
            try:
                rel_parts = path.relative_to(root).parts
            except ValueError:
                continue
            if job.get("exclude_system", True) and _is_system_rel(rel_parts, path.name):
                continue
            if not file_matches_job_types(path.name, job):
                continue
            yield mapping, root, path


def render_filters(job: dict, extra_excludes: list[str] | None = None) -> str:
    lines: list[str] = []
    if job.get("exclude_system", True):
        lines.extend(f"- {pat}" for pat in SYSTEM_PATTERNS)
    version_dir = str(job.get("version_dir") or "").strip("/")
    if version_dir:
        lines.append(f"- /{version_dir}/**")
        lines.append(f"- {version_dir}/**")
    for extra in extra_excludes or []:
        extra = extra.strip().strip("/")
        if extra:
            lines.append(f"- /{extra}/**")
            lines.append(f"- {extra}/**")
    raw = str(job.get("excludes") or "").replace("\r\n", "\n").replace("\r", "\n")
    user_lines = [ln.strip() for ln in raw.split("\n")]
    user_lines = [ln for ln in user_lines if ln]
    if len(user_lines) > 200:
        raise ValueError("Höchstens 200 Ausschlusszeilen")
    for line in user_lines:
        if len(line) > 300:
            raise ValueError("Eine Ausschlusszeile ist zu lang")
        if line.startswith("#"):
            lines.append(line)
            continue
        if line[0] in "+-!":
            lines.append(line)
        else:
            lines.append(f"- {line}")
    for ext in parse_file_types(job.get("exclude_types")):
        lines.append(f"- *.{ext}")
        lines.append(f"- *.{ext.upper()}")
    included = parse_file_types(job.get("include_types"))
    if included:
        for ext in included:
            lines.append(f"+ *.{ext}")
            lines.append(f"+ *.{ext.upper()}")
        lines.append("- *")
    return ("\n".join(lines) + "\n") if lines else ""


def duration_seconds(value: str) -> float:
    raw = str(value or "").strip()
    if not raw:
        return 0.0
    if not DURATION.fullmatch(raw):
        return 0.0
    total = 0.0
    for amount, unit in _DURATION_PART.findall(raw):
        total += float(amount) * _DURATION_SEC[unit]
    return total


def _share_paths_overlap(source: str, dest: str) -> bool:
    source = (source or "").strip("/")
    dest = (dest or "").strip("/")
    if source == dest:
        return True
    if not source or not dest:
        return True
    return source.startswith(dest + "/") or dest.startswith(source + "/")


def source_watch_fingerprint(job: dict, shares_root: Path) -> str:
    items: list[str] = []
    for mapping, root, path in iter_source_files(job, shares_root):
        try:
            stat = path.stat()
        except OSError:
            continue
        rel = path.relative_to(root).as_posix()
        items.append(f"{mapping.get('local') or ''}/{rel}|{stat.st_mtime_ns}|{stat.st_size}")
    digest = hashlib.sha256("\n".join(sorted(items)).encode()).hexdigest()
    return digest


def source_has_ready_files(job: dict, shares_root: Path, *, now_ts: float | None = None) -> bool:
    now_ts = time_now() if now_ts is None else now_ts
    min_age = duration_seconds(str(job.get("min_age") or ""))
    for _mapping, _root, path in iter_source_files(job, shares_root):
        try:
            age = now_ts - path.stat().st_mtime
        except OSError:
            continue
        if age >= min_age:
            return True
    return False


def time_now() -> float:
    return datetime.now().timestamp()


def source_still_changing(before: str, after: str) -> bool:
    return bool(before) and before != after


_SIZE_BYTES = {
    "": 1,
    "b": 1,
    "k": 1000,
    "kb": 1000,
    "kib": 1024,
    "m": 1000**2,
    "mb": 1000**2,
    "mib": 1024**2,
    "g": 1000**3,
    "gb": 1000**3,
    "gib": 1024**3,
    "t": 1000**4,
    "tb": 1000**4,
    "tib": 1024**4,
}


def parse_size_bytes(value: str) -> float | None:
    raw = str(value or "").strip()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([KkMmGgTt](?:i)?[Bb]?)?", raw)
    if not match:
        return None
    unit = (match.group(2) or "").lower()
    factor = _SIZE_BYTES.get(unit)
    if factor is None:
        return None
    return float(match.group(1)) * factor


def _counts_as_type_file(job: dict, rel_parts: tuple[str, ...], name: str) -> bool:
    if job.get("exclude_system", True) and _is_system_rel(rel_parts, name):
        return False
    return file_matches_job_types(name, job)


def _file_would_move(job: dict, path: Path, *, now_ts: float) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    min_age = duration_seconds(str(job.get("min_age") or ""))
    if min_age and (now_ts - stat.st_mtime) < min_age:
        return False
    limit = parse_size_bytes(str(job.get("max_size") or ""))
    if limit is not None and stat.st_size > limit:
        return False
    return True


def dir_has_remaining_type_files(
    job: dict,
    directory: Path,
    root: Path,
    *,
    assume_moved: bool = False,
    now_ts: float | None = None,
) -> bool:
    now_ts = time_now() if now_ts is None else now_ts
    try:
        walker = os.walk(directory, followlinks=False)
    except OSError:
        return True
    for current, dirnames, filenames in walker:
        current_path = Path(current)
        dirnames[:] = [name for name in dirnames if not (current_path / name).is_symlink()]
        for name in filenames:
            path = current_path / name
            if path.is_symlink() or not path.is_file():
                continue
            try:
                rel_parts = path.relative_to(root).parts
            except ValueError:
                return True
            if not _counts_as_type_file(job, rel_parts, name):
                continue
            if assume_moved and _file_would_move(job, path, now_ts=now_ts):
                continue
            return True
    return False


def source_dirs_to_prune(
    job: dict,
    shares_root: Path,
    *,
    assume_moved: bool = False,
    now_ts: float | None = None,
) -> list[tuple[Path, Path, Path]]:
    """Unterordner der Quelle, die nach dem Verschieben keine Dateien der gewählten Typen mehr haben."""
    if not (
        job.get("share_enabled")
        and target_cfg(job, "share")["mode"] == "move"
        and job.get("share_prune_dirs")
    ):
        return []
    found: list[tuple[Path, Path, Path]] = []
    shares_base = shares_root.resolve()
    for mapping in job.get("mappings") or []:
        try:
            root = local_path(shares_root, mapping.get("local") or "")
        except ValueError:
            continue
        root = root.resolve()
        try:
            root.relative_to(shares_base)
        except ValueError:
            continue
        candidates: list[Path] = []
        for current, dirnames, _filenames in os.walk(root, followlinks=False, topdown=True):
            current_path = Path(current)
            dirnames[:] = [name for name in dirnames if not (current_path / name).is_symlink()]
            if current_path == root:
                continue
            candidates.append(current_path)
        candidates.sort(key=lambda item: len(item.parts), reverse=True)
        for directory in candidates:
            try:
                resolved = directory.resolve()
                resolved.relative_to(root)
                resolved.relative_to(shares_base)
            except (OSError, ValueError):
                continue
            if resolved == root or resolved == shares_base:
                continue
            if dir_has_remaining_type_files(
                job, resolved, root, assume_moved=assume_moved, now_ts=now_ts
            ):
                continue
            found.append((root, resolved, shares_base))
    return found


def prune_source_dirs(
    job: dict,
    shares_root: Path,
    *,
    dry_run: bool = False,
    assume_moved: bool = False,
    now_ts: float | None = None,
) -> list[str]:
    removed: list[str] = []
    seen: set[str] = set()
    for root, directory, _shares_base in source_dirs_to_prune(
        job, shares_root, assume_moved=assume_moved or dry_run, now_ts=now_ts
    ):
        try:
            rel = directory.relative_to(shares_root.resolve()).as_posix()
        except ValueError:
            continue
        if rel in seen:
            continue
        if not dry_run:
            if not directory.is_dir() or directory.is_symlink():
                continue
            if dir_has_remaining_type_files(job, directory, root, assume_moved=False, now_ts=now_ts):
                continue
            shutil.rmtree(directory)
        seen.add(rel)
        removed.append(rel)
    return removed


def option_signature(job: dict) -> str:
    payload = {
        "compare": job["compare"],
        "min_age": job["min_age"],
        "max_size": job["max_size"],
        "excludes": job["excludes"],
        "exclude_system": job["exclude_system"],
        "include_types": job.get("include_types") or "",
        "exclude_types": job.get("exclude_types") or "",
        "share_prune_dirs": bool(job.get("share_prune_dirs")),
        "copy_links": job["copy_links"],
        "create_empty_dirs": job["create_empty_dirs"],
        "version_dir": job["version_dir"],
    }
    raw = repr(sorted(payload.items())).encode()
    return hashlib.sha256(raw).hexdigest()


def _ocr_languages(value) -> str:
    from app.ocr import normalize_languages

    return normalize_languages(value)


def _parse_time(value: str) -> str:
    match = re.fullmatch(r"(\d{2}):(\d{2})(?::\d{2})?", str(value or "").strip())
    if not match:
        raise ValueError("Uhrzeit als HH:MM angeben")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise ValueError("Uhrzeit ungültig")
    return f"{hour:02d}:{minute:02d}"


def _schedule(raw) -> dict:
    src = raw if isinstance(raw, dict) else {}
    kind = str(src.get("type") or "manual")
    if kind not in SCHEDULE_TYPES:
        raise ValueError("Zeitplan ungültig")
    try:
        interval = int(src.get("interval_minutes") or 60)
    except (TypeError, ValueError) as exc:
        raise ValueError("Intervall ungültig") from exc
    if interval < 5 or interval > 7 * 24 * 60:
        raise ValueError("Intervall zwischen 5 Minuten und 7 Tagen wählen")
    try:
        weekday = int(src.get("weekday") if src.get("weekday") is not None else 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("Wochentag ungültig") from exc
    if weekday < 0 or weekday > 6:
        raise ValueError("Wochentag ungültig")
    cron = " ".join(str(src.get("cron") or "").split())
    if kind == "cron":
        if len(cron.split()) != 5:
            raise ValueError("Cron braucht 5 Felder: Minute Stunde Tag Monat Wochentag")
        try:
            croniter(cron)
        except (ValueError, KeyError) as exc:
            raise ValueError("Cron-Ausdruck ungültig") from exc
    return {
        "type": kind,
        "interval_minutes": interval,
        "time": _parse_time(str(src.get("time") or "03:00")),
        "weekday": weekday,
        "cron": cron or "0 3 * * *",
    }


def aware(now: datetime, tz: ZoneInfo) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=tz)
    return now.astimezone(tz)


def next_occurrence(schedule: dict, now: datetime, tz: ZoneInfo) -> datetime | None:
    now = aware(now, tz)
    kind = schedule["type"]
    if kind == "manual":
        return None
    if kind == "interval":
        return now + timedelta(minutes=int(schedule["interval_minutes"]))
    hour, minute = (int(part) for part in schedule["time"].split(":"))
    if kind == "daily":
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        return candidate
    if kind == "weekly":
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        days = (int(schedule["weekday"]) - candidate.weekday()) % 7
        candidate += timedelta(days=days)
        if candidate <= now:
            candidate += timedelta(days=7)
        return candidate
    nxt = croniter(schedule["cron"], now).get_next(datetime)
    if nxt.tzinfo is None:
        nxt = nxt.replace(tzinfo=tz)
    else:
        nxt = nxt.astimezone(tz)
    return nxt


def schedule_label(job: dict) -> str:
    schedule = job.get("schedule") if isinstance(job.get("schedule"), dict) else {}
    kind = str(schedule.get("type") or "manual")
    if kind == "manual":
        return "nur manuell"
    if kind == "interval":
        minutes = int(schedule.get("interval_minutes") or 60)
        if minutes % 1440 == 0:
            days = minutes // 1440
            return f"alle {days} Tag" if days == 1 else f"alle {days} Tage"
        if minutes % 60 == 0:
            hours = minutes // 60
            return f"alle {hours} Stunde" if hours == 1 else f"alle {hours} Stunden"
        return f"alle {minutes} Minuten"
    if kind == "daily":
        return f"täglich um {schedule.get('time') or '03:00'}"
    if kind == "weekly":
        return f"{WEEKDAYS[int(schedule.get('weekday') or 0)]} um {schedule.get('time') or '03:00'}"
    return f"Cron {schedule.get('cron') or '0 3 * * *'}"


def slugify(name: str, job_id: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-._")[:40]
    if not base:
        base = "auftrag"
    return f"{base}-{job_id[:8]}"


def backup_prefix(job: dict) -> str:
    version_dir = str(job.get("version_dir") or "").strip("/")
    return f"{version_dir}/{slugify(job['name'], job['id'])}".strip("/")


def _overlaps(sync_remote: str, backup: str) -> bool:
    sync_remote = sync_remote.strip("/")
    backup = backup.strip("/")
    if not sync_remote or not backup:
        return False
    return sync_remote == backup or sync_remote.startswith(backup + "/") or backup.startswith(sync_remote + "/")


def bisync_signature_matches(old: dict | None, job: dict) -> bool:
    if not old:
        return False
    if target_cfg(old, "kdrive")["mode"] != "bisync" or target_cfg(job, "kdrive")["mode"] != "bisync":
        return False
    if not old.get("kdrive_enabled", True) or not job.get("kdrive_enabled", True):
        return False
    return old.get("option_signature") == job["option_signature"]


def prepare_job(
    raw: dict,
    *,
    old: dict | None,
    shares_root: Path,
    now: datetime,
    tz: ZoneInfo,
    relax_confirm: bool = False,
    synology_root: Path | None = None,
    remotes_root: Path | None = None,
    default_synology_share: str = "",
) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Ungültige Daten")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("Name fehlt")
    if len(name) > 80 or any(ord(ch) < 32 for ch in name):
        raise ValueError("Name ist ungültig")
    if "kdrive_enabled" in raw:
        kdrive_enabled = as_bool(raw.get("kdrive_enabled"), True)
    else:
        kdrive_enabled = as_bool((old or {}).get("kdrive_enabled"), True)
    if "synology_enabled" in raw:
        synology_enabled = as_bool(raw.get("synology_enabled"), False)
    else:
        synology_enabled = as_bool((old or {}).get("synology_enabled"), False)
    if "share_enabled" in raw:
        share_enabled = as_bool(raw.get("share_enabled"), False)
    else:
        share_enabled = as_bool((old or {}).get("share_enabled"), False)
    if not kdrive_enabled and not synology_enabled and not share_enabled:
        raise ValueError("Mindestens ein Ziel muss aktiv sein")
    legacy_mode = str(raw.get("mode") or (old or {}).get("mode") or "upload")
    legacy_existing = str(raw.get("existing") or (old or {}).get("existing") or "newer")
    legacy_conflict = str(raw.get("conflict") or (old or {}).get("conflict") or "newer")

    def _field(key: str, fallback: str) -> str:
        if key in raw and raw.get(key) not in (None, ""):
            return str(raw.get(key)).strip()
        if old and old.get(key) not in (None, ""):
            return str(old.get(key)).strip()
        return fallback

    kdrive_mode = _field("kdrive_mode", legacy_mode)
    kdrive_existing = _field("kdrive_existing", legacy_existing)
    kdrive_conflict = _field("kdrive_conflict", legacy_conflict)
    synology_mode = _field(
        "synology_mode",
        "upload" if legacy_mode == "bisync" else legacy_mode,
    )
    synology_existing = _field("synology_existing", legacy_existing)
    share_mode = _field(
        "share_mode",
        "upload" if legacy_mode in {"bisync", "download", "mirror_down"} else legacy_mode,
    )
    share_existing = _field("share_existing", legacy_existing)
    if kdrive_enabled and kdrive_mode not in MODES:
        raise ValueError("WebDAV: Synchronisationsart ungültig")
    if synology_enabled and synology_mode not in MODES:
        raise ValueError("SMB: Synchronisationsart ungültig")
    if synology_enabled and synology_mode == "bisync":
        raise ValueError("Beidseitiger Abgleich gilt nur für WebDAV.")
    if share_enabled and share_mode not in SHARE_MODES:
        raise ValueError("Share: Kopieren, Verschieben oder Angleichen wählen")
    active_targets = int(kdrive_enabled) + int(synology_enabled) + int(share_enabled)
    uses_move_preview = (
        (kdrive_enabled and kdrive_mode in MOVE_MODES)
        or (synology_enabled and synology_mode in MOVE_MODES)
        or (share_enabled and share_mode in MOVE_MODES)
    )
    if uses_move_preview and active_targets > 1:
        raise ValueError(
            "Verschieben geht nur mit einem aktiven Ziel. "
            "Sonst fehlt die Quelldatei für das zweite Ziel."
        )
    if kdrive_enabled and kdrive_existing not in EXISTING:
        raise ValueError("WebDAV: Umgang mit vorhandenen Dateien ungültig")
    if synology_enabled and synology_existing not in EXISTING:
        raise ValueError("SMB: Umgang mit vorhandenen Dateien ungültig")
    if share_enabled and share_existing not in EXISTING:
        raise ValueError("Share: Umgang mit vorhandenen Dateien ungültig")
    if kdrive_enabled and kdrive_conflict not in CONFLICTS:
        raise ValueError("WebDAV: Konfliktregel ungültig")
    # Anzeige / Kompatibilität: primäres Ziel WebDAV, sonst SMB, sonst Share
    if kdrive_enabled:
        mode, existing, conflict = kdrive_mode, kdrive_existing, kdrive_conflict
    elif synology_enabled:
        mode, existing, conflict = synology_mode, synology_existing, "newer"
    else:
        mode, existing, conflict = share_mode, share_existing, "newer"
    synology_share = str(
        raw.get("synology_share")
        if "synology_share" in raw
        else (old or {}).get("synology_share") or default_synology_share or ""
    ).strip()
    rclone_remote = str(
        raw.get("rclone_remote")
        if "rclone_remote" in raw
        else (old or {}).get("rclone_remote") or ""
    ).strip()
    if rclone_remote and not RCLONE_REMOTE_NAME.fullmatch(rclone_remote):
        raise ValueError("WebDAV-Remote ist ungültig")
    if synology_enabled:
        if remotes_root is not None:
            if not remotes_root.is_dir():
                raise ValueError(
                    f"SMB-Remotes fehlen. Im Template den Path Remotes auf {SYNOLOGY_EXAMPLE} setzen "
                    "und Edit → Apply."
                )
            if not synology_share:
                raise ValueError("SMB-Share für diesen Auftrag wählen")
            synology_root = resolve_synology_root(remotes_root, synology_share)
            if not synology_root.is_dir():
                raise ValueError(
                    f"SMB-Share «{synology_share}» fehlt oder ist nicht eingehängt. "
                    "Unter Unassigned Devices einhängen."
                )
        elif synology_root is None or not Path(synology_root).is_dir():
            raise ValueError(
                f"SMB-Remotes fehlen. Im Template den Path Remotes auf {SYNOLOGY_EXAMPLE} setzen "
                "und Edit → Apply."
            )
    compare = str(raw.get("compare") or "modtime")
    if compare not in COMPARES:
        raise ValueError("Vergleich ungültig")
    delete_mode = str(raw.get("delete_mode") or "after")
    if delete_mode not in DELETE_MODES:
        raise ValueError("Löschzeitpunkt ungültig")
    try:
        transfers = int(raw.get("transfers") or 4)
        keep_days = int(raw.get("version_keep_days") or 0)
        max_delete = int(raw.get("max_delete") or 50)
    except (TypeError, ValueError) as exc:
        raise ValueError("Zahl ungültig") from exc
    if transfers < 1 or transfers > 16:
        raise ValueError("Parallele Übertragungen zwischen 1 und 16 wählen")
    if keep_days < 0 or keep_days > 3650:
        raise ValueError("Aufbewahrung der Versionen zwischen 0 und 3650 Tagen")
    if max_delete < 1 or max_delete > 100:
        raise ValueError("Löschgrenze zwischen 1 und 100 Prozent")
    min_age = str(raw.get("min_age") or "").strip()
    max_size = str(raw.get("max_size") or "").strip()
    bandwidth = str(raw.get("bandwidth") or "").strip()
    if min_age and not DURATION.fullmatch(min_age):
        raise ValueError("Mindestalter ungültig, zum Beispiel 1m oder 2h")
    if max_size and not SIZE.fullmatch(max_size):
        raise ValueError("Maximale Dateigrösse ungültig, zum Beispiel 2G")
    if bandwidth and not BANDWIDTH.fullmatch(bandwidth):
        raise ValueError("Bandbreitenlimit ungültig, zum Beispiel 10M")
    excludes = str(raw.get("excludes") or "")
    if len(excludes) > 8000:
        raise ValueError("Ausschlüsse sind zu lang")
    include_types = format_file_types(raw.get("include_types") if "include_types" in raw else (old or {}).get("include_types"))
    exclude_types = format_file_types(raw.get("exclude_types") if "exclude_types" in raw else (old or {}).get("exclude_types"))
    share_prune_dirs = as_bool(
        raw.get("share_prune_dirs") if "share_prune_dirs" in raw else (old or {}).get("share_prune_dirs")
    )
    prune_dirs = bool(share_enabled and share_mode == "move" and share_prune_dirs)
    live_watch = as_bool(raw.get("live_watch") if "live_watch" in raw else (old or {}).get("live_watch"))
    live_watch_awake_only = as_bool(
        raw.get("live_watch_awake_only") if "live_watch_awake_only" in raw else (old or {}).get("live_watch_awake_only")
    )
    version_dir = clean_rel(raw.get("version_dir") or "_Versionen", label="Versionsordner")
    if not version_dir:
        raise ValueError("Versionsordner fehlt")
    mappings_raw = raw.get("mappings")
    if not isinstance(mappings_raw, list) or not mappings_raw:
        raise ValueError("Mindestens ein Ordnerpaar")
    if len(mappings_raw) > 100:
        raise ValueError("Höchstens 100 Ordnerpaare")
    confirm_root = as_bool(raw.get("confirm_root"))
    mappings = []
    seen: set[str] = set()
    for item in mappings_raw:
        if not isinstance(item, dict):
            raise ValueError("Ordnerpaar ungültig")
        local = clean_rel(item.get("local"), label="Unraid-Ordner")
        remote = clean_rel(item.get("remote"), label="WebDAV-Ordner") if kdrive_enabled else ""
        synology = clean_rel(item.get("synology"), label="SMB-Ordner") if synology_enabled else ""
        share = clean_rel(item.get("share"), label="Ziel-Share") if share_enabled else ""
        if local in seen:
            raise ValueError(f"Unraid-Ordner doppelt: {local or '/'}")
        seen.add(local)
        if local == "" and not confirm_root and not relax_confirm:
            raise ValueError("Bestätige, dass der gesamte gemountete Inhalt synchronisiert werden soll.")
        local_path(shares_root, local)
        if kdrive_enabled and remote == "" and not relax_confirm and kdrive_mode in {"download", "mirror_down", "bisync"}:
            # leerer Remote-Pfad = Wurzel ist erlaubt
            pass
        if synology_enabled and synology_root is not None:
            dest_must_exist = synology_mode in {"download", "mirror_down"}
            under_root(synology_root, synology, label="SMB-Ordner", must_exist=dest_must_exist)
        if share_enabled:
            if not share:
                raise ValueError("Zielordner auf dem anderen Share fehlt")
            if _share_paths_overlap(local, share):
                raise ValueError("Quelle und Ziel-Share dürfen sich nicht überlappen")
            under_root(shares_root, share, label="Ziel-Share", must_exist=False)
        if prune_dirs and not local:
            raise ValueError("Unterordner löschen geht nur, wenn die Quelle ein Ordner ist.")
        mappings.append(
            {
                "local": local,
                "remote": remote,
                "synology": synology,
                "share": share,
                "bisync_ready": False,
            }
        )
    mirror_modes = set()
    if kdrive_enabled and kdrive_mode in MIRROR_MODES:
        mirror_modes.add(kdrive_mode)
    if synology_enabled and synology_mode in MIRROR_MODES:
        mirror_modes.add(synology_mode)
    if share_enabled and share_mode in MIRROR_MODES:
        mirror_modes.add(share_mode)
    uses_move = (kdrive_enabled and kdrive_mode in MOVE_MODES) or (
        synology_enabled and synology_mode in MOVE_MODES
    ) or (share_enabled and share_mode in MOVE_MODES)
    if uses_move and not as_bool(raw.get("confirm_delete")) and not relax_confirm:
        raise ValueError(
            "Bestätige das Löschen der Quelldateien nach dem erfolgreichen Verschieben."
        )
    if mirror_modes and not as_bool(raw.get("confirm_delete")) and not relax_confirm:
        if "mirror_down" in mirror_modes and "mirror_up" not in mirror_modes:
            raise ValueError("Bestätige das Löschen lokaler Dateien, die auf dem Ziel fehlen.")
        raise ValueError("Bestätige das Löschen von Zieldateien, die lokal fehlen.")
    job_id = str((old or {}).get("id") or "")
    if not re.fullmatch(r"[0-9a-f-]{36}", job_id):
        job_id = str(uuid.uuid4())
    job = {
        "id": job_id,
        "name": name,
        "enabled": as_bool(raw.get("enabled"), True),
        "kdrive_enabled": kdrive_enabled,
        "synology_enabled": synology_enabled,
        "share_enabled": share_enabled,
        "synology_share": synology_share if synology_enabled else "",
        "rclone_remote": rclone_remote if kdrive_enabled else "",
        "mappings": mappings,
        "mode": mode,
        "existing": existing,
        "conflict": conflict,
        "kdrive_mode": kdrive_mode if kdrive_enabled else "upload",
        "kdrive_existing": kdrive_existing if kdrive_enabled else "newer",
        "kdrive_conflict": kdrive_conflict if kdrive_enabled else "newer",
        "synology_mode": synology_mode if synology_enabled else "upload",
        "synology_existing": synology_existing if synology_enabled else "newer",
        "share_mode": share_mode if share_enabled else "upload",
        "share_existing": share_existing if share_enabled else "newer",
        "version_dir": version_dir,
        "version_keep_days": keep_days,
        "compare": compare,
        "transfers": transfers,
        "bandwidth": bandwidth,
        "min_age": min_age,
        "max_size": max_size,
        "exclude_system": as_bool(raw.get("exclude_system"), True),
        "excludes": excludes.replace("\r\n", "\n").replace("\r", "\n"),
        "include_types": include_types,
        "exclude_types": exclude_types,
        "share_prune_dirs": prune_dirs,
        "live_watch": live_watch,
        "live_watch_awake_only": bool(live_watch and live_watch_awake_only),
        "create_empty_dirs": as_bool(raw.get("create_empty_dirs"), True),
        "copy_links": as_bool(raw.get("copy_links")),
        "track_renames": as_bool(raw.get("track_renames")),
        "verbose": as_bool(raw.get("verbose")),
        "delete_mode": delete_mode,
        "max_delete": max_delete,
        "confirm_delete": as_bool(raw.get("confirm_delete")),
        "confirm_root": confirm_root,
        "ocr_pdf": as_bool(raw.get("ocr_pdf")),
        "ocr_languages": _ocr_languages(raw.get("ocr_languages")),
        "schedule": _schedule(raw.get("schedule")),
        "created_at": (old or {}).get("created_at") or aware(now, tz).isoformat(),
        "updated_at": aware(now, tz).isoformat(),
        "last_run_at": (old or {}).get("last_run_at"),
        "last_status": (old or {}).get("last_status"),
        "last_summary": (old or {}).get("last_summary") or "",
        "watch_fp": None if live_watch and not (old or {}).get("live_watch") else (old or {}).get("watch_fp"),
        "watch_seen_fp": None if live_watch and not (old or {}).get("live_watch") else (old or {}).get("watch_seen_fp"),
        "watch_pending": False if live_watch and not (old or {}).get("live_watch") else bool((old or {}).get("watch_pending")),
    }
    render_filters(job)
    job["option_signature"] = option_signature(job)
    prefix = backup_prefix(job)
    for mapping in job["mappings"]:
        if kdrive_enabled and kdrive_existing == "version" and _overlaps(mapping["remote"], prefix):
            raise ValueError(
                "Der Versionsordner liegt im synchronisierten WebDAV-Ordner. "
                "Wähle einen Ordner daneben, zum Beispiel _Versionen."
            )
        if synology_enabled and synology_existing == "version" and _overlaps(mapping["synology"], prefix):
            raise ValueError(
                "Der Versionsordner liegt im synchronisierten SMB-Ordner. "
                "Wähle einen Ordner daneben, zum Beispiel _Versionen."
            )
        if share_enabled and share_existing == "version" and _overlaps(mapping["share"], prefix):
            raise ValueError(
                "Der Versionsordner liegt im synchronisierten Ziel-Share. "
                "Wähle einen Ordner daneben, zum Beispiel _Versionen."
            )
    ready_by_pair: dict[tuple[str, str], bool] = {}
    if bisync_signature_matches(old, job):
        for mapping in old.get("mappings") or []:
            ready_by_pair[(mapping.get("local", ""), mapping.get("remote", ""))] = bool(mapping.get("bisync_ready"))
    for mapping in job["mappings"]:
        mapping["bisync_ready"] = bool(ready_by_pair.get((mapping["local"], mapping["remote"]), False))
    if old and old.get("schedule") == job["schedule"] and old.get("next_run"):
        job["next_run"] = old.get("next_run")
    else:
        nxt = next_occurrence(job["schedule"], now, tz)
        job["next_run"] = nxt.isoformat() if nxt else None
    return job


def schedule_block(job: dict) -> str:
    if not job.get("kdrive_enabled", True) or target_cfg(job, "kdrive")["mode"] != "bisync":
        return ""
    if all(mapping.get("bisync_ready") for mapping in job.get("mappings") or []):
        return ""
    return "Zeitplan wartet auf den einmaligen Erstabgleich."


def webdav_label(job: dict) -> str:
    name = str(job.get("rclone_remote") or "").strip()
    return name or "WebDAV"


def describe(job: dict) -> str:
    parts = []
    if job.get("ocr_pdf"):
        langs = job.get("ocr_languages") or "deu+eng"
        parts.append(f"PDF-OCR aktiv ({langs}): PDFs werden vor dem Übertragen durchsuchbar gemacht.")
    if job.get("kdrive_enabled", True):
        cfg = target_cfg(job, "kdrive")
        parts.append(f"{webdav_label(job)}: " + MODE_TEXT.get(cfg["mode"], cfg["mode"]))
        if cfg["mode"] == "bisync":
            parts.append(CONFLICT_TEXT.get(cfg["conflict"], ""))
        else:
            parts.append(EXISTING_TEXT.get(cfg["existing"], ""))
        if cfg["existing"] == "version":
            parts.append(f"Versionen liegen unter {job.get('version_dir') or '_Versionen'}.")
    if job.get("synology_enabled"):
        cfg = target_cfg(job, "synology")
        share = (job.get("synology_share") or "").strip()
        label = f"SMB:{share}" if share else "SMB"
        parts.append(f"{label}: " + MODE_TEXT.get(cfg["mode"], cfg["mode"]))
        parts.append(EXISTING_TEXT.get(cfg["existing"], ""))
        if cfg["existing"] == "version":
            parts.append(f"Versionen liegen unter {job.get('version_dir') or '_Versionen'}.")
    if job.get("share_enabled"):
        cfg = target_cfg(job, "share")
        parts.append("Share: " + SHARE_MODE_TEXT.get(cfg["mode"], cfg["mode"]))
        parts.append(EXISTING_TEXT.get(cfg["existing"], ""))
        if cfg["existing"] == "version":
            parts.append(f"Versionen liegen unter {job.get('version_dir') or '_Versionen'}.")
    pairs = []
    for mapping in job.get("mappings") or []:
        local = mapping.get("local") or ""
        src = "der gesamte gemountete Inhalt" if not local else local
        ends = []
        if job.get("kdrive_enabled", True):
            ends.append(f"{webdav_label(job)}:" + (mapping.get("remote") or "/"))
        if job.get("synology_enabled"):
            share = (job.get("synology_share") or "").strip()
            sub = (mapping.get("synology") or "").strip("/")
            if share and sub:
                ends.append(f"SMB:{share}/{sub}")
            elif share:
                ends.append(f"SMB:{share}")
            else:
                ends.append(f"SMB:{sub or '/'}")
        if job.get("share_enabled"):
            ends.append("Share:" + ((mapping.get("share") or "").strip("/") or "/"))
        pairs.append(f"{src} → {' und '.join(ends)}")
    try:
        parts.append(f"Zeitplan: {schedule_label(job)}.")
    except (KeyError, TypeError, ValueError):
        parts.append("Zeitplan: —.")
    parts.append("Ordner: " + ("; ".join(pairs) if pairs else "—") + ".")
    if job.get("live_watch"):
        parts.append("Live-Überwachung: neue Dateien in der Quelle starten den Auftrag.")
        parts.append("Dateien, deren Grösse noch wächst, werden erst nach dem Schreiben übernommen.")
        if job.get("live_watch_awake_only"):
            parts.append("Schlafen die Unraid-Disks, wartet die Überwachung, bis sie wieder laufen.")
    included = str(job.get("include_types") or "").strip()
    excluded_types = str(job.get("exclude_types") or "").strip()
    if included:
        parts.append(f"Nur Dateitypen {included}.")
    if excluded_types:
        parts.append(f"Dateitypen ausgelassen: {excluded_types}.")
    if job.get("share_prune_dirs"):
        parts.append(
            "Unterordner ohne Dateien der gewählten Typen werden nach dem Verschieben gelöscht. "
            "Die gewählte Quelle bleibt. Andere Dateien in einem solchen Ordner werden mitgelöscht."
        )
    if job.get("exclude_system", True):
        parts.append("System- und Temporärdateien werden ausgelassen.")
    if job.get("min_age"):
        parts.append(f"Dateien jünger als {job['min_age']} warten bis zum nächsten Lauf.")
    block = schedule_block(job)
    if block:
        parts.append(block)
    return " ".join(part for part in parts if part)


def public_job(job: dict) -> dict:
    data = dict(job)
    try:
        data["description"] = describe(job)
    except Exception:
        data["description"] = ""
    try:
        data["schedule_label"] = schedule_label(job)
    except (KeyError, TypeError, ValueError):
        data["schedule_label"] = "—"
    data["schedule_block"] = schedule_block(job)
    mappings = job.get("mappings") or []
    data["bisync_ready"] = bool(mappings) and all(mapping.get("bisync_ready") for mapping in mappings)
    return data


def config_exclude(config_dir: Path, shares_root: Path) -> str | None:
    try:
        rel = config_dir.resolve().relative_to(shares_root.resolve()).as_posix()
    except ValueError:
        return None
    if not rel or rel == ".":
        return None
    return rel


def _common_flags(job: dict, *, config_path: Path, dry_run: bool) -> list[str]:
    argv = [
        "--config",
        str(config_path),
        "--transfers",
        str(job["transfers"]),
        "--checkers",
        str(max(8, int(job["transfers"]))),
        "--retries",
        "5",
        "--retries-sleep",
        "10s",
        "--low-level-retries",
        "10",
        "--timeout",
        "10m",
        "--contimeout",
        "60s",
        "--stats",
        "15s",
        "--stats-log-level",
        "NOTICE",
        "--log-level",
        "DEBUG" if dry_run else ("INFO" if job.get("verbose") else "NOTICE"),
    ]
    if job.get("create_empty_dirs"):
        argv.append("--create-empty-src-dirs")
    argv.append("--copy-links" if job.get("copy_links") else "--skip-links")
    if job.get("min_age"):
        argv.extend(["--min-age", job["min_age"]])
    if job.get("max_size"):
        argv.extend(["--max-size", job["max_size"]])
    if job.get("bandwidth"):
        argv.extend(["--bwlimit", job["bandwidth"]])
    if dry_run:
        argv.extend(["--dry-run", "--use-json-log"])
    return argv


def build_commands(
    job: dict,
    *,
    shares_root: Path,
    config_path: Path,
    filter_path: Path,
    workdir_base: Path,
    version_root: Path,
    dry_run: bool = False,
    resync: bool = False,
    stamp: str,
    remote_name: str = "kdrive",
    synology_root: Path | None = None,
) -> list[dict]:
    """Liefert Schritte mit argv und Probelauf-Marker. Ziele: kdrive, synology und/oder share."""
    steps: list[dict] = []
    slug = slugify(job["name"], job["id"])
    kdrive_on = job.get("kdrive_enabled", True)
    synology_on = bool(job.get("synology_enabled"))
    share_on = bool(job.get("share_enabled"))
    if synology_on and (synology_root is None or not Path(synology_root).is_dir()):
        raise ValueError(
            f"SMB-Remotes fehlen. Im Template den Path Remotes auf {SYNOLOGY_EXAMPLE} setzen "
            "und Edit → Apply."
        )
    kd = target_cfg(job, "kdrive")
    syn = target_cfg(job, "synology")
    shr = target_cfg(job, "share")
    for index, mapping in enumerate(job["mappings"]):
        local = local_path(shares_root, mapping["local"])
        local_s = str(local)
        leaf = f"{stamp}-{index}"
        local_backup = version_root / slug / stamp / str(index)

        if kdrive_on:
            mode = kd["mode"]
            existing = kd["existing"]
            conflict = kd["conflict"]
            src_is_local = mode in {"upload", "move", "mirror_up", "bisync"}
            if mode == "bisync":
                way = "both"
            elif mode in {"upload", "move", "mirror_up"}:
                way = "up"
            else:
                way = "down"
            use_backup = existing == "version" or (mode == "bisync" and resync)
            remote = mapping["remote"]
            remote_s = remote_spec(remote_name, remote)
            if mode == "bisync":
                argv = ["rclone", "bisync", local_s, remote_s]
            elif src_is_local:
                op = {"upload": "copy", "move": "move"}.get(mode, "sync")
                argv = ["rclone", op, local_s, remote_s]
            else:
                op = "copy" if mode == "download" else "sync"
                argv = ["rclone", op, remote_s, local_s]
            argv.extend(_common_flags(job, config_path=config_path, dry_run=dry_run))
            if mode == "bisync":
                digest = hashlib.sha1(f"{mapping['local']}\n{mapping['remote']}".encode()).hexdigest()[:12]
                argv.extend(
                    [
                        "--workdir",
                        str(workdir_base / job["id"] / digest),
                        "--filters-file",
                        str(filter_path),
                        "--resilient",
                        "--recover",
                        "--max-delete",
                        str(job["max_delete"]),
                        "--conflict-loser",
                        "pathname",
                        "--conflict-suffix",
                        "unraid,kdrive",
                    ]
                )
                if conflict == "both":
                    argv.extend(["--conflict-resolve", "none"])
                else:
                    resolved = {"newer": "newer", "larger": "larger", "local": "path1", "remote": "path2"}[conflict]
                    argv.extend(["--conflict-resolve", resolved])
                compare = {"modtime": "size,modtime", "checksum": "size,modtime,checksum", "size": "size"}[
                    job["compare"]
                ]
                argv.extend(["--compare", compare])
                if resync:
                    resync_mode = {
                        "newer": "newer",
                        "larger": "larger",
                        "local": "path1",
                        "remote": "path2",
                        "both": "newer",
                    }[conflict]
                    argv.extend(["--resync-mode", resync_mode])
            else:
                argv.extend(["--filter-from", str(filter_path)])
                if existing == "newer":
                    argv.append("--update")
                elif existing == "skip":
                    argv.append("--ignore-existing")
                if job["compare"] == "checksum" and existing != "newer":
                    argv.append("--checksum")
                elif job["compare"] == "size" and existing != "newer":
                    argv.append("--size-only")
                if mode in MIRROR_MODES:
                    if job.get("track_renames"):
                        argv.extend(["--track-renames", "--delete-after"])
                    else:
                        argv.append(
                            {
                                "after": "--delete-after",
                                "during": "--delete-during",
                                "before": "--delete-before",
                            }[job["delete_mode"]]
                        )
            if use_backup:
                remote_backup = f"{job['version_dir'].strip('/')}/{slug}/{stamp}/{index}"
                if mode == "bisync":
                    argv.extend(
                        [
                            "--backup-dir1",
                            str(local_backup),
                            "--backup-dir2",
                            remote_spec(remote_name, remote_backup),
                            "--suffix",
                            leaf,
                            "--suffix-keep-extension",
                        ]
                    )
                elif mode in {"upload", "move", "mirror_up"}:
                    argv.extend(
                        [
                            "--backup-dir",
                            remote_spec(remote_name, remote_backup),
                            "--suffix",
                            leaf,
                            "--suffix-keep-extension",
                        ]
                    )
                else:
                    argv.extend(
                        ["--backup-dir", str(local_backup), "--suffix", leaf, "--suffix-keep-extension"]
                    )
            steps.append(
                {
                    "target": "kdrive",
                    "argv": argv,
                    "plan": {
                        "local": mapping.get("local") or "",
                        "remote": mapping.get("remote") or "",
                        "dir": way,
                        "version": use_backup,
                        "deletes": mode in {"mirror_up", "mirror_down"},
                        "target": "kdrive",
                    },
                }
            )

        if synology_on:
            assert synology_root is not None
            mode = syn["mode"]
            existing = syn["existing"]
            src_is_local = mode in {"upload", "move", "mirror_up"}
            way = "up" if src_is_local else "down"
            use_backup = existing == "version"
            syn_rel = mapping.get("synology") or ""
            syn_path = under_root(
                synology_root,
                syn_rel,
                label="SMB-Ordner",
                must_exist=mode in {"download", "mirror_down"},
            )
            if mode in {"upload", "move", "mirror_up"} and not syn_path.exists() and not dry_run:
                syn_path.mkdir(parents=True, exist_ok=True)
            syn_s = str(syn_path)
            if mode == "move":
                op = "move"
            elif mode in {"upload", "download"}:
                op = "copy"
            else:
                op = "sync"
            if src_is_local:
                argv = ["rclone", op, local_s, syn_s]
            else:
                argv = ["rclone", op, syn_s, local_s]
            argv.extend(_common_flags(job, config_path=config_path, dry_run=dry_run))
            argv.extend(["--filter-from", str(filter_path)])
            if existing == "newer":
                argv.append("--update")
            elif existing == "skip":
                argv.append("--ignore-existing")
            if job["compare"] == "checksum" and existing != "newer":
                argv.append("--checksum")
            elif job["compare"] == "size" and existing != "newer":
                argv.append("--size-only")
            if mode in MIRROR_MODES:
                if job.get("track_renames"):
                    argv.extend(["--track-renames", "--delete-after"])
                else:
                    argv.append(
                        {
                            "after": "--delete-after",
                            "during": "--delete-during",
                            "before": "--delete-before",
                        }[job["delete_mode"]]
                    )
            if use_backup:
                syn_backup = under_root(
                    synology_root,
                    f"{job['version_dir'].strip('/')}/{slug}/{stamp}/{index}",
                    label="SMB-Versionsordner",
                    must_exist=False,
                )
                if mode in {"upload", "move", "mirror_up"}:
                    syn_backup.mkdir(parents=True, exist_ok=True)
                    argv.extend(
                        ["--backup-dir", str(syn_backup), "--suffix", leaf, "--suffix-keep-extension"]
                    )
                else:
                    argv.extend(
                        ["--backup-dir", str(local_backup), "--suffix", leaf, "--suffix-keep-extension"]
                    )
            steps.append(
                {
                    "target": "synology",
                    "argv": argv,
                    "plan": {
                        "local": mapping.get("local") or "",
                        "remote": syn_rel,
                        "dir": way,
                        "version": use_backup,
                        "deletes": mode in {"mirror_up", "mirror_down"},
                        "target": "synology",
                    },
                }
            )

        if share_on:
            mode = shr["mode"]
            existing = shr["existing"]
            way = "up"
            use_backup = existing == "version"
            share_rel = mapping.get("share") or ""
            share_path = under_root(
                shares_root,
                share_rel,
                label="Ziel-Share",
                must_exist=False,
            )
            if not share_path.exists() and not dry_run:
                share_path.mkdir(parents=True, exist_ok=True)
            share_s = str(share_path)
            if mode == "move":
                op = "move"
            elif mode == "upload":
                op = "copy"
            else:
                op = "sync"
            argv = ["rclone", op, local_s, share_s]
            argv.extend(_common_flags(job, config_path=config_path, dry_run=dry_run))
            argv.extend(["--filter-from", str(filter_path)])
            if existing == "newer":
                argv.append("--update")
            elif existing == "skip":
                argv.append("--ignore-existing")
            if job["compare"] == "checksum" and existing != "newer":
                argv.append("--checksum")
            elif job["compare"] == "size" and existing != "newer":
                argv.append("--size-only")
            if mode in MIRROR_MODES:
                if job.get("track_renames"):
                    argv.extend(["--track-renames", "--delete-after"])
                else:
                    argv.append(
                        {
                            "after": "--delete-after",
                            "during": "--delete-during",
                            "before": "--delete-before",
                        }[job["delete_mode"]]
                    )
            if use_backup:
                share_backup = under_root(
                    shares_root,
                    f"{job['version_dir'].strip('/')}/{slug}/{stamp}/{index}",
                    label="Share-Versionsordner",
                    must_exist=False,
                )
                share_backup.mkdir(parents=True, exist_ok=True)
                argv.extend(
                    ["--backup-dir", str(share_backup), "--suffix", leaf, "--suffix-keep-extension"]
                )
            steps.append(
                {
                    "target": "share",
                    "argv": argv,
                    "plan": {
                        "local": mapping.get("local") or "",
                        "remote": share_rel,
                        "dir": way,
                        "version": use_backup,
                        "deletes": mode in {"mirror_up", "mirror_down"},
                        "target": "share",
                    },
                }
            )
    if not steps:
        raise ValueError("Kein aktives Ziel für diesen Auftrag")
    return steps


def command_argvs(steps: list[dict]) -> list[list[str]]:
    return [step["argv"] for step in steps]


def format_command(argv: list[str]) -> str:
    return shlex.join(argv)


def _prefix_rest(token: str, root: str) -> str | None:
    root = root.rstrip("/\\")
    if not root:
        return None
    if token == root:
        return ""
    for sep in ("/", "\\"):
        prefix = root + sep
        if token.startswith(prefix):
            return token[len(prefix) :].replace("\\", "/")
    return None


def _quote_var(var: str, rest: str) -> str:
    rest = rest.strip("/")
    if not rest:
        return f'"{var}"'
    safe = rest.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{var}/{safe}"'


def _shell_word(
    token: str,
    *,
    filter_path: str,
    config_path: str,
    shares_root: str,
    config_dir: str,
    synology_root: str = "",
) -> str:
    if token == filter_path:
        return '"$FILTER"'
    if token == config_path:
        return '"$RCLONE_CONFIG"'
    pairs = [(shares_root, "${SHARES}"), (config_dir, "${CONFIG_DIR}")]
    if synology_root:
        pairs.append((synology_root, "${SYNOLOGY}"))
    pairs = sorted(pairs, key=lambda item: len(item[0]), reverse=True)
    for root, var in pairs:
        rest = _prefix_rest(token, root)
        if rest is not None:
            return _quote_var(var, rest)
    return shlex.quote(token)


def host_sync_script(
    job: dict,
    *,
    shares_root: Path,
    config_dir: Path,
    remote_name: str,
    extra_excludes: list[str] | None = None,
    host_shares: str = HOST_SHARES,
    host_config: str = HOST_CONFIG,
    host_rclone_config: str = HOST_RCLONE_CONFIG,
    synology_root: Path | None = None,
    host_synology: str = HOST_SYNOLOGY,
) -> tuple[str, str]:
    """Shell-Skript für Unraid User Scripts. Nutzt rclone für kDrive und/oder Synology."""
    filters = render_filters(job, extra_excludes)
    config_base = config_dir.resolve()
    shares_base = shares_root.resolve()
    syn_base = synology_root.resolve() if synology_root and synology_root.is_dir() else None
    filter_path = config_base / "filters" / f"{job['id']}.txt"
    config_path = config_base / "rclone-active.conf"
    steps = build_commands(
        job,
        shares_root=shares_base,
        config_path=config_path,
        filter_path=filter_path,
        workdir_base=config_base / "bisync",
        version_root=config_base / "versions",
        dry_run=False,
        resync=False,
        stamp="lauf",
        remote_name=remote_name,
        synology_root=syn_base,
    )
    rendered = []
    for step in steps:
        words = [
            _shell_word(
                part,
                filter_path=str(filter_path),
                config_path=str(config_path),
                shares_root=str(shares_base),
                config_dir=str(config_base),
                synology_root=str(syn_base) if syn_base else "",
            )
            for part in step["argv"]
        ]
        rendered.append(" ".join(words))
    delim = "INFOMANIAK_FILTER"
    while delim in filters:
        delim += "X"
    name = " ".join(str(job.get("name") or "Auftrag").split()) or "Auftrag"
    body = filters if filters.endswith("\n") or not filters else filters + "\n"
    needs_rclone_conf = job.get("kdrive_enabled", True)
    lines = [
        "#!/bin/bash",
        f"# Sync-Skript für den Auftrag {name}",
        "# In Unraid User Scripts einfügen.",
        "# Pfade entsprechen dem Unraid-Template und können hier angepasst werden.",
        "set -euo pipefail",
        f"SHARES={shlex.quote(host_shares)}",
        f"CONFIG_DIR={shlex.quote(host_config)}",
        f"RCLONE_CONFIG={shlex.quote(host_rclone_config)}",
    ]
    if job.get("synology_enabled"):
        lines.append(f"SYNOLOGY={shlex.quote(host_synology)}")
    if needs_rclone_conf:
        lines.extend(
            [
                'if [[ ! -f "$RCLONE_CONFIG" ]]; then',
                '  echo "rclone-Konfiguration fehlt: $RCLONE_CONFIG" >&2',
                "  exit 1",
                "fi",
            ]
        )
    lines.extend(
        [
            "if ! command -v rclone >/dev/null 2>&1; then",
            '  echo "rclone ist auf diesem System nicht vorhanden" >&2',
            "  exit 1",
            "fi",
            'FILTER="$(mktemp)"',
            "trap 'rm -f \"$FILTER\"' EXIT",
            f"cat > \"$FILTER\" << '{delim}'",
            body.rstrip("\n"),
            delim,
            *rendered,
        ]
    )
    if job.get("share_prune_dirs"):
        lines.extend(_host_prune_script(job))
    lines.append("")
    return f"{slugify(job['name'], job['id'])}.sh", "\n".join(lines)


def _host_prune_script(job: dict) -> list[str]:
    included = parse_file_types(job.get("include_types"))
    excluded = parse_file_types(job.get("exclude_types"))
    lines = [
        "",
        "# Unterordner ohne Dateien der gewählten Typen löschen. Die gewählte Quelle bleibt.",
        "has_type_file() {",
        '  local dir="$1"',
        '  local file base ext',
        '  while IFS= read -r -d "" file; do',
        '    base="${file##*/}"',
        '    ext="${base##*.}"',
        '    if [[ "$base" == "$ext" ]]; then ext=""; else ext="$(printf "%s" "$ext" | tr "[:upper:]" "[:lower:]")"; fi',
    ]
    if job.get("exclude_system", True):
        lines.extend(
            [
                '    case "$base" in',
                '      .DS_Store|Thumbs.db|*.partial|*.tmp|*.PARTIAL|*.TMP|~$*|*~) continue ;;',
                "    esac",
            ]
        )
    if excluded:
        pattern = "|".join(excluded)
        lines.append(f'    case "$ext" in {pattern}) continue ;; esac')
    if included:
        pattern = "|".join(included)
        lines.extend(
            [
                f'    case "$ext" in {pattern}) return 0 ;; esac',
                "  done < <(find \"$dir\" -type f -print0 2>/dev/null)",
                "  return 1",
                "}",
            ]
        )
    else:
        lines.extend(
            [
                '    [[ -n "$ext" || -n "$base" ]] && return 0',
                "  done < <(find \"$dir\" -type f -print0 2>/dev/null)",
                "  return 1",
                "}",
            ]
        )
    lines.extend(
        [
            "prune_moved_dirs() {",
            '  local root="$1"',
            '  [[ -d "$root" ]] || return 0',
            '  while IFS= read -r dir; do',
            '    [[ "$dir" == "$root" ]] && continue',
            '    if has_type_file "$dir"; then continue; fi',
            '    rm -rf -- "$dir"',
            '  done < <(find "$root" -mindepth 1 -depth -type d 2>/dev/null)',
            "}",
        ]
    )
    for mapping in job.get("mappings") or []:
        local = mapping.get("local") or ""
        if not local:
            continue
        lines.append(f'prune_moved_dirs "${{SHARES}}/{local}"')
    return lines


def _join_root(root: str, rel: str) -> str:
    rel = (rel or "").replace("\\", "/").strip("/")
    root = (root or "").replace("\\", "/").strip("/")
    if not rel:
        return root or "/"
    return f"{root}/{rel}" if root else rel


def _peer_name(target: str, remote_label: str = "WebDAV") -> str:
    if target == "synology":
        return "SMB"
    if target == "share":
        return "Share"
    return remote_label or "WebDAV"


def _dry_label(kind: str, direction: str, version: bool, target: str = "kdrive") -> str:
    peer = _peer_name(target)
    arrow = {"up": f"Unraid → {peer}", "down": f"{peer} → Unraid"}.get(direction, "beide Seiten")
    if kind == "copy":
        return f"Kopieren · {arrow}"
    if kind == "overwrite":
        extra = ", alte Fassung in den Versionsordner" if version else ""
        return f"Überschreiben{extra} · {arrow}"
    if kind == "move":
        return f"Verschieben · {arrow}"
    if kind == "time":
        return f"Zeitstempel · {arrow}"
    if kind == "delete" and direction == "remote":
        return f"Löschen auf {peer}"
    if kind == "delete" and direction == "local":
        return "Löschen auf Unraid"
    if kind == "delete":
        return "Löschen"
    if kind == "error":
        return f"Fehler · {arrow}"
    return arrow


def _dry_paths(kind: str, direction: str, local_root: str, remote_root: str, obj: str) -> tuple[str, str]:
    if kind in {"delete", "keep"} and direction == "remote":
        return "", _join_root(remote_root, obj)
    if kind in {"delete", "keep"} and direction == "local":
        return _join_root(local_root, obj), ""
    return _join_root(local_root, obj), _join_root(remote_root, obj)


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", _ANSI.sub("", text or "")).strip()


def _side_states(kind: str, way: str) -> tuple[str, str]:
    """Zustand der Datei auf Unraid und auf kDrive: vorhanden, erstellt, überschrieben, gelöscht."""
    if kind == "copy" and way == "down":
        return "create", "exists"
    if kind == "copy" and way == "up":
        return "exists", "create"
    if kind in {"overwrite", "time"} and way == "down":
        return "overwrite" if kind == "overwrite" else "time", "exists"
    if kind in {"overwrite", "time"} and way == "up":
        return "exists", "overwrite" if kind == "overwrite" else "time"
    if kind == "delete" and way == "local":
        return "delete", "absent"
    if kind == "delete" and way == "remote":
        return "absent", "delete"
    if kind == "keep" and way == "local":
        return "exists", "absent"
    if kind == "keep" and way == "remote":
        return "absent", "exists"
    if kind == "move" and way == "down":
        return "create", "delete"
    if kind == "move" and way == "up":
        return "delete", "create"
    return "absent", "absent"


def _note_phase(msg: str, phase: str | None, delete_side: str | None) -> tuple[str | None, str | None]:
    low = _plain(msg).lower().replace(" - ", " ")
    # Path1 ist Unraid, Path2 ist kDrive. "copy to Path1" schreibt nach Unraid.
    if "copy to path1" in low or "copies to path1" in low:
        phase = "down"
    elif "copy to path2" in low or "copies to path2" in low:
        phase = "up"
    elif "path1" in low and "path2" in low:
        if "to path2" in low or "path1 to path2" in low:
            phase = "up"
        elif "to path1" in low or "path2 to path1" in low:
            phase = "down"
    if "delet" in low and "path2" in low and "path1" not in low:
        delete_side = "remote"
    elif "delet" in low and "path1" in low and "path2" not in low:
        delete_side = "local"
    return phase, delete_side


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_BISYNC_CHANGE = re.compile(
    r"Path(?P<side>[12])\s+(?P<what>File is new|File is newer|File was deleted)\s+-\s+(?P<path>.+?)\s*$",
    re.IGNORECASE,
)


def _object_name(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("remote", "path", "name"):
            found = value.get(key)
            if isinstance(found, str) and found:
                return found
    return ""


def parse_dry_run(text: str, limit: int = 400) -> tuple[list[dict], int]:
    """Dateiaktionen eines rclone-Probelaufs: Unraid, Vorgang, Ziel (kDrive/Synology)."""
    local_root = ""
    remote_root = ""
    direction = "up"
    version = False
    target = "kdrive"
    phase: str | None = None
    delete_side: str | None = None
    missing: set[str] = set()
    rows: list[dict] = []
    seen: set[tuple] = set()
    section_start = 0
    in_combined = False
    deletes = True
    bisync_seen = False
    plain = re.compile(
        r"^(?:\d{4}/\d{2}/\d{2}[ T]\d{2}:\d{2}:\d{2}\s+)?(?:NOTICE|INFO|DEBUG)\s*:?\s*(?P<body>.*)$",
        re.IGNORECASE,
    )

    def add(kind: str, obj: str, way: str, label: str | None = None) -> None:
        if not obj or obj in {".", "/"}:
            return
        obj = obj.replace("\\", "/").strip().strip("/")
        if not obj or is_oc_nodes(obj):
            return
        local, remote = _dry_paths(kind, way, local_root, remote_root, obj)
        key = (target, local, remote, kind, way)
        if key in seen:
            return
        seen.add(key)
        local_state, remote_state = _side_states(kind, way)
        rows.append(
            {
                "local": local,
                "remote": remote,
                "local_state": local_state,
                "remote_state": remote_state,
                "kind": kind,
                "direction": way,
                "target": target,
                "target_label": _peer_name(target),
                "label": label or _dry_label(kind, way, version, target),
            }
        )

    def add_bisync(side: str, what: str, path: str) -> None:
        nonlocal bisync_seen
        bisync_seen = True
        if what == "new" and side == "2":
            add("copy", path, "down", "Neu auf WebDAV · kopieren nach Unraid")
        elif what == "new" and side == "1":
            add("copy", path, "up", "Neu auf Unraid · kopieren nach WebDAV")
        elif what == "newer" and side == "2":
            add("overwrite", path, "down", "WebDAV ist neuer · WebDAV → Unraid")
        elif what == "newer" and side == "1":
            add("overwrite", path, "up", "Unraid ist neuer · Unraid → WebDAV")
        elif what == "deleted" and side == "2":
            add("delete", path, "local", "Auf WebDAV gelöscht · löschen auf Unraid")
        elif what == "deleted" and side == "1":
            add("delete", path, "remote", "Auf Unraid gelöscht · löschen auf WebDAV")

    def take_bisync(text: str) -> bool:
        matched_change = _BISYNC_CHANGE.search(_plain(text))
        if not matched_change:
            return False
        what = matched_change.group("what").lower()
        if what.startswith("file is new"):
            kind = "new"
        elif what.startswith("file is newer"):
            kind = "newer"
        else:
            kind = "deleted"
        add_bisync(matched_change.group("side"), kind, matched_change.group("path"))
        return True

    def consider(level: str, msg: str, obj: str) -> None:
        nonlocal phase, delete_side
        msg = _plain(msg)
        obj = _plain(obj)
        low = msg.lower()
        if "directory modification time" in low or "directory modtime" in low:
            return
        if obj and (
            "doesn't exist" in low
            or "does not exist" in low
            or "not found at destination" in low
            or ("need to transfer" in low and "not found" in low)
        ):
            missing.add(obj)
            return
        if obj and "unchanged skipping" in low:
            missing.discard(obj)
            return
        if bisync_seen and ("skipped copy" in low or "skipped delete" in low or "skipped move" in low):
            return
        if "skipped copy" in low or "not copying as --dry-run" in low:
            if not obj and ": " in msg:
                obj, msg = msg.split(": ", 1)
                low = msg.lower()
            kind = "copy" if obj in missing else "overwrite"
            missing.discard(obj)
            way = phase or direction
            if way == "both":
                way = "up"
            label = None
            peer = _peer_name(target)
            if kind == "copy" and way == "down":
                label = f"Neu auf {peer} · kopieren nach Unraid"
            elif kind == "copy" and way == "up":
                label = f"Neu auf Unraid · kopieren nach {peer}"
            add(kind, obj, way if way in {"up", "down"} else "up", label)
            return
        if "skipped delete" in low or "not deleting as --dry-run" in low:
            if not obj and ": " in msg:
                obj = msg.split(": ", 1)[0]
            if direction == "down":
                side = "local"
            elif direction == "up":
                side = "remote"
            else:
                side = delete_side or "remote"
            add("delete", obj, side)
            return
        if "skipped move" in low:
            way = phase or direction
            add("move", obj, "down" if way == "down" else "up")
            return
        if "modification time" in low and ("skipped" in low or "not updating" in low):
            way = phase or direction
            add("time", obj, "down" if way == "down" else "up")
            return
        phase, delete_side = _note_phase(msg, phase, delete_side)

    def drop_section() -> None:
        dropped = rows[section_start:]
        del rows[section_start:]
        for row in dropped:
            seen.discard((row.get("target", "kdrive"), row["local"], row["remote"], row["kind"], row["direction"]))

    def apply_combined(symbol: str, obj: str) -> None:
        way = phase or direction
        if way not in {"up", "down"}:
            way = "up"
        if symbol == "+":
            add("copy", obj, way)
        elif symbol == "*":
            add("overwrite", obj, way)
        elif symbol == "-":
            if direction == "down":
                side = "local"
            elif direction == "up":
                side = "remote"
            else:
                side = delete_side or "remote"
            if deletes:
                add("delete", obj, side)
            elif side == "local":
                add("keep", obj, side, "Nur auf Unraid, wird nicht verändert")
            else:
                add("keep", obj, side, f"Nur auf {_peer_name(target)}, wird nicht verändert")
        elif symbol == "!":
            add("error", obj, way)

    for raw in text.splitlines():
        line = _ANSI.sub("", raw).strip()
        if not line:
            continue
        if line.startswith("# PLAN "):
            in_combined = False
            bisync_seen = False
            section_start = len(rows)
            try:
                marker = json.loads(line[7:])
            except json.JSONDecodeError:
                continue
            local_root = str(marker.get("local") or "")
            remote_root = str(marker.get("remote") or "")
            direction = str(marker.get("dir") or "up")
            version = bool(marker.get("version"))
            deletes = bool(marker.get("deletes", True))
            target = str(marker.get("target") or "kdrive")
            if target not in {"kdrive", "synology", "share"}:
                target = "kdrive"
            phase = None
            delete_side = None
            missing.clear()
            continue
        if line == "# COMBINED":
            drop_section()
            in_combined = True
            continue
        if in_combined:
            matched_change = re.match(r"^([+*\-!])\s+(.+)$", line)
            if matched_change:
                apply_combined(matched_change.group(1), matched_change.group(2).strip())
            continue
        if line.startswith("{"):
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                msg = str(item.get("msg") or "")
                if take_bisync(msg):
                    continue
                skipped = str(item.get("skipped") or "")
                if skipped and f"skipped {skipped}" not in msg.lower():
                    msg = f"Skipped {skipped} as --dry-run is set"
                consider(str(item.get("level") or ""), msg, _object_name(item.get("object")))
            continue
        matched = plain.match(line)
        if not matched:
            take_bisync(line)
            continue
        body = matched.group("body")
        if take_bisync(body):
            continue
        obj = ""
        msg = body
        if ": " in body:
            obj, msg = body.split(": ", 1)
        consider("", msg, obj)
    total = len(rows)
    if limit >= 0:
        rows = rows[:limit]
    return rows, total


def plan_summary(actions: list[dict]) -> str:
    if not actions:
        return "Probelauf: keine Änderungen"
    names = {
        "copy": "kopieren",
        "overwrite": "überschreiben",
        "delete": "löschen",
        "move": "verschieben",
        "time": "Zeitstempel",
        "error": "Fehler",
        "keep": "nur auf einer Seite",
    }
    counts: dict[str, int] = {}
    for item in actions:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    parts = [f"{counts[kind]} {names[kind]}" for kind in names if kind in counts]
    return "Probelauf: " + ", ".join(parts)


def summarize_log(text: str) -> str:
    keys = ("Transferred:", "Errors:", "Checks:", "Elapsed time:")
    found: dict[str, str] = {}
    last = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        last = line
        for key in keys:
            if key in line:
                found[key] = line.split(key, 1)[1].strip()
                found[key] = f"{key} {found[key]}"
    if not found:
        return last[:400]
    return " | ".join(found[key] for key in keys if key in found)[:500]


def rclone_transfer_stats(text: str) -> dict:
    """Datei-Übertragungen und Listed aus rclone-Stats (NOTICE)."""
    files_done = 0
    files_total = 0
    for match in re.finditer(r"(?m)^Transferred:\s+(\d+)\s*/\s*(\d+)\s*,", text or ""):
        files_done = int(match.group(1))
        files_total = int(match.group(2))
    listed = 0
    for match in re.finditer(r"Listed\s+(\d+)", text or ""):
        listed = int(match.group(1))
    return {"files_done": files_done, "files_total": files_total, "listed": listed}


def source_has_files(job: dict, shares_root: Path) -> bool:
    for _mapping, _root, _path in iter_source_files(job, shares_root):
        return True
    return False


def pending_after_transfer(
    job: dict,
    log_text: str,
    shares_root: Path,
    *,
    ocr_result: dict | None = None,
) -> str | None:
    """Wenn OCR/Quellen noch warten (z. B. --min-age), Status «in Arbeit» statt erfolgreich."""
    stats = rclone_transfer_stats(log_text)
    if stats["files_done"] > 0:
        return None
    still_there = source_has_files(job, shares_root)
    if not still_there:
        return None
    ocr_processed = int((ocr_result or {}).get("processed") or 0)
    if ocr_processed > 0:
        return "OCR fertig · Übertragung wartet (z. B. Mindestalter)"
    if any_move_mode(job) and stats["listed"] > 0:
        return "Noch Dateien in der Quelle · Übertragung wartet (z. B. Mindestalter)"
    return None


def old_stamps(names: list[str], *, now: datetime, keep_days: int, tz: ZoneInfo) -> list[str]:
    if keep_days <= 0:
        return []
    now = aware(now, tz)
    cutoff = now - timedelta(days=keep_days)
    chosen = []
    for name in names:
        name = name.strip().strip("/")
        if not name or "/" in name or not STAMP_NAME.fullmatch(name):
            continue
        stamp = datetime.strptime(name, "%Y%m%d-%H%M%S").replace(tzinfo=tz)
        if stamp < cutoff:
            chosen.append(name)
    return chosen


def needs_resync(job: dict) -> bool:
    if not job.get("kdrive_enabled", True):
        return False
    if target_cfg(job, "kdrive")["mode"] != "bisync":
        return False
    return not all(m.get("bisync_ready") for m in job.get("mappings") or [])
