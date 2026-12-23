"""Exercise the VS Code reopen command with a controlled clock and workbench."""
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from infra.testing import vscode_cdp as cdp


class ReopenInDevcontainer(unittest.TestCase):
    def setUp(self):
        self.now = 0
        clock = self.enterContext(patch.object(cdp, "time"))
        clock.monotonic.side_effect = lambda: self.now
        clock.sleep.side_effect = self.advance
        self.ps = self.enterContext(patch.object(cdp.subprocess, "run"))
        self.ps.return_value.stdout = "container\n"
        self.page = Mock()
        self.page.is_closed.return_value = False
        self.page.context.browser.is_connected.return_value = True
        self.page.wait_for_timeout.side_effect = lambda timeout: self.advance(timeout / 1000)
        self.button = self.page.get_by_role.return_value
        self.button.is_visible.return_value = True
        widgets = {}
        self.page.locator.side_effect = lambda selector, **kw: widgets.setdefault(selector, Mock())
        self.host = self.page.locator('.statusbar-item[id="status.host"]')
        self.host.inner_text.return_value = "Dev Container"

    def advance(self, seconds):
        self.assertGreater(seconds, 0)
        self.now += seconds
        self.assertLess(self.now, 600)

    def reopen(self, timeout=2):
        return cdp.reopen_in_devcontainer(self.page, "/project", timeout=timeout)

    def test_reload_and_independent_deadlines(self):
        self.ps.side_effect = lambda *args, **kw: SimpleNamespace(stdout="container\n" if self.now >= 180 else "")

        def status(*, timeout):
            if self.now == 180:
                raise cdp.PlaywrightError("Execution context was destroyed, most likely because of a navigation")
            return "Dev Container" if self.now >= 310 else "Local"

        self.host.inner_text.side_effect = status
        self.assertEqual(self.reopen(300), "container")
        self.assertEqual(self.now, 310)
        self.button.click.assert_called_once()

    def test_host_label_during_reconnection(self):
        pending = ["Disconnected from Dev Container: app", "Reconnecting to Dev Container..."]
        self.host.inner_text.side_effect = [*pending, "Dev Container: app"]
        self.assertEqual(self.reopen(3), "container")
        self.assertEqual(self.now, 2)
        self.host.inner_text.side_effect = pending
        with self.assertRaises(AssertionError) as failure:
            self.reopen()
        self.assertIn(f"last status.host={pending[-1]!r}", str(failure.exception))

    def test_disappearing_button_and_palette_recovery(self):
        self.button.is_visible.side_effect = [True, False]
        self.button.click.side_effect = cdp.PlaywrightTimeoutError("button disappeared")
        palette = self.page.locator(".quick-input-widget input.input")
        palette.is_visible.side_effect = [True, False]
        self.assertEqual(self.reopen(), "container")
        self.assertEqual(self.page.keyboard.press.call_args_list, [call("Escape"), call("F1")])
        self.assertEqual([c.kwargs["timeout"] for c in palette.fill.call_args_list], [1500, 1500])
        self.page.locator(".quick-input-list .monaco-list-row").first.click.assert_called_once()

    def test_trigger_and_docker_deadlines(self):
        self.button.click.side_effect = cdp.PlaywrightTimeoutError("button missing")
        with self.assertRaisesRegex(AssertionError, "Reopen in Container.*button missing"):
            self.reopen(60)
        self.assertEqual(self.now, 45)
        self.ps.assert_not_called()
        self.button.click.side_effect = None
        self.ps.return_value.stdout = ""
        with self.assertRaisesRegex(AssertionError, "development container for /project"):
            self.reopen(0.75)
        self.assertEqual([c.kwargs["timeout"] for c in self.ps.call_args_list], [0.75, 0.25])
        self.assertEqual(self.now, 45.75)

    def test_status_deadline_and_diagnostics(self):
        def status(*, timeout):
            if self.now == 0:
                return "Local"
            self.advance(timeout / 1000)
            raise cdp.PlaywrightTimeoutError("label unavailable")

        self.host.inner_text.side_effect = status
        with self.assertRaisesRegex(AssertionError, "status.host='Local'.*label unavailable"):
            self.reopen()
        self.assertEqual(self.now, 2)

    def test_workbench_exhausts_budget_before_status_read(self):
        workbench = self.page.locator(".monaco-workbench")
        workbench.wait_for.side_effect = lambda timeout: self.advance(timeout / 1000)
        with self.assertRaisesRegex(AssertionError, "remote attachment"):
            self.reopen()
        self.assertEqual(self.now, 2)
        self.host.inner_text.assert_not_called()

    def test_permanent_failures_stop_immediately(self):
        for error in (RuntimeError("unexpected"), cdp.PlaywrightError("strict mode violation")):
            self.host.inner_text.side_effect = error
            with self.assertRaises(type(error)) as raised:
                self.reopen()
            self.assertIs(raised.exception, error)
        self.ps.side_effect = subprocess.CalledProcessError(1, "docker ps", stderr="daemon unavailable")
        with self.assertRaisesRegex(RuntimeError, "docker ps.*1.*daemon unavailable"):
            self.reopen()
        self.page.is_closed.return_value = True
        with self.assertRaisesRegex(AssertionError, "page closed"):
            self.reopen()
        self.page.is_closed.return_value = False
        self.page.context.browser.is_connected.return_value = False
        with self.assertRaisesRegex(AssertionError, "connection closed"):
            self.reopen()
        self.assertEqual(self.now, 0)
