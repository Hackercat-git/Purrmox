#!/bin/bash
# Run on the Proxmox host. Writes the CPU temperature and (with --updates) the number of pending apt
# upgrades per running container to /var/lib/purrmox/host_facts.json inside the Purrmox container.
# Usage: pve-host-facts.sh <purrmox-ctid> [--updates]
# Cron example:
#   */5 * * * * root /usr/local/bin/pve-host-facts.sh 120
#   30 5 * * *  root /usr/local/bin/pve-host-facts.sh 120 --updates
set -u

CT="${1:?container id of Purrmox}"
STATE=/var/lib/purrmox-facts
mkdir -p "$STATE"

if [ "${2:-}" = "--updates" ]; then
    : > "$STATE/updates.new"
    for id in $(pct list | awk 'NR>1 && $2=="running" {print $1}'); do
        count=$(timeout 300 pct exec "$id" -- sh -c 'command -v apt-get >/dev/null || exit 0
            apt-get update -qq >/dev/null 2>&1
            apt-get -s upgrade 2>/dev/null | grep -c "^Inst"' </dev/null 2>/dev/null)
        case "$count" in
            '' | *[!0-9]*) ;;
            *) echo "$id $count" >> "$STATE/updates.new" ;;
        esac
    done
    mv "$STATE/updates.new" "$STATE/updates"
    date +%s > "$STATE/updates_ts"
fi

temp=""
for dir in /sys/class/hwmon/hwmon*; do
    case "$(cat "$dir/name" 2>/dev/null)" in
        k10temp | coretemp | cpu_thermal)
            raw=$(cat "$dir"/temp*_input 2>/dev/null | sort -n | tail -n 1)
            [ -n "$raw" ] && temp=$((raw / 1000))
            ;;
    esac
done

updates=$(awk '{printf "%s\"%s\": %s", (NR > 1 ? ", " : ""), $1, $2}' "$STATE/updates" 2>/dev/null)
updates_ts=$(cat "$STATE/updates_ts" 2>/dev/null || echo null)
temps=""
[ -n "$temp" ] && temps="\"$(hostname -s)\": $temp"

printf '{"ts": %s, "temps": {%s}, "updates": {%s}, "updates_ts": %s}\n' \
    "$(date +%s)" "$temps" "$updates" "$updates_ts" > "$STATE/facts.json"
pct push "$CT" "$STATE/facts.json" /var/lib/purrmox/host_facts.json --perms 0644
