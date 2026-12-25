"""Required test execution and upgrade evidence."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.upgrade import Checks


class RequiredTests(unittest.TestCase):
    def test_only_the_declared_skip_is_allowed(self):
        result = unittest.TestResult()
        result.startTest(self)
        result.addSkip(self, "missing fixture")
        with patch("unittest.main", return_value=SimpleNamespace(result=result)):
            for checks in (Checks(), Checks("job", {})):
                with self.subTest(job=checks.job), patch.object(checks, "complete") as complete:
                    with self.assertRaisesRegex(SystemExit, "required test skipped"):
                        checks.run_tests("suite")
                    with self.assertRaisesRegex(SystemExit, "required test skipped"):
                        checks.run_tests("suite", allowed_skip="another.test")
                    complete.assert_not_called()
                    checks.run_tests("suite", allowed_skip=self.id())
                    complete.assert_called_once_with("suite")
