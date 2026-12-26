"""Run the existing local journeys in the disposable harness environment."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from support.mail_browser_fixture import mail_browser_fixture


def run(*command, **options):
    print("+", *command, flush=True)
    subprocess.run(command, check=True, **options)


def main():
    run(sys.executable, "-m", "compileall", "-q", "src", "tests", "pimcamp")
    run(sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v")
    run(sys.executable, "-m", "unittest", "tests.test_live_adapters", "-v")
    run("node", "--test", "tests/test_mail_ui.mjs")
    run("node", "tests/onboarding_transport.mjs")
    # The disposable Linux image has a Playwright-managed Chromium build.
    browser = shutil.which("google-chrome") or shutil.which("chromium")
    if not browser:
        browser = next(Path("/opt/e2e/browsers").glob("chromium-*/chrome-linux*/chrome"), None)
    if not browser:
        raise RuntimeError("The onboarding browser journey needs a Chromium executable")
    env = dict(os.environ, PIMCAMP_REVIEW_BROWSER=str(browser))
    with subprocess.Popen(
        [sys.executable, "tests/support/onboarding_web_fixture.py"],
        stdout=subprocess.PIPE, text=True,
    ) as fixture:
        try:
            launch = json.loads(fixture.stdout.readline())
            with mail_browser_fixture() as mail_url:
                run("node", "tests/browser_onboarding.mjs", env=dict(
                    env, PIMCAMP_REVIEW_LAUNCH_FILE=launch["launch_file"],
                    PIMCAMP_REVIEW_MAIL_URL=mail_url,
                ))
        finally:
            fixture.terminate()
            fixture.wait()


if __name__ == "__main__":
    main()
