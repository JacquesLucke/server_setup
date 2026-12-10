# Helps to add trailers in multiple languages to every movie in a folder, one by one.
# Use as:
#   uv run scripts/trailer-tools.py add <folder>
#   uv run scripts/trailer-tools.py add --languages=de <folder>
#   uv run scripts/trailer-tools.py add smb://polaris/storage/media/Movies
# URLs like smb:// are accessed through the local gvfs mount, which is created if necessary.
# Every subfolder of the folder is one movie, e.g. "Title (Year)". Its trailers are stored as
# "trailers/trailer-en.<ext>" and "trailers/trailer-de.<ext>" like Jellyfin expects. First, the
# trailers that exist or were skipped already are listed. Then the movies with missing trailers are
# gone through in random order. For every missing trailer, a link is asked for and downloaded with
# yt-dlp. Intros, endcards etc. are cut out using SponsorBlock, if someone marked them for the
# video. The links are kept in "trailers/links.txt", which also records the trailers that were
# skipped, so that they are not asked for again:
#   en: https://www.youtube.com/watch?v=...
#   de: skipped
# The search links use the title in the language of the trailer, which is looked up on Wikidata.
# The movie is identified by the IMDb id in the movie.nfo that Jellyfin stores next to it.

import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from types import FrameType
from typing import Annotated

import typer
from pydantic import BaseModel, ConfigDict, Field

# Words added to the search link of a language. Also the order of the languages in the links file.
SEARCH_WORDS = {
    "en": "trailer",
    "de": "trailer deutsch",
}
DEFAULT_LANGUAGES = "en,de"
TRAILERS_FOLDER = "trailers"
LINKS_FILE = "links.txt"
SKIPPED = "skipped"
EXISTS = "exists"
MISSING = "missing"
# Segments that SponsorBlock users marked and that don't belong into a trailer. "outro" contains
# the endcards of the channel.
SPONSORBLOCK_CATEGORIES = ["sponsor", "intro", "outro", "selfpromo", "interaction"]
YEAR_PATTERN = re.compile(r"\((\d{4})\)$")
WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
# Wikidata asks to identify scripts with a user agent, requests without one may be blocked.
USER_AGENT = "trailer-tools/1.0 (personal media server script)"


class Model(BaseModel):
    # The API returns more keys, only the ones used here are declared.
    model_config = ConfigDict(extra="ignore", frozen=True)


class Label(Model):
    value: str
    language: str = Field(alias="xml:lang")


class Binding(Model):
    label: Label


class Bindings(Model):
    bindings: list[Binding]


class SparqlResult(Model):
    results: Bindings


app = typer.Typer(no_args_is_help=True)


@app.callback()
def main() -> None:
    # Without a callback, typer would run the only command directly instead of requiring "add".
    pass


@app.command()
def add(
    location: str,
    languages: Annotated[
        str, typer.Option(help="Comma separated languages of the trailers to ask for.")
    ] = DEFAULT_LANGUAGES,
) -> None:
    """Ask for a link to every missing trailer and download it."""
    selected = [language.strip() for language in languages.split(",") if language.strip()]
    if not selected:
        raise SystemExit("No languages given.")
    folder = local_path(location)
    print(f"Scanning movies in {folder}...", file=sys.stderr, flush=True)
    movies = sorted(path for path in folder.iterdir() if path.is_dir() and path.name[0] != ".")
    states: dict[Path, dict[str, str]] = {}
    throttle = Throttle()
    width = len(str(len(movies)))
    for index, movie in enumerate(movies, 1):
        states[movie] = trailer_states(movie, selected)
        if throttle.ready():
            print_progress(f"  [{index:>{width}}/{len(movies)}] {movie.name}")
    print_progress(f"  scanned {len(movies)} movies")
    print(file=sys.stderr)
    for movie, movie_states in states.items():
        done = [f"{lang} {state}" for lang, state in movie_states.items() if state != MISSING]
        if done:
            print(f"{movie.name}: {', '.join(done)}")
    print()
    print("Trailers:")
    # Number of movies that have a trailer in each language, updated after every download.
    have: dict[str, int] = {}
    for language in selected:
        counts = Counter(movie_states[language] for movie_states in states.values())
        have[language] = counts[EXISTS]
        print(
            f"  {language}: [{counts[EXISTS]}/{len(movies)}], "
            f"{counts[SKIPPED]} skipped, {counts[MISSING]} missing"
        )

    incomplete = [movie for movie in movies if MISSING in states[movie].values()]
    random.shuffle(incomplete)
    print("Press Enter without a link to skip a trailer permanently, Ctrl+C to stop.")
    for movie in incomplete:
        missing = [lang for lang, state in states[movie].items() if state == MISSING]
        add_trailers(movie, missing, have, len(movies))


def trailer_states(movie: Path, languages: list[str]) -> dict[str, str]:
    trailers = movie / TRAILERS_FOLDER
    links = read_links(trailers / LINKS_FILE)
    states: dict[str, str] = {}
    for language in languages:
        if find_trailer(trailers, language) is not None:
            states[language] = EXISTS
        elif links.get(language) == SKIPPED:
            states[language] = SKIPPED
        else:
            states[language] = MISSING
    return states


def add_trailers(movie: Path, missing: list[str], have: dict[str, int], total: int) -> None:
    trailers = movie / TRAILERS_FOLDER
    links = read_links(trailers / LINKS_FILE)
    titles: dict[str, str] = {}
    if (imdb_id := read_imdb_id(movie)) is not None:
        try:
            titles = fetch_titles(imdb_id, missing)
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            print(f"  Could not get the titles from Wikidata: {error}")
    year = YEAR_PATTERN.search(movie.name)
    print()
    print(f"{movie.name}:")
    for language in missing:
        # The folder name already contains the title in the language of the metadata.
        title = movie.name
        if language in titles:
            title = f"{titles[language]} ({year.group(1)})" if year else titles[language]
        words = SEARCH_WORDS.get(language, f"trailer {language}")
        search = urllib.parse.quote_plus(f"{title} {words}")
        print(
            f"  {language} [{have[language]}/{total}] search: "
            f"https://www.youtube.com/results?search_query={search}"
        )
        while True:
            link = input(f"  {language} link: ").strip()
            if not link:
                links[language] = SKIPPED
                break
            if download_trailer(link, trailers, language):
                links[language] = link
                have[language] += 1
                break
            print("  Download failed, try another link or press Enter to skip.")
        # Written after every trailer, so that nothing is lost when stopping in between.
        write_links(trailers / LINKS_FILE, links)


def read_imdb_id(movie: Path) -> str | None:
    """Reads the IMDb id from the metadata that Jellyfin stores next to the movie."""
    nfo = movie / "movie.nfo"
    if not nfo.exists():
        return None
    match = re.search(r"<imdbid>(tt\d+)</imdbid>", nfo.read_text(errors="replace"))
    return match.group(1) if match else None


def fetch_titles(imdb_id: str, languages: list[str]) -> dict[str, str]:
    """Looks up the titles of the movie in the languages, if Wikidata knows them."""
    # Titles that are the same in all languages are only stored once with the "mul" language.
    filter_languages = ", ".join(f'"{language}"' for language in [*languages, "mul"])
    query = f"""
        SELECT ?label WHERE {{
            ?movie wdt:P345 "{imdb_id}"; rdfs:label ?label.
            FILTER(LANG(?label) IN ({filter_languages}))
        }}
    """
    request = urllib.request.Request(
        f"{WIKIDATA_SPARQL}?{urllib.parse.urlencode({'query': query, 'format': 'json'})}",
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        data: bytes = response.read()
    result = SparqlResult.model_validate_json(data)
    labels = {binding.label.language: binding.label.value for binding in result.results.bindings}
    return {
        language: labels.get(language) or labels["mul"]
        for language in languages
        if language in labels or "mul" in labels
    }


def download_trailer(link: str, trailers: Path, language: str) -> bool:
    # Downloaded locally first, so that no partial files end up on the share.
    with tempfile.TemporaryDirectory() as temp:
        result = subprocess.run(
            [
                "yt-dlp",
                "--no-playlist",
                "--sponsorblock-remove",
                ",".join(SPONSORBLOCK_CATEGORIES),
                "--output",
                f"{temp}/trailer-{language}.%(ext)s",
                link,
            ],
            check=False,
        )
        files = list(Path(temp).iterdir())
        if result.returncode != 0 or len(files) != 1:
            return False
        trailers.mkdir(exist_ok=True)
        destination = trailers / files[0].name
        # Only the content is copied, because the SMB share doesn't support changing the
        # permissions. It's renamed afterwards, so that an interrupted copy is not mistaken for an
        # existing trailer.
        partial = destination.with_name(f"{destination.name}.part")
        shutil.copyfile(files[0], partial)
        partial.rename(destination)
        print(f"  saved {destination}")
        return True


def find_trailer(trailers: Path, language: str) -> Path | None:
    if not trailers.is_dir():
        return None
    return next(
        (path for path in trailers.iterdir() if path.stem == f"trailer-{language}"),
        None,
    )


def read_links(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    links: dict[str, str] = {}
    for line in path.read_text().splitlines():
        language, separator, value = line.partition(":")
        if separator:
            links[language.strip()] = value.strip()
    return links


def write_links(path: Path, links: dict[str, str]) -> None:
    # Known languages first in a fixed order, others are kept behind them.
    order = [*SEARCH_WORDS, *(language for language in links if language not in SEARCH_WORDS)]
    lines = [f"{language}: {links[language]}" for language in order if language in links]
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines))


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
    # The previous line is overwritten.
    print(f"\r{line}\033[K", end="", file=sys.stderr, flush=True)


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


def raise_keyboard_interrupt(signum: int, frame: FrameType | None) -> None:
    raise KeyboardInterrupt


if __name__ == "__main__":
    # Clean up after `kill` the same way as after Ctrl+C.
    signal.signal(signal.SIGTERM, raise_keyboard_interrupt)

    app()
