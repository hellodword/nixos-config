"""Mullvad daemon routing, packet mark and exclusion contract constants."""

import json
from pathlib import Path

_CONTRACT = json.loads(Path(__file__).with_name("mullvad_contract.json").read_text(encoding="utf-8"))
_PEER = _CONTRACT["peer"]

INTERFACE = _CONTRACT["interface"]
TUNNEL_TABLE = _CONTRACT["table"]
MARK_HEX = _CONTRACT["mark"]
CT_MARK_HEX = _CONTRACT["ctMark"]
EXCLUSION_CGROUP = _CONTRACT["exclusionCgroup"]
SETTINGS_VERSION = _CONTRACT["settingsVersion"]

PEER_PORT = _PEER["port"]
CLIENT4 = _PEER["clientIPv4"]
CLIENT6 = _PEER["clientIPv6"]
GATE4 = _PEER["gatewayIPv4"]
GATE6 = _PEER["gatewayIPv6"]
