# siso-gh-hub

One GitHub login may make 5,000 REST calls an hour, over every machine and agent that uses it. The hub is a small program on
`127.0.0.1` that all agents of a machine ask instead, so GitHub is asked once.

| What it does | Why it is cheaper |
|---|---|
| Asks "changed since?" (ETag) | GitHub answers 304, and a 304 costs nothing |
| Twenty agents, one question at the same moment | one call; all twenty get its answer |
| `batch-prs` | up to 25 pull requests with checks and reviews for 1 GraphQL point |
| Pays from a GitHub App where there is one | an App has its own 5,000 an hour, 12,500 at most |

A stored body goes out only after GitHub said 304 to that very question. The one exception is `git/trees/<sha>` and
`git/blobs/<sha>` with the full 40 letters: that name is a hash of the content, so it is asked once and never again.
`commits/<sha>` is still asked, because its comment count, signature verdict and author's profile can change; a 304 is free.

For the head of a branch, `git ls-remote <url> refs/heads/main` makes no API call at all.

Measured on 25 Dec 2026, live: 20 agents, 3 rounds of 4 questions (three `gh api`, one `gh pr view`), 240 `gh` calls through
`siso-gh-route.sh`. 14 were paid: 17 times fewer. All 60 outputs were the same. What you save depends on how often agents
ask the same thing; a question nobody repeats still costs one call.

## Use

Replace `acme` and `app` with your repository owner and name.

```sh
siso-gh-hub exec gh pr view 12 -R acme/app     # gh, through the hub
siso-gh-hub batch-prs --table acme/app#796 acme/app#797
siso-gh-hub get /repos/acme/app/pulls/797
siso-gh-hub status                                          # what is left, and what it saved
```

It starts by itself and leaves after an idle hour. State is in `~/.cache/siso-gh-hub`; deleting it is safe.

## Turn it on for every agent on a machine

`siso-gh-route.sh` (in the `siso` repository, installed as `gh` on the laptop and the Mini) already sends safe reads to a command
of your choice. Link the hub, and make it that command:

```sh
ln -s ~/Projects/siso-omarchy/bin/siso-gh-hub ~/Projects/siso-omarchy/bin/siso-gh-app-init ~/.local/bin/
echo 'acme ~/.local/bin/siso-gh-hub exec' >> ~/.config/siso-stack/gh-routes
```

The first line for an owner wins, so replace a line that is already there. Use the path of that machine's own checkout.
Off again: remove the line. For one call: `SISO_GH_ROUTE=off gh ...`.

## Add an App

```sh
siso-gh-app-init --owner acme        # two clicks in the browser: Create, Install
siso-gh-hub stop                         # the next call starts it again, with the App
```

Run it on the machine whose browser is signed in to GitHub. The App can only read. Its key stays in `~/.config/siso/gh-apps/`,
readable by you alone; `chmod` it wider and the hub refuses it. Apps made by `siso-gh-app-setup` are used too.

`--job` makes an App for one kind of work, with only the permissions that needs. All of them can only read.

| `--job` | reads |
|---|---|
| none, or your own words | all of the below, and contents |
| `ci-read` | actions, runners (administration), checks, statuses |
| `pr-hub` | pull requests, checks, statuses |
| `agent-ro` | contents, issues, pull requests |

The hub lets an App pay only for reads its permissions cover, and for GraphQL only an App that has them all.

**One App per owner is the normal case.** GitHub's terms (section H) say: "You may not share API tokens to exceed GitHub's rate
limitations." A second App for the same owner therefore asks for `--job`: what separate work it does. The jobs above do not
make a row of Apps fine by themselves: where two of them may read the same thing, the hub uses the one with more left. Do not
make them for quota alone.

## Who pays

1. The App of the repository's owner with the most left, down to its last 50.
2. The login, down to its last 200. Those are kept for merges and other writes.
3. Nobody: the hub answers 429 and says when to come back.

GitHub also has limits by the minute, and the hub stays under them so that nobody meets them: 100 calls at once (it uses 50),
900 REST and 2,000 GraphQL points (reads use half, so a write always has room), 80 writes a minute and 500 an hour. A call
waits up to a minute for room; after that it gets a 429 that says when to come back.

If GitHub still says "secondary rate limit", reads and writes both stop for as long as it asks: `retry-after`, or the reset, or a
minute that doubles each time. Another token is not tried: GitHub may ban whoever carries on.
What an App may not see (401, 403, 404) is asked again with the login.

## Limits

- **GraphQL has no ETag.** `gh pr view`, `pr list` and `pr checks` use it, so they save only when asked at the same moment, or
  through `batch-prs`. `gh api repos/...` saves most.
- **`siso-gh-route.sh` repeats a failed call on the login**, a 429 of the hub too. So behind it the last 200 are not protected.
- `batch-prs` reads the first 100 checks of a pull request; `checks_complete` is false when there are more. `rollup` counts all.
- Whether an ETag survives an App token's hourly renewal is not tested. If it does not, each question is paid once more an hour.
- The hub counts its own calls only. Other machines, and `gh` calls that do not go through it, use the same limits unseen.
- No App has been made with `siso-gh-app-init` on the real GitHub yet, only on the fake one in the tests.

## Safety

- It listens on `127.0.0.1` and a socket only you can open. Any other address is refused without `--allow-non-loopback`.
- Every call needs a token. `hub.key` can only read; writes need the login that `gh` has. Any other token is used for its own
  caller only, and its answers are kept apart.
- GitHub tokens are never written to disk, printed or logged. Stored answers are readable by you alone.

## Blood

`blood/` works out the same cache keys as `keys.py`, for the check of the whole store (`siso-gh-hub gc`). `keys` has `caps: []`; `cli` around it
has standard input and output, nothing else. It is optional: without it Python does the work, as on Intel Macs. To use it:

```sh
cd tools/gh_hub/blood && blood check && blood test && blood build ghkey_cli.main -o ~/.local/bin/siso-ghkey
```

Built with Blood 0.0.23 on Linux x86-64: 100,000 entries took 4.1 s, and 15 s in Python, byte for byte the same.

## Tests

`python3 tools/gh_hub/test_gh_hub.py` runs against a GitHub made in the test, with no live call.
