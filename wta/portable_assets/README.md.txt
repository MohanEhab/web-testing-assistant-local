# Approved Playwright suite

The specs and page objects in this bundle come from one approved run. The manifest records the selected test names, version, and SHA-256 of the reviewed code bundle. The assistant, model service and inspection database are unnecessary for execution.

## Run locally

Use a disposable Python 3.13 virtual environment. Review the files before running. Install Chromium and the pinned Python packages from the extracted directory.

```console
python -m venv .venv
```

Activate the environment (`.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` in Bash). Then run:

```console
python -m pip install -r requirements.txt
python -m playwright install chromium
```

Set `WTA_TARGET_ORIGIN` to the exact address shown on the export review. In PowerShell use `$env:WTA_TARGET_ORIGIN = "https://your-staging-host"`. In Bash use `export WTA_TARGET_ORIGIN="https://your-staging-host"`. The manifest stores a checksum of that origin. The target must already be running.

Test data slots, when listed in `suite.json`, replace literal fill values and matching text or value assertions in the approved source. Set each listed environment variable to the intended synthetic test input before running. Supply the same inputs as the original run to reproduce its assertions. Review any replacement test data as a new test condition.

```console
python -m pytest -q
```

Pytest prints each failure and returns a nonzero exit status when any check fails. Keep reports containing page data local unless you have reviewed them for sharing.

## GitHub Actions

Put the extracted contents at the root of a dedicated repository, including the hidden `.github` directory. Set the repository Actions variable `WTA_TARGET_ORIGIN` to the approved staging origin. For each slot in `suite.json`, add a repository Actions secret of the same name containing the intended synthetic fixture. The workflow maps each slot automatically. Open **Actions**, select **Approved Playwright suite**, and choose **Run workflow**. The runner must be able to reach the approved origin. For a loopback target, start the matching fixture inside the job before pytest.

The supplied workflow runs manually with read-only repository access, disables persisted checkout credentials, and publishes no test artifacts. Use a tester-controlled site and an isolated runner. Each run can change state on that site. Browser HTTP requests are restricted to one origin. Redirects, WebSockets, downloads, and service workers are disabled. Flows that depend on them require a separately reviewed integration. These browser controls do not provide OS-level network isolation.
