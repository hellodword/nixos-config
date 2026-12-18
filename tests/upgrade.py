"""Strict assertions by default. Upgrade builders supply the permitted diagnostics."""
import json
from pathlib import Path
import unittest


class Checks:
    def __init__(self, job=None, warnings=None):
        self.job = job
        self.warnings = warnings
        self.failed = set()

    def expect(self, condition, feature, detail=None):
        if type(condition) is not bool:
            raise TypeError(feature)
        if self.warnings is None:
            if not condition:
                raise AssertionError((feature, detail))
        else:
            warning = self.warnings[feature]
            if not condition:
                self.failed.add(warning)
        return condition

    def run_tests(self, step, *, allowed_skip=None, **kwargs):
        result = unittest.main(exit=False, **kwargs).result
        if not result.wasSuccessful() or not result.testsRun:
            raise SystemExit(1)
        if self.warnings is not None and any(case.id() != allowed_skip for case, _ in result.skipped):
            raise SystemExit("required test skipped")
        self.complete(step)

    def complete(self, step):
        if self.warnings is not None:
            Path(f"{step}.json").write_text(json.dumps([self.job, step, sorted(self.failed)]))

    def write(self, output, steps=()):
        for step in steps:
            job, completed, warnings = json.loads(Path(f"{step}.json").read_text())
            if (job != self.job or completed != step or not isinstance(warnings, list)
                    or not set(warnings) <= set(self.warnings.values())):
                raise ValueError(step)
            self.failed.update(warnings)
        report = {"version": 1, "mode": "upgrade", "job": self.job,
                  "required": "passed", "warnings": sorted(self.failed)}
        (Path(output) / "upgrade-result.json").write_text(json.dumps(report) + "\n")


checks = Checks()
