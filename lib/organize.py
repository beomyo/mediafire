"""Organize finished galleries after a download run.

The steps intentionally follow the order of the maintenance scripts:

1. rename images to ``<folder>_<index:04d>_<width>x<height>.<ext>``
   (long folder names are shortened to ``<first3>-<last3>``)
2. rename videos to ``<folder>_<index:04d>.<ext>``
3. prefix each video with ``HH.MM.SS_`` using ffprobe
4. move every video to the configured video folder (default ``<extract_dir>_video``)
   keeping relative paths and remove folders left empty by the move

``only_roots`` lets a download run organize just the galleries it actually
finished instead of walking the whole library every time. A single full pass
is still available (used once after upgrading from older versions).
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .runtime import Cancelled, check_cancelled, run_command

try:
    from PIL import Image
except ImportError:  # pragma: no cover - Pillow is expected on the user's PC
    Image = None


IMAGE_EXTENSIONS = {".jpg", ".png", ".jpeg"}
VIDEO_EXTENSIONS = {
    ".mp4",
    ".avi",
    ".mkv",
    ".mov",
    ".wmv",
    ".flv",
    ".mpeg",
    ".ts",
    ".m4v",
}
FOLDER_NAME_THRESHOLD = 38
UNKNOWN_RESOLUTION = "未知分辨率"
DURATION_PREFIX_PATTERN = re.compile(r"^\d{2}\.\d{2}\.\d{2}_")
FFPROBE_TIMEOUT_SECONDS = 120


def natural_sort_key(text: str) -> list[object]:
    """Sort ``img2`` before ``img10`` while keeping Chinese text stable."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def short_folder_name(folder_name: str) -> str:
    if len(folder_name) > FOLDER_NAME_THRESHOLD:
        return f"{folder_name[:3]}-{folder_name[-3:]}"
    return folder_name


def organized_image_pattern(folder_name: str) -> re.Pattern:
    """Regex for names produced by ``rename_images_in_folder``."""
    short = short_folder_name(folder_name)
    return re.compile(
        rf"{re.escape(short)}_\d{{4}}_(?:\d+x\d+|{UNKNOWN_RESOLUTION})\.[^.]+$",
        re.IGNORECASE,
    )


# Kept as an alias for older internal callers.
_organized_image_pattern = organized_image_pattern


def _relative_parts(path: Path, root: Path) -> tuple[str, ...] | None:
    try:
        return path.relative_to(root).parts
    except ValueError:
        return None


def _normalize_roots(root: Path, only_roots) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()
    for raw in only_roots or ():
        base = Path(raw)
        if not base.is_absolute():
            base = root / base
        if not base.is_dir():
            continue
        key = str(base.resolve())
        if key not in seen:
            seen.add(key)
            roots.append(base)
    return roots


def walk_folders(root: Path, exclude_names: set[str] | None = None, only_roots=None):
    """Yield ``(folder, filenames)``, optionally restricted to given roots.

    ``exclude_names`` holds gallery names still present in the extract temp
    directory, i.e. tasks that did not finish cleanly. Renaming their files
    would make the next run's completion check harder, so they are left alone.
    """
    root = Path(root)
    excluded = set(exclude_names or ())
    if only_roots:
        bases = _normalize_roots(root, only_roots)
    else:
        bases = [root]
    for base in bases:
        for dirpath, dirnames, filenames in os.walk(base):
            current = Path(dirpath)
            parts = _relative_parts(current, root)
            if parts is None:
                dirnames[:] = []
                continue
            if any(part in excluded for part in parts):
                dirnames[:] = []
                continue
            yield current, filenames


def _existing_index(pattern: re.Pattern, folder_name: str, files: list[Path]) -> int:
    """Return the next free index after already-renamed files."""
    short = short_folder_name(folder_name)
    index_pattern = re.compile(rf"^{re.escape(short)}_(\d{{4}})_", re.IGNORECASE)
    highest = 0
    for item in files:
        if pattern.fullmatch(item.name):
            match = index_pattern.match(item.name)
            if match:
                highest = max(highest, int(match.group(1)))
    return highest + 1


def rename_images_in_folder(folder: Path) -> int:
    """Step 1 for one folder; returns the number of renamed files."""
    images = [
        item
        for item in folder.iterdir()
        if item.is_file() and item.suffix.lower() in IMAGE_EXTENSIONS
    ]
    if not images:
        return 0
    images.sort(key=lambda item: natural_sort_key(item.name))
    pattern = organized_image_pattern(folder.name)
    pending = [item for item in images if not pattern.fullmatch(item.name)]
    if not pending:
        # Already organized by an earlier run; opening every image with Pillow
        # just to reproduce the same name would be needlessly expensive.
        return 0

    short = short_folder_name(folder.name)
    next_index = _existing_index(pattern, folder.name, images)
    renamed = 0
    for image in pending:
        check_cancelled()
        try:
            if Image is None:
                raise RuntimeError("未安装 Pillow")
            with Image.open(image) as opened:
                width, height = opened.size
            resolution = f"{width}x{height}"
        except Exception as error:  # noqa: BLE001 - one bad image must not stop the pass
            print(f"无法获取文件 {image.name} 的分辨率信息：{error}", file=sys.stderr)
            resolution = UNKNOWN_RESOLUTION

        extension = image.suffix.lower()
        while True:
            new_name = f"{short}_{next_index:04d}_{resolution}{extension}"
            target = image.with_name(new_name)
            if not target.exists() or target == image:
                break
            next_index += 1
        if new_name == image.name:
            next_index += 1
            continue
        try:
            image.rename(target)
            renamed += 1
            next_index += 1
        except OSError as error:
            print(f"    无法重命名图片 {image.name}：{error}", file=sys.stderr)
            next_index += 1
    return renamed


def rename_images(root: Path, exclude_names: set[str] | None = None, only_roots=None) -> int:
    if Image is None:
        print("    未安装 Pillow，跳过图片重命名", file=sys.stderr)
        return 0
    renamed = 0
    for folder, _filenames in walk_folders(root, exclude_names, only_roots):
        check_cancelled()
        renamed += rename_images_in_folder(folder)
    return renamed


def rename_videos_in_folder(folder: Path) -> int:
    """Step 2 for one folder; returns the number of renamed files."""
    videos = [
        item
        for item in folder.iterdir()
        if item.is_file() and item.suffix.lower() in VIDEO_EXTENSIONS
    ]
    if not videos:
        return 0
    videos.sort(key=lambda item: natural_sort_key(item.name))
    name_pattern = re.compile(rf"^{re.escape(folder.name)}_(\d{{4}})\.[^.]+$", re.IGNORECASE)
    already = [item for item in videos if name_pattern.fullmatch(item.name)]
    pending = [item for item in videos if not name_pattern.fullmatch(item.name)]
    if not pending:
        return 0
    next_index = 1
    for item in already:
        match = name_pattern.match(item.name)
        if match:
            next_index = max(next_index, int(match.group(1)) + 1)
    renamed = 0
    for video in pending:
        check_cancelled()
        extension = video.suffix.lower()
        while True:
            new_name = f"{folder.name}_{next_index:04d}{extension}"
            target = folder / new_name
            if not target.exists() or target == video:
                break
            next_index += 1
        if new_name == video.name:
            next_index += 1
            continue
        try:
            video.rename(target)
            renamed += 1
            next_index += 1
        except OSError as error:
            print(f"    无法重命名视频 {video.name}：{error}", file=sys.stderr)
            next_index += 1
    return renamed


def rename_videos(root: Path, exclude_names: set[str] | None = None, only_roots=None) -> int:
    renamed = 0
    for folder, _filenames in walk_folders(root, exclude_names, only_roots):
        check_cancelled()
        renamed += rename_videos_in_folder(folder)
    return renamed


def video_duration(video: Path) -> float | None:
    try:
        result = run_command(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video),
            ],
            timeout=FFPROBE_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise RuntimeError((result.stderr or "").strip() or f"ffprobe 退出码 {result.returncode}")
        return float(result.stdout.strip())
    except Cancelled:
        raise
    except (OSError, ValueError, RuntimeError, TimeoutError) as error:
        print(f"    无法获取视频时长 {video.name}：{error}", file=sys.stderr)
        return None


def add_duration_prefix(video: Path) -> bool:
    """Step 3 for one file; returns whether the file was renamed."""
    check_cancelled()
    if DURATION_PREFIX_PATTERN.match(video.name):
        return False
    duration = video_duration(video)
    if duration is None:
        return False
    hours, remainder = divmod(duration, 3600)
    minutes, seconds = divmod(remainder, 60)
    prefix = f"{int(hours):02d}.{int(minutes):02d}.{int(seconds):02d}"
    target = video.with_name(f"{prefix}_{video.name}")
    if target.exists():
        print(f"    跳过时长重命名（目标已存在）: {video.name}", file=sys.stderr)
        return False
    try:
        video.rename(target)
        return True
    except OSError as error:
        print(f"    无法为重命名视频添加时长 {video.name}：{error}", file=sys.stderr)
        return False


def add_video_durations(
    root: Path, workers: int = 4, exclude_names: set[str] | None = None, only_roots=None
) -> int:
    if shutil.which("ffprobe") is None:
        print("    未找到 ffprobe，跳过视频时长重命名", file=sys.stderr)
        return 0
    videos = [
        folder / name
        for folder, filenames in walk_folders(root, exclude_names, only_roots)
        for name in filenames
        if Path(name).suffix.lower() in VIDEO_EXTENSIONS
    ]
    if not videos:
        return 0
    results: list[bool] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = [executor.submit(add_duration_prefix, video) for video in videos]
        try:
            for future in futures:
                results.append(future.result())
        except Cancelled:
            for future in futures:
                future.cancel()
            raise
    return sum(results)


def remove_empty_directories(
    root: Path, exclude_names: set[str] | None = None, only_roots=None
) -> int:
    root = Path(root)
    excluded = set(exclude_names or ())
    bases = _normalize_roots(root, only_roots) if only_roots else [root]
    removed = 0
    for base in bases:
        for dirpath, _dirnames, _filenames in os.walk(base, topdown=False):
            path = Path(dirpath)
            if path == root:
                continue
            parts = _relative_parts(path, root)
            if parts is None or any(part in excluded for part in parts):
                continue
            try:
                path.rmdir()
                removed += 1
            except OSError:
                pass
        # With a restricted set of roots the now-empty category folders are
        # outside the walked base, so prune their parents up to the root.
        parent = base.parent
        while parent != root and parent != parent.parent:
            try:
                parent.rmdir()
                removed += 1
            except OSError:
                break
            parent = parent.parent
    return removed


def move_videos(
    root: Path,
    video_root: str | Path | None = None,
    exclude_names: set[str] | None = None,
    only_roots=None,
) -> tuple[int, Path]:
    """Step 4: move all videos to ``video_root`` keeping relative paths.

    ``video_root`` defaults to ``<root>_video`` next to the image folder, which
    matches the layout used before the video folder became configurable.
    """
    root = Path(root)
    if video_root is None:
        destination_root = root.parent / f"{root.name}_video"
    else:
        destination_root = Path(video_root)
    moved = 0
    for folder, filenames in walk_folders(root, exclude_names, only_roots):
        check_cancelled()
        for name in filenames:
            source = folder / name
            if source.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            target = destination_root / source.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                print(f"    跳过移动视频（目标已存在）: {target}", file=sys.stderr)
                continue
            try:
                shutil.move(str(source), str(target))
                moved += 1
            except OSError as error:
                print(f"    无法移动视频 {source}：{error}", file=sys.stderr)
    if moved:
        remove_empty_directories(root, exclude_names, only_roots)
    return moved, destination_root


def organize_outputs(
    extract_root: str | Path,
    workers: int = 4,
    exclude_names: set[str] | None = None,
    only_roots=None,
    video_root: str | Path | None = None,
) -> None:
    """Run the four organization steps in order on ``extract_root``.

    ``only_roots`` restricts the work to the galleries finalized by this run.
    ``video_root`` is the configured folder the videos are moved to; when it is
    omitted the historical ``<extract_root>_video`` sibling is used.
    """
    root = Path(extract_root)
    if not root.is_dir():
        print(f"    整理目录不存在，跳过: {root}", file=sys.stderr)
        return
    if only_roots is not None and not _normalize_roots(root, only_roots):
        return

    check_cancelled()
    scope = "新增目录" if only_roots is not None else "全部目录"
    print("=" * 50)
    print(f"开始整理下载完成的图片和视频（范围：{scope}；顺序：图片重命名 → 视频重命名 → 视频加时长 → 移动视频）")
    print("=" * 50)
    images = rename_images(root, exclude_names, only_roots)
    check_cancelled()
    videos = rename_videos(root, exclude_names, only_roots)
    check_cancelled()
    durations = add_video_durations(root, workers, exclude_names, only_roots)
    check_cancelled()
    moved, video_dir = move_videos(root, video_root, exclude_names, only_roots)
    print(
        f"整理完成：重命名图片 {images} 个，重命名视频 {videos} 个，"
        f"添加时长 {durations} 个，移动视频 {moved} 个"
    )
    if moved:
        print(f"视频目录: {video_dir}")
    print(f"图片目录: {root}")
