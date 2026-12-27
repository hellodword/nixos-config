# Bash completion for the unified `net` operator CLI.

_net_read_public_json() {
  local query="$1"
  local status_file="/run/site-network-policy/public-status.json"
  [[ -r "$status_file" ]] || return 1
  python3 -Es - "$status_file" "$query" <<'PY' 2>/dev/null
import json
from pathlib import Path
import sys

try:
    data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
except Exception:
    raise SystemExit(1)

query = sys.argv[2]
purposes = data.get("purposes")
if not isinstance(purposes, dict):
    raise SystemExit(1)

if query == "purposes":
    for name in sorted(purposes):
        print(name)
elif query == "pinned":
    for name, info in sorted(purposes.items()):
        if isinstance(info, dict) and info.get("pinned"):
            print(name)
elif query.startswith("exits:"):
    target = query.split(":", 1)[1]
    info = purposes.get(target)
    if isinstance(info, dict):
        for exit_name in info.get("exits") or []:
            print(exit_name)
PY
}

_net_purposes() {
  local dynamic
  if dynamic="$(_net_read_public_json purposes)" && [[ -n "$dynamic" ]]; then
    printf '%s\n' "$dynamic"
    return 0
  fi
  if [[ -r /etc/site-network/purposes.txt ]]; then
    cat /etc/site-network/purposes.txt
    return 0
  fi
  printf '%s\n' proxy hideme downloads cryptocurrency ai payment giffgaff linuxdo streaming apns social tiktok google microsoft apple
}

_net_delegate_command() {
  local offset="$1"
  local cur="${COMP_WORDS[COMP_CWORD]}"
  if declare -F _command_offset >/dev/null 2>&1; then
    _command_offset "$offset"
    return 0
  fi
  if ((COMP_CWORD == offset)); then
    mapfile -t COMPREPLY < <(compgen -c -- "$cur")
  else
    mapfile -t COMPREPLY < <(compgen -f -- "$cur")
  fi
}

_net_complete() {
  local cur="${COMP_WORDS[COMP_CWORD]}"
  local prev=""
  if ((COMP_CWORD > 0)); then
    prev="${COMP_WORDS[COMP_CWORD - 1]}"
  fi

  local subcommands="status protect lock direct trace watch exit dns check apply ipv6 logs"
  if ((COMP_CWORD == 1)); then
    mapfile -t COMPREPLY < <(compgen -W "$subcommands --help -h" -- "$cur")
    return 0
  fi

  local sub="${COMP_WORDS[1]}"
  case "$sub" in
    status)
      mapfile -t COMPREPLY < <(compgen -W "--json --waybar --help -h" -- "$cur")
      ;;
    protect|lock|check|apply)
      mapfile -t COMPREPLY < <(compgen -W "--help -h" -- "$cur")
      ;;
    direct)
      if ((COMP_CWORD == 2)) && [[ "$cur" != -* ]]; then
        mapfile -t COMPREPLY < <(compgen -W "dns" -- "$cur")
        local cmds=()
        mapfile -t cmds < <(compgen -c -- "$cur")
        COMPREPLY+=("${cmds[@]}")
        return 0
      fi
      if [[ "${COMP_WORDS[2]:-}" == "dns" ]]; then
        if ((COMP_CWORD == 3)); then
          mapfile -t COMPREPLY < <(compgen -W "show set reset --help -h" -- "$cur")
        elif [[ "${COMP_WORDS[3]:-}" == "set" ]]; then
          mapfile -t COMPREPLY < <(compgen -W "https://120.53.53.53/dns-query https://223.5.5.5/dns-query tls://120.53.53.53 tls://223.5.5.5 tls://1.1.1.1 https://1.1.1.1/dns-query" -- "$cur")
        fi
        return 0
      fi
      local idx=2
      while ((idx < COMP_CWORD)); do
        case "${COMP_WORDS[idx]}" in
          --dns)
            if ((idx + 1 == COMP_CWORD)); then
              mapfile -t COMPREPLY < <(compgen -W "https://120.53.53.53/dns-query https://223.5.5.5/dns-query tls://1.1.1.1 https://1.1.1.1/dns-query" -- "$cur")
              return 0
            fi
            ((idx += 2))
            ;;
          --)
            ((idx += 1))
            _net_delegate_command "$idx"
            return 0
            ;;
          -h|--help)
            return 0
            ;;
          -*)
            ((idx += 1))
            ;;
          *)
            _net_delegate_command "$idx"
            return 0
            ;;
        esac
      done
      if [[ "$cur" == -* ]]; then
        mapfile -t COMPREPLY < <(compgen -W "--dns -- --help -h" -- "$cur")
      else
        _net_delegate_command "$COMP_CWORD"
      fi
      ;;
    trace)
      if [[ "$cur" == -* ]]; then
        mapfile -t COMPREPLY < <(compgen -W "--connect --help -h" -- "$cur")
      fi
      ;;
    watch)
      if [[ "$cur" == -* ]]; then
        mapfile -t COMPREPLY < <(compgen -W "--once --interval --help -h" -- "$cur")
      elif [[ "$prev" != "--interval" ]]; then
        mapfile -t COMPREPLY < <(compgen -W "$(_net_purposes)" -- "$cur")
      fi
      ;;
    exit)
      if ((COMP_CWORD == 2)); then
        mapfile -t COMPREPLY < <(compgen -W "status set reset --help -h" -- "$cur")
        return 0
      fi
      case "${COMP_WORDS[2]}" in
        set)
          if ((COMP_CWORD == 3)); then
            mapfile -t COMPREPLY < <(compgen -W "$(_net_purposes)" -- "$cur")
          elif ((COMP_CWORD == 4)); then
            local exits
            exits="$(_net_read_public_json "exits:${COMP_WORDS[3]}")" || true
            mapfile -t COMPREPLY < <(compgen -W "$exits" -- "$cur")
          fi
          ;;
        reset)
          if ((COMP_CWORD == 3)); then
            local pinned
            pinned="$(_net_read_public_json pinned)" || true
            if [[ -z "$pinned" ]]; then
              pinned="$(_net_purposes)"
            fi
            mapfile -t COMPREPLY < <(compgen -W "$pinned all" -- "$cur")
          fi
          ;;
      esac
      ;;
    dns)
      if ((COMP_CWORD == 2)); then
        mapfile -t COMPREPLY < <(compgen -W "status flush --help -h" -- "$cur")
      fi
      ;;
    ipv6)
      if ((COMP_CWORD == 2)); then
        mapfile -t COMPREPLY < <(compgen -W "status on underlay off --help -h" -- "$cur")
      fi
      ;;
    logs)
      if [[ "$prev" == "-n" || "$prev" == "--lines" ]]; then
        mapfile -t COMPREPLY < <(compgen -W "50 80 200 500" -- "$cur")
      elif [[ "$cur" == -* ]]; then
        mapfile -t COMPREPLY < <(compgen -W "-f --follow -n --lines --help -h" -- "$cur")
      elif ((COMP_CWORD == 2)); then
        mapfile -t COMPREPLY < <(compgen -W "all dns proxy tunnel -f --follow -n --lines --help -h" -- "$cur")
      fi
      ;;
  esac
}

complete -F _net_complete net
