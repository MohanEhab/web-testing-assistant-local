# Web Testing Assistant Local · User guide

Use the bundled pages and fictional data for your first run. You need one private workspace and permission to test any other site you open. The standard Windows launcher and the command-line demo simulate model replies locally. Both use a real browser.

[First test](#run-your-first-test) · [Live Gemini](#connect-gemini-on-windows) · [Remaining requests](#check-remaining-requests) · [Deliberate failure](#compare-two-expectations) · [Locator repair](#repair-a-renamed-button) · [Portable tests](#export-an-approved-test) · [Recovery](#restore-or-reset) · [Troubleshooting](#troubleshooting)

## Start on Windows

The Windows launchers work without typing commands. To preview the workflow without installing the app, watch the [short demo](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.2.0/pitch.mp4) or [full walkthrough](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.2.0/walkthrough.mp4). Both were recorded with live Gemini on v2.1.0. Follow the steps here for the new setup dialog and usage view.

1. [Download the 2.2.0 ZIP](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.2.0/web-testing-assistant-local-2.2.0.zip). Right-click it and choose **Extract All**. Use a short, private, writable path. Open the extracted folder containing the three **Start** files. Windows may hide the `.cmd` extension.
2. Double-click **Start Web Testing Assistant.cmd** for the keyless demo. If Python 3.13 is missing, the launcher can offer to install it with Windows Package Manager. Review the prompts. First use downloads the pinned packages and Chromium.
3. Leave the launcher window open. The app and test site have **different addresses**. Open the application address in your browser if it does not open automatically. The app usually runs at `http://127.0.0.1:8042/` and the shop at `http://127.0.0.1:8842/login.html`. Use the addresses printed in your launcher.

The application starts with the bookshop sign-in page in **Page address**. Keep that address for the [two-case exercise](#compare-two-expectations), or switch to the simpler form below. Press **Ctrl+C** in the launcher when finished. To try [live Gemini](#connect-gemini-on-windows), use the separate live launcher in the same folder.

## Run your first test

The goal is to check that saving a reader's name produces the complete confirmation “Saved”.

1. In **Page address**, keep the shop host and port. Replace `/login.html` with `/practice/confirmation.html`. At the usual port this gives `http://127.0.0.1:8842/practice/confirmation.html`. The command-line demo already selects this form.
2. Choose **Inspect page**. Select **Name** and **Submit** in the map or **Findings**. Check that the selected count is two.
3. Paste this into **Test goal** and choose **Save goal**.

   `Fill Name with "Robin". Click Submit. The page must show "Saved".`

4. Choose **Review or propose test cases** → **Propose test cases**. Check for one case that opens the form, fills Name with Robin, clicks Submit and expects the exact visible text “Saved”.
5. If those details match, select **Approve version 1** and then **Generate test code**. Read the page object, test file and check results. The page object describes how to find each control. The test describes what to do and what to verify.
6. In **Run approval**, verify the target origin, spec file and case. Leave the optional new form message check off for this page-wide example. Choose whether to show Chromium, then **Approve and run**.
7. Expect **one passed case**. Open the screenshot and look for “Saved”. The form keeps the name in the page. This test makes no claim about server storage.

The approval in step 5 lets the app generate code. Step 6 authorizes one execution. Generated Python runs with your operating system permissions. Refuse any code you do not understand or trust.

## Compare two expectations

Return to the app home page. In Windows, use **Restore practice address** and keep shop version 1. In the command-line demo, choose **Shop sign-in**. Inspect the page and select **Write cases locally**. Replace the feature text with this example.

```gherkin
Feature: Help a reader sign in
  Scenario: An empty form needs both fields
    Given I am on the inspected page
    When I click "Sign in (button)"
    Then I see "Enter your email address."
    And I see "Enter your password."

  Scenario: An empty form welcomes the reader
    Given I am on the inspected page
    When I click "Sign in (button)"
    Then I see "Welcome back, reader!"
```

Choose **Preview scenarios**. Both cases must click the button in the form. Check the preview, then choose **Save and review plan**. Approve the plan, generate and review the code, select both cases and approve the run. Use the default offline model for this exercise.

**Expect one pass and one deliberate failure.** The shop asks for both fields. The second case makes an incorrect prediction. In **Case results**, inspect the failed assertion and compare the actual screenshot with the expected welcome.

![Real sign-in run showing the two outcomes and the location of the failed assertion.](media/run.png)

In **Open tester workbench**, review **Requirement traceability**. Follow the welcome sentence to the failing line. An uncited sentence can remain unlinked. Edit the draft to explain the incorrect expectation. **Copy ticket** copies text locally. Review diagnostics and attachments before sharing anything. To test repeatability, review and approve one repeat.

![Edited local ticket and links from the two validation requirements and the welcome expectation to their assertions.](media/workbench.png)

Business scenarios support one English Feature, named Scenarios, Given, When, Then and And. Use the step builder for supported controls. Preview changes again before saving. This subset excludes outlines, example tables and custom step definitions. Eligible original features can be downloaded separately.

## Choose a useful assertion

| Requirement | What to review |
| --- | --- |
| The page displays a message | An exact visible text check compares the complete text with normalized whitespace. A substring check can match longer copy. Either could match a footer. |
| A new warning appears in the submitted form | Select **Require new exact messages in the same form** for that case. The messages must be absent before the final click and visible together afterwards in one stable feedback area in that form. A goal requiring this behavior needs the extra check. |
| The browser blocks a malformed email | Check field validity and the observed browser events. A click, a submit event and server acceptance are separate observations. |
| The user reaches a destination with a specific tab title | Check the destination and browser title on the same case. A heading is page content. Check path capitalization, query and fragment when they matter. |

For a quick comparison, open **Quality lab** → **Run assertion challenge** with the defaults. The faulty page drops “Invalid login” while staying on `/login`. The URL check passes on both variants. The visible status check detects the missing warning.

## Refine a draft

Use **Findings** to compare roles, names and locator match counts. **Open live map** starts another Chromium pass with numbered controls. **Finish map** returns to the findings. A visible map needs a desktop. **Refine scope** can narrow a new inspection to a container or to selected control types. You can compare inspections and export the page records as JSON.

When the expected result is uncertain, ask for clarification or write a case locally. The offline model understands a limited set of English actions and outcomes. Quote input values and exact messages. If the plan asks questions, choose **Save answer** for each response and **Propose with saved answers**. A new proposal has its own history.

On a draft, follow the links under **Plan approval** to review assumptions, edit a case or strike it. Use **Tell the AI what to change** to request a revision. After a run, record a case-specific note under **Review and feedback** → **Needs revision**, then choose **Revise the plan from these notes**. Compare changes before approving. Keep the original requirement intact when investigating a product defect.

## Repair a renamed button

Use the Windows launcher's unversioned `/login.html` and a completed v1 sign-in test. Explicit paths such as `/v1/login.html` stay fixed. Change versions only between runs.

1. Focus the original launcher window and press **2**. Wait for **Demo shop now on v2**. Leave the address unchanged.
2. Choose **Maintain** on the run or **Maintain tests** on the code review, then **Rescan the page**. The old “Sign in” button locator matches zero controls. Compare the proposed “Log in” button's role, location and match count.
3. If the evidence agrees, approve the repair and select **Apply approved repairs**. Review the new versions and confirm that the expected messages stayed the same.
4. Choose **Review and approve rerun**. Check affected cases, target and form message settings again. Authorize the run. A correct locator repair will leave the deliberately wrong welcome case failing if you include it.
5. Press **3** between runs and rescan. Two buttons now say “Continue”. Review candidates before submitting a choice and approving a repair. You can leave it pending. Marking a member unrepairable strikes affected cases when decisions are applied.
6. Press **1** to restore the original site. This changes the shop only. Match the selected test version to the site before running again.

![The old button has zero matches. The proposed replacement preserves the steps and assertions.](media/maintenance.png)

## Export an approved test

Use the completed reading list run with the current approved plan and latest checked code. Choose **Review portable suite**. Inspect paths, selectors, assertions and input slots. Confirm only after reviewing the files, then choose **Download Playwright suite (.zip)**.

Extract the suite into a separate folder and follow its README to install dependencies. Keep the target site running. Set `WTA_TARGET_ORIGIN` to the exact reviewed scheme, host and port without a path. Supply every slot listed in `suite.json`. For the first test at the usual Windows port, in the suite's activated Python environment, run

```powershell
$env:WTA_TARGET_ORIGIN = 'http://127.0.0.1:8842'
$env:WTA_INPUT_1 = 'Robin'
python -m pytest -q
```

The ZIP contains the selected tests and a manual workflow. A separate runner needs access to the same approved target. Password controls, restricted page data and additional form feedback checks can prevent export. Keep these tests in the app. Keep all use within the [evaluation license](LICENSE).

## Verify your installation

From the extracted application folder, after setup, open PowerShell and run

```powershell
.venv\Scripts\python.exe scripts\check_setup.py --offline
.venv\Scripts\python.exe -m scripts.smoke_offline
```

The second command starts a temporary local form, uses simulated replies, approves the fixed example programmatically and runs its generated test in headless Chromium. No running launcher is needed. The last line should read

```text
PASS - Chromium submitted the fictional name and verified Saved
```

### Manual setup

With Python 3.13 installed, run the following in PowerShell from the extracted folder.

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m playwright install chromium
.venv\Scripts\python.exe -m wta --demo
```

For a POSIX shell with Python 3.13, the equivalent commands are

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
.venv/bin/python -m scripts.smoke_offline
.venv/bin/python -m wta --demo
```

Linux may also need Chromium system libraries. Review the system changes before using `.venv/bin/python -m playwright install --with-deps chromium`. The release checks used Windows. The POSIX commands are provided for manual setup.

Open the printed app address, usually `http://127.0.0.1:8000/`. The demo serves the form on port 8765 by default. If busy, append `--demo-port 0` for a free shop port or `--port 8002` for another app port. Bare `python -m wta` uses your configured provider and starts only the application.

## Use your own model

For **zero model spend**, stay with **Start Web Testing Assistant.cmd** or `--demo`. A live session uses your own model access. Check pricing, quotas and how the provider handles submitted data before enabling it. No paid plan, model credits or shared service are included.

| Windows entry point | Model and eligible pages | Default private workspace |
| --- | --- | --- |
| **Start Web Testing Assistant.cmd** | Simulated replies. The standard configuration permits local page evidence. | `data/windows-offline/` |
| **Start Live Model.cmd** | Gemini by default, or your private model configuration. The supplied profile allows HTTP on localhost and 127.0.0.1 at any port. | `data/windows-launcher/` |
| **Start Practice Demo.cmd** | **Live Gemini**. Adds all paths on `https://automationexercise.com` and `https://practicesoftwaretesting.com` to the local origins. | `data/practice-demo/` |

### Connect Gemini on Windows

Check [Google’s terms](https://aistudio.google.com/docs/terms) and [pricing](https://aistudio.google.com/docs/pricing) first. Gemini API access is for developers aged 18 or older using it for professional or business purposes. For a free evaluation in the EEA, UK or Switzerland, use the offline demo. Elsewhere, confirm your project and model qualify for free access and keep billing off if you want to avoid a charge. Use fictional data. Google may use free-tier inputs and outputs to improve its products.

1. Double-click **Start Live Model.cmd**. First use runs the same setup as the offline demo. In the Windows dialog, check the recipient, model and list of sites. Review [what may leave your machine](#decide-what-may-leave-your-machine).
2. Choose **Open Google AI Studio** or go to [API keys](https://aistudio.google.com/apikey). Sign in to your own account. Select a project you may use, then copy an existing Gemini key or choose **Create API key**. Google provides [instructions for creating keys](https://aistudio.google.com/docs/api-key).
3. Return to the dialog and choose **Paste key**. Only the key belongs in the masked field. Review the sharing details. If you agree, tick the consent box and choose **Start live session**. To practice without sending model requests, choose **Use offline demo**. **Cancel** closes setup.
4. Keep the launcher open while you work. Press **Ctrl+C** in that window to end the session. Closing the browser tab alone leaves the server running.

The Windows launcher asks for a key on each new Gemini session. It ignores saved keys and does not write your key to a file. Reopening a running session keeps its existing settings. Keep keys out of the browser form, usage page, test goals, screenshots and configuration files. Clear your clipboard after pasting.

**Start Practice Demo.cmd** also uses live Gemini. Choose it only if you need the two additional practice sites listed above and have permission to share their content.

### Check remaining requests

Open **Usage and limits** in the app. **This live session today** shows requests sent and tokens counted since the current Windows session began or the last daily reset, whichever was later. A retry can add a request. Some responses lack token counts. **Refresh local counts** updates this view without calling the provider.

**Local usage and budgets** includes earlier sessions in this workspace for the same provider and model, even under other keys. Both supplied profiles start without local request or token budgets.

For the shared Gemini project, use **Gemini project usage**. The app shows **unknown** until you supply a reading. A Gemini key alone cannot tell the app how many requests other tools have made.

1. In [AI Studio API keys](https://aistudio.google.com/apikey), check the project that owns your key. In [Rate limits](https://aistudio.google.com/rate-limit), select that project and the model shown in the app.
2. Find the request count and daily limit for the **current Pacific date**. If you see only a 28-day peak, leave today's reading empty. A peak may belong to another day.
3. Under **Record today’s usage from AI Studio**, enter the two whole numbers under **Used today** and **Daily limit**, then select **Save daily reading**. Keep the key itself out of this page.

For example, if you enter 12 used and a daily limit of 50, **Requests left when recorded** shows **38**. The timestamp marks when you saved the numbers. Calls from any key in the same project can reduce that figure. Check the dashboard again for a fresh count. A new Windows session starts without a project reading. Daily readings expire at [midnight Pacific time](https://aistudio.google.com/docs/rate-limits).

Recording a reading leaves local budgets unchanged. Request counts cannot tell you the monetary balance or guarantee a successful call. Check the provider for billing, shorter rate windows and model access.

### Choose a model

The supplied Gemini configuration uses `gemini-3.5-flash-lite`. To try a more capable model available to you, copy `config/model-client.json` outside the application folder. Edit that private copy. For Gemini, use the exact `model` identifier from your account, set `limits_for` to `gemini#` followed by that identifier and keep `limits` empty until you verify your own limits. Confirm support for the configured thinking levels and structured outputs. More reasoning or a larger model can increase cost and latency.

For an existing compatible server, a minimal private file can look like this. Replace the sample model and API base with the values for your server.

```json
{
  "provider": "openai-compatible",
  "model": "your-model-id",
  "compatible_base_url": "http://127.0.0.1:11555/v1",
  "send_pages_from": ["http://127.0.0.1:*", "http://localhost:*"],
  "limits": {}
}
```

The app appends `/chat/completions`. The endpoint needs nonstreaming Chat Completions, strict JSON Schema responses and `max_completion_tokens`. This adapter uses the server's reasoning defaults. A loopback server can run without a key. Remote endpoints require HTTPS and authentication. For advanced command-line use, configure `WTA_COMPATIBLE_API_KEY` and its matching `WTA_COMPATIBLE_KEY_BASE_URL` together. The Gemini command-line client accepts `GEMINI_API_KEY`.

Close any existing live launcher. In a new PowerShell window, from the application folder, point to your private file and check the resolved settings before starting.

```powershell
$env:WTA_MODEL_CONFIG_PATH = 'C:\private\my-model.json'
.venv\Scripts\python.exe -m wta.llm check
& '.\Start Live Model.cmd'
```

The check reads local settings. It does not verify provider access, compatibility, price or quality. The offline and practice launchers select their own configurations.

### Decide what may leave your machine

- **Page access.** Chromium visits the address you supply. Only use authorized test sites and fictional inputs. The `send_pages_from` list governs eligibility for model requests. An origin covers every path on that scheme, host and port. Adding a path cannot limit it to one form.
- **Screening.** Local checks run during inspection. Optional Gemini screening needs separate permission per inspection. It can send the title and eligible text, labels, attributes and nearby text from the captured scope, including unselected controls and captured hidden fields in same-origin frames. Compatible endpoints use local screening.
- **Later requests.** Even with remote screening off, a live suggestion, proposal, revision or code request can send your inputs and eligible evidence. For suggestions, selecting nothing puts the entire captured scope in consideration, subject to limits. A plan proposal needs a saved goal and selected controls. Check the recipient and selected evidence first.
- **Cost.** One action can involve multiple requests, including a correction attempt. [Review local activity and your latest project reading](#check-remaining-requests) before trying again.

## Restore or reset

**Continue work.** Stop with Ctrl+C. Reopen the same launcher and select **Test runs**. A fresh Windows session starts the shop on v1. Restore the intended shop version and confirm the original port before rerunning.

**Undo a change.** Open plan or code version history, compare the two versions and restore the earlier one. Restoration creates a new version with a reference to the original. Review it again. Restoring a plan requires approval and a new build to test that content. Earlier results stay linked to the version that ran.

**Start fresh without losing history.** Close the app. Back up the complete profile folder printed by the launcher, then rename that folder and reopen the same launcher. To restore, close the app, move the new profile aside and return the backup to its original name. Keep the database and evidence files together. The command-line demo uses `data/offline-demo/`. Setting `WTA_DATA_DIR` changes the parent of the profile folders.

Inspection screenshot protection is on by default. The explicit `WTA_SCREENSHOT_FORM_PRIVACY=off` override permits typed values in inspection screenshots. Even with protection on, saved pages, traces, run images, logs and exports can contain sensitive material. Keep the workspace private.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| Launcher closes or setup stalls | Extract the full ZIP, use a short writable folder, install Python 3.13 if necessary and run the [offline setup check](#verify-your-installation). First use needs internet. |
| Live dialog unavailable | Use the offline demo or repair the Python 3.13 installation with the Tcl/Tk option enabled. Relaunch **Start Live Model.cmd**. |
| Remaining requests unknown | [Check the current project and model](#check-remaining-requests). Leave the reading blank if the daily count or limit is missing. Zero means a known count. |
| No desktop display | Clear **Show the browser while it inspects** and **Show the browser while it runs**. Leave the live map closed. |
| Previous shop port is busy | Stop the other shop if it is yours and restart. Otherwise inspect the new address and create a new test there. Never run an old approval against an unfamiliar service. |
| Proposal or approval is unavailable | Save the goal, select unique controls and resolve each question or assumption. Start from a repeatable page address without a query or fragment. |
| Model unavailable | Use **Business scenarios** for a local draft. On an approved plan, expand **Model unavailable? Build from this approved plan** and choose **Build local test code**. Check that the templates support all required steps. |
| Missing evidence or file write error | Stop, back up the profile and use a shorter application or data path. Rerun the smoke check. Check the progress log before interpreting a missing result. |
| Live settings look unchanged | Stop the original live session first. Check the private file path and start **Start Live Model.cmd** from the same shell. An already running launcher reopens its current session. |

[Return to the overview](README.md) · [Architecture and validation](ARCHITECTURE.md)
