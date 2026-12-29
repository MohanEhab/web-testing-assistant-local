"""Page inspection: the worker that drives the browser and the pure helpers it uses.

- `worker.py` runs in its own process (started by `wta/runner/runner.py`), opens the page and captures it.
- `capture.js` is the page-side code the worker runs in the browser to read the elements.
- `findings.py`, `locators.py`, `injection.py` and `a11y.py` are pure Python: they turn what was read
  into the shapes of `wta/models.py` and can be tested without a browser.
"""
