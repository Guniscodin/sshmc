"""Run with python3 -B tests/check_ui_finish_browser.py using installed browser tools."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait


def main() -> None:
    base = Path(__file__).resolve().parents[1] / "src/mcpanel/web"
    profile = SimpleNamespace(
        id="1" * 32, name="Community Survival With Friends", description="Build together.",
        build=SimpleNamespace(value="vanilla"), mc_version="1.21.1",
        modpack_name="CommunityPack_2026_Long_Server_Configuration_And_Adventure_Edition",
        launch_dir=None, mod_downloads=[], git_url=None, ram_mb=2048, port=25565,
        java_path="java", loader_version="latest",
    )
    row = {
        "profile": profile, "state": SimpleNamespace(status=SimpleNamespace(value="stopped"), pid=None),
        "backups": SimpleNamespace(backups=[], total_bytes=0), "backup_state": None, "has_icon": False,
    }
    environment = Environment(loader=FileSystemLoader(base / "templates"), autoescape=True)
    html = environment.get_template("index.html").render(
        data=[row], static_url=lambda name: (base / "static" / name).as_uri(),
    )
    html = html.replace(
        "<head>",
        """<head><meta http-equiv="Content-Security-Policy" content="connect-src 'none'; form-action 'none'">""",
    )
    with TemporaryDirectory(prefix="sshmc-ui-finish-") as temporary:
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
            for width in (375, 1280):
                browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": 800, "deviceScaleFactor": 1, "mobile": False,
                })
                browser.get(page.as_uri())
                wait = WebDriverWait(browser, 5)
                wait.until(lambda _driver: browser.execute_script("return !!window.Alpine && !!window.sshmc"))
                trigger = browser.find_element("xpath", "//button[contains(.,'New Profile')]")
                dialog = browser.find_element("css selector", ".new-profile-dialog")
                for dismissal in ("escape", "close", "cancel", "backdrop", "created"):
                    trigger.send_keys(Keys.ENTER)
                    wait.until(lambda _driver: browser.switch_to.active_element.get_attribute("id") == "create-name")
                    assert dialog.get_property("open")
                    controls = browser.execute_script("""
                        return [...arguments[0].querySelectorAll('button,input,select,textarea,[tabindex]')]
                            .filter(e=>!e.disabled && e.tabIndex>=0 && e.getClientRects().length);
                    """, dialog)
                    controls[0].send_keys(Keys.SHIFT, Keys.TAB)
                    assert browser.execute_script("return arguments[0].contains(document.activeElement)", dialog)
                    controls[-1].send_keys(Keys.TAB)
                    assert browser.execute_script("return arguments[0].contains(document.activeElement)", dialog)
                    if dismissal == "escape":
                        dynamic = browser.execute_script("""
                            const button=document.createElement('button');
                            button.type='button'; button.textContent='Fixture action';
                            arguments[0].querySelector('form').append(button);
                            button.focus(); return button;
                        """, dialog)
                        dynamic.send_keys(Keys.TAB)
                        assert browser.execute_script("return arguments[0].contains(document.activeElement)", dialog)
                        browser.execute_script("arguments[0].remove()", dynamic)
                        browser.execute_script("window.sshmcConfirm({title:'Fixture',message:'Nested confirmation'})")
                        nested = browser.find_element("css selector", ".sshmc-confirm-dialog")
                        assert nested.get_property("open")
                        browser.switch_to.active_element.send_keys(Keys.ESCAPE)
                        wait.until(lambda _driver: not browser.find_elements("css selector", ".sshmc-confirm-dialog"))
                        assert dialog.get_property("open")
                    if dismissal == "escape":
                        browser.switch_to.active_element.send_keys(Keys.ESCAPE)
                    elif dismissal == "close":
                        dialog.find_element("css selector", '[aria-label="Close new profile dialog"]').send_keys(Keys.ENTER)
                    elif dismissal == "cancel":
                        dialog.find_element("xpath", ".//button[normalize-space()='Cancel']").send_keys(Keys.ENTER)
                    elif dismissal == "created":
                        browser.execute_script("window.sshmc.emit('profile-created')")
                    else:
                        ActionChains(browser).move_to_element_with_offset(dialog, -width / 2 + 5, -395).click().perform()
                    wait.until(lambda _driver, target=dialog: not target.get_property("open"))
                    wait.until(lambda _driver, target=trigger: browser.switch_to.active_element == target)
                card = browser.find_element("css selector", ".profile-card")
                assert browser.execute_script("return arguments[0].scrollWidth<=arguments[0].clientWidth+1", card)
                badge = card.find_element("css selector", '.source-badge[data-source="pack"]')
                assert profile.modpack_name in badge.text
                browser.execute_script("""
                    document.querySelector('#toast-container').replaceChildren();
                    window.sshmc.emit('toast',{message:'Profile saved. Changes apply on restart.',type:'info'});
                """)
                toast = browser.find_element("css selector", ".toast-item")
                assert toast.rect["y"] >= (72 if width == 375 else 16)
                if width == 375:
                    toggle = browser.find_element("css selector", ".mobile-nav-toggle")
                    assert browser.execute_script("""
                        const b=arguments[0],r=b.getBoundingClientRect();
                        return b.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2));
                    """, toggle)
                    toggle.click()
                    wait.until(lambda _driver, target=toggle: target.get_attribute("aria-expanded") == "true")
                    toggle.send_keys(Keys.ESCAPE)
                print(f"PASS {width}px modal initial/forward/reverse focus, five close paths, toast placement and pack wrapping.")


if __name__ == "__main__":
    main()
