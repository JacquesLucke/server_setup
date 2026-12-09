# Lists the movie files in a movies or shows folder with their size, length, bitrate, resolution,
# audio languages and subtitle languages.
# Use as:
#   uv run scripts/video-scan.py list <folder>
#   uv run scripts/video-scan.py list --sort=size <folder>
#   uv run scripts/video-scan.py list --sort=length --reverse <folder>
#   uv run scripts/video-scan.py list --only-main smb://polaris/storage/media/Movies
#   uv run scripts/video-scan.py list --include-extras smb://polaris/storage/media/Shows
# URLs like smb:// are accessed through the local gvfs mount, which is created if necessary.
# Every subfolder of the folder is one movie or show. Its main file has the same name as the
# folder, optionally followed by " - <edition>" like Jellyfin expects for multiple versions.

import signal
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import FrameType
from typing import Annotated

import typer
from pydantic import BaseModel, ConfigDict

MOVIE_EXTENSIONS = {
    ".avi",
    ".flv",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
}

# Folder names that Jellyfin uses for extras, compared ignoring case.
EXTRAS_FOLDERS = {
    "behind the scenes",
    "clips",
    "deleted scenes",
    "extras",
    "featurettes",
    "interviews",
    "other",
    "samples",
    "scenes",
    "shorts",
    "trailers",
}
# File name suffixes that Jellyfin uses for extras next to the main file, compared ignoring case.
EXTRAS_SUFFIXES = {
    "-behindthescenes",
    "-clip",
    "-deleted",
    "-featurette",
    "-interview",
    "-other",
    "-sample",
    "-scene",
    "-short",
    "-trailer",
}

# ffprobe mostly waits for the network when the files are on an SMB share, so running several at
# once is much faster.
PROBE_WORKERS = 8
# Used for streams without a language tag.
UNKNOWN_LANGUAGE = "und"
# Appended to the language of the default stream.
DEFAULT_MARKER = "*"
# More languages are only counted, so that the table doesn't get too wide.
MAX_LANGUAGES = 5


class Model(BaseModel):
    # ffprobe outputs many more keys, only the ones used here are declared.
    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)


class Disposition(Model):
    default: int = 0
    forced: int = 0
    # Set for cover art, which is embedded as a video stream.
    attached_pic: int = 0


class Tags(Model):
    language: str | None = None


class Stream(Model):
    codec_type: str
    # Missing for streams that ffprobe can't decode.
    codec_name: str = "unknown"
    # Only set for video streams.
    width: int | None = None
    height: int | None = None
    disposition: Disposition = Disposition()
    tags: Tags = Tags()


class Format(Model):
    # In seconds, e.g. "123.456000". Missing for some broken files.
    duration: str | None = None
    # In bits per second, e.g. "2166730".
    bit_rate: str | None = None


class ProbeResult(Model):
    streams: list[Stream]
    format: Format


@dataclass(frozen=True)
class Candidate:
    path: Path
    # Path relative to the scanned folder, used for display.
    name: Path
    is_main: bool
    is_extra: bool


@dataclass(frozen=True)
class VideoInfo:
    candidate: Candidate
    size: int
    # None if ffprobe failed.
    error: str | None = None
    # In seconds, None if unknown.
    duration: float | None = None
    # In bits per second, None if unknown.
    bitrate: float | None = None
    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    audio: str = ""
    subtitles: str = ""


class SortKey(StrEnum):
    NAME = "name"
    SIZE = "size"
    LENGTH = "length"
    BITRATE = "bitrate"
    RESOLUTION = "resolution"


app = typer.Typer(no_args_is_help=True)


@app.callback()
def main() -> None:
    # Without a callback, typer would run the only command directly instead of requiring "list".
    pass


@app.command("list")
def list_videos(
    location: str,
    sort: Annotated[SortKey, typer.Option(help="Sort by this column.")] = SortKey.NAME,
    reverse: Annotated[
        bool,
        typer.Option(help="Reverse the order. Names are ascending, everything else descending."),
    ] = False,
    include_extras: Annotated[
        bool, typer.Option(help="Also list extras like making-ofs and trailers.")
    ] = False,
    only_main: Annotated[
        bool,
        typer.Option(help="Only list the files named like their folder, i.e. skip show episodes."),
    ] = False,
) -> None:
    """List the movie files in every subfolder of the folder or URL with their metadata."""
    folder = local_path(location)
    candidates = find_candidates(folder)
    skipped_extras = 0
    skipped_not_main = 0
    selected: list[Candidate] = []
    for candidate in candidates:
        if candidate.is_extra and not include_extras:
            skipped_extras += 1
        elif only_main and not candidate.is_main and not candidate.is_extra:
            skipped_not_main += 1
        else:
            selected.append(candidate)

    infos = probe_all(selected)
    infos.sort(key=sort_function(sort), reverse=sort != SortKey.NAME)
    if reverse:
        infos.reverse()
    print_table(infos)

    failed = [info for info in infos if info.error is not None]
    print()
    print("Summary:")
    print(f"  Files: {len(infos)}" + (f" ({len(failed)} could not be read)" if failed else ""))
    print(f"  Total size: {format_size(sum(info.size for info in infos))}")
    print(f"  Total length: {format_duration(sum(info.duration or 0 for info in infos))}")
    if skipped_extras:
        print(f"  Skipped extras: {skipped_extras} (use --include-extras to list them)")
    if skipped_not_main:
        print(f"  Skipped files not named like their folder: {skipped_not_main}")
    for info in failed:
        print(f"  error in {info.candidate.name}: {info.error}")


def find_candidates(folder: Path) -> list[Candidate]:
    """Searches all subfolders and keeps a line updated with the progress."""
    print(f"Searching for movie files in {folder}...", file=sys.stderr, flush=True)
    subfolders = sorted(path for path in folder.iterdir() if path.is_dir())
    found: list[Candidate] = []
    searched_folders = 0
    throttle = Throttle()
    for subfolder in subfolders:
        for directory, directory_names, file_names in subfolder.walk():
            searched_folders += 1
            # Trickplay folders contain thousands of images and are slow to list over SMB.
            directory_names[:] = [
                name for name in directory_names if not name.lower().endswith(".trickplay")
            ]
            for file_name in file_names:
                path = directory / file_name
                if path.suffix.lower() in MOVIE_EXTENSIONS:
                    found.append(make_candidate(folder, subfolder, path))
            if throttle.ready():
                progress = f"searched {searched_folders} folders, found {len(found)} movie files"
                print_progress(f"  {progress} ({subfolder.name})")
    print_progress(f"  searched {searched_folders} folders, found {len(found)} movie files")
    print(file=sys.stderr)
    return found


def make_candidate(folder: Path, subfolder: Path, path: Path) -> Candidate:
    relative_dirs = path.parent.relative_to(subfolder).parts
    stem = path.stem.lower()
    is_extra = any(part.lower() in EXTRAS_FOLDERS for part in relative_dirs) or any(
        stem.endswith(suffix) for suffix in EXTRAS_SUFFIXES
    )
    # Some file names have trailing spaces before the extension.
    stem = stem.strip()
    folder_name = subfolder.name.lower()
    is_main = (
        not is_extra
        and not relative_dirs
        and (stem == folder_name or stem.startswith(f"{folder_name} - "))
    )
    return Candidate(path, path.relative_to(folder), is_main, is_extra)


def probe_all(candidates: list[Candidate]) -> list[VideoInfo]:
    print(f"Reading metadata of {len(candidates)} files...", file=sys.stderr, flush=True)
    infos: list[VideoInfo] = []
    failed = 0
    start = time.monotonic()
    throttle = Throttle()
    width = len(str(len(candidates)))
    with ThreadPoolExecutor(PROBE_WORKERS) as executor:
        futures = [executor.submit(read_info, candidate) for candidate in candidates]
        try:
            for future in as_completed(futures):
                info = future.result()
                infos.append(info)
                if info.error is not None:
                    failed += 1
                if throttle.ready() or len(infos) == len(candidates):
                    print_progress(
                        format_probe_progress(
                            len(infos), len(candidates), width, failed, start, info
                        )
                    )
        except BaseException:
            # Don't wait for all remaining files after Ctrl+C.
            for future in futures:
                future.cancel()
            raise
    if candidates:
        print(file=sys.stderr)
    return infos


def format_probe_progress(
    done: int, total: int, width: int, failed: int, start: float, last: VideoInfo
) -> str:
    elapsed = time.monotonic() - start
    parts = [f"  [{done:>{width}}/{total}] {done / total:.0%}"]
    if done < total:
        parts.append(f"{format_duration(elapsed * (total - done) / done)} left")
    else:
        parts.append(f"took {format_duration(elapsed)}")
    if failed:
        parts.append(f"{failed} failed")
    line = ", ".join(parts)
    if done < total:
        line += f" ({last.candidate.name.name})"
    return line


def read_info(candidate: Candidate) -> VideoInfo:
    try:
        size = candidate.path.stat().st_size
    except OSError as error:
        return VideoInfo(candidate, 0, error=str(error))
    try:
        result = probe(candidate.path)
    except subprocess.CalledProcessError as error:
        return VideoInfo(candidate, size, error=error.stderr.strip() or "ffprobe failed")

    duration = parse_float(result.format.duration)
    bitrate = parse_float(result.format.bit_rate)
    if bitrate is None and duration:
        bitrate = size * 8 / duration
    videos = [
        stream
        for stream in result.streams
        if stream.codec_type == "video" and not stream.disposition.attached_pic
    ]
    # The default video stream is played, otherwise the first one.
    video = next((s for s in videos if s.disposition.default), videos[0] if videos else None)
    return VideoInfo(
        candidate,
        size,
        duration=duration,
        bitrate=bitrate,
        width=video.width if video else None,
        height=video.height if video else None,
        video_codec=video.codec_name if video else None,
        audio=format_languages(result.streams, "audio"),
        subtitles=format_languages(result.streams, "subtitle"),
    )


def format_languages(streams: list[Stream], codec_type: str) -> str:
    """Lists the languages of the streams, the default one first and marked."""
    matching = [stream for stream in streams if stream.codec_type == codec_type]
    # Maps each language to whether it is the default. A language can appear in multiple streams,
    # e.g. with commentary, but is only listed once.
    languages: dict[str, bool] = {}
    for stream in sorted(matching, key=lambda stream: not stream.disposition.default):
        language = stream.tags.language or UNKNOWN_LANGUAGE
        if stream.disposition.forced:
            language += "(forced)"
        languages.setdefault(language, bool(stream.disposition.default))
    names = [
        f"{language}{DEFAULT_MARKER if default else ''}" for language, default in languages.items()
    ]
    if len(names) > MAX_LANGUAGES:
        names = [*names[:MAX_LANGUAGES], f"+{len(names) - MAX_LANGUAGES}"]
    return ", ".join(names) or "-"


def sort_function(sort: SortKey) -> Callable[[VideoInfo], tuple[float, str]]:
    def key(info: VideoInfo) -> tuple[float, str]:
        name = str(info.candidate.name).lower()
        match sort:
            case SortKey.NAME:
                return (0, name)
            case SortKey.SIZE:
                return (info.size, name)
            case SortKey.LENGTH:
                return (info.duration or 0, name)
            case SortKey.BITRATE:
                return (info.bitrate or 0, name)
            case SortKey.RESOLUTION:
                return ((info.width or 0) * (info.height or 0), name)

    return key


def print_table(infos: list[VideoInfo]) -> None:
    header = ["Size", "Length", "Bitrate", "Resolution", "Video", "Audio", "Subtitles", "Name"]
    # Numbers are aligned to the right.
    right_aligned = {"Size", "Length", "Bitrate", "Resolution"}
    rows = [header] + [table_row(info) for info in infos]
    widths = [max(len(row[column]) for row in rows) for column in range(len(header) - 1)]
    for row in rows:
        cells = [
            cell.rjust(width) if title in right_aligned else cell.ljust(width)
            for cell, width, title in zip(row, widths, header)
        ]
        # The name is last and not padded, so that long names don't widen the other columns.
        print("  ".join([*cells, row[-1]]))


def table_row(info: VideoInfo) -> list[str]:
    name = str(info.candidate.name)
    if info.error is not None:
        return [format_size(info.size), "-", "-", "-", "error", "-", "-", name]
    resolution = f"{info.width}x{info.height}" if info.width and info.height else "-"
    return [
        format_size(info.size),
        format_duration(info.duration) if info.duration is not None else "-",
        f"{info.bitrate / 1e6:.1f} Mb/s" if info.bitrate is not None else "-",
        resolution,
        info.video_codec or "-",
        info.audio,
        info.subtitles,
        name,
    ]


class Throttle:
    """Limits how often a progress line is updated, so that printing doesn't slow things down."""

    def __init__(self, interval: float = 0.2) -> None:
        self.interval = interval
        self.last = 0.0

    def ready(self) -> bool:
        now = time.monotonic()
        if now - self.last < self.interval:
            return False
        self.last = now
        return True


def print_progress(line: str) -> None:
    # Progress goes to stderr, so that the table can be piped. The previous line is overwritten.
    print(f"\r{line}\033[K", end="", file=sys.stderr, flush=True)


def format_duration(seconds: float) -> str:
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02}m" if hours else f"{minutes}m{seconds:02}s"


def format_size(size: int) -> str:
    if size < 1024**3:
        return f"{size / 1024**2:.1f} MiB"
    return f"{size / 1024**3:.2f} GiB"


def parse_float(value: str | None) -> float | None:
    # ffmpeg uses "N/A" for unknown values.
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def local_path(location: str) -> Path:
    if "://" not in location:
        return Path(location)
    path = gvfs_local_path(location)
    if path is None:
        # Asks for credentials in the terminal if the server needs them.
        subprocess.run(["gio", "mount", location], check=True)
        path = gvfs_local_path(location)
    if path is None:
        raise SystemExit(f"Could not find a local path for {location}")
    return path


def gvfs_local_path(url: str) -> Path | None:
    result = subprocess.run(["gio", "info", url], check=False, capture_output=True, text=True)
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("local path: "):
            return Path(line.removeprefix("local path: "))
    return None


def probe(path: Path) -> ProbeResult:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
        capture_output=True,
        text=True,
        check=True,
    )
    return ProbeResult.model_validate_json(result.stdout)


def raise_keyboard_interrupt(signum: int, frame: FrameType | None) -> None:
    raise KeyboardInterrupt


if __name__ == "__main__":
    # Clean up after `kill` the same way as after Ctrl+C.
    signal.signal(signal.SIGTERM, raise_keyboard_interrupt)

    app()
