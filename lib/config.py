"""Shared configuration schema and I/O for the mediafire toolkit.

Both ``lib/get_url.py`` and ``lib/download_mediafire.py`` (and the Tkinter GUI
in ``app.py``) read and write the same ``config.json``. Keeping the schema in
one place means the GUI can edit every value that the pipeline modules
understand without the two drifting apart.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT / "config.json"
CUTOFF_DATE_PATTERN = re.compile(r"^\d{8}_\d{6}$")


# --- Defaults -----------------------------------------------------------------
# These mirror the historical hard-coded defaults inside each script so that a
# missing / partial config.json keeps behaving exactly as before.

DEFAULT_OTHERS = ["ai-enhanced"]
DEFAULT_AUTHORS = ["nianniannnian", "铁手叫兽", "son-ye-eun", "Jia", "yeha"]
DEFAULT_AGENCIES = [
    "private-photoshoot",
    "xr-uncensored",
    "X-Level",
    "bimilstory",
    "bluecake",
    "pure-media",
    "lilynah",
]

DEFAULT_PROXY = {
    "enabled": False,
    "url": "http://127.0.0.1:7899",
    "domains": ["misskon.com"],
}

DEFAULT_DOWNLOAD = {
    "output_dir": "output",
    "cutoff_date": None,
    # One working folder holds everything transient: downloaded archives,
    # extraction staging and failed originals (as download/ extract/ fail/).
    "temp_dir": r"G:\green\td_temp",
    # Two final destinations: compressed images and organized videos.
    "image_dir": r"G:\新建文件夹\Collect",
    "video_dir": r"G:\vi",
    "archive_passwords": ["mrcong.com", "misskon.com"],
    "image_quality": 80,
    "image_workers": 7,
    "page_timeout_seconds": 30,
    "download_timeout_seconds": 60,
    "download_segments": 8,
    "link_workers": 3,
    "folder_download_workers": 10,
    "max_retries": 3,
    "max_link_failures": 3,
    "min_free_gib": 20,
    "mediafire_proxy_url": "http://127.0.0.1:7899",
    "history_file": "lib/state/download-history.json",
    "invalid_file_log": "lib/state/invalid-mediafire.log",
    "archive_limit": 10,
}

# Older configs used four separate folders. They are folded into ``temp_dir``
# (downloads + extraction + failures) and the two final folders.
LEGACY_PATH_KEYS = ("download_dir", "extract_dir", "extract_temp_dir", "fail_dir")

DEFAULT_CONFIG = {
    "others": list(DEFAULT_OTHERS),
    "authors": list(DEFAULT_AUTHORS),
    "agencies": list(DEFAULT_AGENCIES),
    "proxy": copy.deepcopy(DEFAULT_PROXY),
    "download": copy.deepcopy(DEFAULT_DOWNLOAD),
}

# Field ordering used by the GUI so the form stays stable and readable.
DOWNLOAD_FIELD_ORDER = [
    "output_dir",
    "cutoff_date",
    "temp_dir",
    "image_dir",
    "video_dir",
    "history_file",
    "invalid_file_log",
    "page_timeout_seconds",
    "download_timeout_seconds",
    "max_retries",
    "max_link_failures",
    "min_free_gib",
    "mediafire_proxy_url",
    "image_quality",
    "image_workers",
    "download_segments",
    "link_workers",
    "folder_download_workers",
    "archive_limit",
]

# Valid ranges for integer settings. The GUI rejects out-of-range values and
# ``normalize_config`` clamps values loaded from a hand-edited config.json.
DOWNLOAD_INTEGER_RANGES = {
    "image_quality": (1, 100),
    "image_workers": (1, 32),
    "page_timeout_seconds": (5, 600),
    "download_timeout_seconds": (5, 3600),
    "download_segments": (1, 32),
    "link_workers": (1, 32),
    "folder_download_workers": (1, 32),
    "max_retries": (1, 50),
    "max_link_failures": (1, 50),
    "archive_limit": (1, 100),
    "min_free_gib": (0, 100000),
}

INTEGER_DOWNLOAD_KEYS = set(DOWNLOAD_INTEGER_RANGES)


def _deep_merge(base, override):
    """Recursively merge ``override`` on top of a copy of ``base``."""
    result = copy.deepcopy(base)
    if isinstance(override, dict):
        for key, value in override.items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = _deep_merge(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
    return result


def _migrate_legacy_paths(download: dict) -> None:
    """Fold an older four-folder setup into ``temp_dir`` / ``image_dir`` / ``video_dir``.

    Older configs had separate ``download_dir``, ``extract_dir``,
    ``extract_temp_dir`` and ``fail_dir`` entries. Downloads and extraction
    leftovers now live under the single ``temp_dir``; the finished images and
    videos keep their own two folders. Values already present in the new keys
    win, and the legacy keys are removed so a re-save produces a clean config.
    """
    if not isinstance(download, dict):
        return
    legacy = {key: str(download.get(key) or "").strip() for key in LEGACY_PATH_KEYS}
    if any(legacy.values()):
        if not str(download.get("temp_dir") or "").strip():
            # Archives are the only real data among the old folders, so prefer
            # the old download folder when no new temporary folder is set.
            temp_dir = legacy["download_dir"] or legacy["extract_temp_dir"]
            if temp_dir:
                download["temp_dir"] = temp_dir
        if not str(download.get("image_dir") or "").strip() and legacy["extract_dir"]:
            download["image_dir"] = legacy["extract_dir"]
        if not str(download.get("video_dir") or "").strip() and legacy["extract_dir"]:
            # The old layout put videos next to the image folder as <name>_video.
            image_dir = Path(legacy["extract_dir"])
            download["video_dir"] = str(image_dir.parent / f"{image_dir.name}_video")
    for key in LEGACY_PATH_KEYS:
        download.pop(key, None)


def _normalize_str_list(value):
    """Return a clean list of non-empty strings from any user input."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def parse_tag_alias(value: str) -> tuple[str, str | None]:
    """Split a config entry into ``(tag, alias)``.

    A tag may carry an optional alias after ``=``, for example
    ``ai-enhanced = [AI-Enhanced]``. The tag is still used for the site URL
    while the alias becomes the folder name of the processed gallery. Entries
    without ``=`` return ``None`` as the alias and keep their galleries in the
    extract root, so older configs keep working and no code-named folder is
    invented.
    """
    text = str(value).strip()
    if "=" in text:
        tag, alias = text.split("=", 1)
        tag = tag.strip()
        alias = alias.strip()
        if tag:
            return tag, alias or None
    return text, None


def categorized_tags(config: dict) -> list[tuple[str, str, str | None]]:
    """Return ``(category, tag, alias)`` in processing-priority order.

    Priority is fixed: others first, then authors, then agencies; within each
    category the configured order is kept.
    """
    result: list[tuple[str, str, str | None]] = []
    for category in ("others", "authors", "agencies"):
        for entry in _normalize_str_list(config.get(category)):
            tag, alias = parse_tag_alias(entry)
            result.append((category, tag, alias))
    return result


def load_config(config_path=DEFAULT_CONFIG_PATH) -> dict:
    """Load ``config.json`` merged over the built-in defaults.

    A missing file yields the defaults; a malformed file raises
    ``json.JSONDecodeError`` so callers can decide how to react.
    """
    path = Path(config_path)
    config = copy.deepcopy(DEFAULT_CONFIG)
    raw = {}
    if path.exists():
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
        if isinstance(raw, dict):
            _migrate_legacy_paths(raw.get("download"))
            config = _deep_merge(DEFAULT_CONFIG, raw)

    raw_download = raw.get("download", {}) if isinstance(raw, dict) else {}
    # Backwards compatibility: an older singular ``archive_password`` overrides
    # the list form when no explicit ``archive_passwords`` was provided.
    if "archive_passwords" not in raw_download and "archive_password" in raw_download:
        config["download"]["archive_passwords"] = raw_download["archive_password"]

    return config


def normalize_config(config: dict) -> dict:
    """Coerce a (possibly GUI-edited) config dict into the canonical shape."""
    prepared = copy.deepcopy(config) if isinstance(config, dict) else {}
    _migrate_legacy_paths(prepared.get("download"))
    config = _deep_merge(DEFAULT_CONFIG, prepared)

    config["others"] = _normalize_str_list(config.get("others"))
    config["authors"] = _normalize_str_list(config.get("authors"))
    config["agencies"] = _normalize_str_list(config.get("agencies"))

    proxy = config.setdefault("proxy", copy.deepcopy(DEFAULT_PROXY))
    if not isinstance(proxy, dict):
        proxy = copy.deepcopy(DEFAULT_PROXY)
        config["proxy"] = proxy
    proxy["enabled"] = bool(proxy.get("enabled", False))
    proxy["url"] = str(proxy.get("url") or "").strip()
    proxy["domains"] = _normalize_str_list(proxy.get("domains"))

    download = config.setdefault("download", copy.deepcopy(DEFAULT_DOWNLOAD))
    download["archive_passwords"] = _normalize_str_list(download.get("archive_passwords"))
    for key, (low, high) in DOWNLOAD_INTEGER_RANGES.items():
        try:
            value = int(download[key])
        except (KeyError, TypeError, ValueError):
            value = DEFAULT_DOWNLOAD[key]
        download[key] = min(high, max(low, value))
    download["mediafire_proxy_url"] = str(download.get("mediafire_proxy_url") or "").strip()
    cutoff = download.get("cutoff_date")
    download["cutoff_date"] = str(cutoff).strip() if cutoff else None
    for key in ("output_dir", "temp_dir", "image_dir", "video_dir",
                "history_file", "invalid_file_log"):
        download[key] = str(download.get(key) or "").strip()

    return config


def save_config(config: dict, config_path=DEFAULT_CONFIG_PATH) -> Path:
    """Persist a config dict as pretty UTF-8 JSON and return the path."""
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = normalize_config(config)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(normalized, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temporary.replace(path)
    return path
