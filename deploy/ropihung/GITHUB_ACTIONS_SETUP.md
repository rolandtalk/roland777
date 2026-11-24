# GitHub Actions deployment

The Raspberry Pi currently checks `main` every two minutes with
`denny777-deploy.timer`. The workflow in `.github/workflows/deploy.yml` changes
this to a push-triggered deployment using a repository-scoped self-hosted
runner on the Pi. The polling timer stays enabled until the first Actions
deployment passes its `/healthz` revision check; that successful run disables
the timer automatically.

## One-time runner setup on the Pi

1. In `dennyroland/Denny777`, open **Settings → Actions → Runners → New
   self-hosted runner**, select **Linux** and **ARM64**, and follow GitHub's
   current download and checksum commands. Runner download URLs and one-time
   registration tokens expire, so use the values shown on that page.
2. Run the downloaded runner as the same Linux account that owns the existing
   `~/.config/denny777` and `~/.local/share/denny777` deployment directories.
   Configure it with the repository URL and these labels:
   `self-hosted,linux,ARM64,denny777`.
3. Install and start the runner as a service for that account. The account must
   have its systemd user manager available (the existing deployment already
   uses `systemctl --user`). Do not paste the one-time runner token into chat,
   a commit, or a repository secret.
4. Push a commit to `main`, then check **Actions → Deploy Denny777**. A green
   run confirms the Pi served the revision. The workflow disables the old
   two-minute deployment timer after that check succeeds.

The scheduled market-scan timers are separate and are not changed by this
workflow.

