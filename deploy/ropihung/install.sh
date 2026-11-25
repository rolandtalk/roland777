#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
runtime="$HOME/.local/libexec/denny777"
store="$HOME/.local/share/denny777"
config="$HOME/.config/denny777"
units="$HOME/.config/systemd/user"
for program in git ssh bwrap flock curl python3 systemctl; do command -v "$program" >/dev/null; done
test -s "$config/deploy_key"
test -s "$config/known_hosts"
mkdir -p "$units"
install -d -m 0700 "$runtime" "$store" "$store/releases" "$store/venvs" "$store/backups" "$store/data"
install -m 0700 deploy.sh sandbox.sh "$runtime/"
install -m 0600 denny777.service denny777-deploy.service denny777-deploy.timer \
    denny777-market-scan.service denny777-market-scan.timer "$units/"
systemctl --user daemon-reload
systemctl --user start denny777-deploy.service
systemctl --user enable denny777.service
systemctl --user enable --now denny777-deploy.timer
systemctl --user enable --now denny777-market-scan.timer
systemctl --user restart denny777-market-scan.timer
