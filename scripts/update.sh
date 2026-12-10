#!/bin/bash
# Safe update: fetch the new code, test it in a separate folder BEFORE the live one
# changes (the web server serves straight from the live folder), apply it, verify the system is healthy, and roll back automatically if not.
#
#   netmon update            update now
#   netmon update --check    show what would change, change nothing
#
# Refuses to run if you have uncommitted changes (so a rollback can never lose work).
set -uo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${NETMON_PY:-$APP_DIR/.venv/bin/python}"
cd "$APP_DIR" || exit 1
die() { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }
say() { printf '\033[1;36m==> %s\033[0m\n' "$*"; }

branch="$(git symbolic-ref --short -q HEAD)" || die "Not on a branch (detached HEAD); nothing was changed."
[ -z "$(git status --porcelain)" ] || die "You have uncommitted changes; commit or stash them first. Nothing was changed."
git fetch -q origin || die "Could not reach GitHub; nothing was changed."
upstream="origin/$branch"
git rev-parse --verify -q "$upstream" >/dev/null || die "No $upstream to update from."
before="$(git rev-parse HEAD)"
if [ "$before" = "$(git rev-parse "$upstream")" ]; then echo "Already up to date ($(git rev-parse --short HEAD))."; exit 0; fi
if ! git merge-base --is-ancestor "$before" "$upstream"; then die "Local history has diverged from $upstream; resolve that by hand. Nothing was changed."; fi

say "Changes available"
git log --oneline "$before..$upstream"
[ "${1:-}" = "--check" ] && { echo; echo "(--check: nothing applied)"; exit 0; }

# Re-install the previous version so the running system matches the code again.
rollback() {
  printf '\033[33mRolling back to %s...\033[0m\n' "$(git rev-parse --short "$before")" >&2
  git reset -q --hard "$before"
  ./install.sh --no-system >/dev/null 2>&1
}

# Self-improve records a fingerprint of its gate files. If it was on, healthy and matching before this update, and a person (a terminal,
# not the automatic deploy) is updating, re-record it afterwards so merging a change to those files does not need `selfimprove on` again.
si_rerecord=0
[ -t 0 ] && "$PY" src/selfimprove.py fingerprint-ok >/dev/null 2>&1 && si_rerecord=1

say "Backing up first"
[ "${UPDATE_NO_APPLY:-0}" = 1 ] || BACKUP_KIND=update ./scripts/backup.sh >/dev/null 2>&1 || echo "(backup skipped or failed; continuing)"

# The new version is checked out and tested here, so nothing in the live folder changes until it has passed.
target="$(git rev-parse "$upstream")"
stage="$(mktemp -d)" || die "Could not create a temporary folder; nothing was changed."
cleanup() { cd "$APP_DIR" && { git worktree remove --force "$stage/new" >/dev/null 2>&1; rm -rf "$stage"; git worktree prune; }; }
trap cleanup EXIT
git worktree add -q --detach "$stage/new" "$target" || die "Could not check out the new version; nothing was changed."

say "Testing the new version before applying it"
cd "$stage/new" || die "Could not enter the temporary folder; nothing was changed."
[ "${UPDATE_SKIP_PIP:-0}" = 1 ] || "$PY" -m pip install -q -r requirements.txt -r requirements-dev.txt 2>&1 | tail -1
"$PY" -m compileall -q src scripts || die "Update rejected: the new code does not compile. Nothing was applied."
conf="${NETMON_CONF:-$APP_DIR/netmon.conf}"
[ -f "$conf" ] || conf=""
"$PY" src/configcheck.py ${conf:+"$conf"} || die "Update rejected: your netmon.conf has errors (see above). Nothing was applied."
if ! tests_out="$("$PY" -m pytest -x -q 2>&1)"; then echo "$tests_out" | tail -15; die "Update rejected: the new version failed its own tests. Nothing was applied."; fi
[ "${UPDATE_NO_APPLY:-0}" = 1 ] && { echo "Self-tests passed (UPDATE_NO_APPLY: not applied)."; exit 0; }
cd "$APP_DIR" || die "Could not return to $APP_DIR; nothing was changed."

# The tests take minutes: make sure the live folder was not touched meanwhile.
[ "$(git rev-parse HEAD)" = "$before" ] && [ "$(git symbolic-ref --short -q HEAD)" = "$branch" ] && [ -z "$(git status --porcelain)" ] \
  || die "The live folder changed while testing; nothing was applied. Run the update again."
git merge -q --ff-only "$target" || die "Fast-forward failed; nothing was changed."

say "Applying"
# Mark the restart on the Timeline and the Graphs page, so a blip at this moment is read as the update, not a real drop.
"$PY" src/events.py record maintenance "Monitor updated" "The monitor was updated and its services restarted (a manual update or a self-improvement deploy). A gap or blip right here is the update, not a real drop." info >/dev/null 2>&1 || true
./install.sh --no-system >/dev/null 2>&1 || { rollback; die "install.sh failed; rolled back."; }

say "Verifying (up to $(( ${UPDATE_VERIFY_TRIES:-18} * ${UPDATE_VERIFY_SLEEP:-5} )) s)"
healthy=0
for _ in $(seq 1 "${UPDATE_VERIFY_TRIES:-18}"); do
  sleep "${UPDATE_VERIFY_SLEEP:-5}"
  if ./bin/netmon doctor >/dev/null 2>&1; then healthy=1; break; fi
done
if [ "$healthy" != 1 ]; then
  echo; ./bin/netmon doctor || true
  rollback
  die "The system was not healthy after the update, so it was rolled back to the previous version."
fi
[ "$si_rerecord" = 1 ] && "$PY" src/selfimprove.py rerecord >/dev/null 2>&1 && echo "Self-improve gate fingerprint re-recorded."
echo "Updated: $(git rev-parse --short "$before") -> $(git rev-parse --short HEAD). All checks pass."
