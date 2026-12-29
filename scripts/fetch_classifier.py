"""Download the injection guard's classifier into models/ and check every file.

    .venv\\Scripts\\python.exe scripts\\fetch_classifier.py           # download what is missing, check all
    .venv\\Scripts\\python.exe scripts\\fetch_classifier.py --check   # only check the files already there

The files, their exact Hugging Face revision, sizes and SHA-256 hashes are pinned in
config/injection-classifier.json. Each missing file is downloaded from

    https://huggingface.co/<model_id>/resolve/<revision>/<path in the repository>

into a `.part` file next to its place, hashed while it arrives, and renamed into place only when its size
and hash match the pinned ones; a file that does not match is deleted and reported. A file that is
already there is kept when its size and hash match, and replaced when they do not. The model folder is
git-ignored. The script prints one line per file and exits 0 only when every pinned
file is present and verified. It needs the internet once; the app itself never downloads anything.
"""

from __future__ import annotations

import argparse
import hashlib
import ssl
import sys
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

import httpx

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from wta.inspector.classifier import (  # noqa: E402
    CONFIG_PATH,
    ClassifierConfig,
    ClassifierUnavailable,
    ModelFile,
    file_sha256,
    load_config,
    shown,
)

URL = "https://huggingface.co/{model_id}/resolve/{revision}/{remote}"
CHUNK = 1024 * 1024
TIMEOUT = httpx.Timeout(60.0, read=300.0)

Print = Callable[[str], None]


def file_url(config: ClassifierConfig, item: ModelFile) -> str:
    return URL.format(model_id=config.model_id, revision=config.revision, remote=item.remote)


def verified(path: Path, item: ModelFile) -> bool:
    """True when the file is there with the pinned size and SHA-256."""
    return path.is_file() and path.stat().st_size == item.size and file_sha256(path) == item.sha256


def download(client: httpx.Client, url: str, part: Path, item: ModelFile) -> Optional[str]:
    """Stream one file into `part`. Returns None when it matches, else why it does not (and deletes it)."""
    digest = hashlib.sha256()
    size = 0
    try:
        with client.stream("GET", url, follow_redirects=True) as response:
            if response.status_code != 200:
                return f"the server answered {response.status_code}"
            with open(part, "wb") as handle:
                for chunk in response.iter_bytes(CHUNK):
                    handle.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
    except httpx.HTTPError as error:
        part.unlink(missing_ok=True)
        return f"the download failed ({type(error).__name__})"
    if size != item.size:
        part.unlink(missing_ok=True)
        return f"it has {size} bytes, not the pinned {item.size}"
    if digest.hexdigest() != item.sha256:
        part.unlink(missing_ok=True)
        return "its SHA-256 does not match the pinned hash"
    return None


def fetch(config: ClassifierConfig, client: Optional[httpx.Client], *, check_only: bool = False,
          say: Print = print) -> int:
    """Check and, unless `check_only`, download every pinned file. Returns the number of problems."""
    problems = 0
    say(f"Classifier {config.model_id} at revision {config.revision} ({config.license}), "
        f"into {shown(config.folder)}")
    if not check_only:
        config.folder.mkdir(parents=True, exist_ok=True)
    for item in config.files:
        path = config.folder / item.local
        if verified(path, item):
            say(f"ok        {item.local}: present, {item.size} bytes, SHA-256 matches")
            continue
        if check_only or client is None:
            state = "missing" if not path.exists() else "present but its size or SHA-256 does not match"
            say(f"PROBLEM   {item.local}: {state}")
            problems += 1
            continue
        url = file_url(config, item)
        part = path.with_name(path.name + ".part")
        started = time.monotonic()
        say(f"download  {item.local}: {item.size} bytes from {url}")
        problem = download(client, url, part, item)
        if problem is not None:
            say(f"PROBLEM   {item.local}: not kept, because {problem}")
            problems += 1
            continue
        part.replace(path)
        say(f"ok        {item.local}: downloaded in {time.monotonic() - started:.1f} s, SHA-256 matches")
    say("Every pinned file is present and verified." if not problems
        else f"{problems} file(s) are missing or do not match; the guard will use the word rules alone.")
    return problems


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download and check the injection guard's classifier files.")
    parser.add_argument("--check", action="store_true", help="only check the files already there")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="the classifier settings file")
    return parser.parse_args(argv)


def default_client() -> httpx.Client:
    """An HTTP client that trusts the operating system's certificate store (ssl.create_default_context),
    not only the certifi bundle, so the download also works behind an antivirus or company proxy that
    inspects HTTPS with its own root certificate."""
    return httpx.Client(timeout=TIMEOUT, verify=ssl.create_default_context())


def main(argv: Optional[Sequence[str]] = None, client_factory: Callable[[], httpx.Client] = default_client,
         say: Print = print) -> int:
    args = parse_args(argv)
    try:
        config = load_config(args.config)
    except ClassifierUnavailable as error:
        say(f"PROBLEM   {error}")
        return 1
    if args.check:
        return 1 if fetch(config, None, check_only=True, say=say) else 0
    with client_factory() as client:
        return 1 if fetch(config, client, say=say) else 0


if __name__ == "__main__":
    sys.exit(main())
