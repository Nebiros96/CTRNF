#!/usr/bin/env python3
"""Local API server for the CTRNF dashboard in web/."""

from __future__ import annotations

import argparse
import csv
import hashlib
import shutil
import uuid
import ctypes
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import webbrowser
import zipfile
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import time_trial_logger as core
import craft

def craft_inventory_path():
    return RESULTS_CSV.parent / ("crates-preview.csv" if os.environ.get("CTRNF_CRAFT_PREVIEW") == "1" else "crates.csv")

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WEB_DIR = ROOT / "web"
STREAM_DIR = ROOT / "streaming"
STREAM_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}
LOGO_PATH = ROOT / "utils" / "logo_by_LexiLoo826.png"
ICON_PATH = ROOT / "utils" / "ctrnf.ico"
ACHIEVEMENT_ICON_DIR = ROOT / "utils" / "achievements"
WUMPACOIN_PATH = ROOT / "utils" / "store" / "CTRNF-Wumpa_Coin.webp"
ACHIEVEMENT_ICON_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".jfif": "image/jpeg",
}
APP_NAME = "CTR Nitro Fueled - Personal Dashboard"
APP_VERSION = "CTR - v1.6.1"
APP_VERSION_TAG = APP_VERSION.rsplit(" ", 1)[-1]
GITHUB_REPO = "Nebiros96/CTRNF"
GITHUB_RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=100"
GITHUB_RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases"
DATA_DIR = core.USER_DATA_DIR
TRACKS_CSV = core.TRACKS_CSV_PATH
SKINS_CSV = core.SKINS_CSV_PATH
RESULTS_CSV = core.CSV_PATH
RALLY_RESULTS_CSV = core.RALLY_RING_CSV_PATH
VELO_SKIN = "SystemData_availableDrivers_55_skins_0_outfit"
SETTINGS_PATH = DATA_DIR / "settings.json"
GAME_PROCESSES = {"shadps4", "sacredfire", "crashteamracingnitrofueled"}
LOG_SEARCH_SKIP = {
    "$recycle.bin",
    "system volume information",
    "windows",
    "program files",
    "program files (x86)",
    "node_modules",
    ".git",
    "__pycache__",
}


def version_key(value: str) -> tuple[int, int, int, int, int] | None:
    match = re.search(r"v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-.]?(alpha|beta|rc)(?:[.-]?(\d+))?)?", value or "", re.IGNORECASE)
    if not match:
        return None
    major, minor, patch, stage, stage_number = match.groups()
    stage_rank = {"alpha": 0, "beta": 1, "rc": 2, None: 3}[stage.casefold() if stage else None]
    return int(major), int(minor), int(patch or 0), stage_rank, int(stage_number or 0)


def saved_log_path() -> Path | None:
    """Ruta elegida o encontrada antes. None si este equipo todavía no tiene una."""
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8")).get("log_path", "")
    except (OSError, ValueError, AttributeError):
        return None
    text = str(raw).strip() if raw else ""
    return Path(text).expanduser() if text else None


def _is_log_name(name: str) -> bool:
    folded = name.casefold()
    return folded == "last_run.log" or (folded.startswith("last_run_") and folded.endswith(".log"))


def _newest_log(paths: list[Path]) -> Path | None:
    files: list[Path] = []
    for path in paths:
        try:
            if path.is_file():
                files.append(path)
        except OSError:
            continue
    if not files:
        return None
    return max(files, key=lambda path: path.stat().st_mtime)


def _logs_under(root: Path, max_depth: int) -> list[Path]:
    if max_depth < 0 or not root.is_dir():
        return []
    found: list[Path] = []
    base = root.resolve()

    def on_error(_error: OSError) -> None:
        return

    for current, dirs, files in os.walk(base, onerror=on_error):
        try:
            depth = len(Path(current).resolve().relative_to(base).parts)
        except (OSError, ValueError):
            dirs.clear()
            continue
        if depth >= max_depth:
            dirs.clear()
        dirs[:] = [name for name in dirs if name.casefold() not in LOG_SEARCH_SKIP]
        found.extend(Path(current) / name for name in files if _is_log_name(name))
    return found


def _recognized_pids() -> list[int]:
    if not hasattr(subprocess, "CREATE_NO_WINDOW"):
        return []
    try:
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    process_ids: list[int] = []
    for row in csv.reader(result.stdout.splitlines()):
        if len(row) < 2 or not row[1].isdigit():
            continue
        process_name = re.sub(r"[^a-z0-9]", "", row[0].casefold())
        if process_name.endswith("exe"):
            process_name = process_name[:-3]
        if process_name in GAME_PROCESSES:
            process_ids.append(int(row[1]))
    return process_ids


def _executable_path(pid: int) -> Path | None:
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
    kernel32.QueryFullProcessImageNameW.argtypes = (
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_uint32),
    )
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(0x1000, 0, pid)
    if not handle:
        return None
    try:
        size = ctypes.c_uint32(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        text = buffer.value.strip()
        return Path(text) if text else None
    finally:
        kernel32.CloseHandle(handle)


def _running_game_dirs() -> list[Path]:
    directories: list[Path] = []
    seen: set[str] = set()
    for pid in _recognized_pids():
        executable = _executable_path(pid)
        if executable is None:
            continue
        parent = executable.parent
        broad = parent.parent
        directories_for_pid = [parent]
        try:
            broad_name = broad.name.casefold()
            if broad.is_dir() and broad != broad.anchor and broad != parent and broad_name not in LOG_SEARCH_SKIP:
                directories_for_pid.append(broad)
        except OSError:
            pass
        for directory in directories_for_pid:
            try:
                if not directory.is_dir():
                    continue
                resolved = directory.resolve()
                if resolved == Path(resolved.anchor):
                    continue
                key = str(resolved).casefold()
            except OSError:
                continue
            if key in seen:
                continue
            seen.add(key)
            directories.append(directory)
    return directories


def _known_log_roots() -> list[Path]:
    roots = [
        Path(os.environ.get("USERPROFILE", "")) / "Documents",
        Path("C:/CTRNF"),
        Path("C:/Games"),
        Path("D:/Games"),
    ]
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
    else:
        roots.append(Path.cwd())
    return roots


def search_log_file(*, include_known_folders: bool = True) -> Path | None:
    """Ayuda de arranque. No recorre el disco entero ni pisa una ruta ya guardada."""
    near_game: list[Path] = []
    for directory in _running_game_dirs():
        near_game.extend(_logs_under(directory, 3))
    found = _newest_log(near_game)
    if found is not None or not include_known_folders:
        return found
    discovered: list[Path] = []
    for root in _known_log_roots():
        discovered.extend(_logs_under(root, 4))
    return _newest_log(discovered)


def remember_log_file(path: Path) -> None:
    resolved = path.expanduser().resolve()
    core.DEFAULT_LOG = resolved
    current: dict = {}
    try:
        loaded = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            current = loaded
    except (OSError, ValueError):
        current = {}
    current["log_path"] = str(resolved)
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")


def set_log_file(path: Path | None) -> None:
    if path is not None and str(path).strip():
        remember_log_file(path)
        return
    core.DEFAULT_LOG = Path("last_run.log")
    current: dict = {}
    try:
        loaded = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            current = loaded
    except (OSError, ValueError):
        current = {}
    current["log_path"] = ""
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")


PROFILES_PATH = DATA_DIR / "profiles.json"
PROFILES_DIR = DATA_DIR / "profiles"
LEGACY_FILES = {"time_trials.csv": DATA_DIR / "time_trials.csv", "rally_ring.csv": DATA_DIR / "rally_ring.csv", "wallet.csv": DATA_DIR / "store" / "wallet.csv"}


def load_profiles() -> dict:
    if not PROFILES_PATH.exists():
        return {"profiles": [], "active": None, "legacy_assigned": False}
    data = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), list):
        raise ValueError("Invalid profiles file; restore profiles.json from a backup.")
    ids = set()
    for profile in data["profiles"]:
        if not isinstance(profile, dict) or not isinstance(profile.get("name"), str) or not profile["name"].strip():
            raise ValueError("Invalid profile in profiles.json.")
        identifier = profile.get("id", "")
        if str(uuid.UUID(identifier)) != identifier or identifier in ids:
            raise ValueError("Invalid or duplicate profile ID in profiles.json.")
        ids.add(identifier)
    if data.get("active") is not None and data["active"] not in ids:
        raise ValueError("The active profile does not exist.")
    return data


def save_profiles(data: dict) -> None:
    PROFILES_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = PROFILES_PATH.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(PROFILES_PATH)


def activate_profile(profile_id: str) -> None:
    global RESULTS_CSV, RALLY_RESULTS_CSV, DATA_FILES
    folder = PROFILES_DIR / profile_id
    RESULTS_CSV = core.CSV_PATH = folder / "time_trials.csv"
    RALLY_RESULTS_CSV = core.RALLY_RING_CSV_PATH = folder / "rally_ring.csv"
    core.STORE_WALLET_PATH = folder / "store" / "wallet.csv"
    DATA_FILES = {"time_trials.csv": RESULTS_CSV, "rally_ring.csv": RALLY_RESULTS_CSV, "wallet.csv": core.STORE_WALLET_PATH, "crates.csv": folder / "crates.csv"}


def assign_legacy_data(data: dict, profile_id: str) -> None:
    if data.get("legacy_assigned"):
        raise ValueError("Existing data has already been assigned.")
    folder = PROFILES_DIR / profile_id
    sources = [(name, path) for name, path in LEGACY_FILES.items() if path.is_file() and path.stat().st_size]
    targets = [(src, folder / ("store/wallet.csv" if name == "wallet.csv" else name)) for name, src in sources]
    if any(dst.exists() and (not dst.is_file() or hashlib.sha256(src.read_bytes()).digest() != hashlib.sha256(dst.read_bytes()).digest()) for src, dst in targets):
        raise ValueError("This user already has different data; choose a new empty user.")
    for src, dst in targets:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists():
            temporary = dst.with_suffix(dst.suffix + ".migration.tmp")
            shutil.copy2(src, temporary)
            if hashlib.sha256(src.read_bytes()).digest() != hashlib.sha256(temporary.read_bytes()).digest():
                raise OSError(f"Verification failed for {src.name}.")
            temporary.replace(dst)
        if hashlib.sha256(src.read_bytes()).digest() != hashlib.sha256(dst.read_bytes()).digest():
            raise OSError(f"Verification failed for {src.name}.")
    data["legacy_assigned"] = profile_id
    save_profiles(data)


def legacy_data_pending(data: dict) -> bool:
    return not data.get("legacy_assigned") and any(p.is_file() and p.stat().st_size for p in LEGACY_FILES.values())


DATA_FILES = {
    "time_trials.csv": RESULTS_CSV,
    "rally_ring.csv": RALLY_RESULTS_CSV,
    "wallet.csv": core.STORE_WALLET_PATH,
    "crates.csv": RESULTS_CSV.parent / "crates.csv",
}


def export_data(path: Path) -> None:
    with core._store_lock, craft.LOCK:
        _export_data_locked(path)


def _backup_folder_name(name: str) -> str:
    # A display name is not necessarily a valid Windows folder name.
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(". ")
    if not safe or safe in (".", ".."):
        safe = "User"
    if safe.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        safe = "_" + safe
    return safe


def _backup_entries(archive: zipfile.ZipFile) -> dict[str, str]:
    """Accept the current single-folder format and older flat backups."""
    recognized = set(DATA_FILES) | {"profile.json"}
    candidates = {}
    for entry in archive.infolist():
        parts = entry.filename.split("/")
        if entry.is_dir() or len(parts) not in (1, 2) or parts[-1] not in recognized:
            continue
        prefix = parts[0] if len(parts) == 2 else ""
        if prefix in (".", "..") or "\\" in prefix:
            raise ValueError("Invalid backup folder.")
        key = (prefix, parts[-1])
        if key in candidates:
            raise ValueError("Backup contains duplicate files.")
        candidates[key] = entry.filename
    prefixes = {prefix for prefix, _ in candidates}
    if len(prefixes) > 1:
        raise ValueError("Backup must contain files for one user only.")
    return {name: value for (_, name), value in candidates.items()}


def _export_data_locked(path: Path) -> None:
    if path.exists():
        raise ValueError("That file already exists. Choose another name so the current backup stays.")
    profiles = load_profiles()
    active = next((p for p in profiles["profiles"] if p["id"] == profiles.get("active")), None)
    if not active:
        raise ValueError("Select a user before exporting.")
    folder = _backup_folder_name(active["name"])
    available = [(name, source) for name, source in DATA_FILES.items() if source.is_file()]
    with zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{folder}/profile.json", json.dumps(active, ensure_ascii=False))
        for name, source in available:
            archive.write(source, arcname=f"{folder}/{name}")


def _is_initial_wallet(path: Path) -> bool:
    """Only the automatically created, untouched grant can be replaced."""
    try:
        rows = read_csv(path)
        return (len(rows) == 1 and rows[0].get("id") == "1"
                and rows[0].get("kind") == "grant"
                and rows[0].get("coins") == str(core.BASE_WUMPAS)
                and all(not rows[0].get(field) for field in ("mode", "race_id", "item_id")))
    except (OSError, UnicodeError, csv.Error):
        return False


def import_data(path: Path) -> list[str]:
    with core._store_lock, craft.LOCK:
        return _import_data_locked(path)


def _import_data_locked(path: Path) -> list[str]:
    with zipfile.ZipFile(path, "r") as archive:
        entries = _backup_entries(archive)
        selected = set(entries).intersection(DATA_FILES)
        if not selected and "profile.json" not in entries:
            raise ValueError("The file does not contain a user profile or compatible data files.")
        staged = {}
        schemas = {
            "time_trials.csv": {"id", "track", "skin", "time_raw", "time_seconds", "captured_at"},
            "rally_ring.csv": {"id", "track", "skin", "score", "laps", "captured_at"},
            "wallet.csv": set(core.WALLET_FIELDS),
            "crates.csv": set(craft.FIELDS),
        }
        for name in selected:
            raw = archive.read(entries[name]).decode("utf-8-sig")
            if not raw.splitlines():
                raise ValueError(f"{name} is empty.")
            delimiter = ";" if raw.splitlines()[0].count(";") > raw.splitlines()[0].count(",") else ","
            reader = csv.DictReader(raw.splitlines(), delimiter=delimiter)
            if not schemas[name].issubset(set(reader.fieldnames or [])):
                raise ValueError(f"The layout of {name} is not compatible.")
            rows = list(reader)
            if name != "crates.csv" and any(not row.get("id") for row in rows):
                raise ValueError(f"{name} contains rows without an ID.")
            staged[name] = raw.encode("utf-8-sig")
        conflicts = [name for name in selected if DATA_FILES[name].exists() and DATA_FILES[name].stat().st_size > 0
                     and not (name == "wallet.csv" and _is_initial_wallet(DATA_FILES[name]))]
        if conflicts:
            raise ValueError("Import cancelled: " + ", ".join(sorted(conflicts)) + " already has data. Export a copy and move or rename those CSV files before restoring.")
        for name, content in staged.items():
            DATA_FILES[name].parent.mkdir(parents=True, exist_ok=True)
            target = DATA_FILES[name]
            temporary = target.with_suffix(target.suffix + ".import.tmp")
            temporary.write_bytes(content)
            temporary.replace(target)
        return sorted(staged)


def read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists() or path.stat().st_size == 0:
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        header = source.readline()
        delimiter = ";" if header.count(";") > header.count(",") else ","
        source.seek(0)
        return [core.localize_image_fields(row) for row in csv.DictReader(source, delimiter=delimiter)]


def trophies_payload(running: bool) -> dict:
    core.ensure_rally_progression(RALLY_RESULTS_CSV)
    results = read_csv(RALLY_RESULTS_CSV)
    built = core.build_trophies(results)
    return {
        "mode": "rally_trophies",
        "game_running": running,
        "log_found": core.DEFAULT_LOG is not None and core.DEFAULT_LOG.is_file(),
        "trophies": built["trophies"],
        "multiplier": built["multiplier"],
        "summary": {
            "records": len(results),
            "unlocked": built["unlocked"],
            "trophies": built["total"],
        },
        "balance": core.wallet_balance(),
    }


def progress_payload(running: bool) -> dict:
    core.ensure_rally_progression(RALLY_RESULTS_CSV)
    results = read_csv(RALLY_RESULTS_CSV)
    built = core.build_rally_progression(results)
    return {
        "mode": "rally_progress",
        "game_running": running,
        "log_found": core.DEFAULT_LOG is not None and core.DEFAULT_LOG.is_file(),
        "progression": built["characters"],
        "tokens": core.token_progress(),
        "active_character_id": built["active_character_id"],
        "multiplier": built["multiplier"],
        "store_bonus": built["store_bonus"],
        "summary": {
            "records": len(results),
            "unlocked": built["unlocked"],
            "skins": built["total_skins"],
        },
        "balance": core.wallet_balance(),
    }


def display_date(value: str) -> str:
    try:
        return datetime.fromisoformat(value).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return "null"


def to_millis(value: str) -> int | None:
    raw = (value or "").strip().replace(",", ".")
    if not raw:
        return None
    if ":" in raw:
        match = re.fullmatch(r"(?:(\d+):)?(\d{1,2})[:.](\d{1,3})", raw)
        if not match:
            return None
        minutes_s, seconds_s, fraction_s = match.groups()
        minutes, seconds = int(minutes_s or 0), int(seconds_s)
        if seconds > 59:
            return None
        return minutes * 60_000 + seconds * 1_000 + int(fraction_s.ljust(3, "0"))
    try:
        value = Decimal(raw) * 1_000
        return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return None


def dev_clock(value: str) -> str:
    total = to_millis(value)
    if total is None:
        return (value or "").strip() or "null"
    minutes, rest = divmod(total, 60_000)
    seconds, milliseconds = divmod(rest, 1_000)
    return f"{minutes}:{seconds:02d}:{milliseconds:03d}"


def trial_clock(row: dict[str, str]) -> str:
    raw = (row.get("time_raw") or "").strip()
    if clock_millis(raw) is not None:
        return raw
    return dev_clock((row.get("time_seconds") or "").strip())


_CLOCK_RE = re.compile(r"^(\d+):(\d{2})[:.](\d{2,3})$")


def clock_millis(value: str) -> int | None:
    """Lee relojes M:SS:CC/CCC y conserva la precisión de las filas históricas."""
    match = _CLOCK_RE.fullmatch((value or "").strip())
    if not match:
        return None
    minutes, seconds, fraction = match.groups()
    seconds, milliseconds = int(seconds), int(fraction.ljust(3, "0"))
    if seconds > 59:
        return None
    return int(minutes) * 60_000 + seconds * 1_000 + milliseconds


def format_signed_clock(milliseconds: int) -> str:
    """Diferencia en el mismo reloj del juego. Negativo: el PB es más rápido."""
    sign = "−" if milliseconds < 0 else "+" if milliseconds > 0 else ""
    total = abs(milliseconds)
    minutes, rest = divmod(total, 60_000)
    seconds, fraction = divmod(rest, 1_000)
    body = f"{minutes}:{seconds:02d}:{fraction:03d}"
    return f"{sign}{body}" if sign else body


def beat_flags(time_seconds: str, dev_time: str, velo_time: str) -> dict[str, bool]:
    player = to_millis(time_seconds)
    dev = to_millis(dev_time)
    velo = to_millis(velo_time)
    return {
        "beat_dev": player is not None and dev is not None and player < dev,
        "beat_velo": player is not None and velo is not None and player < velo,
    }


def trial_card(row: dict[str, str], skin_by_raw: dict[str, dict[str, str]]) -> dict | None:
    try:
        seconds = float(row.get("time_seconds", ""))
    except (TypeError, ValueError):
        return None
    skin = (row.get("skin") or "null").strip()
    skin_data = skin_by_raw.get(skin, {})
    time_raw = (row.get("time_raw") or "").strip()
    if to_millis(time_raw) is not None:
        time_raw = dev_clock(time_raw)
    elif seconds >= 0:
        time_raw = dev_clock(str(seconds))
    return {
        "seconds": seconds,
        "time_seconds": (row.get("time_seconds") or "").strip(),
        "character": (skin_data.get("character") or "").strip() or "null",
        "skin_url": (skin_data.get("url") or "").strip(),
        "time_raw": time_raw or "null",
        "date": display_date(row.get("captured_at", "")),
        "captured_at": row.get("captured_at", ""),
        "pb": (row.get("pb") or "0").strip(),
        "beat_dev": False,
        "beat_velo": False,
    }


def record_date_key(row: dict) -> float:
    """Place undated records after dated records, preserving their input order."""
    try:
        value = datetime.fromisoformat(row.get("captured_at") or "")
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return float("inf")


def profile_logs(trials: list[dict], rallies: list[dict], tracks: list[dict], skins: list[dict], wallet: list[dict] | None = None) -> list[dict]:
    """Combine race histories without changing their recorded local date or IDs."""
    tracks_by_raw = {(row.get("track") or "").strip(): row for row in tracks}
    skins_by_raw = {(row.get("skin") or "").strip(): row for row in skins}
    logs = []
    earnings = {(row.get("mode", "").strip(), row.get("race_id", "").strip()): row.get("coins", "").strip()
                for row in (wallet or []) if row.get("kind", "").strip() == "earn" and row.get("race_id", "").strip()}
    for mode, rows in (("Time Trial", trials), ("Ring Rally", rallies)):
        for row in rows:
            track = (row.get("track") or "").strip()
            skin = (row.get("skin") or "").strip()
            skin_data = skins_by_raw.get(skin, {})
            captured_at = (row.get("captured_at") or "").strip()
            try:
                date = datetime.fromisoformat(captured_at).strftime("%d/%m/%Y %H:%M")
            except ValueError:
                date = captured_at or "—"
            stamp = record_date_key(row)
            logs.append({"mode": mode, "id": (row.get("id") or "").strip() or "—",
                         "track": tracks_by_raw.get(track, {}).get("track_clean") or track or "—",
                         "character": skin_data.get("character") or "—",
                         "skin": skin_data.get("skin_name") or skin or "—",
                         "skin_url": skin_data.get("url") or "",
                         "result": (trial_clock(row) if mode == "Time Trial" else row.get("score")) or "",
                         "multiplier": (row.get("multiplier") or "").strip() if mode == "Ring Rally" else "",
                         "wumpas": earnings.get(("time_trial" if mode == "Time Trial" else "rally_ring", (row.get("id") or "").strip())),
                         "date": date, "captured_at": captured_at,
                         "timestamp": stamp if stamp != float("inf") else None})
    logs.sort(key=lambda row: (record_date_key(row) == float("inf"),
                               -record_date_key(row) if record_date_key(row) != float("inf") else 0))
    return logs


def reference_entry(kind: str, character: str, skin_url: str, raw_time: str) -> dict | None:
    if to_millis(raw_time) is None:
        return None
    return {
        "kind": kind,
        "reference": True,
        "character": character or "null",
        "skin_url": skin_url,
        "time_raw": dev_clock(raw_time),
    }


def rally_track_indicators(rows: list[dict[str, str]]) -> dict:
    scores = []
    laps = 0
    for row in rows:
        try:
            scores.append(int(row.get("score", "")))
        except (TypeError, ValueError):
            pass
        try:
            laps += int(row.get("laps", ""))
        except (TypeError, ValueError):
            pass
    total_score = sum(core._cell_int(row, "score_mult") if (row.get("score_mult") or "").strip() else core._cell_int(row, "score") for row in rows)
    return {"records": len(rows), "total_laps": laps, "average_score": sum(scores) / len(scores) if scores else None, "total_score": total_score}


def profile_character_totals(characters: list[dict], skins: list[dict], trials: list[dict], rallies: list[dict], tracks: list[dict] = ()) -> list[dict]:
    """Aggregate races by catalog character, regardless of the skin used."""
    totals = {
        row["character_id"]: {"character_id": row["character_id"], "character": row.get("character", ""),
                              "url": row.get("url_character", ""), "trial_runs": 0,
                              "rally_runs": 0, "score": 0, "laps": 0, "tracks": {}}
        for row in characters if row.get("character_id")
    }
    skin_character = {row.get("skin", ""): row.get("character_id", "") for row in skins}
    track_names = {row.get("track", ""): row.get("track_clean") or row.get("track", "") for row in tracks}
    developer_times = {row.get("track", ""): to_millis(row.get("dev_time") or "") for row in tracks}
    best_by_track = {}
    best_by_character_track = {}
    for row in trials:
        try:
            seconds = float(row.get("time_seconds", ""))
        except (TypeError, ValueError):
            continue
        track = (row.get("track") or "").strip()
        character_id = skin_character.get((row.get("skin") or "").strip())
        rank = (seconds, record_date_key(row))
        if track not in best_by_track or rank < best_by_track[track][0]:
            best_by_track[track] = (rank, row)
        key = (character_id, track)
        if key not in best_by_character_track or rank < best_by_character_track[key][0]:
            best_by_character_track[key] = (rank, row)
    for rows, mode in ((trials, "trial"), (rallies, "rally")):
        for row in rows:
            character = totals.get(skin_character.get((row.get("skin") or "").strip()))
            if character is None:
                continue
            track = (row.get("track") or "").strip()
            breakdown = character["tracks"].setdefault(track, {"track": track, "track_clean": track_names.get(track, track or "Unknown track"),
                                                               "trial_runs": 0, "rally_runs": 0, "score": 0, "laps": 0})
            character[f"{mode}_runs"] += 1
            breakdown[f"{mode}_runs"] += 1
            if mode == "rally":
                for field, source in (("score", row.get("score_mult") or row.get("score")), ("laps", row.get("laps"))):
                    try:
                        value = int(source or 0)
                        character[field] += value
                        breakdown[field] += value
                    except (TypeError, ValueError):
                        pass
    for character in totals.values():
        for track, breakdown in character["tracks"].items():
            best = best_by_character_track.get((character["character_id"], track))
            if best:
                best_row = best[1]
                breakdown["best_time"] = trial_clock(best_row)
                breakdown["best_seconds"] = best[0][0]
                breakdown["best_pb"] = str(best_row.get("pb") or "0").strip() == "1"
                dev = developer_times.get(track)
                breakdown["best_top1"] = best_by_track[track][1] is best_row and (dev is None or core._millis_from_seconds(best[0][0]) <= dev)
        character["tracks"] = list(character["tracks"].values())
    return sorted(totals.values(), key=lambda row: row["character"].casefold())


def track_indicators(rows: list[dict[str, str]]) -> dict:
    ordered: list[tuple[int, float]] = []
    for row in rows:
        try:
            seconds = float(row.get("time_seconds", ""))
        except (TypeError, ValueError):
            continue
        try:
            row_id = int(row.get("id", ""))
        except (TypeError, ValueError):
            row_id = 10**12
        ordered.append((row_id, seconds))
    if not ordered:
        return {"records": len(rows), "absolute": None, "relative": None, "stdev": None, "average": None}
    ordered.sort(key=lambda item: item[0])
    values = [seconds for _, seconds in ordered]
    first = values[0]
    delta = min(values) - first
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    return {
        "records": len(rows),
        "absolute": round(delta, 3),
        "relative": round(delta / first * 100, 3) if first else None,
        "stdev": round(variance ** 0.5, 3),
        "average": mean,
    }


def developer_rank(entries: list[dict], raw_time: str) -> int | None:
    target = to_millis(raw_time)
    if target is None:
        return None
    ahead = sum(
        1
        for item in entries
        if (player := to_millis(item.get("time_seconds", ""))) is not None and player <= target
    )
    return ahead + 1


def track_catalog(
    tracks: list[dict[str, str]],
    results: list[dict[str, str]],
    skin_by_raw: dict[str, dict[str, str]],
) -> list[dict]:
    velo_skin = skin_by_raw.get(VELO_SKIN, {})
    velo_name = (velo_skin.get("character") or "").strip() or "Emperor Velo XXVII"
    velo_url = (velo_skin.get("url") or "").strip()
    grouped: dict[str, list[dict]] = {}
    counts: dict[str, int] = {}
    for row in results:
        track = (row.get("track") or "").strip()
        if not track:
            continue
        counts[track] = counts.get(track, 0) + 1
        card = trial_card(row, skin_by_raw)
        if card:
            grouped.setdefault(track, []).append(card)

    catalog = []
    for track_row in tracks:
        key = (track_row.get("track") or "").strip()
        entries = sorted(grouped.get(key, []), key=lambda item: (item["seconds"], record_date_key(item)))
        dev_time = track_row.get("dev_time") or ""
        velo_time = track_row.get("velo_time") or ""
        for item in entries:
            flags = beat_flags(item.get("time_seconds", ""), dev_time, velo_time)
            item["beat_dev"] = flags["beat_dev"]
            item["beat_velo"] = flags["beat_velo"]
        dev_time_surpass = 1 if any(item.get("beat_dev") for item in entries) else 0
        dev_entry = reference_entry(
            "dev",
            (track_row.get("dev_name") or "").strip() or "null",
            (track_row.get("dev_url") or "").strip(),
            dev_time,
        )
        if dev_entry is not None:
            dev_entry["rank"] = developer_rank(entries, dev_time)
        references = [
            entry
            for entry in (
                dev_entry,
                reference_entry("velo", velo_name, velo_url, velo_time),
            )
            if entry
        ]
        catalog.append(
            {
                "track": key,
                "track_clean": (track_row.get("track_clean") or "").strip() or "null",
                "track_game": (track_row.get("track_game") or "").strip(),
                "url": (track_row.get("url") or "").strip(),
                "dev_time": dev_clock(track_row.get("dev_time") or ""),
                "dev_name": (track_row.get("dev_name") or "").strip() or "null",
                "dev_url": (track_row.get("dev_url") or "").strip(),
                "dev_time_surpass": dev_time_surpass,
                "pb": entries[0]["time_raw"] if entries else "null",
                "records": counts.get(key, 0),
                "references": references,
                "top5": [
                    {k: value for k, value in item.items() if k not in {"seconds", "time_seconds"}}
                    for item in entries[:5]
                ],
            }
        )
    return catalog


def catalog_track(value: str, track_by_raw: dict[str, dict]) -> str:
    """Return the catalog key when value is a real course. Hub and menus are not."""
    text = (value or "").strip()
    if not text or text.casefold() in {"null", "none"}:
        return ""
    folded = text.casefold()
    for key in track_by_raw:
        if key.casefold() == folded:
            return key
    return ""


def is_game_running() -> bool:
    process_ids = _recognized_pids()
    if not process_ids:
        return False

    user32 = ctypes.windll.user32
    visible_process = False

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def inspect_window(hwnd, _lparam):
        nonlocal visible_process
        if not user32.IsWindowVisible(hwnd):
            return True
        owner_pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if owner_pid.value in process_ids:
            visible_process = True
            return False
        return True

    user32.EnumWindows(inspect_window, 0)
    return visible_process


class DashboardState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        saved = saved_log_path()
        if saved is not None:
            core.DEFAULT_LOG = saved
        self.metadata = {"track": "", "skin": ""}
        self.browsed = {"time_trial": "", "rally_ring": ""}
        self.game_running = is_game_running()
        self.log = None
        self._open_log(seed=self.game_running and saved is not None and saved.is_file())

    def _open_log(self, *, seed: bool = False) -> None:
        if self.log:
            self.log.close()
        self.log = None
        path = core.DEFAULT_LOG
        if path is None or not path.is_file():
            return
        if seed:
            core.scan_existing_log(path, self.metadata)
        self.log = path.open("r", encoding="utf-8", errors="replace")
        self.log.seek(0, 2)

    def poll_log(self) -> None:
        with self.lock:
            if not self.log:
                return
            try:
                if core.DEFAULT_LOG.stat().st_size < self.log.tell():
                    self.log.seek(0)
                while True:
                    line = self.log.readline()
                    if not line:
                        break
                    core.extract_metadata(line, self.metadata)
            except OSError:
                return

    def refresh_game_status(self) -> None:
        running_now = is_game_running()
        with self.lock:
            was_running = self.game_running
            self.game_running = running_now
        if running_now and not was_running:
            with self.lock:
                self.metadata = {"track": "", "skin": ""}
                if core.DEFAULT_LOG is None or not core.DEFAULT_LOG.is_file():
                    found = search_log_file(include_known_folders=False)
                    if found is not None:
                        remember_log_file(found)
                self._open_log(seed=True)

    def update_log(self, path: Path | None) -> dict:
        with self.lock:
            set_log_file(path)
            self.metadata = {"track": "", "skin": ""}
            self._open_log(seed=self.game_running)
        return {"log_path": str(path) if path and path.is_file() else "", "log_found": bool(path and path.is_file())}

    def get_payload(self, browse_track: str = "", mode: str = "time_trial") -> dict:
        self.refresh_game_status()
        self.poll_log()
        if mode == "profile":
            with self.lock:
                running = self.game_running
            tracks = read_csv(TRACKS_CSV)
            skins = read_csv(SKINS_CSV)
            trials = read_csv(RESULTS_CSV)
            core.ensure_rally_progression(RALLY_RESULTS_CSV)
            rallies = read_csv(RALLY_RESULTS_CSV)
            # Mod races remain in the saved history and Time Trial mode, but
            # do not contribute to any profile overview or summary.
            mod_tracks = {(row.get("track") or "").strip() for row in tracks if core.is_mod_track(row)}
            tracks = [row for row in tracks if not core.is_mod_track(row)]
            trials = [row for row in trials if (row.get("track") or "").strip() not in mod_tracks]
            rallies = [row for row in rallies if (row.get("track") or "").strip() not in mod_tracks]
            skin_by_raw = {row.get("skin", ""): row for row in skins}
            counts = {}
            for row in [*trials, *rallies]:
                skin = (row.get("skin") or "").strip()
                if skin in skin_by_raw:
                    counts[skin] = counts.get(skin, 0) + 1
            favorite = max(counts, key=counts.get) if counts else ""
            catalog = track_catalog(tracks, trials, skin_by_raw)
            for track in catalog:
                track["trial_history"] = []
                track["rally_history"] = []
                for row in trials:
                    if (row.get("track") or "").strip() == track["track"]:
                        try:
                            value = float((row.get("time_seconds") or "").replace(",", "."))
                            if value > 0:
                                track["trial_history"].append({"value": value, "label": trial_clock(row), "date": row.get("captured_at", "")})
                        except ValueError:
                            pass
                for row in rallies:
                    if (row.get("track") or "").strip() == track["track"]:
                        try:
                            value = int(row.get("score", ""))
                            if value >= 0:
                                skin = skin_by_raw.get((row.get("skin") or "").strip(), {})
                                track["rally_history"].append({"value": value, "date": row.get("captured_at", ""),
                                                               "display_date": display_date(row.get("captured_at", "")),
                                                               "character": skin.get("character", ""),
                                                               "skin_url": skin.get("url", "")})
                        except ValueError:
                            pass
                track_rallies = [row for row in rallies if (row.get("track") or "").strip() == track["track"]]
                rally_stats = rally_track_indicators(track_rallies)
                scores = [entry["value"] for entry in track["rally_history"]]
                track["rally_records"] = rally_stats["records"]
                track["rally_pb"] = max(scores) if scores else None
                track["rally_average"] = rally_stats["average_score"]
                track["rally_laps"] = rally_stats["total_laps"]
                track["rally_score"] = sum(core._cell_int(row, "score_mult") if (row.get("score_mult") or "").strip() else core._cell_int(row, "score") for row in track_rallies)
                track["rally_available"] = not core.is_mod_track(track)
            progress = core.build_rally_progression(rallies)
            trophy_unlocked, trophy_total = core.build_trophy_summary(rallies)
            profiles = load_profiles()
            active_user = next((p["name"] for p in profiles["profiles"] if p["id"] == profiles.get("active")), "")
            with craft.LOCK:
                crate_state = craft.state(craft_inventory_path())
            crates, _ = craft.catalog()
            return {"mode": "profile", "game_running": running, "user_name": active_user,
                    "crates": crates, "crate_inventory": crate_state["inventory"], "crate_acquired": crate_state["acquired"],
                    "log_found": core.DEFAULT_LOG is not None and core.DEFAULT_LOG.is_file(),
                    "balance": core.wallet_balance(), "catalog": catalog,
                    "profile_album": {
                        "progression": progress["characters"],
                        "active_character_id": progress["active_character_id"],
                        "multiplier": progress["multiplier"],
                        "store_bonus": progress["store_bonus"],
                    },
                    "logs": profile_logs(trials, rallies, tracks, skins, core.ensure_wallet()),
                    "characters": profile_character_totals(read_csv(core.CHARACTERS_CSV_PATH), skins, trials, rallies, tracks),
                    "favorite": skin_by_raw.get(favorite), "favorite_runs": counts.get(favorite, 0),
                    "trial_records": len(trials), "rally_records": len(rallies),
                    "skins_unlocked": progress["unlocked"], "skins_total": progress["total_skins"],
                    "trophies_unlocked": trophy_unlocked, "trophies_total": trophy_total}
        if mode == "store":
            with self.lock:
                running = self.game_running
            payload = core.store_payload()
            payload["game_running"] = running
            payload["log_found"] = core.DEFAULT_LOG is not None and core.DEFAULT_LOG.is_file()
            return payload
        if mode == "rally_progress":
            with self.lock:
                running = self.game_running
            return progress_payload(running)
        if mode == "rally_trophies":
            with self.lock:
                running = self.game_running
            return trophies_payload(running)
        tracks = read_csv(TRACKS_CSV)
        skins = read_csv(SKINS_CSV)
        rally_mode = mode == "rally_ring"
        if rally_mode:
            tracks = [row for row in tracks if not core.is_mod_track(row)]
        results_path = RALLY_RESULTS_CSV if rally_mode else RESULTS_CSV
        if rally_mode:
            core.ensure_rally_progression(RALLY_RESULTS_CSV)
        results = read_csv(results_path)
        skin_by_raw = {row.get("skin", ""): row for row in skins}
        track_by_raw = {row.get("track", ""): row for row in tracks}

        browse_track = (browse_track or "").strip()
        with self.lock:
            running = self.game_running
            live_meta = dict(self.metadata)
        newest = results[-1] if results else None
        live_track = catalog_track(live_meta.get("track", ""), track_by_raw)
        last_saved = catalog_track((newest.get("track") if newest else "") or "", track_by_raw)
        # After a race the game loads the hub. That level is not a course, so the
        # panel keeps the track of this mode's last saved record. The live skin stays.
        if running and live_track:
            selected_track = live_track
        elif not running and browse_track in track_by_raw:
            selected_track = browse_track
        else:
            selected_track = last_saved
        mode_key = "rally_ring" if rally_mode else "time_trial"
        with self.lock:
            if running:
                self.browsed[mode_key] = ""
            elif browse_track in track_by_raw:
                self.browsed[mode_key] = browse_track
        current_track = track_by_raw.get(selected_track, {})

        track_times: list[dict] = []
        for row in results:
            track = (row.get("track") or "null").strip()
            if track != selected_track:
                continue
            skin = (row.get("skin") or "null").strip()
            try:
                value = int(row.get("score", "")) if rally_mode else float(row.get("time_seconds", ""))
            except (TypeError, ValueError):
                continue
            skin_data = skin_by_raw.get(skin, {})
            track_times.append(
                {
                    "track": track,
                    "track_clean": (current_track.get("track_clean") or "").strip() or "null",
                    "skin": skin,
                    "character": (skin_data.get("character") or "").strip() or "null",
                    "skin_url": (skin_data.get("url") or "").strip(),
                    "seconds": value,
                    "time_raw": ((row.get("score") or "") if rally_mode else trial_clock(row)).strip() or "null",
                    "score": (row.get("score") or "").strip(),
                    "laps": (row.get("laps") or "").strip(),
                    "date": display_date(row.get("captured_at", "")),
                    "captured_at": row.get("captured_at", ""),
                    "pb": (row.get("pb") or "0").strip(),
                    **({"beat_dev": False, "beat_velo": False} if rally_mode else beat_flags(
                        row.get("time_seconds", ""),
                        current_track.get("dev_time", ""),
                        current_track.get("velo_time", ""),
                    )),
                }
            )
        top10 = sorted(track_times, key=lambda item: (-item["seconds"] if rally_mode else item["seconds"], record_date_key(item)))[:10]

        last = None
        if newest:
            track = (newest.get("track") or "null").strip()
            skin = (newest.get("skin") or "null").strip()
            track_data = track_by_raw.get(track, {})
            skin_data = skin_by_raw.get(skin, {})
            last = {
                "track": track,
                "track_clean": (track_data.get("track_clean") or "").strip() or "null",
                "character": (skin_data.get("character") or "").strip() or "null",
                "skin": skin,
                "time_raw": ((newest.get("score") or "") if rally_mode else trial_clock(newest)).strip() or "null",
                "score": (newest.get("score") or "").strip(),
                "laps": (newest.get("laps") or "").strip(),
                "pb": (newest.get("pb") or "0").strip(),
                "delta_pb": (newest.get("delta_pb") or "").strip(),
                **(
                    {
                        "score_mult": (newest.get("score_mult") or "").strip(),
                        "multiplier": (newest.get("multiplier") or "").strip(),
                        "notes": (newest.get("notes") or "").strip(),
                    }
                    if rally_mode
                    else {}
                ),
                **({"beat_dev": False, "beat_velo": False} if rally_mode else beat_flags(
                    newest.get("time_seconds", ""),
                    track_data.get("dev_time", ""),
                    track_data.get("velo_time", ""),
                )),
            }
        live_skin = (live_meta.get("skin") or "").strip()
        if running:
            selected = {"track": selected_track, "skin": live_skin}
        else:
            last_skin = (newest.get("skin") or "").strip() if newest else ""
            selected = {"track": selected_track, "skin": last_skin or live_skin}

        catalog = track_catalog(tracks, results, skin_by_raw) if not rally_mode else [
            {
                "track": row.get("track", ""),
                "track_clean": row.get("track_clean", ""),
                "track_game": row.get("track_game", ""),
                "records": sum(1 for result in results if result.get("track") == row.get("track")),
                "url": row.get("url", ""),
            }
            for row in tracks
        ]
        official = [track for track in catalog if not core.is_mod_track(track)]
        devs_beaten = sum(track.get("dev_time_surpass", 0) for track in official)
        bonuses = None
        track_level = None
        if rally_mode:
            levels = craft.state(craft_inventory_path())["levels"]
            track_level = levels.get(selected_track, 0) if selected_track else None
            bonuses = core.rally_selection_bonuses(selected_track, selected["skin"], results, core.load_rally_catalog(), levels)
        return {
            "tracks": tracks,
            "skins": skins,
            "selected": selected,
            "game_running": running,
            "log_found": core.DEFAULT_LOG is not None and core.DEFAULT_LOG.is_file(),
            "current_track": {
                "track": selected_track,
                "track_clean": (current_track.get("track_clean") or "").strip() or "null",
            },
            "last_trial": last,
            "top10": top10,
            "catalog": catalog,
            "summary": {
                "records": len(results),
                "devs_beaten": 0 if rally_mode else devs_beaten,
                "tracks": len(catalog) if rally_mode else len(official),
            },
            "mode": "rally_ring" if rally_mode else "time_trial",
            "selection_bonuses": bonuses,
            "track_level": track_level,
            "balance": core.wallet_balance(),
            "indicators": (rally_track_indicators if rally_mode else track_indicators)(
                [row for row in results if (row.get("track") or "").strip() == selected_track]
            ),
        }

    def overlay_state(self, card: str = "pb") -> dict:
        """Datos de una tarjeta de OBS para la pista que el log tiene cargada."""
        self.refresh_game_status()
        self.poll_log()
        with self.lock:
            running = self.game_running
            live = dict(self.metadata)

        log_found = core.DEFAULT_LOG is not None and core.DEFAULT_LOG.is_file()
        kind = card if card in {"pb", "last", "rally"} else "pb"
        mode_key = "rally_ring" if kind == "rally" else "time_trial"
        tracks = read_csv(TRACKS_CSV)
        track_by_raw = {row.get("track", ""): row for row in tracks}
        course_rows = read_csv(RALLY_RESULTS_CSV if kind == "rally" else RESULTS_CSV)
        newest = course_rows[-1] if course_rows else None
        live_track = catalog_track(live.get("track", ""), track_by_raw)
        last_saved = catalog_track((newest.get("track") if newest else "") or "", track_by_raw)
        with self.lock:
            remembered = self.browsed.get(mode_key, "")
        live_skin = (live.get("skin") or "").strip()
        saved_skin = ((newest.get("skin") if newest else "") or "").strip()
        if running and live_track:
            track_key, skin_raw = live_track, live_skin
        elif not running and remembered in track_by_raw:
            track_key, skin_raw = remembered, saved_skin or live_skin
        elif running:
            track_key, skin_raw = last_saved, live_skin or saved_skin
        else:
            track_key, skin_raw = last_saved, saved_skin or live_skin
        if not track_key:
            return {"active": False, "card": kind, "game_running": running, "log_found": log_found}

        track_row = track_by_raw.get(track_key, {})
        skins = {row.get("skin", ""): row for row in read_csv(SKINS_CSV)}

        def identity(raw: str) -> dict[str, str]:
            text = (raw or "").strip()
            row = skins.get(text, {}) if text and text.casefold() not in {"null", "none"} else {}
            return {
                "character": (row.get("character") or "").strip(),
                "skin": text,
                "skin_name": (row.get("skin_name") or "").strip(),
                "skin_url": (row.get("url") or "").strip(),
            }

        def row_id(row: dict[str, str]) -> int:
            try:
                return int(row.get("id") or 0)
            except (TypeError, ValueError):
                return 0

        def shown_date(row: dict[str, str] | None) -> str:
            text = display_date((row or {}).get("captured_at", ""))
            return "" if text == "null" else text

        base = {
            "active": True,
            "card": kind,
            "game_running": running,
            "log_found": log_found,
            "track": track_key,
            "track_clean": (track_row.get("track_clean") or "").strip() or track_key,
        }
        live_identity = identity(skin_raw)

        if kind == "rally":
            best_score: int | None = None
            best_row: dict[str, str] | None = None
            for row in read_csv(RALLY_RESULTS_CSV):
                if (row.get("track") or "").strip() != track_key:
                    continue
                try:
                    score = int(row.get("score") or "")
                except (TypeError, ValueError):
                    continue
                if best_row is None or score > best_score or (score == best_score and record_date_key(row) < record_date_key(best_row)):
                    best_score = score
                    best_row = row
            who = identity((best_row or {}).get("skin", "")) if best_row else {}
            return {
                **base,
                **who,
                "score": f"{best_score:,}" if best_score is not None else "",
                "date": shown_date(best_row),
            }

        best_seconds: float | None = None
        best_row: dict[str, str] | None = None
        last_row: dict[str, str] | None = None
        records = 0
        for row in read_csv(RESULTS_CSV):
            if (row.get("track") or "").strip() != track_key:
                continue
            records += 1
            if last_row is None or row_id(row) >= row_id(last_row):
                last_row = row
            try:
                seconds = float(row.get("time_seconds") or "")
            except (TypeError, ValueError):
                continue
            if best_seconds is None or seconds < best_seconds or (seconds == best_seconds and record_date_key(row) < record_date_key(best_row)):
                best_seconds = seconds
                best_row = row

        def clock_of(row: dict[str, str] | None, seconds: float | None) -> str:
            raw = ((row or {}).get("time_raw") or "").strip()
            if clock_millis(raw) is not None:
                return dev_clock(raw)
            if seconds is None:
                return ""
            shown = dev_clock(f"{seconds:.3f}")
            return "" if shown == "null" else shown

        pb = clock_of(best_row, best_seconds)
        if kind == "last":
            try:
                last_seconds = float((last_row or {}).get("time_seconds") or "")
            except (TypeError, ValueError):
                last_seconds = None
            last_clock = clock_of(last_row, last_seconds)
            last_millis = clock_millis(last_clock)
            pb_millis = clock_millis(pb)
            delta = last_millis - pb_millis if last_millis is not None and pb_millis is not None else None
            who = identity((last_row or {}).get("skin", "")) if last_row else live_identity
            return {
                **base,
                **who,
                "time": last_clock,
                "date": shown_date(last_row),
                "records": records,
                "delta_millis": delta,
                "delta": format_signed_clock(delta) if delta is not None else "",
            }

        dev = dev_clock(track_row.get("dev_time") or "")
        if dev == "null":
            dev = ""
        pb_millis = clock_millis(pb)
        dev_millis = clock_millis(dev)
        delta = pb_millis - dev_millis if pb_millis is not None and dev_millis is not None else None
        who = identity((best_row or {}).get("skin", "")) if best_row else {}
        return {
            **base,
            **who,
            "pb": pb,
            "date": shown_date(best_row),
            "dev_time": dev,
            "dev_name": (track_row.get("dev_name") or "").strip(),
            "dev_url": (track_row.get("dev_url") or "").strip(),
            "delta_millis": delta,
            "delta": format_signed_clock(delta) if delta is not None else "",
            "beat_dev": delta is not None and delta < 0,
        }


STATE = DashboardState()


class DashboardServer(ThreadingHTTPServer):
    """One dashboard owns the port. A second launch must move to the next free port."""

    allow_reuse_address = False
    daemon_threads = False


class Handler(BaseHTTPRequestHandler):
    server_version = "CTRTimeTrialDashboard/1.6.1"

    def log_message(self, format: str, *args) -> None:
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/craft":
            try:
                rules = json.loads((ROOT / "data" / "track_crate_rules.json").read_text(encoding="utf-8"))
                crates = json.loads((ROOT / "data" / "crates.json").read_text(encoding="utf-8"))
                workshop = craft.state(craft_inventory_path())
                track_catalog = core.load_rally_catalog()['tracks']
                for track in rules["tracks"]:
                    track["image_url"] = core.catalog_image_url(track["track_catalog_fields"].get("url", ""))
                    track['game'] = track_catalog.get(track['track'], {}).get('track_game', '')
                    level = workshop['levels'].get(track['track'], 0)
                    track['next_requirements'] = craft.requirements(track, level + 1)
                payload = json.dumps({"tracks": rules["tracks"], "crates": crates["crates"], "rates": rules["crate_exchange"]["recipes"], **workshop}, ensure_ascii=False).encode("utf-8")
                self._send(200, payload, "application/json; charset=utf-8")
            except (OSError, ValueError, KeyError) as exc:
                self._send(500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json; charset=utf-8")
            return
        if path == "/api/overlay":
            card = parse_qs(urlparse(self.path).query).get("card", ["pb"])[0]
            try:
                payload = json.dumps(STATE.overlay_state(card), ensure_ascii=False).encode("utf-8")
            except (OSError, ValueError, csv.Error) as exc:
                self._send(500, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                return
            self._send(200, payload, "application/json; charset=utf-8")
            return
        if path == "/api/state":
            browse = parse_qs(urlparse(self.path).query).get("track", [""])[0]
            mode = parse_qs(urlparse(self.path).query).get("mode", ["time_trial"])[0]
            try:
                payload = json.dumps(STATE.get_payload(browse, mode), ensure_ascii=False).encode("utf-8")
            except (OSError, ValueError, csv.Error) as exc:
                self._send(500, json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                return
            self._send(200, payload, "application/json; charset=utf-8")
            return
        if path == "/api/assets-version":
            try:
                version = "|".join(
                    f"{name}:{(WEB_DIR / name).stat().st_mtime_ns}:{(WEB_DIR / name).stat().st_size}"
                    for name in ("index.html", "style.css", "app.js")
                )
                self._send(200, json.dumps({"version": version}).encode("utf-8"), "application/json; charset=utf-8")
            except OSError as exc:
                self._send(500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json; charset=utf-8")
            return
        if path.startswith("/catalog/"):
            name = path.removeprefix("/catalog/")
            image = core.catalog_image_file(name)
            if image is None:
                self._send(404, b"Not found", "text/plain; charset=utf-8")
                return
            content_type = {
                ".webp": "image/webp",
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".gif": "image/gif",
                ".avif": "image/avif",
            }[image.suffix.lower()]
            try:
                self._send(200, image.read_bytes(), content_type)
            except OSError:
                self._send(404, b"Not found", "text/plain; charset=utf-8")
            return

        if path.startswith("/skins/"):
            from urllib.parse import unquote
            name = unquote(path.removeprefix("/skins/"))
            image = (core.SKIN_IMAGE_DIR / name).resolve()
            root = core.SKIN_IMAGE_DIR.resolve()
            if name != Path(name).name or image.parent != root or image.suffix.lower() not in {".png", ".jpg", ".jpeg"} or not image.is_file():
                self._send(404, b"Not found", "text/plain; charset=utf-8")
                return
            content_type = "image/png" if image.suffix.lower() == ".png" else "image/jpeg"
            self._send(200, image.read_bytes(), content_type)
            return

        if path.startswith("/achievements/"):
            name = Path(path).name
            suffix = Path(name).suffix.lower()
            icon = (ACHIEVEMENT_ICON_DIR / name).resolve()
            root = ACHIEVEMENT_ICON_DIR.resolve()
            if (
                name != path.removeprefix("/achievements/")
                or suffix not in ACHIEVEMENT_ICON_TYPES
                or root not in icon.parents
                or not icon.is_file()
            ):
                self._send(404, b"Not found", "text/plain; charset=utf-8")
                return
            self._send(200, icon.read_bytes(), ACHIEVEMENT_ICON_TYPES[suffix])
            return

        if path == "/wumpacoin.webp":
            try:
                self._send(200, WUMPACOIN_PATH.read_bytes(), "image/webp")
            except OSError:
                self._send(404, b"Not found", "text/plain; charset=utf-8")
            return

        if path == "/favicon.ico":
            try:
                self._send(200, ICON_PATH.read_bytes(), "image/x-icon")
            except OSError:
                self._send(404, b"Icon not found", "text/plain; charset=utf-8")
            return

        if path == "/logo.png":
            try:
                self._send(200, LOGO_PATH.read_bytes(), "image/png")
            except OSError:
                self._send(404, b"Logo not found", "text/plain; charset=utf-8")
            return

        if path in {"/streaming", "/streaming/"}:
            path = "/streaming/index.html"
        if path.startswith("/streaming/"):
            self._send_stream(path)
            return

        files = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/index.html": ("index.html", "text/html; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
            "/app.js": ("app.js", "text/javascript; charset=utf-8"),
        }
        entry = files.get(path)
        if entry:
            filename, content_type = entry
            try:
                self._send(200, (WEB_DIR / filename).read_bytes(), content_type)
            except OSError:
                self._send(404, b"Dashboard asset not found", "text/plain; charset=utf-8")
            return
        self._send(404, b"Not found", "text/plain; charset=utf-8")

    def _send_stream(self, path: str) -> None:
        relative = path.removeprefix("/streaming/").lstrip("/")
        root = STREAM_DIR.resolve()
        target = (STREAM_DIR / relative).resolve()
        content_type = STREAM_TYPES.get(target.suffix.lower())
        if (
            not relative
            or not content_type
            or (root != target and root not in target.parents)
            or not target.is_file()
        ):
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        try:
            self._send(200, target.read_bytes(), content_type)
        except OSError:
            self._send(404, b"Not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        route = urlparse(self.path).path
        if route == "/api/craft/preview" and os.environ.get("CTRNF_CRAFT_PREVIEW") == "1":
            try:
                from uuid import uuid4
                raw = "octane/t111_crash_cove/t111_crash_cove"
                boxes = craft.award(craft_inventory_path(), raw, "rally_ring", "preview-" + uuid4().hex, laps=9)
                self._send(200, json.dumps({"loot": boxes}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            except (ValueError, OSError, csv.Error) as exc:
                self._send(400, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json; charset=utf-8")
            return
        if route in ("/api/craft/exchange", "/api/craft/unlock"):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(size).decode("utf-8"))
                path = craft_inventory_path()
                result = craft.exchange(path, str(data.get("source_crate_id") or ""), str(data.get("target_crate_id") or ""), data.get("quantity", 1)) if route.endswith("exchange") else craft.unlock(path, data.get("track_id"))
                self._send(200, json.dumps(result).encode("utf-8"), "application/json; charset=utf-8")
            except (ValueError, OSError, csv.Error, json.JSONDecodeError) as exc:
                self._send(400, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json; charset=utf-8")
            return
        if route == "/api/store/buy":
            try:
                size = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(size).decode("utf-8") or "{}")
                payload = core.buy_store_item(str(data.get("item_id") or ""))
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except (ValueError, OSError, csv.Error, json.JSONDecodeError) as exc:
                body = json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8")
                self._send(400, body, "application/json; charset=utf-8")
            return
        if route != "/api/record":
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(size).decode("utf-8"))
            STATE.refresh_game_status()
            with STATE.lock:
                game_running = STATE.game_running
            if not game_running:
                raise ValueError("The game must be running to save a record.")
            mode = str(data.get("mode") or "time_trial")
            unlocks: list = []
            if mode == "rally_ring":
                record, unlocks = core.save_rally_record(str(data.get("track") or "null"), str(data.get("skin") or "null"), str(data.get("score") or ""), str(data.get("laps") or ""), RALLY_RESULTS_CSV)
            else:
                record = core.save_record(str(data.get("track") or "null"), str(data.get("skin") or "null"), str(data.get("time") or ""), RESULTS_CSV)
            loot = []
            loot_error = None
            try:
                tier = "neither"
                if mode != "rally_ring":
                    _, rules = craft.catalog()
                    track = next(t for t in rules["tracks"] if t["track"] == record["track"])
                    meta = track["track_catalog_fields"]
                    flags = beat_flags(record.get("time_seconds", ""), meta.get("dev_time", ""), meta.get("velo_time", ""))
                    tier = "dev_beaten" if flags["beat_dev"] else "velo_only" if flags["beat_velo"] else "neither"
                loot = craft.award(craft_inventory_path(), record["track"], mode, f"{mode}:{record['id']}", laps=int(record.get("laps") or 0), tier=tier, quantity_multiplier=core._weekend_wumpa_multiplier(record["captured_at"]), extra_boxes=core.purchased_lootbox_bonus(mode))
            except (OSError, ValueError, KeyError, StopIteration, csv.Error) as exc:
                loot_error = str(exc) or "Track is not in the crate catalog"
            body = json.dumps({"record": record, "unlocks": unlocks, "loot": loot, "loot_error": loot_error}, ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
        except (ValueError, OSError, csv.Error, json.JSONDecodeError) as exc:
            body = json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8")
            self._send(400, body, "application/json; charset=utf-8")


def create_dashboard_server(parser_port: int = 8899) -> DashboardServer:
    if not WEB_DIR.is_dir():
        raise FileNotFoundError(f"Interface folder not found: {WEB_DIR}")
    if not 1 <= parser_port <= 65535:
        raise ValueError("the port must be between 1 and 65535")
    server = None
    for port in (parser_port, *range(parser_port + 1, min(parser_port + 16, 65536))):
        try:
            server = DashboardServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        raise OSError(f"No local port is available from {parser_port} to {min(parser_port + 15, 65535)}.")
    core.ensure_wallet()
    return server


def run_server_only(parser_port: int = 8899) -> None:
    server = create_dashboard_server(parser_port)

    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"CTR Nitro-Fueled dashboard: {url}")
    print(f"Overlays OBS 420×100: {url}streaming/pb.html  {url}streaming/last.html  {url}streaming/rally.html")
    print(f"Time Trial CSV: {RESULTS_CSV}")
    print(f"Ring Rally CSV: {RALLY_RESULTS_CSV}")
    print("Leave this server open. web/ reloads when the interface files change. Ctrl+C to close.")
    webbrowser.open(url)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nDashboard closed.")
    finally:
        server.server_close()


def release_executable_url(release: dict) -> str:
    """Direct download of the CTRNF.exe asset attached to a GitHub release."""
    for asset in release.get("assets") or []:
        if (asset.get("name") or "").casefold() == "ctrnf.exe":
            return (asset.get("browser_download_url") or "").strip()
    return ""


def download_release_executable(url: str, progress) -> Path:
    folder = Path(tempfile.gettempdir()) / "CTRNF-update"
    folder.mkdir(parents=True, exist_ok=True)
    partial = folder / "CTRNF.exe.part"
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/octet-stream", "User-Agent": "CTRNF-Personal-Dashboard"},
    )
    with urllib.request.urlopen(request, timeout=60) as response, partial.open("wb") as handle:
        total = int(response.headers.get("Content-Length") or 0)
        read = 0
        while True:
            chunk = response.read(256 * 1024)
            if not chunk:
                break
            handle.write(chunk)
            read += len(chunk)
            if progress is not None:
                progress(read, total)
    with partial.open("rb") as handle:
        signature = handle.read(2)
    if signature != b"MZ" or partial.stat().st_size < 1_000_000:
        partial.unlink(missing_ok=True)
        raise ValueError("the downloaded file is not the CTRNF executable")
    destination = folder / "CTRNF.exe"
    partial.replace(destination)
    return destination


def schedule_executable_swap(source: Path, destination: Path) -> None:
    """A detached helper replaces the running exe after this process exits, then reopens it."""
    script = source.parent / "apply-update.ps1"
    source_text = str(source).replace("'", "''")
    destination_text = str(destination).replace("'", "''")
    script.write_text(
        "\n".join((
            "$ErrorActionPreference = 'Stop'",
            f"$source = '{source_text}'",
            f"$destination = '{destination_text}'",
            f"Wait-Process -Id {os.getpid()} -ErrorAction SilentlyContinue",
            "$deadline = (Get-Date).AddSeconds(40)",
            "do {",
            "  try {",
            "    Move-Item -LiteralPath $source -Destination $destination -Force -ErrorAction Stop",
            "    break",
            "  } catch {",
            "    if ((Get-Date) -gt $deadline) { throw }",
            "    Start-Sleep -Milliseconds 400",
            "  }",
            "} while ($true)",
            "Start-Process -FilePath $destination",
            "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue",
            "",
        )),
        encoding="utf-8",
    )
    command = [
        "powershell",
        "-NoProfile",
        "-WindowStyle",
        "Hidden",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
    ]
    base = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(command, creationflags=base | 0x01000000, close_fds=True)
    except OSError:
        subprocess.Popen(command, creationflags=base, close_fds=True)


class DashboardLauncher:
    BG = "#0b0712"
    PANEL = "#150f22"
    SIDE = "#120c1d"
    WELL = "#0f0a19"
    LINE = "#2e2347"
    TEXT = "#f7f3ff"
    MUTED = "#a99cc6"
    DISABLED = "#221935"
    DISABLED_TEXT = "#6a5c88"
    SECONDARY = "#241a38"
    SECONDARY_HOVER = "#33264f"
    GOOD = "#49f2a1"
    BAD = "#ff4f6d"
    PRIMARY = "#6f5cad"
    PRIMARY_HOVER = "#8776c4"

    def __init__(self, root, parser_port: int = 8899) -> None:
        import tkinter as tk
        from tkinter import filedialog, ttk

        self.tk = tk
        self.filedialog = filedialog
        self.root = root
        self.parser_port = parser_port
        self.server = None
        self.server_thread = None
        self.url = ""
        self.closing = False
        self.server_busy = False
        self.profiles = load_profiles()
        if self.profiles.get("active"):
            activate_profile(self.profiles["active"])
        self.root.title(APP_NAME)
        self.root.configure(bg=self.BG)
        self.root.resizable(True, True)
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        window_width = max(900, min(1000, screen_width - 40))
        window_height = max(680, min(840, screen_height - 90))
        self.root.minsize(min(900, window_width), 680)
        self.root.geometry(f"{window_width}x{window_height}")
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._apply_window_icon()

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Launcher.TFrame", background=self.BG)
        style.configure("Panel.TFrame", background=self.PANEL)
        style.configure("Brand.TLabel", background=self.BG, foreground="#fff2e1", font=("Segoe UI", 22, "bold italic"))
        style.configure("Title.TLabel", background=self.BG, foreground=self.TEXT, font=("Segoe UI", 18, "bold"))
        style.configure("Eyebrow.TLabel", background=self.BG, foreground="#d4c6ff", font=("Segoe UI", 9, "bold"))
        style.configure("Body.TLabel", background=self.BG, foreground=self.MUTED, font=("Segoe UI", 10))
        style.configure("PanelTitle.TLabel", background=self.PANEL, foreground=self.TEXT, font=("Segoe UI", 15, "bold"))
        style.configure("Status.TLabel", background=self.PANEL, foreground=self.MUTED, font=("Segoe UI", 10))
        self._style_button(style, "Accent.TButton", self.PRIMARY, self.TEXT, self.PRIMARY_HOVER, font=("Segoe UI", 13, "bold"), padding=(16, 15))
        self._style_button(style, "Danger.TButton", "#c4243f", self.TEXT, "#e23d55", font=("Segoe UI", 13, "bold"), padding=(16, 15))
        self._style_button(style, "Secondary.TButton", self.SECONDARY, self.TEXT, self.SECONDARY_HOVER, font=("Segoe UI", 10), padding=(12, 8))
        style.configure("Side.TFrame", background=self.SIDE)
        style.configure("SideTitle.TLabel", background=self.SIDE, foreground=self.MUTED, font=("Segoe UI", 9, "bold"))
        style.configure("SideActive.TLabel", background=self.PRIMARY, foreground=self.TEXT, font=("Segoe UI", 10, "bold"), padding=(12, 11))
        style.configure("SideLabel.TLabel", background=self.SIDE, foreground=self.MUTED, font=("Segoe UI", 8, "bold"))
        style.configure("SideValue.TLabel", background=self.SIDE, foreground=self.TEXT, font=("Segoe UI", 9), wraplength=185)
        style.configure("Footer.TLabel", background=self.BG, foreground=self.MUTED, font=("Segoe UI", 9))
        self._style_button(style, "Nav.TButton", "#261c39", self.TEXT, "#3a2b54", font=("Segoe UI", 10), padding=(12, 10), anchor="w")
        self._style_button(style, "NavActive.TButton", self.PRIMARY, self.TEXT, self.PRIMARY_HOVER, font=("Segoe UI", 10, "bold"), padding=(12, 10), anchor="w")
        self._style_button(style, "Settings.TButton", self.PRIMARY, self.TEXT, self.PRIMARY_HOVER, font=("Segoe UI", 10, "bold"), padding=(12, 9))
        style.configure("Update.TFrame", background="#2a2148")
        style.configure("Update.TLabel", background="#2a2148", foreground=self.TEXT, font=("Segoe UI", 9))
        self._style_button(style, "UpdateLink.TButton", self.PRIMARY, self.TEXT, self.PRIMARY_HOVER, font=("Segoe UI", 9, "bold"), padding=(9, 5))
        self._style_button(style, "UpdateQuiet.TButton", self.SECONDARY, self.TEXT, self.SECONDARY_HOVER, font=("Segoe UI", 9), padding=(8, 5))
        style.configure("Users.TCombobox", fieldbackground=self.WELL, background=self.SECONDARY, foreground=self.TEXT, arrowcolor=self.TEXT, padding=8)
        style.map("Users.TCombobox", fieldbackground=[("readonly", self.WELL)], foreground=[("readonly", self.TEXT)], selectbackground=[("readonly", self.WELL)], selectforeground=[("readonly", self.TEXT)])
        root.option_add("*TCombobox*Listbox.background", self.WELL)
        root.option_add("*TCombobox*Listbox.foreground", self.TEXT)
        root.option_add("*TCombobox*Listbox.selectBackground", self.PRIMARY)
        root.option_add("*TCombobox*Listbox.selectForeground", self.TEXT)
        style.configure("TSeparator", background=self.LINE)
        style.configure("TScrollbar", background=self.LINE, troughcolor=self.WELL, bordercolor=self.WELL, arrowcolor=self.MUTED)
        style.map("TScrollbar", background=[("active", self.PRIMARY_HOVER)])

        shell = ttk.Frame(root, style="Launcher.TFrame", padding=(18, 14))
        shell.pack(fill="both", expand=True)
        top = ttk.Frame(shell, style="Launcher.TFrame", padding=(0, 0, 0, 10))
        top.pack(fill="x")
        self.brand_logo = None
        if LOGO_PATH.is_file():
            try:
                self.brand_logo = tk.PhotoImage(file=str(LOGO_PATH)).subsample(9, 9)
                tk.Label(top, image=self.brand_logo, bg=self.BG, borderwidth=0).pack(side="left", padx=(0, 16))
            except tk.TclError:
                self.brand_logo = None
        ttk.Label(top, text="CRASH™ TEAM RACING NF - DASHBOARD", style="Brand.TLabel").pack(side="left", anchor="center")
        ttk.Separator(shell, orient="horizontal").pack(fill="x")

        self.pending_release = None
        self.updating = False
        self.release_url = GITHUB_RELEASES_URL
        self.dismissed_update = False
        self.update_banner = ttk.Frame(shell, style="Update.TFrame", padding=(12, 8))
        self.update_status_var = tk.StringVar(value="Checking for updates…")
        ttk.Label(self.update_banner, textvariable=self.update_status_var, style="Update.TLabel", wraplength=520).pack(side="left", fill="x", expand=True, padx=(2, 12))
        update_actions = ttk.Frame(self.update_banner, style="Update.TFrame")
        update_actions.pack(side="right")
        self.update_button = ttk.Button(update_actions, text="Update now", style="UpdateLink.TButton", command=self.start_update, state="disabled")
        self.update_button.pack(side="left")
        self.news_button = ttk.Button(update_actions, text="Release notes", style="UpdateQuiet.TButton", command=self.open_latest_release)
        self.news_button.pack(side="left", padx=(6, 0))
        self.dismiss_button = ttk.Button(update_actions, text="Not now", style="UpdateQuiet.TButton", command=self.dismiss_update, state="disabled")
        self.dismiss_button.pack(side="left", padx=(6, 0))
        self.review_button = ttk.Button(update_actions, text="Check again", style="UpdateQuiet.TButton", command=self.check_updates)
        self.review_button.pack(side="left", padx=(6, 0))
        self.update_button.pack_forget()
        self.dismiss_button.pack_forget()

        content = ttk.Frame(shell, style="Launcher.TFrame")
        self.page_row = content
        content.pack(fill="both", expand=True, pady=(14, 0))
        sidebar = ttk.Frame(content, style="Side.TFrame", width=220, padding=(12, 16))
        sidebar.pack(side="left", fill="y", padx=(0, 14))
        sidebar.pack_propagate(False)
        ttk.Label(sidebar, text="NAVIGATION", style="SideTitle.TLabel").pack(anchor="w", padx=8, pady=(4, 13))
        self.nav_icons = {name: tk.PhotoImage(file=str(ROOT / "utils" / "nav" / f"{name}.png")) for name in ("server", "users", "streaming", "settings")}
        self.server_nav_button = ttk.Button(sidebar, text="  Server", image=self.nav_icons["server"], compound="left", style="NavActive.TButton", command=self.show_server_page)
        self.server_nav_button.pack(fill="x")
        self.users_nav_button = ttk.Button(sidebar, text="  Users", image=self.nav_icons["users"], compound="left", style="Nav.TButton", command=self.show_users_page)
        self.users_nav_button.pack(fill="x", pady=(6, 0))
        self.streaming_nav_button = ttk.Button(sidebar, text="  Streaming", image=self.nav_icons["streaming"], compound="left", style="Nav.TButton", command=self.show_streaming_page)
        self.streaming_nav_button.pack(fill="x", pady=(6, 0))
        self.settings_nav_button = ttk.Button(sidebar, text="  Settings", image=self.nav_icons["settings"], compound="left", style="Nav.TButton", command=self.show_settings_page)
        self.settings_nav_button.pack(fill="x", pady=(6, 0))
        ttk.Label(sidebar, text="ACTIVE USER", style="SideLabel.TLabel").pack(anchor="w", padx=8, pady=(18, 6))
        self.active_user_var = tk.StringVar(value="No user selected")
        ttk.Label(sidebar, textvariable=self.active_user_var, style="SideValue.TLabel").pack(anchor="w", padx=8)
        ttk.Label(sidebar, text="STATUS", style="SideLabel.TLabel").pack(anchor="w", padx=8, pady=(27, 6))
        self.side_state_var = tk.StringVar(value="● Stopped")
        self.side_state_label = ttk.Label(sidebar, textvariable=self.side_state_var, style="SideValue.TLabel", foreground=self.BAD)
        self.side_state_label.pack(anchor="w", padx=8)
        ttk.Label(sidebar, text="CONNECTION", style="SideLabel.TLabel").pack(anchor="w", padx=8, pady=(20, 6))
        ttk.Label(sidebar, text="This computer only", style="SideValue.TLabel").pack(anchor="w", padx=8)
        ttk.Label(sidebar, text="PERSONAL DATA", style="SideLabel.TLabel").pack(anchor="w", padx=8, pady=(20, 6))
        ttk.Label(sidebar, text="%LOCALAPPDATA%\\CTRNF\\\ndata", style="SideValue.TLabel").pack(anchor="w", padx=8)

        self.workspace = ttk.Frame(content, style="Launcher.TFrame")
        self.workspace.pack(side="left", fill="both", expand=True)
        self.root.bind_all("<MouseWheel>", self._on_mousewheel)
        self.server_page, card = self._scroll_page((26, 24))
        self.server_page.pack(fill="both", expand=True)
        ttk.Label(card, text="GAME  /  LOCAL SERVER", style="Eyebrow.TLabel", background=self.PANEL).pack(anchor="w")
        ttk.Label(card, text="Connect your dashboard", style="PanelTitle.TLabel").pack(anchor="w", pady=(7, 0))
        ttk.Label(card, text="Start the server to log races and review your progress.", style="Status.TLabel", wraplength=600).pack(anchor="w", pady=(6, 18))
        self.status_var = tk.StringVar(value="Server stopped")
        self.status_label = ttk.Label(card, textvariable=self.status_var, style="Status.TLabel", wraplength=600)
        self.status_label.pack(anchor="w", pady=(0, 18))
        self.start_button = ttk.Button(card, text="START SERVER", style="Accent.TButton", command=self.start)
        self.start_button.pack(fill="x")
        actions = ttk.Frame(card, style="Panel.TFrame")
        actions.pack(fill="x", pady=(12, 0))
        self.open_button = ttk.Button(actions, text="Open dashboard", style="Secondary.TButton", command=self.open_dashboard, state="disabled")
        self.open_button.pack(side="left")
        ttk.Separator(card, orient="horizontal").pack(fill="x", pady=(25, 14))
        ttk.Label(card, text="The interface opens in your default browser. The server stays on while this window is open.", style="Status.TLabel", wraplength=600).pack(anchor="w")

        self._build_streaming_page()
        self._build_users_page()

        self.settings_page, settings_body = self._scroll_page((20, 16))
        ttk.Label(settings_body, text="SETTINGS  /  LOCAL PREFERENCES", style="Eyebrow.TLabel", background=self.PANEL).pack(anchor="w")
        ttk.Label(settings_body, text="Settings", style="PanelTitle.TLabel").pack(anchor="w", pady=(7, 0))

        log_panel = ttk.Frame(settings_body, style="Panel.TFrame")
        log_panel.pack(fill="x", pady=(14, 0))
        ttk.Label(log_panel, text="Game log file", style="PanelTitle.TLabel").pack(anchor="w")
        ttk.Label(log_panel, text="On startup the app tries to find the log. If it does not appear, choose it once and it stays on this computer. You can change it if you move the game.", style="Status.TLabel", wraplength=600).pack(anchor="w", pady=(6, 10))
        self.log_path_var = tk.StringVar(value="Looking for the game log…")
        ttk.Label(log_panel, textvariable=self.log_path_var, style="Status.TLabel", wraplength=600).pack(anchor="w", pady=(0, 10))
        self.choose_log_button = ttk.Button(log_panel, text="Choose .log file…", style="Secondary.TButton", command=self.choose_log)
        self.choose_log_button.pack(anchor="w")
        self.searching_log = False
        self.log_dialog_open = False

        backup_panel = ttk.Frame(settings_body, style="Panel.TFrame")
        backup_panel.pack(fill="x", pady=(20, 0))
        ttk.Label(backup_panel, text="Import and export data", style="PanelTitle.TLabel").pack(anchor="w")
        ttk.Label(backup_panel, text="Stop the server to export or import a user backup. Imports fill empty datasets and can replace an untouched starting wallet; existing records are protected.", style="Status.TLabel", wraplength=600).pack(anchor="w", pady=(6, 10))
        self.data_count_var = tk.StringVar(value="")
        ttk.Label(backup_panel, textvariable=self.data_count_var, style="Status.TLabel").pack(anchor="w", pady=(0, 12))
        backup_actions = ttk.Frame(backup_panel, style="Panel.TFrame")
        backup_actions.pack(fill="x")
        ttk.Button(backup_actions, text="Export backup…", style="Settings.TButton", command=self.export_backup).pack(side="left")
        ttk.Button(backup_actions, text="Import backup…", style="Secondary.TButton", command=self.import_backup).pack(side="left", padx=(10, 0))

        self.settings_status_var = tk.StringVar(value="")
        self.settings_status_label = ttk.Label(settings_body, textvariable=self.settings_status_var, style="Status.TLabel", wraplength=600)
        self.settings_status_label.pack(anchor="w", pady=(12, 0))
        saved = saved_log_path()
        self.searching_log = saved is None or not saved.is_file()
        self.refresh_settings()
        if self.searching_log:
            self.root.after(200, self._start_log_search)

        footer = ttk.Frame(shell, style="Launcher.TFrame")
        footer.pack(side="bottom", fill="x", pady=(12, 0))
        ttk.Label(footer, text=APP_VERSION, style="Footer.TLabel").pack(side="left", anchor="w")
        ttk.Label(footer, text="Developed by Julián Gómez", style="Footer.TLabel").pack(side="right", anchor="e")
        self.check_updates()
        if not self.profiles.get("active") or legacy_data_pending(self.profiles):
            self.show_users_page()

    def _apply_window_icon(self) -> None:
        """Tk on Windows only paints a title-bar icon from a BMP .ico, not from PNG-in-ICO."""
        if not ICON_PATH.is_file():
            return
        path = str(ICON_PATH.resolve())
        try:
            self.root.iconbitmap(default=path)
        except self.tk.TclError:
            try:
                self.root.iconbitmap(path)
            except self.tk.TclError:
                pass

    def _style_button(self, style, name: str, background: str, foreground: str, hover: str, **options) -> None:
        style.configure(
            name,
            background=background,
            foreground=foreground,
            bordercolor=background,
            lightcolor=background,
            darkcolor=background,
            focuscolor=background,
            **options,
        )
        style.map(
            name,
            background=[("active", hover), ("disabled", self.DISABLED)],
            foreground=[("disabled", self.DISABLED_TEXT)],
            bordercolor=[("active", hover), ("disabled", self.DISABLED)],
            lightcolor=[("active", hover), ("disabled", self.DISABLED)],
            darkcolor=[("active", hover), ("disabled", self.DISABLED)],
        )

    def _scroll_page(self, padding: tuple[int, int]):
        from tkinter import ttk

        outer = ttk.Frame(self.workspace, style="Panel.TFrame")
        canvas = self.tk.Canvas(outer, bg=self.PANEL, highlightthickness=0, bd=0)
        bar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas, style="Panel.TFrame", padding=padding)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")

        def fit(_event=None):
            width = canvas.winfo_width()
            if width <= 1:
                return
            inner.update_idletasks()
            height = max(inner.winfo_reqheight(), 1)
            canvas.coords(window, 0, 0)
            canvas.itemconfigure(window, width=width, height=height)
            view_height = canvas.winfo_height()
            if height <= view_height:
                canvas.configure(scrollregion=(0, 0, width, view_height))
                canvas.yview_moveto(0)
                if bar.winfo_ismapped():
                    bar.pack_forget()
            else:
                canvas.configure(scrollregion=(0, 0, width, height))
                if not bar.winfo_ismapped():
                    bar.pack(side="right", fill="y")
                top, _bottom = canvas.yview()
                if top <= 0:
                    canvas.yview_moveto(0)

        inner.bind("<Configure>", fit)
        canvas.bind("<Configure>", fit)
        canvas.pack(side="left", fill="both", expand=True)
        outer._ctrnf_scroll = canvas
        return outer, inner

    def _build_users_page(self) -> None:
        from tkinter import ttk

        self.users_page, body = self._scroll_page((26, 24))
        ttk.Label(body, text="USERS  /  LOCAL PROFILES", style="Eyebrow.TLabel", background=self.PANEL).pack(anchor="w")
        ttk.Label(body, text="Users", style="PanelTitle.TLabel").pack(anchor="w", pady=(7, 0))
        ttk.Label(body, text="Each user has separate race records and a Store wallet. Stop the server before changing users.", style="Status.TLabel", wraplength=600).pack(anchor="w", pady=(6, 14))
        self.user_choice = self.tk.StringVar()
        self.user_selector = ttk.Combobox(body, textvariable=self.user_choice, state="readonly", width=45, style="Users.TCombobox")
        self.user_selector.pack(anchor="w", fill="x")
        ttk.Button(body, text="Select user", style="Secondary.TButton", command=self.select_user).pack(anchor="w", pady=(8, 18))
        ttk.Label(body, text="Create a user", style="PanelTitle.TLabel").pack(anchor="w")
        self.user_name = self.tk.StringVar()
        ttk.Entry(body, textvariable=self.user_name).pack(anchor="w", fill="x", pady=(8, 8))
        ttk.Button(body, text="Create user", style="Settings.TButton", command=self.create_user).pack(anchor="w")
        ttk.Button(body, text="Import user from backup…", style="Secondary.TButton", command=self.import_user).pack(anchor="w", pady=(8, 0))
        self.legacy_label = ttk.Label(body, text="", style="Status.TLabel", wraplength=600)
        self.legacy_label.pack(anchor="w", pady=(20, 8))
        self.assign_button = ttk.Button(body, text="Assign existing data to selected user", style="Secondary.TButton", command=self.assign_existing_data)
        self.assign_button.pack(anchor="w")
        self.users_status = self.tk.StringVar()
        self.users_status_label = ttk.Label(body, textvariable=self.users_status, style="Status.TLabel", wraplength=600)
        self.users_status_label.pack(anchor="w", pady=(14, 0))
        self.refresh_users()

    def refresh_users(self) -> None:
        self.user_labels = [p["name"] for p in self.profiles["profiles"]]
        self.user_selector.configure(values=self.user_labels)
        active = self.profiles.get("active")
        index = next((i for i, p in enumerate(self.profiles["profiles"]) if p["id"] == active), None)
        self.user_choice.set(self.user_labels[index] if index is not None else "")
        pending = legacy_data_pending(self.profiles)
        self.legacy_label.configure(text="Existing data detected. Select an empty user and assign the data before starting. The original files remain as a backup." if pending else "No previous data to assign. Create or select a user to get started.")
        if pending:
            self.assign_button.pack(anchor="w", before=self.users_status_label)
        else:
            self.assign_button.pack_forget()
        if hasattr(self, "active_user_var"):
            self.active_user_var.set(self.profiles["profiles"][index]["name"] if index is not None else "No user selected")

    def _user_change_allowed(self) -> bool:
        if self.server_busy:
            self.users_status.set("Stop the server and wait for it to finish before changing users.")
            return False
        return True

    def create_user(self) -> None:
        if not self._user_change_allowed():
            return
        name = self.user_name.get().strip()
        if not name or len(name) > 80 or any(ord(ch) < 32 for ch in name):
            self.users_status.set("Enter a name of 1 to 80 characters.")
            return
        if any(p["name"].casefold() == name.casefold() for p in self.profiles["profiles"]):
            self.users_status.set("That user name already exists.")
            return
        profile = {"id": str(uuid.uuid4()), "name": name}
        updated = dict(self.profiles, profiles=[*self.profiles["profiles"], profile], active=profile["id"])
        try:
            save_profiles(updated)
            self.profiles = updated
            activate_profile(profile["id"])
            self.user_name.set("")
            self.refresh_users()
            self.users_status.set("User created. " + ("Assign the existing data if it belongs to this user." if legacy_data_pending(updated) else ""))
        except OSError as exc:
            self.users_status.set(str(exc))

    def import_user(self) -> None:
        if not self._user_change_allowed():
            return
        chosen = self.filedialog.askopenfilename(title="Import user backup", filetypes=(("CTRNF backup", "*.zip"),))
        if not chosen:
            return
        old_active = self.profiles.get("active")
        created_folder = None
        try:
            with zipfile.ZipFile(chosen) as archive:
                entries = _backup_entries(archive)
                profile = json.loads(archive.read(entries["profile.json"]).decode("utf-8"))
            if not isinstance(profile, dict) or not isinstance(profile.get("name"), str) or not profile["name"].strip() or len(profile["name"]) > 80:
                raise ValueError("Invalid profile in backup.")
            identifier = profile.get("id", "")
            if not isinstance(identifier, str) or str(uuid.UUID(identifier)) != identifier:
                raise ValueError("Invalid profile ID in backup.")
            if any(p["id"] == identifier or p["name"].casefold() == profile["name"].casefold() for p in self.profiles["profiles"]) or (PROFILES_DIR / identifier).exists():
                raise ValueError("A user with this ID or name already exists.")
            activate_profile(identifier)
            created_folder = PROFILES_DIR / identifier
            import_data(Path(chosen))
            updated = dict(self.profiles, profiles=[*self.profiles["profiles"], {"id": identifier, "name": profile["name"]}], active=identifier)
            save_profiles(updated)
            self.profiles = updated
            self.refresh_users()
            self.users_status.set("User and data imported with the original ID.")
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, UnicodeError, csv.Error) as exc:
            if created_folder and created_folder.is_dir():
                shutil.rmtree(created_folder)
            if old_active:
                activate_profile(old_active)
            self.users_status.set(f"Import failed: {exc}. Older backups can be imported into a selected user in Settings.")

    def select_user(self) -> None:
        if not self._user_change_allowed():
            return
        index = self.user_selector.current()
        if index < 0:
            self.users_status.set("Choose a user first.")
            return
        profile = self.profiles["profiles"][index]
        updated = dict(self.profiles, active=profile["id"])
        try:
            save_profiles(updated)
            self.profiles = updated
            activate_profile(profile["id"])
            self.refresh_users()
            self.users_status.set(f"Active user: {profile['name']}")
        except OSError as exc:
            self.users_status.set(str(exc))

    def assign_existing_data(self) -> None:
        from tkinter import messagebox
        if not self._user_change_allowed():
            return
        index = self.user_selector.current()
        if index < 0:
            self.users_status.set("Choose a user first.")
            return
        profile = self.profiles["profiles"][index]
        if not messagebox.askyesno("Assign existing data", f"Copy all existing races and Store data to {profile['name']}? The original files will remain as a backup.", parent=self.root):
            return
        try:
            assign_legacy_data(self.profiles, profile["id"])
            self.select_user()
            self.refresh_users()
            self.users_status.set("Existing data assigned and verified. Original files remain as a backup.")
        except (OSError, ValueError) as exc:
            self.users_status.set(str(exc))

    def _build_streaming_page(self) -> None:
        from tkinter import ttk

        page, body = self._scroll_page((26, 24))
        self.streaming_page = page
        self.stream_rows = {}
        ttk.Label(body, text="STREAMING  /  OBS", style="Eyebrow.TLabel", background=self.PANEL).pack(anchor="w")
        ttk.Label(body, text="OBS overlays", style="PanelTitle.TLabel").pack(anchor="w", pady=(7, 0))
        ttk.Label(
            body,
            text="Three browser sources. In OBS use width 420 and height 100, and leave custom CSS empty: the background is already transparent. The addresses appear when the server starts.",
            style="Status.TLabel",
            wraplength=600,
        ).pack(anchor="w", pady=(6, 4))
        cards = (
            (
                "pb",
                "Time Trial PB",
                "The current track, your best time, the date of that PB, and the developer time.",
                "/streaming/pb.html",
            ),
            (
                "last",
                "Latest record",
                "The last time saved on that track, its date, how many records it has, and the gap to your PB.",
                "/streaming/last.html",
            ),
            (
                "rally",
                "Ring Rally PB",
                "The best score on the current track and the date you set it.",
                "/streaming/rally.html",
            ),
        )
        for key, title, detail, path in cards:
            panel = ttk.Frame(body, style="Panel.TFrame")
            panel.pack(fill="x", pady=(16, 0))
            ttk.Label(panel, text=title, style="PanelTitle.TLabel").pack(anchor="w")
            ttk.Label(panel, text=detail, style="Status.TLabel", wraplength=560).pack(anchor="w", pady=(6, 10))
            row = ttk.Frame(panel, style="Panel.TFrame")
            row.pack(fill="x")
            var = self.tk.StringVar()
            entry = self.tk.Entry(
                row,
                textvariable=var,
                readonlybackground=self.WELL,
                fg=self.TEXT,
                disabledforeground=self.MUTED,
                bg=self.WELL,
                relief="flat",
                font=("Segoe UI", 10),
                state="readonly",
                borderwidth=0,
                highlightthickness=1,
                highlightbackground=self.LINE,
                highlightcolor=self.PRIMARY,
            )
            entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
            button = ttk.Button(
                row,
                text="Copy",
                style="Secondary.TButton",
                state="disabled",
                command=lambda key=key: self.copy_stream_url(key),
            )
            button.pack(side="left")
            self.stream_rows[key] = {"var": var, "button": button, "path": path}

    def _set_stream_urls(self, port: int | None) -> None:
        for row in self.stream_rows.values():
            if port:
                row["var"].set(f"http://127.0.0.1:{port}{row['path']}")
                row["button"].configure(state="normal", text="Copy")
            else:
                row["var"].set("")
                row["button"].configure(state="disabled", text="Copy")

    def copy_stream_url(self, key: str) -> None:
        row = self.stream_rows.get(key)
        if not row:
            return
        url = row["var"].get().strip()
        if not url:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        row["button"].configure(text="Copied")
        self.root.after(1200, lambda button=row["button"]: button.configure(text="Copy"))

    def _on_mousewheel(self, event) -> None:
        widget = self.root.winfo_containing(event.x_root, event.y_root)
        target = None
        while widget is not None:
            target = getattr(widget, "_ctrnf_scroll", None)
            if target is not None:
                break
            widget = getattr(widget, "master", None)
        if target is None:
            return
        top, bottom = target.yview()
        if top <= 0 and bottom >= 1:
            return
        if event.delta > 0 and top <= 0:
            return
        if event.delta < 0 and bottom >= 1:
            return
        target.yview_scroll(int(-event.delta / 120), "units")

    def _show_page(self, page, nav) -> None:
        for frame in (self.server_page, self.streaming_page, self.users_page, self.settings_page):
            frame.pack_forget()
        page.pack(fill="both", expand=True)
        for button in (self.server_nav_button, self.streaming_nav_button, self.users_nav_button, self.settings_nav_button):
            button.configure(style="Nav.TButton")
        nav.configure(style="NavActive.TButton")

    def start(self) -> None:
        if not self.profiles.get("active"):
            self.show_users_page()
            self.users_status.set("Select a user or create one before starting the server.")
            return
        if legacy_data_pending(self.profiles):
            self.show_users_page()
            self.users_status.set("Assign your existing data to a user before starting the server.")
            return
        if self.server_busy:
            return
        self.server_busy = True
        self.start_button.configure(state="disabled")
        self.status_var.set("Starting server…")
        threading.Thread(target=self._start_server, daemon=True).start()

    def check_updates(self) -> None:
        self.review_button.configure(state="disabled")
        self.update_status_var.set("Checking GitHub for updates…")
        threading.Thread(target=self._fetch_releases, daemon=True).start()

    def _fetch_releases(self) -> None:
        state = "error"
        release = None
        try:
            request = urllib.request.Request(
                GITHUB_RELEASES_API,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "CTRNF-Personal-Dashboard"},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                releases = json.loads(response.read().decode("utf-8"))
            available = []
            for item in releases:
                if item.get("draft"):
                    continue
                key = version_key(item.get("tag_name", ""))
                if key is not None:
                    available.append((key, item))
            if not available:
                state = "none"
            else:
                latest_key, latest = max(available, key=lambda pair: pair[0])
                current_key = version_key(APP_VERSION_TAG)
                if current_key is not None and latest_key > current_key:
                    state, release = "update", latest
                else:
                    state, release = "current", latest
        except urllib.error.HTTPError as exc:
            state = "none" if exc.code == 404 else "error"
        except (OSError, ValueError, json.JSONDecodeError):
            state = "error"
        try:
            self.root.after(0, lambda: self._show_release_state(state, release))
        except self.tk.TclError:
            pass

    def _show_release_state(self, state: str, release: dict | None) -> None:
        self.pending_release = release if state == "update" else None
        self.review_button.configure(state="normal")
        self.update_button.pack_forget()
        self.dismiss_button.pack_forget()
        self.update_button.configure(state="disabled", text="Update now")
        self.dismiss_button.configure(state="disabled")
        self.release_url = GITHUB_RELEASES_URL
        self.update_banner.pack_forget()
        if state == "update" and release and not self.dismissed_update:
            tag = release.get("tag_name", "New version")
            self.release_url = release.get("html_url") or GITHUB_RELEASES_URL
            self.update_status_var.set(f"Update available: {tag}  ·  installed {APP_VERSION_TAG}")
            self.update_button.configure(state="normal")
            self.dismiss_button.configure(state="normal")
            self.update_button.pack(side="left", before=self.news_button)
            self.dismiss_button.pack(side="left", before=self.review_button, padx=(6, 0))
            self.news_button.configure(text="Release notes")
            self.update_banner.pack(fill="x", pady=(8, 0), before=self.page_row)

    def open_latest_release(self) -> None:
        webbrowser.open(self.release_url)

    def start_update(self) -> None:
        if self.updating or not self.pending_release:
            return
        if not getattr(sys, "frozen", False):
            self.update_status_var.set("In-app update replaces CTRNF.exe. Opening the release so you can download it.")
            self.open_latest_release()
            return
        url = release_executable_url(self.pending_release)
        if not url:
            self.update_status_var.set("This release has no CTRNF.exe attached. Opening the release page.")
            self.open_latest_release()
            return
        self.updating = True
        self.update_button.configure(state="disabled", text="Downloading…")
        self.dismiss_button.configure(state="disabled")
        self.update_status_var.set("Downloading the new version…")
        threading.Thread(target=self._download_update, args=(url,), daemon=True).start()

    def _download_update(self, url: str) -> None:
        try:
            def progress(read: int, total: int) -> None:
                if total:
                    text = f"Downloading the new version… {min(100, int(read * 100 / total))}%"
                else:
                    text = f"Downloading the new version… {read // (1024 * 1024)} MB"
                try:
                    self.root.after(0, lambda value=text: self.update_status_var.set(value))
                except self.tk.TclError:
                    pass

            staged = download_release_executable(url, progress)
            self.root.after(0, lambda: self._apply_downloaded_update(staged))
        except (OSError, urllib.error.URLError, ValueError) as exc:
            try:
                self.root.after(0, lambda message=str(exc): self._update_failed(message))
            except self.tk.TclError:
                pass

    def _apply_downloaded_update(self, staged: Path) -> None:
        self.update_status_var.set("Installing the update. The app will reopen.")
        try:
            schedule_executable_swap(staged, Path(sys.executable))
        except OSError as exc:
            self._update_failed(str(exc))
            return
        self.close()

    def _update_failed(self, message: str) -> None:
        self.updating = False
        self.update_button.configure(state="normal", text="Update now")
        self.dismiss_button.configure(state="normal")
        self.update_status_var.set(f"The update could not be downloaded. {message}")

    def dismiss_update(self) -> None:
        self.dismissed_update = True
        self.update_banner.pack_forget()

    def show_server_page(self) -> None:
        self._show_page(self.server_page, self.server_nav_button)

    def show_streaming_page(self) -> None:
        self._show_page(self.streaming_page, self.streaming_nav_button)

    def show_users_page(self) -> None:
        self._show_page(self.users_page, self.users_nav_button)
        self.refresh_users()

    def show_settings_page(self) -> None:
        self._show_page(self.settings_page, self.settings_nav_button)
        self.refresh_settings()

    def _start_log_search(self) -> None:
        threading.Thread(target=self._search_log_worker, daemon=True).start()

    def _search_log_worker(self) -> None:
        found = search_log_file()
        try:
            self.root.after(0, lambda: self._finish_log_search(found))
        except self.tk.TclError:
            pass

    def _finish_log_search(self, found: Path | None) -> None:
        self.searching_log = False
        if self.log_dialog_open:
            return
        saved = saved_log_path()
        if saved is not None and saved.is_file():
            self.refresh_settings()
            return
        if found is not None:
            STATE.update_log(found)
            self.settings_status_var.set("The log was found and saved on this computer.")
            self.settings_status_label.configure(foreground=self.GOOD)
            self.refresh_settings()
            return
        self.show_settings_page()
        self.refresh_settings()
        self.choose_log()

    def refresh_settings(self) -> None:
        saved = saved_log_path()
        ready = saved is not None and saved.is_file()
        if ready:
            self.log_path_var.set(f"{saved.parent}\n{saved.name}")
            self.choose_log_button.configure(text="Change .log file…")
        elif self.searching_log:
            self.log_path_var.set("Looking for the game log…")
            self.choose_log_button.configure(text="Choose .log file…")
        elif saved is not None:
            self.log_path_var.set(f"The saved path is no longer there:\n{saved}\nChoose the log in the game's new location.")
            self.choose_log_button.configure(text="Choose .log file…")
        else:
            self.log_path_var.set("The log was not found. Choose the last_run file from your game. The path stays on this computer.")
            self.choose_log_button.configure(text="Choose .log file…")
        tt_count = len(read_csv(RESULTS_CSV))
        rally_count = len(read_csv(RALLY_RESULTS_CSV))
        self.data_count_var.set(f"Time Trial: {tt_count} records     ·     Ring Rally: {rally_count} records")

    def choose_log(self) -> None:
        if self.log_dialog_open:
            return
        self.log_dialog_open = True
        saved = saved_log_path()
        dialog_args = {
            "parent": self.root,
            "title": "Select the game log",
            "filetypes": (("Log file", "*.log"), ("All files", "*.*")),
        }
        if saved is not None and saved.parent.is_dir():
            dialog_args["initialdir"] = str(saved.parent)
        try:
            chosen = self.filedialog.askopenfilename(**dialog_args)
        finally:
            self.log_dialog_open = False
        if not chosen:
            self.refresh_settings()
            return
        try:
            STATE.update_log(Path(chosen))
            self.settings_status_var.set("Path saved. It will be used on the next launches until you change it.")
            self.settings_status_label.configure(foreground=self.GOOD)
            self.refresh_settings()
        except (OSError, ValueError) as exc:
            self.settings_status_var.set(str(exc))
            self.settings_status_label.configure(foreground=self.BAD)

    def export_backup(self) -> None:
        if self.server_busy:
            self.settings_status_var.set("Stop the server before exporting to ensure a consistent backup.")
            return
        if not self.profiles.get("active") or legacy_data_pending(self.profiles):
            self.settings_status_var.set("Select a user and assign existing data first.")
            return
        chosen = self.filedialog.asksaveasfilename(
            parent=self.root,
            title="Export CTRNF backup",
            initialfile="CTRNF-backup.zip",
            defaultextension=".zip",
            filetypes=(("CTRNF backup", "*.zip"),),
        )
        if not chosen:
            return
        try:
            export_data(Path(chosen))
            self.settings_status_var.set("Backup exported.")
            self.settings_status_label.configure(foreground=self.GOOD)
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            self.settings_status_var.set(str(exc))
            self.settings_status_label.configure(foreground=self.BAD)

    def import_backup(self) -> None:
        if not self.profiles.get("active") or self.server_busy:
            self.settings_status_var.set("Select a user and stop the server before importing.")
            return
        chosen = self.filedialog.askopenfilename(
            parent=self.root,
            title="Import CTRNF backup",
            filetypes=(("CTRNF backup", "*.zip"),),
        )
        if not chosen:
            return
        try:
            imported = import_data(Path(chosen))
            self.settings_status_var.set("Imported: " + ", ".join(imported))
            self.settings_status_label.configure(foreground=self.GOOD)
            self.refresh_settings()
        except (OSError, ValueError, zipfile.BadZipFile, UnicodeDecodeError, csv.Error) as exc:
            self.settings_status_var.set(str(exc))
            self.settings_status_label.configure(foreground=self.BAD)

    def _start_server(self) -> None:
        try:
            server = create_dashboard_server(self.parser_port)
            self.server = server
            self.url = f"http://127.0.0.1:{server.server_address[1]}/"
            self.server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
            self.server_thread.start()
            if self.closing:
                server.shutdown()
                server.server_close()
                return
            try:
                self.root.after(0, self._server_started)
            except self.tk.TclError:
                server.shutdown()
                server.server_close()
        except Exception as exc:
            self.root.after(0, lambda message=str(exc): self._server_failed(message))

    def _server_started(self) -> None:
        port = self.server.server_address[1]
        self.status_var.set(f"Server running on port {port}")
        self._set_stream_urls(port)
        self.side_state_var.set("● Running")
        self.side_state_label.configure(foreground=self.GOOD)
        self.status_label.configure(foreground=self.GOOD)
        self.open_button.configure(state="normal")
        self.start_button.configure(state="normal", text="STOP SERVER", style="Danger.TButton", command=self.stop)
        self.open_dashboard()

    def _server_failed(self, message: str) -> None:
        self.server_busy = False
        self.status_var.set(f"The server could not start: {message}")
        self._set_stream_urls(None)
        self.side_state_var.set("● Unavailable")
        self.side_state_label.configure(foreground=self.BAD)
        self.status_label.configure(foreground=self.BAD)
        self._show_start_button()

    def open_dashboard(self) -> None:
        if self.url:
            webbrowser.open(self.url)

    def stop(self) -> None:
        server = self.server
        if not server:
            return
        self.server = None
        self.url = ""
        self._set_stream_urls(None)
        self.open_button.configure(state="disabled")
        self._show_start_button()
        self.start_button.configure(state="disabled")
        self.status_var.set("Server stopping…")
        self.side_state_var.set("● Stopped")
        self.side_state_label.configure(foreground=self.BAD)
        self.status_label.configure(foreground=self.MUTED)
        def shutdown():
            server.shutdown()
            server.server_close()
            self.server_busy = False
            try:
                self.root.after(0, self._server_stopped)
            except self.tk.TclError:
                pass
        threading.Thread(target=shutdown, daemon=True).start()

    def _server_stopped(self) -> None:
        self.status_var.set("Server stopped")
        self._show_start_button()

    def _show_start_button(self) -> None:
        self.start_button.configure(state="normal", text="START SERVER", style="Accent.TButton", command=self.start)

    def close(self) -> None:
        self.closing = True
        self.stop()
        self.root.destroy()


def run_launcher(parser_port: int = 8899) -> None:
    import tkinter as tk

    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Nebiros96.CTRNF.Dashboard")
        except (AttributeError, OSError):
            pass
    root = tk.Tk()
    DashboardLauncher(root, parser_port)
    root.mainloop()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8899, help="local dashboard port (default: 8899)")
    parser.add_argument("--server-only", action="store_true", help="start the server without the launcher window")
    args = parser.parse_args()
    if args.server_only:
        profiles = load_profiles()
        if not profiles.get("active") or legacy_data_pending(profiles):
            raise SystemExit("Select a user and assign existing data in the launcher first.")
        activate_profile(profiles["active"])
        run_server_only(args.port)
    else:
        run_launcher(args.port)


if __name__ == "__main__":
    main()
