"""Frame already authorized, privacy-filtered evidence for a text-based provider."""
import json
import math

MAX_BYTES = 262144
MAX_DEPTH = 24
MAX_NODES = 16384


class EvidenceError(ValueError):
    """A fixed metadata-only failure code."""


def frame_evidence(data: dict) -> str:
    """Return one bounded JSON evidence block. This primitive performs no screening."""
    if type(data) is not dict:
        raise EvidenceError("invalid_object")
    nodes = 0
    chars = 0

    def validate(value, depth):
        nonlocal nodes, chars
        nodes += 1
        if nodes > MAX_NODES or depth > MAX_DEPTH:
            raise EvidenceError("structure_limit")
        kind = type(value)
        if kind is dict:
            for key, child in value.items():
                if type(key) is not str:
                    raise EvidenceError("invalid_key")
                validate(key, depth + 1)
                validate(child, depth + 1)
        elif kind is list:
            for child in value:
                validate(child, depth + 1)
        elif kind is str:
            chars += len(value)
            if chars > MAX_BYTES:
                raise EvidenceError("size_limit")
        elif kind is int:
            if value.bit_length() > 1024:
                raise EvidenceError("number_limit")
        elif kind is float:
            if not math.isfinite(value):
                raise EvidenceError("invalid_number")
        elif value is not None and kind is not bool:
            raise EvidenceError("invalid_type")

    validate(data, 0)
    payload = json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e")
    block = "<page_data>\n" + payload + "\n</page_data>"
    if len(block) > MAX_BYTES:  # The serialization above is ASCII.
        raise EvidenceError("size_limit")
    return block
