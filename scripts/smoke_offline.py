"""Check the bundled form, offline plan, code and actual browser test in a temporary workspace."""

import os
import tempfile
import time
from urllib.parse import urlsplit

from fastapi.testclient import TestClient


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait_done(client, path):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        item = client.get(path).raise_for_status().json()
        if item["status"] not in ("queued", "running"):
            require(item["status"] == "done", f"{path} ended with {item['status']}")
            return item
        time.sleep(0.25)
    raise TimeoutError(path)


def exercise(client, target):
    version = client.get("/api/health").raise_for_status().json()["version"]
    settings = client.get("/api/config").raise_for_status().json()
    require(settings["provider"] == "offline", "Expected the offline model")
    require(target in client.get("/").raise_for_status().text, "Missing practice URL")
    print(f"Web Testing Assistant {version} - offline")

    def submit(path, **fields):
        return client.post(path, json=fields).raise_for_status().json()

    iid = submit("/api/inspections", url=target, headed=False)["inspection_id"]
    base = f"/api/inspections/{iid}"
    page = wait_done(client, base)
    selected = [e["element_id"] for e in page["elements"] if e["accessible_name"] in ("Name", "Submit")]
    require(len(selected) == 2, "The reading list form needs Name and Submit")
    print("Inspected the local reading list form in headless Chromium")

    goal = 'Fill Name with "Robin". Click Submit. The page must show "Saved".'
    client.put(base + "/session", json={"goal": goal, "selected_element_ids": selected}).raise_for_status()
    proposed = submit(base + "/plans")
    require(proposed["plan_id"] and proposed["call"]["provider"] == "offline", "Offline plan unavailable")
    plan = "/api/plans/" + proposed["plan_id"]
    cases = client.get(plan).raise_for_status().json()["cases"]
    require(len(cases) == 1 and [e["expected"] for e in cases[0]["expected_results"]] == ["Saved"], "Expected one Saved check")
    submit(plan + "/approve", version=proposed["version"])
    generated = submit(plan + "/code")
    require(generated["check"] and generated["check"]["ok"], "Generated test failed review")
    code = "/api/code/" + generated["code_id"]
    files = client.get(code).raise_for_status().json()["files"]
    specs = [f["path"] for f in files if f["role"] == "spec"]
    require(len(specs) == 1, "Expected one test file")
    print("Reviewed one simulated plan and checked its generated test")

    origin = "http://" + urlsplit(target).netloc
    approval = submit(code + "/approve", version=generated["version"], target_origin=origin,
                      spec_paths=specs, headed=False)
    run_id = submit("/api/run-approvals/" + approval["approval_id"] + "/start")["run_id"]
    run = "/api/runs/" + run_id
    wait_done(client, run)
    results = client.get(run + "/results").raise_for_status().json()
    require([r["outcome"] for r in results] == ["passed"], "The generated form test did not pass")
    print("PASS - Chromium submitted the fictional name and verified Saved")


def main():
    for name in ("WTA_MODEL_CONFIG_PATH", "WTA_OFFLINE_FAIL"):
        os.environ.pop(name, None)
    os.environ.update(WTA_OFFLINE_MODEL="1", WTA_MODEL_SCREEN="off")
    with tempfile.TemporaryDirectory(prefix="wta-smoke-") as root:
        os.environ["WTA_DATA_DIR"] = root
        from wta.app import create_app
        from wta.demo_workspace import practice_shop

        with practice_shop(0) as target:
            app = create_app()
            app.state.demo_target = target
            with TestClient(app, base_url="http://127.0.0.1") as client:
                exercise(client, target)


if __name__ == "__main__":
    main()

