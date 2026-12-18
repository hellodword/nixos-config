"""Exercise Firefox Wayland rendering, Fcitx5 Chinese input, and power-menu guard."""

import json
import os
from pathlib import Path
import re
import shutil
import time

from runtime import cleanup_step, managed_process, wait_for
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.support.ui import WebDriverWait


ROOT = Path.home() / "application-workspace"
ARTIFACTS = ROOT / "artifacts"
STARTED = time.monotonic()
RUN = {"application": "firefox", "phases": []}


def write_atomic_json(path, payload):
    pending = path.with_suffix(path.suffix + ".pending")
    pending.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    pending.replace(path)


def phase(name, **details):
    RUN.update(details, phase=name, seconds=time.monotonic() - STARTED)
    RUN["phases"].append({"phase": name, "seconds": RUN["seconds"]})
    write_atomic_json(ARTIFACTS / "firefox-state.json", RUN)
    print(
        json.dumps(
            {"application": "firefox", "phase": name, "seconds": RUN["seconds"], **details},
            ensure_ascii=False,
        ),
        flush=True,
    )


def failure(error):
    RUN.setdefault(
        "failure",
        {"phase": RUN.get("phase"), "type": type(error).__name__, "message": str(error)},
    )


def input_observer(evaluate, expected="你好"):
    """Observe real IME composition and commit delivery in a DOM input."""
    evaluate(
        """element => {
        const state = { composing: false, committed: '', events: [] };
        const receive = event => {
            if (event.type === 'compositionstart') {
                state.composing = true;
                state.committed = '';
            }
            if (event.type === 'compositionend') {
                state.composing = false;
                state.committed = event.data || element.value;
            }
            if (event.type === 'input' && !event.isComposing && event.data) {
                state.committed += event.data;
            }
            state.events.push({type: event.type, data: event.data ?? '',
                               time: performance.now(), composing: event.isComposing});
            state.events = state.events.slice(-20);
        };
        for (const event of ['compositionstart', 'compositionupdate', 'compositionend', 'input']) {
            element.addEventListener(event, receive);
        }
        element.applicationInput = () => ({...state, text: element.value,
            connected: element.isConnected,
            focused: document.hasFocus() && document.activeElement === element});
    }"""
    )

    def observe(stage):
        state = evaluate("element => element.applicationInput()")
        if stage == "preedit":
            preedit = " ".join(event["data"] for event in state["events"]) + " " + state["text"]
            complete = "nihao" in re.sub(r"[\s'’]", "", preedit) or expected in preedit
            state["ready"] = state["focused"] and state["composing"] and complete
        else:
            state["ready"] = state["focused"] and not state["composing"] and expected in state["committed"]
        return state

    return observe


def input_json(name, value):
    pending = ROOT / (name + ".pending")
    pending.write_text(json.dumps(value, ensure_ascii=False))
    pending.replace(ROOT / name)


def ui_input(*actions, window, observe=None):
    """Acknowledge application receipt while the VM owns the keyboard."""
    request_id = str(time.monotonic_ns())
    request = ROOT / "input-request.json"
    acknowledgement = ROOT / "input-complete"
    progress = ROOT / "input-progress.json"
    started = time.monotonic()
    deadline = started + 165
    history, last = [], None
    input_json(request.name, {"id": request_id, "actions": actions, "window": window})
    try:
        while time.monotonic() < deadline:
            if progress.exists():
                current_phase = json.loads(progress.read_text())
                if current_phase["id"] == request_id:
                    if current_phase.get("error"):
                        raise AssertionError(current_phase["error"])
                    if current_phase["phase"] in ("preedit", "committed"):
                        state = observe(current_phase["phase"])
                        observed = {**current_phase, **state}
                        if observed != last:
                            history.append({**observed, "observedSeconds": time.monotonic() - started})
                            input_json("input-observed.json", observed)
                            last = observed
                    elif current_phase != last:
                        history.append(current_phase)
                        last = current_phase
            if acknowledgement.exists() and acknowledgement.read_text() == request_id:
                return
            time.sleep(0.1)
        raise AssertionError(f"Desktop input timed out: {last!r}")
    except Exception as error:
        input_json("input-observed.json", {"id": request_id, "error": str(error)})
        raise
    finally:
        (ARTIFACTS / ("input-" + request_id + ".json")).write_text(
            json.dumps(history, ensure_ascii=False, indent=2)
        )
        request.unlink(missing_ok=True)


def run_firefox():
    profile = Path.home() / ".config/mozilla/firefox/default"
    phase("launch", executable=shutil.which("firefox"), session=os.environ.get("XDG_CURRENT_DESKTOP"))
    with managed_process(
        ARTIFACTS / "firefox.log",
        ["firefox", "--no-remote", "--profile", str(profile), "--marionette"],
    ) as process:
        wait_for(
            lambda: process.poll() is not None or (profile / "lock").is_symlink(),
            "Firefox profile lock",
        )
        options = Options()
        options.binary_location = shutil.which("firefox")
        service = Service(
            executable_path=shutil.which("geckodriver"),
            service_args=["--connect-existing", "--marionette-port", "2828"],
            log_output=str(ARTIFACTS / "geckodriver.log"),
        )
        browser = webdriver.Firefox(options=options, service=service)
        try:
            phase("page")
            browser.get("http://127.0.0.1:8765/")
            assert "浏览器工作区" in browser.find_element(By.TAG_NAME, "h1").text
            WebDriverWait(browser, 30).until(
                lambda driver: driver.find_element(By.ID, "ready").text == "Page loaded"
            )
            field = browser.find_element(By.ID, "message")
            field.click()
            committed = input_observer(
                lambda script: browser.execute_script("return (" + script + ")(arguments[0])", field)
            )
            ui_input(
                {"pinyin": "nihao", "candidateScreenshot": "firefox-candidates"},
                window="firefox|navigator",
                observe=committed,
            )
            assert field.get_attribute("value") == "你好", repr(field.get_attribute("value"))
            screenshot = browser.save_screenshot(str(ARTIFACTS / "firefox.png"))
            ui_input({"powerGuard": "Firefox"}, window="firefox|navigator")
        except Exception:
            with cleanup_step("Firefox diagnostics"):
                browser.save_screenshot(str(ARTIFACTS / "firefox-failure.png"))
            raise
        finally:
            with cleanup_step("closing Firefox"):
                browser.quit()
    return {"profile": str(profile), "page": "loaded and rendered", "input": "你好", "screenshot": screenshot}


def main():
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    RUN.update(started=time.time(), result="running")
    phase("starting")
    try:
        result = run_firefox()
        RUN.update(result="passed", outcome=result)
    except Exception as error:
        failure(error)
        RUN.update(result="failed", notes=getattr(error, "__notes__", []))
        raise
    finally:
        phase("finished")
        write_atomic_json(ARTIFACTS / "firefox-result.json", RUN)
    print(json.dumps({"application": "firefox", "result": "passed"}))


if __name__ == "__main__":
    main()
