"""Keep desktop resources and route each selected launch action through its wrapper."""

from pathlib import Path
import re
import sys

output, original = map(Path, sys.argv[1:3])
commands = {}
for path in map(Path, sys.argv[3:]):
    wrapper = output / path
    if wrapper.is_file():
        commands[str(original / path)] = wrapper
        if path.parent == Path("bin") or path.name not in commands:
            commands[path.name] = wrapper


def replace(match):
    key, executable = match.groups()
    wrapper = commands.get(executable.strip('"'))
    if wrapper is None:
        return match.group(0)
    value = f'"{wrapper}"' if executable.startswith('"') else str(wrapper)
    return f"{key}={value}"


for pattern in ("share/applications/*.desktop", "etc/xdg/autostart/*.desktop", "share/dbus-1/services/*.service"):
    for descriptor in output.glob(pattern):
        text = descriptor.read_text()
        updated = re.sub(r'^(Exec|TryExec)=("[^"]+"|[^\s]+)', replace, text, flags=re.MULTILINE)
        if updated != text:
            descriptor.unlink()
            descriptor.write_text(updated)
