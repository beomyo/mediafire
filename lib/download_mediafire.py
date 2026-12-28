"""Download MediaFire files listed in output JSON files and post-process archives.

Imported by ``app.py``; the public entry point is :func:`execute`.
"""

from __future__ import annotations

import builtins
import contextvars
from datetime import datetime
import hashlib
import html
import json
import os
import re
import stat
import shutil
import sys
import tempfile
import threading
import traceback
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Iterable
from urllib.parse import unquote, urlparse

from .config import categorized_tags, load_config
from .organize import organize_outputs, organized_image_pattern
from .verification import (
    click_verification_box,
    read_page_state as read_verification_state,
    verification_present,
)
from .runtime import (
    TOOLS,
    Cancelled,
    check_cancelled,
    project_path,
    report_progress,
    request_user_continue,
    run_command,
    sleep_cancellable,
)

import requests
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service


CHROME = TOOLS / "chrome-win64" / "chrome.exe"
CHROMEDRIVER = TOOLS / "chromedriver-win64" / "chromedriver.exe"
WINRAR = TOOLS / "WinRAR" / "WinRAR.exe"
CAESIUM = TOOLS / "caesiumclt" / "caesiumclt.exe"
ARCHIVE_SUFFIXES = {".rar", ".zip", ".7z"}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".jfif", ".png", ".webp", ".gif", ".tif", ".tiff", ".bmp", ".avif", ".heic", ".heif", ".jxl", ".ico"}
MEDIAFIRE_PATTERN = re.compile(r"^https?://(?:www\.)?mediafire\.com/(?:file|view|folder)/[^\"'<\s?#]+", re.IGNORECASE)
RAR_FIRST_VOLUME_PATTERN = re.compile(r"\.part0*1\.rar$", re.IGNORECASE)
OUTPUT_TIMESTAMP_FORMAT = "%Y%m%d_%H%M%S"
OUTPUT_TIMESTAMP_PATTERN = re.compile(r"^\d{8}_\d{6}$")
TASK_LABEL: contextvars.ContextVar[str] = contextvars.ContextVar("task_label", default="[--/--]")
EXTRACT_TIMEOUT_SECONDS = 12 * 3600
CAESIUM_TIMEOUT_SECONDS = 10 * 60
SEGMENT_ATTEMPTS = 2
MAX_FILENAME_LENGTH = 180


def task_print(*args, **kwargs) -> None:
    """Prefix every pipeline message with the owning link's progress marker."""
    prefix = TASK_LABEL.get()
    separator = kwargs.get("sep", " ")
    text = separator.join(str(arg) for arg in args)
    builtins.print(f"{prefix} {text}", **kwargs)


print = task_print


class PermanentMediaFireError(RuntimeError):
    """The MediaFire page explicitly reports that a file is unavailable."""


def load_settings(config_path: Path) -> dict:
    """Return the ``download`` section of the shared config, defaults filled in.

    Legacy single-password configs are still honoured (``archive_password``),
    which ``lib.config`` folds into ``archive_passwords`` on load. The category
    tags and their aliases are attached under ``_tag_aliases`` /
    ``_tag_priority`` so the downloader can place finished folders correctly.
    """
    config = load_config(config_path)
    settings = dict(config.get("download") or {})
    aliases: dict[str, str] = {}
    priority: dict[str, int] = {}
    for rank, (_category, tag, alias) in enumerate(categorized_tags(config)):
        key = tag.casefold()
        if alias:
            aliases.setdefault(key, alias)
        priority.setdefault(key, rank)
    settings["_tag_aliases"] = aliases
    settings["_tag_priority"] = priority
    return settings


def as_path(value: str) -> Path:
    """Resolve config paths against the project root, not the current cwd."""
    return project_path(value)


def load_history(history_file: Path) -> dict:
    if not history_file.exists():
        return {"version": 1, "downloads": {}, "failures": {}}
    try:
        with history_file.open("r", encoding="utf-8") as handle:
            history = json.load(handle)
        if isinstance(history.get("downloads"), dict):
            history.setdefault("failures", {})
            return history
    except json.JSONDecodeError:
        # A truncated history would otherwise block every run with no way to
        # recover. Keep a copy and continue with an empty history; completed
        # archives on disk are still reused, so this is safe.
        backup = history_file.with_name(
            history_file.name + ".corrupt-" + time.strftime("%Y%m%d_%H%M%S")
        )
        try:
            history_file.replace(backup)
            print(f"[警告] 下载记录损坏，已备份到 {backup}，本次以空记录继续", file=sys.stderr)
            return {"version": 1, "downloads": {}, "failures": {}}
        except OSError as error:
            raise RuntimeError(f"下载记录文件损坏且无法备份: {history_file}: {error}") from error
    except OSError:
        raise
    raise RuntimeError(f"下载记录文件无效: {history_file}")


def save_history(history_file: Path, history: dict) -> None:
    history_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = history_file.with_suffix(history_file.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(history, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temporary.replace(history_file)


def output_json_files(output_dir: Path, cutoff_date: str | None) -> tuple[Iterable[Path], int]:
    """Return JSON files at or after the optional timestamp-directory cutoff."""
    if cutoff_date is None:
        return output_dir.rglob("*.json"), 0

    if not isinstance(cutoff_date, str) or not OUTPUT_TIMESTAMP_PATTERN.fullmatch(cutoff_date):
        raise ValueError(f"截止日期必须为 {OUTPUT_TIMESTAMP_FORMAT} 格式: {cutoff_date!r}")
    try:
        datetime.strptime(cutoff_date, OUTPUT_TIMESTAMP_FORMAT)
    except ValueError as error:
        raise ValueError(f"截止日期不是有效时间: {cutoff_date!r}") from error

    files: list[Path] = list(output_dir.glob("*.json"))
    skipped_directories = 0
    for directory in output_dir.iterdir():
        if not directory.is_dir():
            continue
        if OUTPUT_TIMESTAMP_PATTERN.fullmatch(directory.name) and directory.name < cutoff_date:
            skipped_directories += 1
            continue
        files.extend(directory.rglob("*.json"))
    return files, skipped_directories


def canonical_mediafire_url(url: str) -> str:
    parsed = urlparse(url)
    return parsed._replace(netloc=parsed.netloc.lower(), fragment="").geturl().rstrip("/")


def build_url_alias_map(output_dir: Path, settings: dict) -> dict[str, str]:
    """Map each MediaFire link to its category alias (folder name).

    A link can appear in several category JSON files; the configured priority
    decides the winner: others first, then authors, then agencies. Only tags
    with an explicit ``tag = alias`` entry are categorized; the rest keep their
    finished folders directly under the extract root.
    """
    aliases = settings.get("_tag_aliases") or {}
    priority = settings.get("_tag_priority") or {}
    if not aliases:
        return {}

    best: dict[str, tuple[int, str | None]] = {}
    for data_file in Path(output_dir).rglob("*.json"):
        key = data_file.stem.casefold()
        rank = priority.get(key)
        if rank is None:
            continue
        alias = aliases.get(key)
        try:
            data = json.loads(data_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, list):
            continue
        for item in data:
            if not isinstance(item, dict):
                continue
            match = MEDIAFIRE_PATTERN.match(item.get("url", "") or "")
            if not match:
                continue
            canonical = canonical_mediafire_url(match.group(0).rstrip(".,;)"))
            previous = best.get(canonical)
            if previous is None or rank < previous[0]:
                best[canonical] = (rank, alias)
    return {url: alias for url, (rank, alias) in best.items() if alias}


def alias_root(root: Path, alias: str | None) -> Path:
    """Return ``root/<alias>`` while refusing absolute or parent paths."""
    if not alias:
        return root
    relative = Path(alias)
    if relative.is_absolute():
        relative = Path(relative.name)
    parts = [part for part in relative.parts if part not in ("", ".", "..")]
    return root.joinpath(*parts) if parts else root


def find_output_folder(root: Path, name: str, max_depth: int = 3) -> Path | None:
    """Find a gallery folder directly under ``root`` or in a category folder."""
    direct = root / name
    if direct.exists():
        return direct
    try:
        for dirpath, dirnames, _filenames in os.walk(root):
            current = Path(dirpath)
            depth = len(current.relative_to(root).parts)
            if depth >= max_depth:
                dirnames[:] = []
                continue
            candidate = current / name
            if candidate.exists():
                return candidate
    except OSError:
        return None
    return None


def find_mediafire_entries(
    output_dir: Path, cutoff_date: str | None = None
) -> tuple[list[dict], int, int]:
    """Return unique MediaFire links with their JSON metadata and statistics."""
    entries: list[dict] = []
    seen: set[str] = set()
    occurrences = 0
    data_files, skipped_directories = output_json_files(output_dir, cutoff_date)
    for data_file in data_files:
        try:
            data = json.loads(data_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, list):
            continue
        for item in data:
            if not isinstance(item, dict):
                continue
            match = MEDIAFIRE_PATTERN.match(item.get("url", "") or "")
            if not match:
                continue
            canonical = canonical_mediafire_url(match.group(0).rstrip(".,;)"))
            occurrences += 1
            if canonical in seen:
                continue
            seen.add(canonical)
            entries.append(
                {
                    "url": canonical,
                    "title": str(item.get("title", "") or "").strip(),
                    "time": str(item.get("time", "") or "").strip(),
                    "source": str(data_file),
                }
            )
    return entries, occurrences, skipped_directories


def pending_mediafire_entries(settings: dict, output_dir: str | Path | None = None) -> dict:
    """Return the links that still need downloading, with title/source metadata.

    Links already recorded as completed (or known dead as invalid) in the
    history file are excluded, so callers only ever see outstanding work.
    """
    resolved_output_dir = as_path(output_dir or settings["output_dir"])
    if not resolved_output_dir.is_dir():
        raise FileNotFoundError(f"JSON 输入目录不存在: {resolved_output_dir}")
    cutoff_date = settings.get("cutoff_date")
    entries, occurrences, skipped_directories = find_mediafire_entries(resolved_output_dir, cutoff_date)
    history = load_history(as_path(settings["history_file"]))
    downloads = history["downloads"]
    failures = history.get("failures") or {}
    pending: list[dict] = []
    completed = 0
    invalid = 0
    failed = 0
    for entry in entries:
        status = (downloads.get(entry["url"]) or {}).get("status")
        if status == "completed":
            completed += 1
        elif status == "invalid":
            invalid += 1
        elif status == "failed":
            failed += 1
        else:
            failure = failures.get(entry["url"]) or {}
            entry["attempts"] = int(failure.get("count", 0) or 0)
            entry["last_error"] = str(failure.get("last_error", "") or "")
            pending.append(entry)
    return {
        "entries": pending,
        "output_dir": resolved_output_dir,
        "occurrences": occurrences,
        "unique": len(entries),
        "completed": completed,
        "invalid": invalid,
        "failed": failed,
        "skipped_directories": skipped_directories,
    }


def create_browser(visible: bool, proxy: str | None = None) -> webdriver.Chrome:
    options = Options()
    options.binary_location = str(CHROME)
    options.page_load_strategy = "eager"
    options.add_argument("--disable-notifications")
    options.add_argument("--disable-logging")
    options.add_argument("--log-level=3")
    options.add_argument("--window-size=1280,900")
    # 去掉自动化标记，避免 Cloudflare 一上来就要求交互验证。
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    if proxy:
        options.add_argument(f"--proxy-server={proxy}")
    else:
        # Page resolution and downloads ignore any Windows/system proxy
        # (Clash, v2ray and friends) unless a fallback proxy is requested.
        options.add_argument("--no-proxy-server")
    if not visible:
        # Keep a full Chrome renderer for MediaFire; headless mode does not expose
        # its download button reliably. This matches the OUO resolver behavior.
        options.add_argument("--window-position=-32000,-32000")
    driver = webdriver.Chrome(
        service=Service(str(CHROMEDRIVER), log_output=os.devnull), options=options
    )
    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"},
        )
    except WebDriverException:
        pass
    return driver


def _mediafire_captcha_dom_present(driver: webdriver.Chrome) -> bool:
    try:
        return bool(driver.find_elements(
            "css selector", "#download_repair_wrapper, iframe[title*='reCAPTCHA'], #recaptcha"
        ))
    except WebDriverException:
        return False


def _handle_mediafire_verification(
    driver: webdriver.Chrome, last_click_at: float
) -> tuple[bool, float, bool]:
    """Click the verification checkbox and report whether a captcha is present.

    The checkbox is an ordinary "请验证您是真人" label or a Cloudflare Turnstile
    widget (closed shadow DOM).  Both need real mouse events, so the detection
    and click are shared with the OUO parsing stage.
    """
    state = read_verification_state(driver)
    present = verification_present(state) or _mediafire_captcha_dom_present(driver)
    target = (state or {}).get("target")
    now = time.monotonic()
    clicked = False
    if target and now - last_click_at >= 4.0:
        print("    检测到人机验证，自动点击验证方框…")
        clicked = click_verification_box(driver, target)
        last_click_at = now
    return present, last_click_at, clicked


def mediafire_download_url(
    driver: webdriver.Chrome, page_url: str, timeout: int, visible: bool = False
) -> str:
    """Load the file page in Chrome and read either supported download button."""
    driver.set_page_load_timeout(timeout)
    try:
        driver.get(page_url)
    except WebDriverException:
        # MediaFire occasionally keeps analytics requests open after the page is usable.
        driver.execute_script("window.stop();")

    deadline = time.monotonic() + timeout
    selectors = [
        "#downloadButton[href]",
        "a[aria-label='Download file'][href]",
        "a.input.popsok[href]",
        "a[href*='download'][href]",
    ]
    captcha_present = False
    captcha_deadline: float | None = None
    last_verification_click = 0.0
    while time.monotonic() < (captcha_deadline or deadline):
        check_cancelled()
        if driver.find_elements("css selector", "h2.errorFileBlocked-title"):
            raise PermanentMediaFireError(f"MediaFire 文件已失效: {page_url}")
        # Click the verification checkbox first (real mouse events).  The
        # generated label class is unstable; the checkbox semantics and visible
        # Chinese label / Turnstile host are the stable hooks.
        (
            verification_showing,
            last_verification_click,
            _verification_clicked,
        ) = _handle_mediafire_verification(driver, last_verification_click)
        if verification_showing:
            captcha_present = True
            if visible and captcha_deadline is None:
                # The page is showing a challenge; give the user time to solve
                # it in the visible Chrome window instead of failing at the
                # normal page timeout.
                captcha_deadline = time.monotonic() + 120
                print("    检测到人机验证，请在 Chrome 窗口中完成验证（最多额外等待 120 秒）…")
        for selector in selectors:
            for element in driver.find_elements("css selector", selector):
                href = element.get_attribute("href")
                if not href or urlparse(href).scheme not in {"http", "https"}:
                    continue
                if is_mediafire_file_page(href):
                    # Captcha/repair links point back at the file page itself;
                    # returning one would save an HTML page as the archive.
                    continue
                return href
        sleep_cancellable(0.5)
    if captcha_present:
        raise TimeoutError("MediaFire 要求人机验证（reCAPTCHA），无法自动获取下载按钮")
    raise TimeoutError("未找到 MediaFire 下载按钮")




def resolve_mediafire_download_url(
    page_url: str,
    timeout: int,
    visible: bool,
    driver: webdriver.Chrome,
    proxy_url: str | None = None,
) -> str:
    """Resolve the download button: direct first, proxy only as a fallback.

    The returned URL is later fetched with direct_get, so the file itself never
    travels through a proxy even when the page had to be opened with one.
    """
    try:
        return mediafire_download_url(driver, page_url, timeout, visible)
    except TimeoutError as direct_error:
        if not proxy_url:
            raise
        print(f"    直连未找到下载按钮，改用代理 {proxy_url} 获取直链")
        proxy_driver: webdriver.Chrome | None = None
        try:
            proxy_driver = create_browser(visible, proxy_url)
            direct_url = mediafire_download_url(proxy_driver, page_url, timeout, visible)
            print("    代理获取直链成功，文件仍将直连下载")
            return direct_url
        except Cancelled:
            raise
        except PermanentMediaFireError:
            raise
        except Exception as proxy_error:
            raise TimeoutError(
                f"直连和代理均未找到 MediaFire 下载按钮: {direct_error}; 代理: {proxy_error}"
            ) from proxy_error
        finally:
            if proxy_driver is not None:
                proxy_driver.quit()


def mediafire_folder_file_urls(
    driver: webdriver.Chrome, folder_url: str, timeout: int, visible: bool = False
) -> list[str]:
    """Return the file-page URLs listed by a MediaFire folder page."""
    driver.set_page_load_timeout(timeout)
    try:
        driver.get(folder_url)
    except WebDriverException:
        driver.execute_script("window.stop();")
    deadline = time.monotonic() + timeout
    found: list[str] = []
    seen: set[str] = set()
    last_count = 0
    stable_since: float | None = None
    captcha_present = False
    captcha_deadline: float | None = None
    last_verification_click = 0.0
    while time.monotonic() < (captcha_deadline or deadline):
        check_cancelled()
        if driver.find_elements("css selector", "h2.errorFileBlocked-title"):
            raise PermanentMediaFireError(f"MediaFire 文件夹已失效: {folder_url}")
        (
            verification_showing,
            last_verification_click,
            verification_clicked,
        ) = _handle_mediafire_verification(driver, last_verification_click)
        if verification_showing:
            captcha_present = True
            if visible and captcha_deadline is None:
                captcha_deadline = time.monotonic() + 120
                print("    文件夹页面要求人机验证，请在 Chrome 窗口中完成验证（最多额外等待 120 秒）…")
        if verification_clicked:
            # Let the challenge finish instead of scrolling the page away
            # right after the checkbox was clicked.
            sleep_cancellable(0.5)
            continue
        # MediaFire loads folder rows lazily; without scrolling, folders with
        # more than one screenful of files would silently be under-collected.
        try:
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            for selector in (".folder-list", "#folder-content", ".main-content", "body"):
                for container in driver.find_elements("css selector", selector):
                    driver.execute_script(
                        "arguments[0].scrollTop = arguments[0].scrollHeight;", container
                    )
        except WebDriverException:
            pass
        for element in driver.find_elements("css selector", "a.foldername[href]"):
            href = html.unescape((element.get_attribute("href") or "").strip())
            match = re.match(r"https?://(?:www\.)?mediafire\.com/file/[^\"'<\s?#]+", href, re.IGNORECASE)
            if match:
                normalized = match.group(0).rstrip(".,;)")
                if normalized not in seen:
                    seen.add(normalized)
                    found.append(normalized)
        if found and len(found) == last_count:
            if stable_since is not None and time.monotonic() - stable_since >= 2:
                return found
        else:
            last_count = len(found)
            stable_since = time.monotonic()
        sleep_cancellable(0.5)
    if captcha_present:
        raise TimeoutError("MediaFire 文件夹要求人机验证；请勾选『显示 Chrome 窗口』后重试")
    raise TimeoutError("未找到 MediaFire 文件夹中的文件链接")


def is_mediafire_folder(url: str) -> bool:
    return urlparse(url).path.lower().startswith("/folder/")


def archives_for_extraction(archives: list[Path]) -> list[Path]:
    """Select standalone archives and each RAR set's first volume."""
    selected: list[Path] = []
    for archive in archives:
        suffix = archive.suffix.lower()
        if suffix not in ARCHIVE_SUFFIXES:
            continue
        if suffix != ".rar" or ".part" not in archive.stem.lower() or RAR_FIRST_VOLUME_PATTERN.search(archive.name):
            selected.append(archive)
    return selected


ARCHIVE_MAGIC = {
    ".rar": (b"Rar!\x1a\x07",),
    ".zip": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
    ".7z": (b"7z\xbc\xaf\x27\x1c",),
}


def archive_signature_ok(path: Path, suffix: str | None = None) -> bool:
    """Return whether an archive-looking file really starts with its magic.

    MediaFire answers some requests with an HTML page (captcha or expired link)
    and a 200 status; without this check such a page is saved as a .rar and
    every later run keeps failing on it.
    """
    signatures = ARCHIVE_MAGIC.get((suffix or path.suffix).lower())
    if not signatures:
        return True
    try:
        with path.open("rb") as handle:
            head = handle.read(8)
    except OSError:
        return False
    return any(head.startswith(signature) for signature in signatures)


def is_mediafire_file_page(url: str) -> bool:
    """True for the MediaFire page URL itself (the captcha/repair links)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in {"mediafire.com", "www.mediafire.com"} and parsed.path.lower().startswith("/file/")


def _safe_filename(name: str) -> str:
    """Strip Windows-illegal characters and cap the name for long-path safety."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ") or "download.bin"
    if len(name) <= MAX_FILENAME_LENGTH:
        return name
    volume_match = re.search(r"(\.part\d+\.rar)$", name, re.IGNORECASE)
    suffix = volume_match.group(1) if volume_match else Path(name).suffix
    stem = name[:-len(suffix)] if suffix else name
    return f"{stem[:120]}-{hashlib.sha1(stem.encode('utf-8')).hexdigest()[:12]}{suffix}"


def filename_from_response(response: requests.Response, fallback_url: str) -> str:
    disposition = response.headers.get("content-disposition", "")
    match = re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)", disposition, re.I)
    name = unquote(next((value for value in match.groups() if value), "")) if match else ""
    if name:
        # requests decodes HTTP headers as Latin-1. MediaFire sometimes puts a
        # raw UTF-8 filename in filename= instead of using filename*=UTF-8.
        name = restore_utf8_header_filename(name)
    if not name:
        name = unquote(Path(urlparse(fallback_url).path).name) or "download.bin"
    return _safe_filename(name)


def folder_member_filename(file_url: str) -> str:
    """Decode a folder member name while keeping RAR volume suffixes intact."""
    name = urlparse(file_url).path.rsplit("/", 2)[-2]
    for _ in range(3):
        decoded = unquote(name)
        if decoded == name:
            break
        name = decoded
    return _safe_filename(name)


def restore_utf8_header_filename(name: str) -> str:
    """Restore raw UTF-8 bytes incorrectly decoded as an HTTP Latin-1 header."""
    try:
        restored = name.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return name
    # Do not alter ordinary Latin file names merely because they happen to decode.
    return restored if any(ord(character) > 127 for character in restored) else name


def available_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    index = 2
    while candidate.exists():
        candidate = directory / f"{Path(filename).stem} ({index}){Path(filename).suffix}"
        index += 1
    return candidate


def write_response(response: requests.Response, destination: Path) -> int:
    written = 0
    with destination.open("wb") as handle:
        for chunk in response.iter_content(chunk_size=4 * 1024 * 1024):
            check_cancelled()
            if chunk:
                handle.write(chunk)
                written += len(chunk)
    return written


def direct_get(url: str, **kwargs) -> requests.Response:
    """HTTP GET that ignores any system or environment proxy."""
    kwargs["proxies"] = {"http": None, "https": None}
    return requests.get(url, **kwargs)


CONTENT_RANGE_PATTERN = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")


def download_range(
    download_url: str,
    headers: dict,
    byte_range: tuple[int, int],
    part_path: Path,
    timeout: int,
) -> None:
    start, end = byte_range
    expected = end - start + 1
    last_error: Exception | None = None
    for attempt in range(1, SEGMENT_ATTEMPTS + 1):
        check_cancelled()
        part_path.parent.mkdir(parents=True, exist_ok=True)
        range_headers = {**headers, "Range": f"bytes={start}-{end}"}
        try:
            with direct_get(
                download_url, headers=range_headers, stream=True, timeout=(20, timeout)
            ) as response:
                if response.status_code != 206:
                    raise RuntimeError(f"服务器未响应 Range 请求（HTTP {response.status_code}）")
                content_range = (response.headers.get("content-range") or "").strip()
                match = CONTENT_RANGE_PATTERN.match(content_range)
                if not match or int(match.group(1)) != start or int(match.group(2)) != end:
                    raise RuntimeError(f"服务器返回的 Range 不匹配: {content_range!r}")
                write_response(response, part_path)
            actual = part_path.stat().st_size
            if actual != expected:
                raise RuntimeError(f"分段大小不正确: {start}-{end}（收到 {actual}，应为 {expected}）")
            return
        except Cancelled:
            part_path.unlink(missing_ok=True)
            raise
        except Exception as error:
            last_error = error
            part_path.unlink(missing_ok=True)
            if attempt < SEGMENT_ATTEMPTS:
                sleep_cancellable(min(2 * attempt, 5))
    raise RuntimeError(f"分段 {start}-{end} 下载失败: {last_error}")


def download_in_segments(
    download_url: str,
    headers: dict,
    destination: Path,
    size: int,
    segments: int,
    timeout: int,
) -> None:
    check_cancelled()
    destination.parent.mkdir(parents=True, exist_ok=True)
    segments = min(max(1, segments), size)
    block_size, remainder = divmod(size, segments)
    ranges: list[tuple[int, int]] = []
    start = 0
    for index in range(segments):
        length = block_size + (1 if index < remainder else 0)
        ranges.append((start, start + length - 1))
        start += length

    part_paths = [destination.with_name(f"{destination.name}.part{index}") for index in range(segments)]
    partial = destination.with_suffix(destination.suffix + ".part")
    try:
        with ThreadPoolExecutor(max_workers=segments) as executor:
            futures = [
                executor.submit(download_range, download_url, headers, byte_range, part_path, timeout)
                for byte_range, part_path in zip(ranges, part_paths)
            ]
            try:
                for future in as_completed(futures):
                    future.result()
            except Cancelled:
                for future in futures:
                    future.cancel()
                raise
        with partial.open("wb") as output:
            for part_path in part_paths:
                check_cancelled()
                with part_path.open("rb") as input_file:
                    while chunk := input_file.read(4 * 1024 * 1024):
                        output.write(chunk)
        if partial.stat().st_size != size:
            raise RuntimeError("合并后的文件大小不正确")
        if not archive_signature_ok(partial, destination.suffix):
            raise RuntimeError("下载内容不是有效的压缩包（可能是网页或错误页）")
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)
        for part_path in part_paths:
            part_path.unlink(missing_ok=True)


def _download_single(
    download_url: str,
    headers: dict,
    destination: Path,
    partial: Path,
    timeout: int,
) -> None:
    with direct_get(download_url, headers=headers, stream=True, timeout=(20, timeout)) as response:
        response.raise_for_status()
        written = write_response(response, partial)
        length = int(response.headers.get("content-length", "0"))
        if length > 0 and written != length:
            raise RuntimeError(f"下载内容不完整: 收到 {written} / {length} 字节")
        if not archive_signature_ok(partial, destination.suffix):
            raise RuntimeError("下载内容不是有效的压缩包（可能是网页或错误页）")
        partial.replace(destination)


def _segment_plan(segments: int) -> list[int]:
    if segments < 2:
        return []
    candidates = {segments, max(2, segments // 2), 2}
    return sorted(candidates, reverse=True)


def download_file(
    download_url: str,
    page_url: str,
    download_dir: Path,
    timeout: int,
    segments: int,
    destination_override: Path | None = None,
) -> Path:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/152 Safari/537.36", "Referer": page_url}
    destination: Path | None = None
    partial: Path | None = None
    check_cancelled()
    try:
        with direct_get(download_url, headers=headers, stream=True, timeout=(20, timeout)) as response:
            response.raise_for_status()
            filename = filename_from_response(response, download_url)
            destination = destination_override or download_dir / filename
            # A completed archive is atomic. Reuse it after a restart instead
            # of silently creating "(2)", then let the archive queue decide
            # whether it still needs processing. A 30 KB HTML page saved as
            # .rar by an older run is replaced instead of being reused forever.
            if destination.is_file() and destination.stat().st_size > 0:
                if archive_signature_ok(destination):
                    print(f"    复用已下载完成的文件: {destination.name}")
                    return destination
                print(
                    f"    已有文件不是有效压缩包（可能是网页），删除后重新下载: {destination.name}",
                    file=sys.stderr,
                )
                destination.unlink(missing_ok=True)
            content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
            if content_type.startswith("text/") or content_type in {
                "application/json",
                "application/xhtml+xml",
                "application/xml",
            }:
                # MediaFire serves its captcha / expired-link page with HTTP 200.
                raise RuntimeError(
                    f"服务器返回网页而不是文件（{content_type or '未知类型'}），"
                    "可能是人机验证或直链已过期"
                )
            partial = destination.with_suffix(destination.suffix + ".part")
            content_length = int(response.headers.get("content-length", "0"))
            range_supported = response.headers.get("accept-ranges", "").lower() == "bytes"
            if segments > 1 and range_supported and content_length >= 8 * 1024 * 1024:
                # Close the probe response before opening concurrent CDN connections.
                response.close()
                succeeded = False
                for attempt_segments in _segment_plan(segments):
                    check_cancelled()
                    try:
                        download_in_segments(
                            download_url, headers, destination, content_length, attempt_segments, timeout
                        )
                        succeeded = True
                        break
                    except Cancelled:
                        raise
                    except Exception as error:
                        print(f"    分段下载失败（{attempt_segments} 段）: {error}")
                if not succeeded:
                    print("    分段下载不可用，改用单连接")
                    _download_single(download_url, headers, destination, partial, timeout)
            else:
                written = write_response(response, partial)
                if content_length > 0 and written != content_length:
                    raise RuntimeError(f"下载内容不完整: 收到 {written} / {content_length} 字节")
                if not archive_signature_ok(partial, destination.suffix):
                    raise RuntimeError("下载内容不是有效的压缩包（可能是网页或错误页）")
                partial.replace(destination)
    except Exception:
        if partial is not None:
            partial.unlink(missing_ok=True)
        raise
    assert destination is not None
    if not destination.is_file() or destination.stat().st_size == 0:
        destination.unlink(missing_ok=True)
        raise RuntimeError("下载结果为空")
    return destination


def append_invalid_mediafire_log(log_path: Path, page_url: str, error: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')}\t{page_url}\t{error}\n")


def wait_for_disk_space(path: Path, minimum_gib: int = 20) -> None:
    minimum_gib = max(0, int(minimum_gib))
    minimum = minimum_gib * 1024 ** 3
    last_prompt = 0.0
    while True:
        check_cancelled()
        usage = shutil.disk_usage(path)
        if usage.free >= minimum:
            return
        now = time.monotonic()
        if now - last_prompt >= 30:
            last_prompt = now
            # ``request_user_continue`` blocks on Enter in the console and on a
            # dialog box in the GUI, so the same loop serves both front-ends.
            request_user_continue(
                f"磁盘空间不足：{path.drive or path} 仅剩 {usage.free / 1024 ** 3:.2f} GiB，"
                f"需要至少 {minimum_gib} GiB。清理后点击“确定”继续。"
            )
        else:
            print(
                f"    磁盘空间仍不足（{usage.free / 1024 ** 3:.2f} / {minimum_gib} GiB），"
                "继续等待…",
                file=sys.stderr,
            )
            sleep_cancellable(10)


def extract_archive(archive: Path, extract_temp_root: Path, passwords: str | Iterable[str]) -> Path:
    """Extract with each configured password in order until one succeeds."""
    if isinstance(passwords, str):
        candidates = [passwords]
    else:
        candidates = [str(password).strip() for password in passwords if str(password).strip()]
    if not candidates:
        raise RuntimeError("未配置有效的压缩包密码")

    last_error: Exception | None = None
    for password_index, password in enumerate(candidates, 1):
        check_cancelled()
        staging = Path(tempfile.mkdtemp(prefix="extract-", dir=str(extract_temp_root)))
        try:
            command = [str(WINRAR), "x", "-y", "-ibck", f"-p{password}", str(archive), str(staging) + os.sep]
            result = run_command(command, timeout=EXTRACT_TIMEOUT_SECONDS)
            contents = list(staging.iterdir())
            diagnostic = result.stderr.strip() or result.stdout.strip() or "无详细输出"
            if not contents:
                if result.returncode != 0:
                    raise RuntimeError(f"WinRAR 解压失败 (退出码 {result.returncode}): {diagnostic}")
                raise RuntimeError("压缩包解压后为空")
            if result.returncode != 0:
                # A warning with usable content is not a failure: keep it neutral
                # so only "all passwords failed" shows up in red in the GUI log.
                print(f"    第 {password_index}/{len(candidates)} 个密码返回警告码 {result.returncode}，但已生成解压内容，继续处理")
            if len(contents) == 1 and contents[0].is_dir():
                destination = extract_temp_root / contents[0].name
                if destination.exists():
                    raise RuntimeError(f"临时原图目录已存在，拒绝覆盖: {destination}")
                shutil.move(str(contents[0]), str(destination))
                shutil.rmtree(staging)
                return destination

            base_name = re.sub(r"\.part\d+\.rar$", "", archive.name, flags=re.IGNORECASE)
            destination = extract_temp_root / Path(base_name).stem
            if destination.exists():
                raise RuntimeError(f"临时原图目录已存在，拒绝覆盖: {destination}")
            destination.mkdir()
            for item in contents:
                shutil.move(str(item), str(destination / item.name))
            shutil.rmtree(staging)
            return destination
        except Cancelled:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except TimeoutError as error:
            shutil.rmtree(staging, ignore_errors=True)
            raise RuntimeError(f"解压超时，已停止: {archive.name}: {error}") from error
        except Exception as error:
            last_error = error
            shutil.rmtree(staging, ignore_errors=True)
            if password_index != len(candidates):
                # Only the final "all passwords failed" message is an error; a
                # single wrong candidate is normal, so keep it neutral.
                print(f"    第 {password_index}/{len(candidates)} 个密码不匹配，尝试下一个密码")

    assert last_error is not None
    raise RuntimeError(f"解压处理失败: 所有密码均尝试失败: {last_error}") from last_error


def compress_one(
    image: Path,
    quality: int,
    output: Path,
) -> tuple[Path, bool, str]:
    """Write a JPG when processing changes its byte size."""
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="caesium-", dir=str(image.parent)) as temporary:
        temp_dir = Path(temporary)
        command = [str(CAESIUM), "-q", str(quality)]
        # Caesium rejects --format jpeg when the input is already JPEG. Leaving
        # the format unset still compresses it as JPEG; other formats become JPG.
        if image.suffix.lower() not in {".jpg", ".jpeg"}:
            command.extend(["--format", "jpeg"])
        command.extend(["-o", str(temp_dir), str(image)])
        try:
            result = run_command(command, timeout=CAESIUM_TIMEOUT_SECONDS)
        except Cancelled:
            raise
        except TimeoutError as error:
            return image, False, str(error)
        generated = next((item for item in temp_dir.iterdir() if item.is_file() and item.suffix.lower() in IMAGE_SUFFIXES and item.stat().st_size > 0), None)
        if result.returncode != 0 or generated is None:
            return image, False, result.stderr.strip() or result.stdout.strip() or "caesiumclt 未生成文件"
        for attempt in range(5):
            try:
                shutil.copyfile(generated, output)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.4 * (attempt + 1))
    if output.stat().st_size == image.stat().st_size:
        output.unlink(missing_ok=True)
        return image, False, "压缩后的 JPG 大小未发生变化"
    return image, True, ""


def unlink_file_with_retries(path: Path, attempts: int = 5) -> bool:
    """Delete a file after clearing RAR's read-only bit and waiting for locks."""
    for attempt in range(attempts):
        try:
            # WinRAR can preserve a read-only DOS attribute. In that case every
            # image fails to delete with WinError 5 even though no process owns
            # it; make it writable before treating the error as a file lock.
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
            path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt == attempts - 1:
                return False
            time.sleep(0.4 * (attempt + 1))
    return False


def move_file_with_retries(source: Path, destination: Path, attempts: int = 5) -> bool:
    for attempt in range(attempts):
        try:
            shutil.move(str(source), str(destination))
            return True
        except PermissionError:
            if attempt == attempts - 1:
                return False
            time.sleep(0.4 * (attempt + 1))
    return False


def compress_images(
    root: Path,
    destination: Path,
    quality: int,
    workers: int,
) -> list[Path]:
    check_cancelled()
    images = [item for item in root.rglob("*") if item.is_file() and item.suffix.lower() in IMAGE_SUFFIXES]
    if not images:
        print("    未发现可压缩的图片")
        return []
    targets: dict[Path, Path] = {}
    failures: set[Path] = set()
    for image in images:
        key = image.relative_to(root).with_suffix("")
        if key in targets:
            failures.update((image, targets[key]))
        else:
            targets[key] = image
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(compress_one, image, quality, destination / image.relative_to(root).with_suffix(".jpg")): image
            for image in images if image not in failures
        }
        for future in as_completed(futures):
            try:
                image, succeeded, error = future.result()
                error_text = error
            except Cancelled:
                for pending in futures:
                    pending.cancel()
                raise
            except Exception as exception:
                image = futures[future]
                succeeded = False
                error_text = str(exception)
            if not succeeded:
                failures.add(image)
                print(f"    压缩失败，保留原图: {image.relative_to(root)} ({error_text})", file=sys.stderr)
    # Validate the final output by the relative filename without its suffix,
    # so PNG/WEBP/JPEG sources are all matched to their JPG output correctly.
    for image in images:
        check_cancelled()
        output = destination / image.relative_to(root).with_suffix(".jpg")
        if image in failures or not output.is_file() or output.stat().st_size == image.stat().st_size:
            failures.add(image)
        elif not unlink_file_with_retries(image):
            # Do not leave a successful JPG beside an original. Treat an
            # occupied source as a compression failure and move it to fail/.
            output.unlink(missing_ok=True)
            failures.add(image)
            print(f"    无法删除原图，转入失败目录: {image.relative_to(root)}", file=sys.stderr)
    if failures:
        print(f"    {len(failures)} 张图片压缩失败，已保留原图", file=sys.stderr)
    print(f"    已处理 {len(images)} 张图片，成功 {len(images) - len(failures)} 张")
    return sorted(failures)


def remove_directory_with_retries(directory: Path, attempts: int = 5) -> bool:
    """Remove a directory, including files carrying Windows' read-only bit."""

    def make_writable_and_retry(function, path, _exc_info) -> None:
        """Clear the read-only attribute before retrying rmtree's operation."""
        target = Path(path)
        try:
            os.chmod(target, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
            function(path)
        except OSError:
            # Let shutil.rmtree report the original failure if the retry also
            # fails (for example, while another process still owns the file).
            raise

    last_error: OSError | None = None
    for attempt in range(attempts):
        try:
            shutil.rmtree(directory, onerror=make_writable_and_retry)
            return True
        except OSError as error:
            last_error = error
            time.sleep(0.4 * (attempt + 1))
    print(f"    临时目录无法删除，保留供稍后清理: {directory} ({last_error})", file=sys.stderr)
    return False


def is_already_compressed(raw_folder: Path, destination: Path) -> bool:
    """Return whether every source image has a size-changing JPG output.

    ``organize_outputs`` renames finished JPGs (folder name + index +
    resolution), so the original relative names no longer match after a run.
    In that case fall back to comparing the number of JPGs per directory, which
    still proves every source image was produced.
    """
    images = [path for path in raw_folder.rglob("*") if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES]
    if not images:
        return False
    exact = True
    for image in images:
        compressed = destination / image.relative_to(raw_folder).with_suffix(".jpg")
        if not compressed.is_file() or compressed.stat().st_size == image.stat().st_size:
            exact = False
            break
    if exact:
        return True

    source_counts: dict[Path, int] = {}
    output_counts: dict[Path, int] = {}
    for image in images:
        relative_dir = image.relative_to(raw_folder).parent
        source_counts[relative_dir] = source_counts.get(relative_dir, 0) + 1
    for output in destination.rglob("*.jpg"):
        if output.is_file():
            # Only organized names are trustworthy here: a half-finished
            # first-time compression can coincidentally have the same number
            # of remaining originals and produced JPGs, and deleting the raw
            # folder in that state would lose pictures.
            if not organized_image_pattern(output.parent.name).fullmatch(output.name):
                return False
            relative_dir = output.relative_to(destination).parent
            output_counts[relative_dir] = output_counts.get(relative_dir, 0) + 1
    return source_counts == output_counts


def output_folder_is_complete(raw_folder: Path, output_folder: Path) -> bool:
    """Best-effort check whether an earlier run already finished this folder.

    Used on startup: a leftover temp folder normally means the previous run was
    interrupted, but compression can also finish and only fail to delete the
    temp folder afterwards. In that case the finished output must be kept.
    """
    if not output_folder.is_dir():
        return False
    sources = [path for path in raw_folder.rglob("*") if path.is_file()]
    if not sources:
        return any(output_folder.iterdir())
    return is_already_compressed(raw_folder, output_folder)


def finalize_extracted_folder(
    raw_folder: Path,
    output_root: Path,
    fail_root: Path,
    quality: int,
    workers: int,
    alias: str | None = None,
) -> tuple[Path, Path | None]:
    """Keep output pure: JPGs/non-images only, or originals under fail/.

    When ``alias`` is set the finished gallery is placed in
    ``output_root/<alias>/`` (for example ``[AI-Enhanced]``) instead of the
    extract root; failed originals follow the same category.
    """
    destination_root = alias_root(output_root, alias)
    fail_destination_root = alias_root(fail_root, alias)
    destination = destination_root / raw_folder.name
    if destination.exists():
        if destination.is_dir() and is_already_compressed(raw_folder, destination):
            print(f"    成品目录已验证完成，跳过重复压缩: {destination}")
            if not remove_directory_with_retries(raw_folder):
                raise RuntimeError(f"已完成任务的临时目录无法删除: {raw_folder}")
            return destination, None
        raise RuntimeError(f"成品目录已存在，拒绝混合文件: {destination}")
    destination.mkdir(parents=True)
    try:
        check_cancelled()
        for directory in (path for path in raw_folder.rglob("*") if path.is_dir()):
            (destination / directory.relative_to(raw_folder)).mkdir(parents=True, exist_ok=True)
        for source in (path for path in raw_folder.rglob("*") if path.is_file() and path.suffix.lower() not in IMAGE_SUFFIXES):
            target = destination / source.relative_to(raw_folder)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
        failures = compress_images(raw_folder, destination, quality, workers)
        if not failures:
            remove_directory_with_retries(raw_folder)
            return destination, None
        for compressed in (path for path in destination.rglob("*.jpg") if path.is_file()):
            check_cancelled()
            if not unlink_file_with_retries(compressed):
                raise RuntimeError(f"压缩后的 JPG 仍被占用，无法清理: {compressed}")
        fail_destination = fail_destination_root / raw_folder.name
        if fail_destination.exists():
            if fail_destination.is_dir():
                print(f"    失败目录已存在，合并新的失败文件: {fail_destination}")
            else:
                fail_destination = available_path(fail_destination_root, raw_folder.name)
        fail_destination.mkdir(parents=True, exist_ok=True)
        for image in failures:
            check_cancelled()
            target = fail_destination / image.relative_to(raw_folder)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                target = available_path(target.parent, target.name)
            if not move_file_with_retries(image, target):
                raise RuntimeError(f"未压缩原图仍被占用，无法移入失败目录: {image}")
        remove_directory_with_retries(raw_folder)
        return destination, fail_destination
    except Exception:
        # Leave the raw source tree in place for manual recovery when a partial
        # migration fails; deleting it here could discard original files.
        raise


def require_tools() -> None:
    missing = [str(path) for path in (CHROME, CHROMEDRIVER, WINRAR, CAESIUM) if not path.is_file()]
    if missing:
        raise FileNotFoundError("缺少所需程序:\n" + "\n".join(missing))


def run(
    links: Iterable[str],
    settings: dict,
    visible: bool,
    limit: int | None,
    url_aliases: dict[str, str] | None = None,
) -> dict:
    require_tools()
    check_cancelled()
    temp_root = as_path(settings["temp_dir"])
    # A single temporary folder keeps the downloaded archives, the extraction
    # staging area and failed originals together.
    download_dir = temp_root / "download"
    extract_temp_root = temp_root / "extract"
    fail_root = temp_root / "fail"
    extract_root = as_path(settings["image_dir"])
    video_root = as_path(settings["video_dir"])
    min_free_gib = max(0, int(settings.get("min_free_gib", 20)))
    page_timeout = int(settings["page_timeout_seconds"])
    download_timeout = int(settings["download_timeout_seconds"])
    segment_count = int(settings["download_segments"])
    max_attempts = max(1, int(settings.get("max_retries", 1)))
    max_link_failures = max(1, int(settings.get("max_link_failures", 3)))
    proxy_url = (settings.get("mediafire_proxy_url") or "").strip() or None

    # Archives are atomic download results and survive restarts. Only clean the
    # matching raw/output folders left by an interrupted task; completed output
    # folders in extract_root must never be wiped wholesale on restart.
    download_dir.mkdir(parents=True, exist_ok=True)
    extract_temp_root.mkdir(parents=True, exist_ok=True)
    extract_root.mkdir(parents=True, exist_ok=True)
    fail_root.mkdir(parents=True, exist_ok=True)

    # leftovers from a killed run: <name>.part and split <name>.part<N>. They are
    # never reused and would otherwise sit next to the finished archives.
    for stale in download_dir.iterdir():
        check_cancelled()
        if stale.is_file() and re.search(r"\.part\d*$", stale.name, re.IGNORECASE):
            stale.unlink(missing_ok=True)
    for raw_path in list(extract_temp_root.iterdir()):
        check_cancelled()
        if raw_path.is_dir():
            # Finished folders may now live under a category/alias sub-folder.
            stale_output = find_output_folder(extract_root, raw_path.name)
            if stale_output is not None and output_folder_is_complete(raw_path, stale_output):
                # The previous run finished the output but could not delete the
                # temp folder; deleting the output here would lose the data.
                print(f"    上次任务已完成但临时目录未清理，保留成品: {stale_output}")
                remove_directory_with_retries(raw_path)
                continue
            if stale_output is not None:
                if stale_output.is_dir() and not remove_directory_with_retries(stale_output):
                    raise RuntimeError(f"无法清理未完成任务的成品目录，已停止运行: {stale_output}")
                if stale_output.exists() and not stale_output.is_dir():
                    raise RuntimeError(f"未完成任务的成品路径不是目录，拒绝删除: {stale_output}")
            if not remove_directory_with_retries(raw_path):
                raise RuntimeError(f"无法清理未完成任务的临时目录，已停止运行: {raw_path}")
        else:
            # extract-* staging remnants have no output folder yet.
            raw_path.unlink(missing_ok=True)

    history_file = as_path(settings["history_file"])
    history = load_history(history_file)
    downloads = history["downloads"]
    failures = history.get("failures")
    if not isinstance(failures, dict):
        failures = {}
        history["failures"] = failures
    archive_aliases = history.get("archive_aliases")
    if not isinstance(archive_aliases, dict):
        archive_aliases = {}
        history["archive_aliases"] = archive_aliases
    archive_pages = history.get("archive_pages")
    if not isinstance(archive_pages, dict):
        archive_pages = {}
        history["archive_pages"] = archive_pages
    organize_pending = history.get("organize_pending")
    if not isinstance(organize_pending, list):
        organize_pending = []
        history["organize_pending"] = organize_pending

    url_aliases = url_aliases or {}
    invalid_log = as_path(settings["invalid_file_log"])
    selected = list(links)[:limit] if limit else list(links)
    total = len(selected)

    history_lock = threading.Lock()
    disk_lock = threading.Lock()
    archive_condition = threading.Condition()
    archive_limit = max(1, int(settings["archive_limit"]))
    active_archive_sets = 0
    post_futures: list[Future] = []
    compression_futures: list[Future] = []
    post_futures_lock = threading.Lock()
    scheduled_archive_sets: set[str] = set()
    scheduled_archive_sets_lock = threading.Lock()

    stats = {"download_ok": 0, "skipped": 0, "invalid": 0, "failed": 0}
    stats_lock = threading.Lock()
    progress_lock = threading.Lock()
    progress_done = [0]
    history_dirty = False
    last_history_save = 0.0
    HISTORY_SAVE_INTERVAL = 3.0

    def bump(name: str) -> None:
        with stats_lock:
            stats[name] += 1

    def advance_progress() -> None:
        with progress_lock:
            progress_done[0] += 1
            current = progress_done[0]
        if total:
            report_progress(current, total, f"处理链接 {current}/{total}")

    def persist_history(force: bool = False) -> None:
        """Write history at most every few seconds; call while holding the lock."""
        nonlocal history_dirty, last_history_save
        history_dirty = True
        now = time.monotonic()
        if force or now - last_history_save >= HISTORY_SAVE_INTERVAL:
            save_history(history_file, history)
            history_dirty = False
            last_history_save = now

    def archive_set_key(path: Path) -> str:
        match = re.match(r"^(.*)\.part\d+\.rar$", path.name, re.IGNORECASE)
        return match.group(1).lower() if match else path.name.lower()

    def reserve_archive_sets(count: int) -> None:
        nonlocal active_archive_sets
        if count <= 0:
            return
        with archive_condition:
            if count > archive_limit:
                print(
                    f"    本次需要 {count} 个压缩包槽位，超过上限 {archive_limit}，"
                    "将临时超出上限（不会卡死）"
                )
            # The important part: when no archive is active, allow an oversized
            # request instead of waiting for a condition that can never hold
            # (a folder with more archive sets than archive_limit used to hang
            # the whole run forever).
            while active_archive_sets > 0 and active_archive_sets + count > archive_limit:
                check_cancelled()
                print(f"    压缩包队列已满（{active_archive_sets}/{archive_limit}），等待解压完成")
                archive_condition.wait(timeout=5)
            active_archive_sets += count

    def release_archive_set() -> None:
        nonlocal active_archive_sets
        with archive_condition:
            active_archive_sets = max(0, active_archive_sets - 1)
            archive_condition.notify_all()

    def delete_archives(paths: list[Path]) -> None:
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                print(f"    无法删除压缩包 {path}: {error}", file=sys.stderr)

    compression_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="compress-folder")
    extraction_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="extract-archive")

    def abort_cleanup() -> None:
        """Release background workers and flush history on any exit path."""
        extraction_executor.shutdown(wait=True, cancel_futures=True)
        compression_executor.shutdown(wait=True, cancel_futures=True)
        with history_lock:
            if history_dirty:
                try:
                    save_history(history_file, history)
                except OSError as error:
                    print(f"[警告] 无法写入下载记录: {error}", file=sys.stderr)

    def remember_archive_meta(archive_key: str, alias: str | None, page_url: str | None) -> None:
        with history_lock:
            changed = False
            if alias and archive_aliases.get(archive_key) != alias:
                archive_aliases[archive_key] = alias
                changed = True
            if page_url and archive_pages.get(archive_key) != page_url:
                archive_pages[archive_key] = page_url
                changed = True
            if changed:
                persist_history()

    def forget_archive_meta(archive_key: str) -> None:
        with history_lock:
            changed = False
            if archive_aliases.pop(archive_key, None) is not None:
                changed = True
            if archive_pages.pop(archive_key, None) is not None:
                changed = True
            if changed:
                persist_history()

    def finish_archive(
        label: str,
        raw_folder: Path,
        all_parts: list[Path],
        page_url: str | None,
        alias: str | None,
    ) -> None:
        token = TASK_LABEL.set(label)
        try:
            check_cancelled()
            destination, fail_destination = finalize_extracted_folder(
                raw_folder,
                extract_root,
                fail_root,
                int(settings["image_quality"]),
                max(1, int(settings["image_workers"])),
                alias,
            )
            # Record completion and the pending organization before deleting the
            # archives: if the process dies in between, the remaining archive
            # lets the next run verify the finished output instead of losing the
            # only copy of the data.
            with history_lock:
                if page_url:
                    downloads[page_url] = {
                        "status": "completed",
                        "extract_path": str(destination),
                        "fail_path": str(fail_destination) if fail_destination else None,
                        "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    }
                    failures.pop(page_url, None)
                try:
                    relative = str(destination.relative_to(extract_root))
                except ValueError:
                    relative = None
                if relative and relative not in organize_pending:
                    organize_pending.append(relative)
                persist_history(force=True)
            delete_archives(all_parts)
            if all_parts:
                forget_archive_meta(archive_set_key(all_parts[0]))
            if fail_destination:
                print(f"    部分图片失败，已移至: {fail_destination}；已删除压缩包")
            else:
                print("    解压和压缩完成，已删除压缩包")
        except Cancelled:
            print("    任务已取消，保留压缩包和临时目录", file=sys.stderr)
        except Exception as error:
            print(f"    解压或压缩失败，保留压缩包以便下次重试: {error}", file=sys.stderr)
            print(traceback.format_exc(), file=sys.stderr)
        finally:
            release_archive_set()
            TASK_LABEL.reset(token)

    def queue_archive(
        label: str,
        archive: Path,
        all_parts: list[Path],
        page_url: str | None,
        recovering: bool = False,
        alias: str | None = None,
    ) -> bool:
        # Extraction and compression each have their own single-worker FIFO
        # queue. The next archive may extract while the prior folder compresses.
        archive_key = archive_set_key(archive)
        with scheduled_archive_sets_lock:
            if archive_key in scheduled_archive_sets:
                print(f"    压缩包已在恢复/处理队列中，跳过重复任务: {archive.name}")
                return False
            scheduled_archive_sets.add(archive_key)
        remember_archive_meta(archive_key, alias, page_url)

        def extract_then_compress() -> None:
            token = TASK_LABEL.set(label)
            try:
                check_cancelled()
                passwords = settings.get("archive_passwords", settings.get("archive_password", ""))
                raw_folder = extract_archive(archive, extract_temp_root, passwords)
                if recovering:
                    expected_output = alias_root(extract_root, alias) / raw_folder.name
                    stale_output = (
                        expected_output
                        if expected_output.exists()
                        else find_output_folder(extract_root, raw_folder.name)
                    )
                    if stale_output is not None:
                        if not stale_output.is_dir() or not remove_directory_with_retries(stale_output):
                            raise RuntimeError(f"无法清理恢复任务的旧成品目录: {stale_output}")
                        print(f"    已清理恢复任务的旧成品目录: {stale_output}")
                check_cancelled()
                print(f"    已从 {archive.name} 解压: {raw_folder}，已进入压缩队列")
                with post_futures_lock:
                    compression_futures.append(
                        compression_executor.submit(
                            finish_archive, label, raw_folder, all_parts, page_url, alias
                        )
                    )
            except Cancelled:
                print("    任务已取消，保留压缩包和临时目录", file=sys.stderr)
                release_archive_set()
                raise
            except Exception as error:
                print(f"    解压失败，保留压缩包以便下次重试: {error}", file=sys.stderr)
                print(traceback.format_exc(), file=sys.stderr)
                release_archive_set()
            finally:
                TASK_LABEL.reset(token)

        with post_futures_lock:
            post_futures.append(extraction_executor.submit(extract_then_compress))
        return True

    def mark_completed(page_url: str) -> None:
        with history_lock:
            downloads[page_url] = {
                "status": "completed",
                "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            failures.pop(page_url, None)
            persist_history()

    def record_failure(page_url: str, error: Exception) -> int:
        with history_lock:
            record = failures.get(page_url)
            count = (int(record.get("count", 0)) if isinstance(record, dict) else 0) + 1
            failures[page_url] = {
                "count": count,
                "last_error": str(error),
                "last_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            if count >= max_link_failures:
                downloads[page_url] = {
                    "status": "failed",
                    "failure_reason": str(error),
                    "failed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            # Debounced: a crash can at worst lose the last few failure counters,
            # which only means those links are retried again.
            persist_history()
            return count

    try:
        # Resume complete archives left by an interrupted run. They count towards
        # the disk limit immediately and are processed before newly queued work.
        existing_groups: dict[str, list[Path]] = {}
        for path in download_dir.iterdir():
            check_cancelled()
            if path.is_file() and path.suffix.lower() in ARCHIVE_SUFFIXES:
                if not archive_signature_ok(path):
                    # An HTML page saved as .rar by an older run; it will be replaced
                    # when its link is downloaded again, never queued for extraction.
                    print(f"    跳过无效压缩包（网页或损坏文件）: {path.name}", file=sys.stderr)
                    continue
                existing_groups.setdefault(archive_set_key(path), []).append(path)
        resumable_groups = [paths for paths in existing_groups.values() if archives_for_extraction(paths)]
        if resumable_groups:
            with archive_condition:
                active_archive_sets = len(resumable_groups)
            for paths in resumable_groups:
                check_cancelled()
                candidates = archives_for_extraction(paths)
                if candidates:
                    recovery_key = archive_set_key(candidates[0])
                    queue_archive(
                        f"[恢复/{total}]",
                        candidates[0],
                        paths,
                        archive_pages.get(recovery_key),
                        recovering=True,
                        alias=archive_aliases.get(recovery_key),
                    )
            print(f"恢复 {len(resumable_groups)} 个保留的压缩包任务")
    except BaseException:
        abort_cleanup()
        raise

    def process_link(index: int, page_url: str) -> None:
        label = f"[{index}/{total}]"
        token = TASK_LABEL.set(label)
        reserved_count = 0
        alias = url_aliases.get(canonical_mediafire_url(page_url))

        def attempt_once() -> None:
            nonlocal reserved_count
            reserved_count = 0
            if is_mediafire_folder(page_url):
                check_cancelled()
                # The folder browser is only used to enumerate member links.
                # One browser per task is intentional: a fresh profile keeps
                # Cloudflare from correlating requests.
                folder_driver = create_browser(visible)
                try:
                    urls = mediafire_folder_file_urls(folder_driver, page_url, page_timeout, visible)
                finally:
                    folder_driver.quit()
                print(f"    文件夹内发现 {len(urls)} 个文件")
                if not urls:
                    raise RuntimeError("文件夹内没有可下载的文件")
                members: list[tuple[str, str, str]] = []
                failed_members: list[str] = []
                for url in urls:
                    check_cancelled()
                    member_driver = create_browser(visible)
                    try:
                        direct_url = resolve_mediafire_download_url(
                            url, page_timeout, visible, member_driver, proxy_url
                        )
                    except Cancelled:
                        raise
                    except Exception as error:  # noqa: BLE001 - one member must not abort the rest
                        member_name = folder_member_filename(url)
                        failed_members.append(member_name)
                        print(f"    分卷直链获取失败，本次跳过: {member_name}: {error}", file=sys.stderr)
                        continue
                    finally:
                        # One MediaFire member gets one browser process.
                        member_driver.quit()
                    members.append((url, direct_url, folder_member_filename(url)))
                if not members:
                    raise RuntimeError("文件夹内没有可下载的文件")
                archive_names = archives_for_extraction([Path(member[2]) for member in members])
                groups = {archive_set_key(path) for path in archive_names}
                reserve_archive_sets(len(groups))
                reserved_count = len(groups)

                def download_member(member: tuple[str, str, str]) -> tuple[str, Path | None, Exception | None]:
                    member_token = TASK_LABEL.set(label)
                    try:
                        check_cancelled()
                        with disk_lock:
                            wait_for_disk_space(download_dir, min_free_gib)
                        path = download_file(
                            member[1],
                            member[0],
                            download_dir,
                            download_timeout,
                            segment_count,
                            download_dir / member[2],
                        )
                        return member[2], path, None
                    except Cancelled:
                        raise
                    except Exception as error:  # noqa: BLE001 - keep downloading the other members
                        return member[2], None, error
                    finally:
                        TASK_LABEL.reset(member_token)

                with ThreadPoolExecutor(max_workers=max(1, int(settings["folder_download_workers"]))) as executor:
                    results = list(executor.map(download_member, members))
                paths = [path for _, path, error in results if path is not None]
                for member_name, _path, error in results:
                    if error is not None:
                        failed_members.append(member_name)
                        print(f"    分卷下载失败，本次跳过: {member_name}: {error}", file=sys.stderr)
                if failed_members:
                    # Keep every finished archive so the next attempt only retries
                    # the missing members instead of downloading everything again.
                    raise RuntimeError(f"有 {len(failed_members)} 个文件未下完，本次不标记完成，下次继续")
                by_group: dict[str, list[Path]] = {}
                for path in paths:
                    if path.suffix.lower() in ARCHIVE_SUFFIXES:
                        by_group.setdefault(archive_set_key(path), []).append(path)
                if not by_group:
                    mark_completed(page_url)
                    return
                queued_count = 0
                for group_paths in by_group.values():
                    check_cancelled()
                    candidates = archives_for_extraction(group_paths)
                    if not candidates:
                        # e.g. only xxx.part3.rar was found: not a usable set.
                        print(
                            f"    分卷不完整（缺少 part1），保留文件待下次处理: {group_paths[0].name}",
                            file=sys.stderr,
                        )
                        continue
                    if queue_archive(label, candidates[0], group_paths, page_url, alias=alias):
                        queued_count += 1
                for _ in range(reserved_count - queued_count):
                    release_archive_set()
                reserved_count = 0
                print("    已下载，已进入解压队列" if queued_count else "    已复用恢复中的压缩包，不重复排队")
            else:
                check_cancelled()
                browser = create_browser(visible)
                try:
                    direct_url = resolve_mediafire_download_url(
                        page_url, page_timeout, visible, browser, proxy_url
                    )
                finally:
                    browser.quit()
                # Browser is no longer needed while the archive is downloaded.
                reserve_archive_sets(1)
                reserved_count = 1
                with disk_lock:
                    wait_for_disk_space(download_dir, min_free_gib)
                archive = download_file(
                    direct_url,
                    page_url,
                    download_dir,
                    download_timeout,
                    segment_count,
                )
                if archive.suffix.lower() not in ARCHIVE_SUFFIXES:
                    release_archive_set()
                    reserved_count = 0
                    print("    非压缩包，保留下载文件")
                    mark_completed(page_url)
                    return
                queued = queue_archive(label, archive, [archive], page_url, alias=alias)
                if queued:
                    reserved_count = 0
                else:
                    release_archive_set()
                    reserved_count = 0
                print("    已下载，已进入解压队列" if queued else "    已复用恢复中的压缩包，不重复排队")

        try:
            with history_lock:
                record = downloads.get(page_url)
                failure_record = failures.get(page_url)
            status = record.get("status") if isinstance(record, dict) else None
            if status in {"completed", "invalid", "failed"}:
                bump("skipped")
                return
            prior_failures = (
                int(failure_record.get("count", 0))
                if isinstance(failure_record, dict) else 0
            )
            # A link that already failed in earlier runs gets fewer attempts so
            # a permanently broken link cannot cost the full retry budget every
            # single run.
            link_attempts = max(1, max_attempts - prior_failures)
            if prior_failures:
                print(f"    该链接此前已失败 {prior_failures} 次，本次最多尝试 {link_attempts} 次")
            print(page_url)
            for attempt in range(1, link_attempts + 1):
                check_cancelled()
                try:
                    attempt_once()
                    with history_lock:
                        if failures.pop(page_url, None) is not None:
                            persist_history()
                    bump("download_ok")
                    return
                except PermanentMediaFireError as error:
                    append_invalid_mediafire_log(invalid_log, page_url, str(error))
                    with history_lock:
                        downloads[page_url] = {
                            "status": "invalid",
                            "invalid_reason": str(error),
                            "invalid_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        }
                        failures.pop(page_url, None)
                        persist_history(force=True)
                    bump("invalid")
                    print(f"    文件已失效，已记录: {invalid_log}", file=sys.stderr)
                    return
                except Cancelled:
                    raise
                except Exception as error:
                    if attempt < link_attempts:
                        delay = min(5 * attempt, 60)
                        print(
                            f"    第 {attempt}/{link_attempts} 次失败，{delay} 秒后重试: {error}",
                            file=sys.stderr,
                        )
                        sleep_cancellable(delay)
                        continue
                    print(traceback.format_exc(), file=sys.stderr)
                    count = record_failure(page_url, error)
                    bump("failed")
                    if count >= max_link_failures:
                        print(
                            f"    下载失败（累计 {count} 次），已暂停该链接，"
                            f"可在下载页“重置失败/失效”后重试: {error}",
                            file=sys.stderr,
                        )
                    else:
                        print(
                            f"    下载失败（累计 {count} 次），下次运行会继续重试: {error}",
                            file=sys.stderr,
                        )
                    return
                finally:
                    for _ in range(reserved_count):
                        release_archive_set()
                    reserved_count = 0
        finally:
            advance_progress()
            TASK_LABEL.reset(token)

    workers = max(1, int(settings["link_workers"]))
    print(
        f"链接并发数: {workers}，压缩包上限: {archive_limit}，图片线程数: {settings['image_workers']}，"
        f"单链接最多尝试 {max_attempts} 次"
    )
    if total:
        report_progress(0, total, f"开始下载 0/{total}")

    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(process_link, index, url) for index, url in enumerate(selected, 1)]
            try:
                for future in as_completed(futures):
                    future.result()
            except Cancelled:
                for future in futures:
                    future.cancel()
                raise
        with post_futures_lock:
            queued = list(post_futures)
        for future in queued:
            future.result()
        with post_futures_lock:
            compressed = list(compression_futures)
        for future in compressed:
            future.result()
        check_cancelled()

        # Organize the galleries finalized by this run (or one full pass after
        # upgrading from an older version). Folders still present in the temp
        # directory belong to failed tasks and are skipped so the next run can
        # verify/retry them.
        unfinished = {path.name for path in extract_temp_root.iterdir() if path.is_dir()}
        if unfinished:
            print(f"    有 {len(unfinished)} 个任务未完成，跳过这些目录的整理")
        with history_lock:
            pending_roots = list(organize_pending)
            initial_full = not bool(history.get("organize_initialized"))
            if history_dirty:
                save_history(history_file, history)
                history_dirty = False
        if initial_full:
            print("    首次运行新版整理逻辑：执行一次全量整理")
        roots = None if initial_full else [extract_root / path for path in pending_roots]
        if initial_full or roots:
            check_cancelled()
            report_progress(total, total, "整理成品目录…")
            organize_outputs(
                extract_root, exclude_names=unfinished, only_roots=roots, video_root=video_root
            )
            with history_lock:
                # Keep entries that were deliberately skipped because a failed
                # task still owns a same-named temp folder; they are retried next
                # run instead of being dropped from the queue.
                remaining = [
                    entry for entry in pending_roots
                    if (extract_root / entry).name in unfinished
                ]
                history["organize_pending"] = remaining
                history["organize_initialized"] = True
                persist_history(force=True)

        summary = (
            f"下载汇总: 共 {total} 个链接，本次成功 {stats['download_ok']}，"
            f"跳过 {stats['skipped']}，失效 {stats['invalid']}，失败 {stats['failed']}"
        )
        print(summary)
        report_progress(total, total, summary)
        return stats
    finally:
        # Always release background workers, even on cancel/error; otherwise the
        # process would keep running invisibly after the window closes.
        abort_cleanup()

def reset_link_states(settings: dict, statuses: tuple[str, ...] = ("failed", "invalid")) -> int:
    """Clear failed/invalid link states so the next run retries them."""
    history_file = as_path(settings["history_file"])
    history = load_history(history_file)
    downloads = history["downloads"]
    failures = history.get("failures")
    if not isinstance(failures, dict):
        failures = {}
        history["failures"] = failures
    removed = 0
    changed = False
    for url, record in list(downloads.items()):
        if isinstance(record, dict) and record.get("status") in statuses:
            downloads.pop(url, None)
            failures.pop(url, None)
            removed += 1
            changed = True
    # Also clear failure counters for links that were never marked failed.
    for url in list(failures):
        if url not in downloads:
            failures.pop(url, None)
            changed = True
            removed += 1
    if changed:
        save_history(history_file, history)
    return removed


def execute(
    settings: dict,
    *,
    output_dir: str | Path | None = None,
    visible: bool = False,
    limit: int | None = None,
    check_only: bool = False,
    links: Iterable[str] | None = None,
) -> None:
    """Resolve MediaFire links from the output JSON and download them.

    Entry point used by the GUI (app.py). When links is given, only those links
    are processed; otherwise every link that is still outstanding is used.
    """
    check_cancelled()
    if limit is not None and int(limit) < 1:
        raise ValueError("『仅处理前 N 个』必须大于等于 1")
    resolved_output_dir = as_path(output_dir or settings["output_dir"])
    if not resolved_output_dir.is_dir():
        raise FileNotFoundError(f"JSON 输入目录不存在: {resolved_output_dir}")
    url_aliases = build_url_alias_map(resolved_output_dir, settings)

    if links is not None:
        selected = list(dict.fromkeys(links))
        print(f"已手动选择 {len(selected)} 个链接")
        if check_only:
            for link in selected:
                print(link)
            return
        if selected:
            run(selected, settings, visible, None, url_aliases)
        return

    cutoff_date = settings.get("cutoff_date")
    pending = pending_mediafire_entries(settings, resolved_output_dir)
    if cutoff_date is not None:
        print(f"截止日期: {cutoff_date}，跳过 {pending['skipped_directories']} 个较早输出目录")
    print(
        f"图集链接统计: 去重后 {pending['unique']} 个，"
        f"待下载 {len(pending['entries'])} 个，已完成 {pending['completed']} 个，"
        f"已失效 {pending['invalid']} 个，已暂停 {pending['failed']} 个"
    )
    if check_only:
        for entry in pending["entries"]:
            print(entry["url"])
        return
    if not pending["entries"]:
        summary = "没有需要下载的链接"
        print(summary)
        report_progress(0, 0, summary)
        return
    run([entry["url"] for entry in pending["entries"]], settings, visible, limit, url_aliases)
