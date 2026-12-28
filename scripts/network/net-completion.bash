# Bash completion for the unified `net` operator CLI.

_net_read_public_json() {
  local status_file="/run/site-network-policy/public-status.json" jq_bin="@jq@"
  [[ -x "$jq_bin" ]] || jq_bin="jq"
  [[ -r "$status_file" ]] || return 1
  case "$1" in
    purposes) "$jq_bin" -r '.purposes | objects | keys[]' "$status_file" 2>/dev/null ;;
    pinned) "$jq_bin" -r '.purposes | objects | to_entries | sort_by(.key)[] | select((.value | type == "object") and ((.value.pinned // "") != "")) | .key' "$status_file" 2>/dev/null ;;
    exits:*) NET_PURPOSE="${1#exits:}" "$jq_bin" -r '.purposes | objects | .[env.NET_PURPOSE] | objects | .exits | arrays[]' "$status_file" 2>/dev/null ;;
  esac
}

_net_purposes() {
  local dynamic
  if dynamic="$(_net_read_public_json purposes)" && [[ -n "$dynamic" ]]; then
    printf '%s\n' "$dynamic"
  elif [[ -r /etc/site-network/purposes.txt ]]; then
    cat /etc/site-network/purposes.txt
  else
    printf '%s\n' proxy hideme downloads cryptocurrency ai payment giffgaff linuxdo streaming apns social tiktok google microsoft apple
  fi
}

_net_delegate_command() {
  local offset="$1" cur="${COMP_WORDS[COMP_CWORD]}"
  if declare -F _command_offset >/dev/null 2>&1; then
    _command_offset "$offset"
  elif ((COMP_CWORD == offset)); then
    mapfile -t COMPREPLY < <(compgen -c -- "$cur")
  else
    mapfile -t COMPREPLY < <(compgen -f -- "$cur")
  fi
}

_net_complete() {
  local cur="${COMP_WORDS[COMP_CWORD]}" prev=""
  ((COMP_CWORD > 0)) && prev="${COMP_WORDS[COMP_CWORD - 1]}"
  if ((COMP_CWORD == 1)); then
    mapfile -t COMPREPLY < <(compgen -W "status protect lock direct trace watch exit dns check apply ipv6 logs --help -h" -- "$cur")
    return 0
  fi
  case "${COMP_WORDS[1]}" in
    status) mapfile -t COMPREPLY < <(compgen -W "--json --waybar --help -h" -- "$cur") ;;
    protect|lock|check|apply) mapfile -t COMPREPLY < <(compgen -W "--help -h" -- "$cur") ;;
    direct)
      if ((COMP_CWORD == 2)); then
        if [[ "$cur" == -* ]]; then
          mapfile -t COMPREPLY < <(compgen -W "-- --help -h" -- "$cur")
        else
          local cmds=()
          mapfile -t COMPREPLY < <(compgen -W "dns" -- "$cur")
          mapfile -t cmds < <(compgen -c -- "$cur")
          COMPREPLY+=("${cmds[@]}")
        fi
      elif [[ "${COMP_WORDS[2]}" == "dns" ]]; then
        if ((COMP_CWORD == 3)); then
          mapfile -t COMPREPLY < <(compgen -W "show set reset --help -h" -- "$cur")
        elif [[ "${COMP_WORDS[3]:-}" == "set" ]]; then
          mapfile -t COMPREPLY < <(compgen -W "https://120.53.53.53/dns-query https://223.5.5.5/dns-query tls://120.53.53.53 tls://223.5.5.5 tls://1.1.1.1 https://1.1.1.1/dns-query" -- "$cur")
        fi
      elif [[ "${COMP_WORDS[2]}" == "--" ]]; then
        _net_delegate_command 3
      elif [[ "${COMP_WORDS[2]}" != -h && "${COMP_WORDS[2]}" != --help ]]; then
        _net_delegate_command 2
      fi
      ;;
    trace) [[ "$cur" == -* ]] && mapfile -t COMPREPLY < <(compgen -W "--connect --help -h" -- "$cur") ;;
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
      elif [[ "${COMP_WORDS[2]}" == "set" && "$COMP_CWORD" -eq 3 ]]; then
        mapfile -t COMPREPLY < <(compgen -W "$(_net_purposes)" -- "$cur")
      elif [[ "${COMP_WORDS[2]}" == "set" && "$COMP_CWORD" -eq 4 ]]; then
        mapfile -t COMPREPLY < <(compgen -W "$(_net_read_public_json "exits:${COMP_WORDS[3]}" || true)" -- "$cur")
      elif [[ "${COMP_WORDS[2]}" == "reset" && "$COMP_CWORD" -eq 3 ]]; then
        local pinned
        pinned="$(_net_read_public_json pinned || true)"
        mapfile -t COMPREPLY < <(compgen -W "${pinned:-$(_net_purposes)} all" -- "$cur")
      fi
      ;;
    dns) ((COMP_CWORD == 2)) && mapfile -t COMPREPLY < <(compgen -W "status flush --help -h" -- "$cur") ;;
    ipv6) ((COMP_CWORD == 2)) && mapfile -t COMPREPLY < <(compgen -W "status on underlay off --help -h" -- "$cur") ;;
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
