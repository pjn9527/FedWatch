#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
cd -- "$repo"
timer=$(systemd-escape --path --template=fedwatch-hourly@.timer "$repo")
service=${timer%.timer}.service
state_dir=$(dirname -- "$repo")
run_uid=${SUDO_UID:-$(id -u)}

sudo env FEDWATCH_STATE_DIR="$state_dir" docker compose build --build-arg "RUN_UID=$run_uid" collector
sudo install -m 0644 deploy/fedwatch-hourly@.service deploy/fedwatch-hourly@.timer /etc/systemd/system/
sudo systemctl daemon-reload
already_active=0
if systemctl is-active --quiet "$timer"; then
    already_active=1
fi
previous_start=$(systemctl show --property=ExecMainStartTimestampMonotonic --value "$service")
since=$(date '+%Y-%m-%d %H:%M:%S')
sudo systemctl enable --now "$timer"
systemctl list-timers --all --no-pager "$timer"
printf 'Service log: sudo journalctl --no-pager -u %q -n 100\n' "$service"

if (( already_active )); then
    last_result=$(systemctl show --property=Result --value "$service")
    printf 'Existing timer is active. Last service result: %s\n' "$last_result"
    test "$last_result" = success
    exit
fi

printf 'Waiting for the first timer-triggered collection...\n'
deadline=$((SECONDS + 600))
while (( SECONDS < deadline )); do
    started=$(systemctl show --property=ExecMainStartTimestampMonotonic --value "$service")
    status=$(systemctl show --property=ActiveState --value "$service")
    if [[ -n $started && $started != 0 && $started != "$previous_start" && ( $status == inactive || $status == failed ) ]]; then
        break
    fi
    sleep 2
done
if (( SECONDS >= deadline )); then
    printf 'First automatic run has not been verified. Check the service log above.\n' >&2
    exit 1
fi
sudo journalctl --no-pager --since "$since" -u "$service" -o cat |
    awk '/SQLite 已保存 #[0-9]+/ { print; saved++ }
         /\[ERROR\]/ { print }
         END { printf "SQLite saves in first automatic run: %d/8\n", saved; exit (saved != 8) }'
test "$(systemctl show --property=Result --value "$service")" = success
systemctl list-timers --all --no-pager "$timer"
