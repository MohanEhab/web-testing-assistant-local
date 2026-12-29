"""Export an inspection as a JSON file.

Two shapes:
- native: the `Inspection` exactly as stored, so it can be loaded back with `Inspection.model_validate`.
- design: a portable page record, so the sample
  inspection output follows the design's own field names. When the inspection is a rescan or a
  refinement, the record also carries the change report against its parent inspection.
"""

from __future__ import annotations

from typing import Optional

from wta.compare import compare_inspections
from wta.models import ElementFinding, ElementRef, Inspection


def native_export(inspection: Inspection) -> dict:
    """The inspection as plain JSON data."""
    return inspection.model_dump(mode="json")


def design_export(inspection: Inspection, parent: Optional[Inspection] = None) -> dict:
    """The design's page record for this inspection.

    `parent` is the inspection this one points at (for a rescan or refinement). When it is given, the
    record's `compared_records` and `control_changes` hold the parent-versus-this comparison.
    Otherwise both are empty lists. Inspection records always set `failing_case_classifications` to `[]`.
    """
    compared_records: list[dict] = []
    control_changes: list[dict] = []
    if parent is not None:
        compared_records = [_record_reference(parent, "before"), _record_reference(inspection, "after")]
        control_changes = _control_changes(parent, inspection)

    return {
        "inspection_id": inspection.inspection_id,
        "page_address": inspection.final_url or inspection.url,
        "read_at": inspection.started_at,
        "site_version": inspection.site_version,
        "stored_page_copy": inspection.page_copy_path or "",
        "inspection_pass": inspection.inspection_pass,
        "controls": [_control(element) for element in inspection.elements],
        "address_ladder": [_addresses(element) for element in inspection.elements],
        "compared_records": compared_records,
        "control_changes": control_changes,
        "failing_case_classifications": [],
    }


def _control(element: ElementFinding) -> dict:
    """One control with the nine fields the design records."""
    return {
        "element_id": element.element_id,
        "tag": element.tag,
        "role": element.role,
        "accessible_name": element.accessible_name,
        "label": element.label_text,
        "attributes": dict(element.attributes),
        "visible": element.visible,
        "enabled": element.enabled,
        "nearby_text": element.nearby_text,
        "place": {
            "region": element.region,
            "bbox": element.bbox.model_dump() if element.bbox else None,
            "css_path": element.css_path,
        },
    }


def _addresses(element: ElementFinding) -> dict:
    """The ladder of locators for one control, best first, with their live match counts."""
    return {
        "element_id": element.element_id,
        "addresses": [
            {
                "strategy": locator.strategy,
                "expression": locator.expression,
                "match_count": locator.match_count,
                "unique": locator.unique,
                "stability": locator.stability,
            }
            for locator in element.locators
        ],
    }


def _record_reference(inspection: Inspection, record: str) -> dict:
    """One of the two stored inspections a change report compares."""
    return {
        "record": record,
        "inspection_id": inspection.inspection_id,
        "inspection_pass": inspection.inspection_pass,
        "site_version": inspection.site_version,
        "page_address": inspection.final_url or inspection.url,
        "read_at": inspection.started_at,
    }


def _ref(ref: Optional[ElementRef]) -> Optional[dict]:
    return ref.model_dump() if ref else None


def _control_changes(parent: Inspection, inspection: Inspection) -> list[dict]:
    """Every control added, removed or changed between the parent and this inspection."""
    comparison = compare_inspections(parent, inspection)
    changes = []
    for ref in comparison.removed:
        changes.append({"change": "removed", "before": _ref(ref), "after": None, "kinds": [], "details": [],
                        "best_locator_still_unique": None})
    for ref in comparison.added:
        changes.append({"change": "added", "before": None, "after": _ref(ref), "kinds": [], "details": [],
                        "best_locator_still_unique": None})
    for change in comparison.changed:
        changes.append({
            "change": "changed",
            "before": _ref(change.base),
            "after": _ref(change.other),
            "kinds": list(change.kinds),
            "details": list(change.details),
            "best_locator_still_unique": change.best_locator_still_unique,
        })
    return changes
