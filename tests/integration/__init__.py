"""Run CI prechecks strictly unless an upgrade candidate declares their warnings."""

import json
import os
from pathlib import Path


def precheck(job):
    from tests.upgrade import Checks

    state = os.environ.get("NIX_CI_UPGRADE_STATE")
    if not state:
        return Checks()
    manifest = json.loads((Path(state) / "manifest.json").read_text())
    return Checks(job, manifest["upgrade"]["prechecks"][job])


def finish_precheck(checks):
    if checks.warnings is None:
        return
    from infra.ci.report import load_manifest, record

    state = Path(os.environ["NIX_CI_UPGRADE_STATE"])
    output = state / "prechecks" / checks.job
    output.mkdir(parents=True)
    checks.write(output)
    record(state, {
        "kind": "precheck", "candidate": load_manifest(state)["upgrade"]["head"],
        "upgradeResult": json.loads((output / "upgrade-result.json").read_text()),
    })
