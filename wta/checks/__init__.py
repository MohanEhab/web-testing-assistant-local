"""Checks on generated test code, made before the code may run.

Everything here reads code with `ast` and never imports, compiles or runs it. The package imports only
the standard library, `wta.models` and `wta.codeshape`.

- `check_bundle` is the pre-run check: code shape, allow-lists, observed and unique locators, weakening
  and secrets.
- `extract_steps` and `extract_assertions` read the steps and assertions back from the specs.
- `check_intent` proves the specs keep every step and expected result of the approved plan.
- `check_repair_intent` proves a repair after a page change touched only locators.
"""

from .extract import extract_assertions, extract_steps
from .intent import check_intent, check_repair_intent
from .prerun import check_bundle

__all__ = ["check_bundle", "check_intent", "check_repair_intent", "extract_assertions", "extract_steps"]
