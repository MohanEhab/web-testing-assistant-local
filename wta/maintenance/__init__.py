"""Assisted maintenance, the pure core: repair candidates, drift entries and the page-object patch.

When the tester rescans a page, the maintenance services compare the stored inspection with the new one
(`wta/compare.py`) and use this package to decide, for every page-object member a test uses, whether its
locator still works (`drift.py`), which elements of the new page could be its new home and why
(`candidates.py`), and how to rewrite only that member's locator and element id once the tester has
approved a repair (`patch.py`). Repairs are deterministic: nothing here calls a model.

Every module here is pure. It imports only the standard library, `wta.models` and `wta.codeshape`, reads
no file, and never runs the generated code it edits.
"""
