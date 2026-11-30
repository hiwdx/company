#!/bin/sh
# Close the dedicated public Alpha app without removing its Machine or volume.
set -eu
umask 077
app=hiwd-company-alpha

machines() {
  flyctl machine list --json --app "$app"
}

inventory=$(machines)
# Ignore destroyed Machines and require at most one live entry, in Tokyo.
machine_id=$(printf '%s\n' "$inventory" | jq -r '
  (. // []) | map(select(.state != "destroyed"))
  | if length == 0 then ""
    elif length == 1 and .[0].region == "nrt" and (.[0].id | test("^[a-f0-9]+$")) then .[0].id
    else error("Unexpected Company machine inventory; inspect in Fly and close the app manually")
    end')
if [ -z "$machine_id" ]; then
  echo 'Company has no Machine to stop.'
  exit 0
fi

config_dir=$(mktemp -d)
config="$config_dir/machine.json"
trap 'rm -f "$config"; rmdir "$config_dir"' EXIT
flyctl machine cordon "$machine_id" --app "$app"
inventory=$(machines)
if ! printf '%s\n' "$inventory" | jq -e --arg id "$machine_id" '
    any(.[]; .id == $id and .state == "stopped")' >/dev/null; then
  flyctl machine stop "$machine_id" --app "$app" --signal SIGTERM --timeout 15 --wait-timeout 45s
fi

current=$(flyctl machine status "$machine_id" --app "$app" --display-config)
service_count=$(printf '%s\n' "$current" | jq -er '
  if type == "object" then (.services // []) | length else error("Invalid Machine config") end')
if [ "$service_count" -gt 0 ]; then
  printf '%s\n' "$current" | jq '.services = []' > "$config"
  flyctl machine update "$machine_id" --app "$app" \
    --machine-config "$config" --skip-start --skip-health-checks --yes
fi

inventory=$(machines)
printf '%s\n' "$inventory" | jq -e --arg id "$machine_id" '
  map(select(.state != "destroyed")) | length == 1 and .[0].id == $id and .[0].state == "stopped"' >/dev/null
flyctl machine status "$machine_id" --app "$app" --display-config |
  jq -e 'type == "object" and ((.services // []) == [])' >/dev/null
echo "Company Machine $machine_id is stopped and has no public services."
