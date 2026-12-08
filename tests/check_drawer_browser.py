"""Run with python3 -B tests/check_drawer_browser.py using installed Selenium/Chromium."""

from pathlib import Path
from tempfile import TemporaryDirectory

from jinja2 import Environment, FileSystemLoader
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait


def main() -> None:
    base = Path(__file__).resolve().parents[1] / "src/mcpanel/web"
    environment = Environment(loader=FileSystemLoader(base / "templates"), autoescape=True)
    html = environment.get_template("index.html").render(
        data=[], static_url=lambda name: (base / "static" / name).as_uri(),
    )
    html = html.replace(
        "<head>",
        """<head><meta http-equiv="Content-Security-Policy" content="connect-src 'none'; form-action 'none'">""",
    )
    with TemporaryDirectory(prefix="sshmc-drawer-") as temporary:
        page = Path(temporary) / "dashboard.html"
        page.write_text(html)
        options = webdriver.ChromeOptions()
        options.binary_location = "/usr/bin/chromium"
        for argument in [
            "--headless", "--no-sandbox", "--disable-background-networking",
            "--disable-dev-shm-usage", "--host-resolver-rules=MAP * ~NOTFOUND",
            f"--user-data-dir={temporary}/browser",
        ]:
            options.add_argument(argument)
        with webdriver.Chrome(service=Service("/usr/bin/chromedriver"), options=options) as browser:
            browser.execute_cdp_cmd("Network.enable", {})
            browser.execute_cdp_cmd("Network.emulateNetworkConditions", {
                "offline": True, "latency": 0, "downloadThroughput": 0, "uploadThroughput": 0,
            })

            def resize(width: int) -> None:
                browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": 800, "deviceScaleFactor": 1, "mobile": False,
                })

            resize(375)
            browser.get(page.as_uri())
            toggle = browser.find_element("css selector", ".mobile-nav-toggle")
            drawer = browser.find_element("id", "main-sidebar")
            wait = WebDriverWait(browser, 5)

            def closed() -> bool:
                return toggle.get_attribute("aria-expanded") == "false" and drawer.get_property("inert")

            def press(key: str) -> None:
                ActionChains(browser).send_keys(key).perform()

            wait.until(lambda _driver: closed())
            assert toggle.get_attribute("aria-controls") == drawer.get_attribute("id")
            assert drawer.get_attribute("aria-hidden") == "true"
            toggle.send_keys(Keys.ENTER)
            wait.until(lambda _driver: not drawer.get_property("inert"))
            press(Keys.ESCAPE)
            wait.until(lambda _driver: closed())
            assert browser.switch_to.active_element == toggle
            toggle.send_keys(Keys.ENTER)
            wait.until(lambda _driver: not drawer.get_property("inert"))
            press(Keys.TAB)
            assert browser.execute_script("return arguments[0].contains(document.activeElement)", drawer)
            press(Keys.ESCAPE)
            wait.until(lambda _driver: closed())
            assert browser.switch_to.active_element == toggle
            press(Keys.TAB)
            assert not browser.execute_script("return arguments[0].contains(document.activeElement)", drawer)
            toggle.send_keys(Keys.ENTER)
            profile_button = drawer.find_element("css selector", ".sidebar-nav-item")
            profile_button.send_keys(Keys.ENTER)
            wait.until(lambda _driver: closed())
            assert browser.switch_to.active_element == toggle
            toggle.send_keys(Keys.ENTER)
            profile_button.send_keys(Keys.TAB)
            backdrop = browser.find_element("css selector", ".sidebar-drawer-backdrop")
            ActionChains(browser).move_to_element_with_offset(backdrop, 170, 0).click().perform()
            wait.until(lambda _driver: closed())
            assert browser.switch_to.active_element == toggle

            resize(1280)
            wait.until(lambda _driver: not drawer.get_property("inert"))
            assert drawer.get_attribute("aria-hidden") is None
            profile_button.send_keys(Keys.ENTER)
            assert browser.switch_to.active_element == profile_button
            resize(1000)
            assert browser.switch_to.active_element == profile_button
            resize(768)
            wait.until(lambda _driver: closed())
            assert browser.switch_to.active_element == toggle
            resize(769)
            wait.until(lambda _driver: not drawer.get_property("inert"))
            resize(375)
            wait.until(lambda _driver: closed())
            assert toggle.get_attribute("aria-expanded") == "false"
            # A fresh desktop load also releases the initial inert attribute.
            resize(1280)
            browser.refresh()
            wait.until(lambda _driver: not browser.find_element("id", "main-sidebar").get_property("inert"))
            print("PASS mobile closed/open tab order, Escape, tab selection, backdrop focus return, desktop focus, 768/769px resize and fresh desktop load.")


if __name__ == "__main__":
    main()
