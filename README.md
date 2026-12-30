# Web Testing Assistant Local

Review an AI-generated Playwright test before it runs. Trace a failed assertion back to its linked requirement.

**[Download v2.2.0 for Windows (.zip)](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.2.0/web-testing-assistant-local-2.2.0.zip)** · [Setup guide](GUIDE.md) · [Architecture](ARCHITECTURE.md)

[![In the Quality lab, both forms end at /login. The URL check passes twice. Only the message check catches the missing “Invalid login” warning.](media/quality-lab.gif)](media/quality-lab-result.png)

[Short demo (2:56)](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.2.0/pitch.mp4) · [Full walkthrough (16:56)](https://github.com/MohanEhab/web-testing-assistant-local/releases/download/v2.2.0/walkthrough.mp4) · [Still image of the result](media/quality-lab-result.png)

Both videos show v2.1.0. The Quality lab runs locally. Separate sections show live Gemini. The Windows setup dialog and usage view are new in v2.2.0.

## Quick start on Windows

The standard launcher uses **real Chromium and simulated model replies**. It runs without an API key or model fees.

1. Right-click the ZIP and choose **Extract All**. Use a short, writable path and open the extracted folder.
2. Double-click **Start Web Testing Assistant.cmd** and leave the window open. First use needs internet to set up Python 3.13, the packages and Chromium.
3. In the app, open **Quality lab** and choose **Run assertion challenge** with the defaults. Compare the two rows under **Which assertions detect the fault?** Both forms end at `/login`. Only the working form shows “Invalid login”.

**Optional live Gemini.** Double-click **Start Live Model.cmd** and [use your own key](GUIDE.md#connect-gemini-on-windows). Live requests can incur charges. Check [what may leave your machine](GUIDE.md#decide-what-may-leave-your-machine) before starting. In [Usage and limits](GUIDE.md#check-remaining-requests), review local requests and enter **Used today** and **Daily limit** from AI Studio to see how many requests remained when you checked.

## Test the bookshop sign-in form

A reader enters the wrong password. Which “Sign in” should the test click? On the bundled shop’s page map, **link 4** opens the page and **button 9** submits the form.

[![The tester selects the Sign in button numbered 9 and skips the navigation link numbered 4. Open the full page map.](media/sign-in.png)](media/inspection.png)

Find button `e009` in the [sample plan](media/plan.png) and check the expected warning against the requirement. Approve the plan, then generate Python. Review the code and target before approving one browser run.

In a [separate exercise](GUIDE.md#compare-two-expectations), submit the same form with both fields empty. One case passes when the shop asks for an email address and password. The other deliberately expects “Welcome back, reader!” and fails at line 15.

[![Line 15 in specs/test_login.py checks for a welcome after an empty submission. The edited ticket questions the expectation. Open the original run.](media/welcome.png)](media/run.png)

Follow the failed assertion back to the requirement in the [tester workbench](media/workbench.png). Here the expectation needs correcting.

When the shop renames the button to “Log in”, [review the proposed locator change](media/maintenance.png) and [rerun the affected cases](GUIDE.md#repair-a-renamed-button). If you keep the welcome assertion, it should still fail.

## How a test reaches Chromium

The [architecture](ARCHITECTURE.md) follows a different example. [Submit a name on the reading list form](GUIDE.md#run-your-first-test) and check for the exact text “Saved”. Changing the confirmation to “Saved later” makes that check fail.

[![The tester approves a plan and one run separately. Playwright checks for “Saved” in Chromium. SQLite links the result to the approved versions.](ARCHITECTURE.png)](https://raw.githubusercontent.com/MohanEhab/web-testing-assistant-local/main/ARCHITECTURE.png)

[Open the full-size diagram](https://raw.githubusercontent.com/MohanEhab/web-testing-assistant-local/main/ARCHITECTURE.png) · [See what was tested](ARCHITECTURE.md#validation-scope) · [Verify your installation](GUIDE.md#verify-your-installation)

## Privacy and license

The app is for one trusted local operator. Generated Python runs with your operating system permissions. Review the code before execution. Use fictional data on sites you have permission to test. Keep saved pages, screenshots and traces private.

[Gemini and compatible endpoints](GUIDE.md#use-your-own-model) require your own access. No hosted model or credits are included.

Free for [personal, noncommercial evaluation](LICENSE) on your own devices. The license excludes redistribution, commercial use and hosted services. [Third-party notices](THIRD_PARTY.md)
