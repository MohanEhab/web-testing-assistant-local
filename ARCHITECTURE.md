# How a requirement reaches Chromium

A QA engineer can approve a plan while refusing to run its generated test. The local application keeps those decisions separate. It also preserves which page, plan, code and browser result belong together when the page changes.

[![The tester approves the reading list plan and one run separately. Playwright checks for “Saved” in Chromium. SQLite links the result to the approved versions.](ARCHITECTURE.png)](https://raw.githubusercontent.com/MohanEhab/web-testing-assistant-local/main/ARCHITECTURE.png)

[Full-size PNG](https://raw.githubusercontent.com/MohanEhab/web-testing-assistant-local/main/ARCHITECTURE.png) · [Vector preview (SVG)](ARCHITECTURE.svg) · [Run the example](GUIDE.md#run-your-first-test) · [Validation scope](#validation-scope)

## Follow one requirement

Take the [reading list form](GUIDE.md#run-your-first-test). The instruction `The page must show "Saved".` supplies the requirement. The inspection establishes which field and button exist. The browser run establishes what appeared after the click.

| Stage | Decision or observation | Implementation |
| --- | --- | --- |
| Inspect | A Playwright worker reads supported controls within the chosen scope. It records names, roles, visibility, location and locator match counts. | `wta/inspector/worker.py` and `wta/inspector/locators.py` |
| Draft | The tester selects Name and Submit. A model proposes steps and outcomes, or the tester previews business scenarios locally. The app checks control references and expected results against captured evidence and supplied requirements. | `wta/plan_grounding.py` and `wta/business_scenarios.py` |
| Approve the plan | Open questions and unresolved assumptions can block approval. The decision records the plan version and its content hash. | `wta/plan_services.py` |
| Build | Generation produces Python page objects and pytest specs. Local checks compare file structure, locators, action order and assertions with the approved plan. Local templates are also available for supported cases. | `wta/checks/prerun.py` and `wta/checks/intent.py` |
| Approve one run | The decision binds the code version and hash, target origin, files, cases, form checks and browser visibility. The service checks for stale or used approvals before dispatch. | `wta/run_services.py` |
| Execute | A separate worker runs selected pytest tests with Playwright. Results may include a failed assertion line, screenshots and a trace. | `wta/runner/test_runner.py` and `wta/runner/test_worker.py` |
| Investigate | A traceability row connects a cited requirement to an assertion and its case outcome. Unlinked sentences remain visible. A ticket starts as an editable local draft. | `wta/workbench.py` |

In a controlled regression, changing only “Saved” to “Saved later” made the exact-text test fail. A different question is whether a message appeared **inside the submitted form**. A matching footer can satisfy a page-wide check. For the stronger requirement the tester approves an extra observer that compares the form's feedback area before and after the click. A failure in that observer can have no generated assertion line.

## What persists across a restart

FastAPI serves Jinja templates, HTMX updates and a JSON API under `/api` on loopback. Both interfaces call the application services. The browser window displaying the app is separate from the Chromium session interacting with the test page.

- **SQLite** in `wta.sqlite3` stores inspection records, selections, goals, model calls, versions, approvals, runs, feedback and repair decisions. A uniqueness constraint on the run's approval ID prevents two stored runs from consuming one approval.
- **Inspection files** under `artifacts/` can include a page copy, screenshot and inspection JSON. Native export preserves the stored record. Design export summarizes controls and comparisons. Its `failing_case_classifications` field is always an empty list. Run-specific classifications belong to the maintenance report.
- **Run files** under `runs/` include generated source, logs and available screenshots and traces. Copy the entire stopped [profile workspace](GUIDE.md#restore-or-reset) to preserve these links.
- **Startup recovery** checks for interrupted inspections and test runs and marks unfinished work as failed. A fresh execution needs its own approval.

The storage and lifecycle code is in `wta/store/db.py`, `wta/config.py` and `wta/app.py`.

## What happens when a button changes

In shop v2 the old “Sign in” button locator matches nothing. A rescan compares the original and current inspections, evaluates observed alternatives and shows what changed. The tester reviews the proposed “Log in” replacement. A ranking score helps compare candidates. It cannot decide whether the product's behavior is still correct.

[![Locator review comparing a renamed button with the original role and surrounding evidence.](media/maintenance.png)](GUIDE.md#repair-a-renamed-button)

`wta/maintenance_services.py` checks the combined repair against the original actions and assertions. Applying approved decisions writes the new plan, its repair approval and the matching code version together in a SQLite transaction. Marking a member unrepairable strikes its affected cases. Remaining active cases need a fresh run decision. `wta/history_services.py` restores older content as another version, preserving earlier decisions and failures.

## Trust and data boundaries

**One local operator.** The launcher binds to `127.0.0.1`. The inspector and generated-test runner use separate processes, bounded working folders and timeouts. They share your OS account. These process boundaries provide no OS sandbox. Browser request controls do not isolate arbitrary Python or guarantee that all network traffic stays local. Review the code and use only approved test systems with synthetic inputs.

**Model access.** The standard Windows launcher and `--demo` use deterministic local replies. A live provider receives structured requests selected by purpose. Page data and supplied inputs may leave the machine. Page-origin eligibility, remote screening permission, model requests and test execution are separate decisions. Screening is fallible. Review the [scope and recipient](GUIDE.md#decide-what-may-leave-your-machine) before enabling any live workflow.

**Usage.** The [Windows dialog](GUIDE.md#connect-gemini-on-windows) collects a Gemini key for one live session. Local budgets use the provider and model's history in this workspace, across keys. [Project readings](GUIDE.md#check-remaining-requests) are separate observations. They neither authorize model calls nor change how local limits are enforced. Opening the usage page makes no provider request.

**Evidence scope.** Browser evidence supports the checks that ran. A click does not establish server acceptance. A case pass cannot establish coverage of uncited requirements. Export checks may withhold a portable suite when the approved run depends on local observations. Review all files before reuse.

**Quality lab.** The assertion challenge uses a fixed headless Chromium exercise on the application's thread pool. It compares two controlled page variants. The generated-test worker follows the separate approval path above. The lab's six plan examples measure only the supplied examples.

## Validation scope

For this version, [run the offline smoke check](GUIDE.md#verify-your-installation) to verify the bundled form in your installation. It uses a simulated model and real Chromium. It cannot verify a live key, account limits or provider responses.

### Historical checks for 2.1.0

On 29 December 2026, selected Windows checks used Python 3.13.17, headless Chromium, synthetic local pages and simulated or scripted replies. They exercised separate approvals, deliberate regressions, selective reruns, ambiguous locator changes, recovery and portable suites.

| Test level | Distinct latest passes |
| --- | ---: |
| Unit | 3,981 |
| Integration | 309 |
| System | 78 |
| Application | 110 |
| **Total** | **4,478** |

The total combines separate runs across development snapshots and an extracted runtime package. Each test and parameter combination counts once at its latest recorded outcome. Two empty parameter sets were skipped. The package subset had 1,075 distinct passes, including 966 also exercised on source. Some earlier source passes were never repeated on the package. A deliberate failure counted as a successful check only if the expected defect was detected.

A separate local adapter exercise passed two fresh, agent-written responses through a loopback Chat Completions fixture. The same generated test passed, failed on a changed warning and passed after restoration. A matching footer fooled the page-wide assertion. The extra form observer rejected that footer and accepted a new exact message in the form. This exercise used a local handoff and established no hosted API performance, pricing or compatibility.

These 2.1.0 checks exclude an independent user trial, a clean-machine desktop install and live provider verification. The broader development suite and its fixtures stay separate.

[Overview](README.md) · [User guide](GUIDE.md) · [Evaluation license](LICENSE)
