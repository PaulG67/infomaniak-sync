"""Unraid-Spindown lesen, ohne die Disks aufzuwecken."""

from __future__ import annotations

from pathlib import Path

HOST_EMHTTP = "/var/local/emhttp"
CONTAINER_EMHTTP = "/unraid-emhttp"
_SKIP = {"parity", "parity2", "boot", "flash"}


def disks_ini_path(emhttp_dir: Path) -> Path:
    return Path(emhttp_dir) / "disks.ini"


def parse_spundown(text: str) -> dict[str, bool]:
    current = ""
    found: dict[str, bool] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip().strip("\"'")
            continue
        if not current or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip().lower() != "spundown":
            continue
        found[current] = value.strip().strip("\"'").lower() in {"1", "true", "yes", "on"}
    return found


def _relevant(states: dict[str, bool]) -> dict[str, bool]:
    chosen = {}
    for name, down in states.items():
        key = name.lower()
        if key in _SKIP or key.startswith("parity"):
            continue
        chosen[name] = down
    return chosen


def spin_status(emhttp_dir: Path | None) -> dict:
    root = Path(emhttp_dir) if emhttp_dir else Path(CONTAINER_EMHTTP)
    path = disks_ini_path(root)
    info = {
        "available": False,
        "path": str(path),
        "example": HOST_EMHTTP,
        "all_asleep": False,
        "asleep": [],
        "awake": [],
    }
    if not path.is_file():
        return info
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return info
    relevant = _relevant(parse_spundown(text))
    if not relevant:
        return info
    asleep = sorted(name for name, down in relevant.items() if down)
    awake = sorted(name for name, down in relevant.items() if not down)
    info.update(
        available=True,
        all_asleep=bool(asleep) and not awake,
        asleep=asleep,
        awake=awake,
    )
    return info


def live_watch_blocked_by_sleep(job: dict, emhttp_dir: Path | None) -> bool:
    """True, wenn die Live-Überwachung die Shares jetzt nicht lesen soll."""
    if not job.get("live_watch_awake_only"):
        return False
    status = spin_status(emhttp_dir)
    if not status["available"]:
        return True
    return bool(status["all_asleep"])
