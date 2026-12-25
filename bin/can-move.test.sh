#!/usr/bin/env bash
# can-move.test.sh [path to can-move]: builds throwaway repos and checks the verdict on each. Last line PASS or FAIL.
set -uo pipefail
C="${1:-$(dirname "$(readlink -f "$0")")/can-move}"
D="$(mktemp -d)"; trap 'rm -rf "$D"' EXIT
g() { git -c user.name=t -c user.email=t@t -c init.defaultBranch=main "$@" >/dev/null 2>&1; }
fail=0
want() { # want <verdict> <folder> <what>
  got="$("$C" "$2" "$D/roots" 2>/dev/null | tail -1)"
  if [ "$got" = "$1" ]; then echo "ok   $3"; else echo "FAIL $3: wanted $1, got $got"; fail=1; fi
}
mkdir -p "$D/roots"
# a remote, and a clone with everything pushed
g init --bare "$D/remote.git"
g clone "$D/remote.git" "$D/roots/pushed"; (cd "$D/roots/pushed" && echo a > a && g add a && g commit -m a && g push origin HEAD)
want MOVE-OK "$D/roots/pushed" "repo with everything pushed"
# a commit no remote has
g clone "$D/remote.git" "$D/roots/unpushed"; (cd "$D/roots/unpushed" && echo b > b && g add b && g commit -m b)
want DO-NOT-MOVE "$D/roots/unpushed" "repo with a commit no remote has"
# a plain folder inside that repo is not that repo (the 2 Dec bug: every folder under a workspace repo was refused)
mkdir -p "$D/roots/unpushed/plain/sub"; echo x > "$D/roots/unpushed/plain/sub/x"
want MOVE-OK "$D/roots/unpushed/plain" "plain folder inside a repo that has unpushed commits"
# a store with a worktree outside it (the 1 Dec break)
g clone "$D/remote.git" "$D/roots/store"; g -C "$D/roots/store" worktree add -b wt "$D/roots/wt"
want DO-NOT-MOVE "$D/roots/store" "repo that stores a worktree living elsewhere"
# the linked worktree itself: clean moves, dirty doesn't
g -C "$D/roots/wt" push origin wt
want MOVE-OK "$D/roots/wt" "clean linked worktree"
echo dirty > "$D/roots/wt/dirty"
want DO-NOT-MOVE "$D/roots/wt" "linked worktree with an uncommitted file"
# a bare repo holding a branch no remote has
g clone --bare "$D/remote.git" "$D/roots/bare.git"; g -C "$D/roots/bare.git" remote add up "$D/remote.git"; g -C "$D/roots/bare.git" fetch up
g -C "$D/roots/unpushed" push "$D/roots/bare.git" HEAD:refs/heads/only-here
want DO-NOT-MOVE "$D/roots/bare.git" "bare repo with a branch no remote has"
# a home folder: a repo that points in counts, but the folders macOS guards are never opened (a look in ~/Music opens a pop-up)
export HOME="$D/home"; mkdir -p "$HOME/Music/m" "$HOME/code"; g clone "$D/remote.git" "$HOME/mine"
echo "gitdir: $HOME/mine/.git/modules/x" > "$HOME/Music/m/.git"
got="$("$C" "$HOME/mine" "$HOME" 2>/dev/null | tail -1)"; [ "$got" = MOVE-OK ] && echo "ok   ~/Music is not searched" || { echo "FAIL ~/Music was searched: $got"; fail=1; }
echo "gitdir: $HOME/mine/.git/modules/x" > "$HOME/code/.git"
got="$("$C" "$HOME/mine" "$HOME" 2>/dev/null | tail -1)"; [ "$got" = DO-NOT-MOVE ] && echo "ok   the rest of the home folder is" || { echo "FAIL ~/code was not searched: $got"; fail=1; }
[ "$fail" = 0 ] && echo PASS || { echo FAIL; exit 1; }
