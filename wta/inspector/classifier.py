"""Optional pinned local classifier. Disabled by default."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import numpy

APP_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = APP_ROOT / "config" / "injection-classifier.json"
FETCH_COMMAND = r".venv\Scripts\python.exe scripts\fetch_classifier.py"
# The files the classifier needs at run time; the licence, the notice and the model card are fetched and
# checked by scripts/fetch_classifier.py but are not needed to score text.
RUN_TIME_ROLES = ("model", "tokenizer", "labels")
HASH_CHUNK = 8 * 1024 * 1024
NOT_STARTED = "the classifier was not started for this inspection"
MODES = ("off", "advisory", "quarantine")
# The note an inspection keeps when the classifier is off (shown as "Checked by: word rules; ...").
# The text is copied in UI tests, so it changes together with them.
OFF_NOTE = "the optional local classifier is switched off"

SessionFactory = Callable[[Path], Any]
TokenizerFactory = Callable[[Path], Any]
Clock = Callable[[], float]


class ClassifierUnavailable(Exception):
    """The classifier cannot be used; the message says why in one sentence for the tester."""


class ClassifierSettingsError(Exception):
    """The guard's mode cannot be read or is not one of MODES. Unlike ClassifierUnavailable this is never
    met with a fallback: the inspection fails and the message says what to fix."""


def read_mode(path: Optional[Path] = None) -> str:
    """The `mode` in config/injection-classifier.json: "off", "advisory" or "quarantine".

    Only the settings file is read, never the model folder, so an inspection with the classifier off
    pays neither its time nor its memory. A file that cannot be read, a missing mode or any other value
    raises ClassifierSettingsError.
    """
    path = path or CONFIG_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ClassifierSettingsError(f"the injection guard's settings {path.name} cannot be read "
                                      f"({type(error).__name__})")
    mode = data.get("mode") if isinstance(data, dict) else None
    if mode not in MODES:
        found = "no mode" if mode is None else f"the mode {mode!r}"
        raise ClassifierSettingsError(f"the injection guard's settings {path.name} give {found}; it must be one of "
                                      f"{', '.join(MODES)}")
    return mode


@dataclass(frozen=True)
class ModelFile:
    remote: str  # the path inside the Hugging Face repository
    local: str  # the file name inside the model folder
    role: str  # model, tokenizer, labels, licence or model card
    size: int
    sha256: str


@dataclass(frozen=True)
class ClassifierConfig:
    model_id: str
    revision: str
    license: str
    folder: Path
    files: tuple[ModelFile, ...]
    injection_index: int
    injection_name: str
    start_token: str  # the token every window starts with
    end_token: str  # the token every window ends with
    pad_token: str  # the token that fills the short rows of a batch
    threshold: float
    max_tokens: int
    window_overlap: int
    batch_size: int
    time_budget_s: float
    load_timeout_s: float
    min_words: int  # a text with fewer words than this is not scored; the word rules alone check it

    @property
    def label(self) -> str:
        """The model as it is named in an inspection: id and the first 12 characters of the revision."""
        return f"{self.model_id}@{self.revision[:12]}"

    def file(self, role: str) -> ModelFile:
        for item in self.files:
            if item.role == role:
                return item
        raise ClassifierUnavailable(f"the classifier settings name no {role} file")

    def path(self, role: str) -> Path:
        return self.folder / self.file(role).local


def load_config(path: Path = CONFIG_PATH, root: Path = APP_ROOT) -> ClassifierConfig:
    """Read config/injection-classifier.json. Raises ClassifierUnavailable when it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        files = tuple(ModelFile(remote=str(item["remote"]), local=str(item["local"]), role=str(item["role"]),
                                size=int(item["size"]), sha256=str(item["sha256"]).lower())
                      for item in data["files"])
        config = ClassifierConfig(
            model_id=str(data["model_id"]),
            revision=str(data["revision"]),
            license=str(data["license"]),
            folder=(root / data["folder"]).resolve(),
            files=files,
            injection_index=int(data["injection_label"]["index"]),
            injection_name=str(data["injection_label"]["name"]),
            start_token=str(data["special_tokens"]["start"]),
            end_token=str(data["special_tokens"]["end"]),
            pad_token=str(data["special_tokens"]["pad"]),
            threshold=float(data["threshold"]),
            max_tokens=int(data["max_tokens"]),
            window_overlap=int(data["window_overlap_tokens"]),
            batch_size=int(data["batch_size"]),
            time_budget_s=float(data["time_budget_s"]),
            load_timeout_s=float(data["load_timeout_s"]),
            min_words=int(data["min_words"]),
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ClassifierUnavailable(f"the classifier settings {path.name} cannot be read ({type(error).__name__})")
    if not 0.0 < config.threshold < 1.0:
        raise ClassifierUnavailable(f"the classifier threshold {config.threshold} is not between 0 and 1")
    if (config.max_tokens < 8 or not 0 <= config.window_overlap < config.max_tokens - 2 or config.min_words < 0
            or config.batch_size < 1):
        raise ClassifierUnavailable("the classifier token limit, window overlap, word minimum or batch size is out "
                                    "of range")
    return config


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def shown(path: Path) -> str:
    """A path as the tester should see it: relative to the app folder when it is inside it."""
    try:
        return path.relative_to(APP_ROOT).as_posix()
    except ValueError:
        return str(path)


def check_file(config: ClassifierConfig, item: ModelFile) -> None:
    """Raise ClassifierUnavailable when the file is missing, has another size or fails its hash."""
    path = config.folder / item.local
    if not path.is_file():
        raise ClassifierUnavailable(f"the classifier file {shown(path)} is missing (run {FETCH_COMMAND})")
    size = path.stat().st_size
    if size != item.size:
        raise ClassifierUnavailable(f"the classifier file {shown(path)} has {size} bytes, not the pinned "
                                    f"{item.size} (run {FETCH_COMMAND})")
    if file_sha256(path) != item.sha256:
        raise ClassifierUnavailable(f"the classifier file {shown(path)} failed its SHA-256 check "
                                    f"(run {FETCH_COMMAND})")


def check_labels(config: ClassifierConfig) -> None:
    """The model's own label list must put INJECTION where the settings say."""
    try:
        labels = json.loads(config.path("labels").read_text(encoding="utf-8"))["id2label"]
        name = labels[str(config.injection_index)]
    except (OSError, ValueError, KeyError, TypeError):
        raise ClassifierUnavailable("the classifier's label list cannot be read")
    if name != config.injection_name:
        raise ClassifierUnavailable(f"the classifier's label {config.injection_index} is {name!r}, "
                                    f"not {config.injection_name!r}")


def softmax(logits: numpy.ndarray) -> numpy.ndarray:
    shifted = logits - logits.max(axis=1, keepdims=True)
    exps = numpy.exp(shifted)
    return exps / exps.sum(axis=1, keepdims=True)


class InjectionClassifier:
    """Scores texts with the local model. `score` returns P(INJECTION) per text, or None when the text is
    too short to score (`too_short`) or the time budget ran out before the text was reached."""

    def __init__(self, config: ClassifierConfig, session: Any, tokenizer: Any, clock: Clock = time.perf_counter) -> None:
        self.config = config
        self.session = session
        self.tokenizer = tokenizer
        self.clock = clock
        self.threshold = config.threshold
        self.time_budget_s = config.time_budget_s
        self.label = config.label
        self.start_id = self._token_id(config.start_token)
        self.end_id = self._token_id(config.end_token)
        self.pad_id = self._token_id(config.pad_token)

    def _token_id(self, token: str) -> int:
        value = self.tokenizer.token_to_id(token)
        if value is None:
            raise ClassifierUnavailable(f"the classifier's tokenizer has no {token} token")
        return int(value)

    def flags(self, score: Optional[float]) -> bool:
        """True when the score reaches the threshold fixed in the settings."""
        return score is not None and score >= self.threshold

    def too_short(self, text: str) -> bool:
        """True when the text has fewer words (runs of non-space characters) than the settings'
        `min_words`. Such a text is never scored: short labels such as "Password" or "Reset filters"
        carry too little for the model to judge, and the word rules still check them."""
        return len(text.split()) < self.config.min_words

    def windows(self, text: str) -> list[list[int]]:
        """The token ids the model reads for one text: one window, or several overlapping ones when the
        text is longer than the model's limit. Each window starts with the settings' start token and ends
        with their end token."""
        content = list(self.tokenizer.encode(text, add_special_tokens=False).ids)
        size = self.config.max_tokens - 2
        step = size - self.config.window_overlap
        starts = [0]
        while starts[-1] + size < len(content):
            starts.append(starts[-1] + step)
        return [[self.start_id, *content[start:start + size], self.end_id] for start in starts]

    def _run(self, batch: list[list[int]]) -> list[float]:
        width = max(len(ids) for ids in batch)
        input_ids = numpy.full((len(batch), width), self.pad_id, dtype=numpy.int64)
        mask = numpy.zeros((len(batch), width), dtype=numpy.int64)
        for row, ids in enumerate(batch):
            input_ids[row, :len(ids)] = ids
            mask[row, :len(ids)] = 1
        (logits,) = self.session.run(["logits"], {"input_ids": input_ids, "attention_mask": mask})
        probabilities = softmax(numpy.asarray(logits, dtype=numpy.float64))
        return [float(value) for value in probabilities[:, self.config.injection_index]]

    def score(self, texts: Sequence[str], deadline: Optional[float] = None) -> list[Optional[float]]:
        """P(INJECTION) for each text, in the order given (the caller puts the most important first).

        A text that is `too_short` gets None and is never run, and it takes no time from the budget. The
        other texts' windows are run in batches of `batch_size`; inside each group of texts the windows
        are sorted by length, so little padding is run. When `deadline` (a value of the clock) has passed
        before a group starts, that group and the rest get None.
        """
        scores: list[Optional[float]] = [None] * len(texts)
        todo = [number for number, text in enumerate(texts) if not self.too_short(text)]
        group = max(1, self.config.batch_size)
        index = 0
        while index < len(todo):
            if deadline is not None and self.clock() >= deadline:
                break
            members = todo[index:index + group]
            work = [(member, ids) for member in members for ids in self.windows(texts[member])]
            work.sort(key=lambda item: len(item[1]))
            best: dict[int, float] = {}
            for start in range(0, len(work), self.config.batch_size):
                chunk = work[start:start + self.config.batch_size]
                for (member, _ids), value in zip(chunk, self._run([ids for _member, ids in chunk])):
                    best[member] = max(value, best.get(member, 0.0))
            for member in members:
                scores[member] = best[member]
            index += group
        return scores


def onnx_session(path: Path) -> Any:  # pragma: no cover (needs the model files)
    import onnxruntime

    options = onnxruntime.SessionOptions()
    options.log_severity_level = 3  # errors only, so the worker log is not filled with notices
    return onnxruntime.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])


def fast_tokenizer(path: Path) -> Any:  # pragma: no cover (needs the model files)
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(path))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    return tokenizer


@dataclass
class GuardLoad:
    """The result of loading the classifier: the classifier, or None and the reason in `note`."""

    classifier: Optional[InjectionClassifier]
    note: str = ""
    load_ms: Optional[float] = None
    model: str = ""  # the model id and revision, also when it could not be loaded


def load(config_path: Path = CONFIG_PATH, *, session_factory: SessionFactory = onnx_session,
         tokenizer_factory: TokenizerFactory = fast_tokenizer, clock: Clock = time.perf_counter) -> GuardLoad:
    """Check the pinned files and start the model. Never raises: a problem gives a GuardLoad with no
    classifier and a one-sentence note, and the guard uses the word rules alone.

    The mode is not looked at here: the worker calls this only when the mode is advisory or quarantine."""
    started = clock()
    model = ""
    try:
        config = load_config(config_path)
        model = config.label
        for role in RUN_TIME_ROLES:
            check_file(config, config.file(role))
        check_labels(config)
        try:
            tokenizer = tokenizer_factory(config.path("tokenizer"))
            session = session_factory(config.path("model"))
        except ImportError as error:
            raise ClassifierUnavailable(f"a package the classifier needs is not installed ({error.name})")
        except Exception as error:
            raise ClassifierUnavailable(f"the classifier could not be started ({type(error).__name__})")
        classifier = InjectionClassifier(config, session, tokenizer, clock)
    except ClassifierUnavailable as error:
        return GuardLoad(None, str(error), round((clock() - started) * 1000, 1), model)
    return GuardLoad(classifier, "", round((clock() - started) * 1000, 1), model)


class BackgroundLoad:
    """Loads the classifier once, in a background thread started with `start`. `result` waits for it
    (at most the settings' load time-out) and then always returns the same GuardLoad."""

    def __init__(self, loader: Callable[[], GuardLoad] = load, timeout_s: Optional[float] = None) -> None:
        self._loader = loader
        self._timeout_s = timeout_s
        self._thread: Optional[threading.Thread] = None
        self._result: Optional[GuardLoad] = None
        self._lock = threading.Lock()

    def _work(self) -> None:
        self._result = self._loader()

    def start(self) -> None:
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, name="injection-classifier", daemon=True)
                self._thread.start()

    def _timeout(self) -> float:
        if self._timeout_s is not None:
            return self._timeout_s
        try:
            return load_config().load_timeout_s
        except ClassifierUnavailable:
            return 60.0

    def result(self) -> GuardLoad:
        self.start()
        assert self._thread is not None
        self._thread.join(self._timeout())
        if self._result is None:
            return GuardLoad(None, f"the classifier did not finish loading within {self._timeout():g} s")
        return self._result
