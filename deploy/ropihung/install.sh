#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
runtime="$HOME/.local/libexec/roland777"
store="$HOME/.local/share/roland777"
config="$HOME/.config/roland777"
units="$HOME/.config/systemd/user"
for program in git ssh bwrap flock curl python3 systemctl; do command -v "$program" >/dev/null; done
test -s "$config/deploy_key"
test -s "$config/known_hosts"
mkdir -p "$units"
install -d -m 0700 "$runtime" "$store" "$store/releases" "$store/venvs" "$store/backups" "$store/data"
install -m 0700 deploy.sh sandbox.sh "$runtime/"
install -m 0600 roland777.service roland777-deploy.service roland777-deploy.timer \
    roland777-market-scan.service roland777-market-scan.timer "$units/"
systemctl --user daemon-reload
systemctl --user start roland777-deploy.service
systemctl --user enable roland777.service
systemctl --user enable --now roland777-deploy.timer
systemctl --user enable --now roland777-market-scan.timer
systemctl --user restart roland777-market-scan.timer
