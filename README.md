# Web Testing Assistant Local

Turn a requirement into a Playwright test you can review, run and maintain. Choose controls on a real page, check the proposed steps and approve a browser run. If it fails, trace the result back to the requirement and the exact check that ran.

**[Download v2.1.0 for personal evaluation](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.1.0/web-testing-assistant-local-2.1.0.zip)** · [Short demo](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.1.0/pitch.mp4) · [Full walkthrough](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.1.0/walkthrough.mp4) · [Setup guide](GUIDE.md) · [Architecture](ARCHITECTURE.md)

[![The Quality lab removes a login warning. Both versions pass a URL check. Only the message check catches the defect.](media/cover.png)](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.1.0/pitch.mp4)

## Try it on Windows

1. Extract the entire ZIP to a short, writable folder on your computer. Double-click **Start Web Testing Assistant.cmd**. First use needs internet for Python 3.13, the pinned packages and Chromium.
2. Keep the launcher open. In the app, choose **Quality lab** → **Run assertion challenge**. Leave the sample values unchanged.
3. Compare the two rows. Both forms stay on `/login`. Only the working form displays `Invalid login`. Which assertion would you keep?

The standard launcher uses a simulated model and real Chromium. **No API key or model fee is required.** For a first generated test, [submit a reading list form and check for “Saved”](GUIDE.md#run-your-first-test). The guide also covers manual setup, optional live models and recovery.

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
