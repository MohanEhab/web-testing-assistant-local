"""Render deterministic page objects and specs from an approved plan."""

from __future__ import annotations

import json
import re
import time
from pathlib import PurePosixPath

from wta.codeshape import ACTION_TO_METHOD, KIND_TO_MATCHER
from wta.llm.prompt import estimate_tokens
from wta.llm.provider import ProviderRequest, ProviderResult
from wta.llm.settings import OFFLINE_MODEL
from wta.models import CasePlan


def _stem(value: str) -> str:
    name = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_") or "index"
    return "page_" + name if name[0].isdigit() else name


def _render(data: dict) -> dict:
    plan = CasePlan.model_validate(data["plan"])
    cases = [case for case in plan.cases if case.status == "active"]
    stem = _stem(PurePosixPath(data["page_path"]).stem)
    cls = "".join(part.title() for part in stem.split("_")) + "Page"
    members = {e["element_id"]: e["member"] for e in data["elements"]}
    page = [
        "from playwright.sync_api import Page",
        "from wta_base import BasePage",
        "",
        f"class {cls}(BasePage):",
        f"    path = {data['page_path']!r}",
        f"    ELEMENTS = {dict((v, k) for k, v in members.items())!r}",
        "",
        "    def __init__(self, page: Page) -> None:",
        "        super().__init__(page)",
    ]
    for e in data["elements"]:
        locators = e["locators"]
        locator = next(
            (loc for loc in locators if loc["unique"]),
            locators[0] if locators else None,
        )
        if locator is not None:
            page.append(f"        self.{e['member']} = {locator['expression']}")
    methods = set()
    spec = [
        "from playwright.sync_api import Page, expect",
        f"from pages.{stem}_page import {cls}",
    ]
    for case in cases:
        spec.extend(
            [
                "",
                f"def test_{case.case_id}_{_stem(case.name)}(page: Page, base_url: str) -> None:",
                f"    po = {cls}(page)",
            ]
        )
        for step in case.steps:
            if step.action == "goto":
                spec.append("    po.open()")
                continue
            member = members[step.element_id]
            method = f"{step.action}_{member}"
            argument = "" if step.value is None else repr(step.value)
            spec.append(f"    po.{method}({argument})")
            if method not in methods:
                methods.add(method)
                parameter = ", value: str" if step.value is not None else ""
                value = "value" if parameter else ""
                page.extend(
                    [
                        "",
                        f"    def {method}(self{parameter}) -> None:",
                        f"        self.{member}.{ACTION_TO_METHOD[step.action]}({value})",
                    ]
                )
        for result in case.expected_results:
            matcher = KIND_TO_MATCHER[result.kind]
            value = ""
            if result.kind == "url":
                target, value = "page", f"base_url + {result.expected!r}"
            elif result.kind == "title":
                target, value = "page", repr(result.expected)
            elif result.kind in {"page_text", "page_text_exact"}:
                method = "exact_text_on_page" if result.kind == "page_text_exact" else "text_on_page"
                target = f"po.{method}({result.expected!r})"
            else:
                target = f"po.{members[result.element_id]}"
                if result.kind in ("text", "contains_text", "value"):
                    value = repr(result.expected)
                elif result.kind == "count":
                    value = str(int(result.expected))
                elif result.kind == "checked":
                    matcher = matcher[0 if result.expected == "true" else 1]
                elif result.kind == "field_validity":
                    matcher = matcher[0 if result.expected == "valid" else 1]
                    value = '"validationMessage", ""'
            spec.append(f"    expect({target}).{matcher}({value})")
    return {
        "summary": "Implement the approved active cases.",
        "files": [
            {
                "path": f"pages/{stem}_page.py",
                "role": "page_object",
                "text": "\n".join(page) + "\n",
            },
            {
                "path": f"specs/test_{stem}.py",
                "role": "spec",
                "text": "\n".join(spec) + "\n",
            },
        ],
    }


def answer(request: ProviderRequest) -> ProviderResult:
    """Render only the plan and locator data supplied to this call."""
    started = time.perf_counter()
    block = request.prompt.split("\n<page_data>\n", 1)[1].removesuffix("\n</page_data>")
    text = json.dumps(_render(json.loads(block)), ensure_ascii=False)
    inputs = estimate_tokens(
        request.system_instruction, request.prompt, json.dumps(request.response_schema)
    )
    outputs = estimate_tokens(text)
    return ProviderResult(
        text,
        OFFLINE_MODEL,
        inputs,
        outputs,
        0,
        inputs + outputs,
        (time.perf_counter() - started) * 1000,
        "STOP",
        provider_attempts=0,
    )
