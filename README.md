# Web Testing Assistant Local

Turn a requirement into a Playwright test you can review, run and maintain. Choose controls on a real page, check the proposed steps and approve a browser run. If it fails, trace the result back to the requirement and the exact check that ran.

**[Download v2.2.0 for Windows (.zip)](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.2.0/web-testing-assistant-local-2.2.0.zip)** · [Setup guide](GUIDE.md) · [Use your own Gemini key](GUIDE.md#connect-gemini-on-windows) · [Usage and limits](GUIDE.md#check-remaining-requests) · [Architecture](ARCHITECTURE.md)

[![The Quality lab removes a login warning. Both versions pass a URL check. Only the message check catches the defect.](media/cover.png)](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.2.0/pitch.mp4)

**Reviewing the project for a role?** Watch the [short demo](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.2.0/pitch.mp4) or [full walkthrough](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.2.0/walkthrough.mp4) without installing anything. Both show live Gemini in v2.1.0. This version adds a new Windows setup dialog and usage view.

## Try it on Windows without typing commands

1. Right-click the ZIP, choose **Extract All** and open the extracted folder. Use a short, writable path.
2. Double-click **Start Web Testing Assistant.cmd**. Leave its window open. First use needs internet to set up Python 3.13, the app packages and Chromium. The app opens in your browser.
3. Choose **Quality lab** → **Run assertion challenge** with the sample values. Both forms stay on `/login`. Only the working form displays `Invalid login`. Which assertion would you keep?

The standard launcher uses a simulated model and real Chromium. **No API key or model fee is required.** For a first generated test, [submit a reading list form and check for “Saved”](GUIDE.md#run-your-first-test).

**Prefer live Gemini?** Double-click **Start Live Model.cmd** in the same folder. [Paste your own key in the Windows dialog](GUIDE.md#connect-gemini-on-windows) and review what may be sent before starting. Live requests can incur charges. [Usage and limits](GUIDE.md#check-remaining-requests) shows local requests and lets you record what remained in your project when you checked AI Studio.

## Follow a test through review

**Choose what matters on the page.** In the bundled bookshop, the navigation link and the form button both say “Sign in”. The map lets you pick the button and check how Playwright will find it.

![Numbered page map with Email address, Password and the Sign in button selected separately from the navigation link.](media/inspection.png)

**Decide what counts as success.** [Review a sample plan](media/plan.png) with the expected warning and the evidence behind each check. Approve that version, then review the generated Python and approve one run against the selected target. You can also [write the cases yourself](GUIDE.md#compare-two-expectations).

**Investigate a failure.** These two cases submit the same empty form. One expects two required-field messages. The other deliberately expects a welcome. The [tester workbench](media/workbench.png) links that failed expectation to line 15 and opens an editable ticket. Check the expectation before filing a bug.

![The empty form produces both validation messages. The welcome assertion fails with a screenshot and trace.](media/run.png)

**Repair a changed locator.** The next shop version renames the button to “Log in”. Review the [proposed locator change](media/maintenance.png), keep the warning assertion intact and rerun the affected cases. A third version has two “Continue” buttons and needs your judgment.

## How it runs

[![A QA engineer makes two decisions in the local FastAPI app. Services call a model adapter, dispatch Playwright workers and save evidence in SQLite and local files.](ARCHITECTURE.png)](ARCHITECTURE.md)

One trusted operator runs the app locally. Workers use your operating system account. Review generated code before execution, use fictional data and test only sites you have permission to use. Treat saved pages, screenshots and traces as private.

[Optional Gemini and compatible endpoints](GUIDE.md#use-your-own-model) require your own access and may incur charges. No hosted model or credits are included. See [what was tested](ARCHITECTURE.md#validation-scope) and [how to repeat the browser check](GUIDE.md#verify-your-installation).

Free for [personal, noncommercial evaluation](LICENSE) on your own devices. Redistribution, commercial use and hosted service use are excluded. [Third-party notices](THIRD_PARTY.md)
