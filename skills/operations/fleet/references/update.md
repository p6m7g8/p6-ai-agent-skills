# Updating the fleet's own code

Off unless the realm config has `"update": true`. Then the scaler starts `python3 -B bin/fleet-update REALM
--running SHA` every 15 minutes, detached, output in `update.log`. By hand, the same command without `--running`
updates now, even with `update` off. It uses `update.run` in the state folder, never a `*.lock`.
Refused, no change: not a git checkout, tracked files changed, not on the `origin/HEAD` branch, local commits,
another realm up without `update`. Steps: fetch; try the new commit in a temporary worktree; if the fleet is up it
needs `bin/fleet restart --help` or nothing moves (`fleet down`, update by hand, `fleet up`); fast-forward only;
if up, run the new `restart` (up to 20 minutes). A fleet that is down is never started.
Way back: a failed restart resets a clean checkout to the old commit, then tries the old `restart` once if the
fleet is down. The failed commit goes to `update.json`; it is not retried by itself if the fleet went down. A fleet
a person took down is not brought back. Whether another realm runs the new commit cannot be told: check by hand.
