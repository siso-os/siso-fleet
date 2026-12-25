"""A client that names its Bedrock release in a file of its own (`tag` and `ref`), and lands its changes on its own machine.

Manual updates left one repo behind. The rollout now opens a change at the configured interval, and the repo's
agents check and land it. Only the pin file is read or written through GitHub. No code is copied to this machine."""
import base64, json, re
from datetime import datetime, timezone
from urllib.parse import quote

BRANCH = 'siso/bedrock-next'
LOOK_MIN = 30  # between two looks at one pin
SIGNED = '_Written by `siso-kit-rollout`._'


def order(tag): return tuple(int(n) for n in re.fullmatch(r'v(\d+)\.(\d+)\.(\d+)', tag).groups())


def moved(text, tag, sha):
    """The same file with only these two values changed."""
    for key, value in (('ref', sha), ('tag', tag)):
        text, n = re.subn(rf'("{key}"\s*:\s*")[^"]*"', lambda m: f'{m[1]}{value}"', text)
        if n != 1:
            raise ValueError(f'"{key}" stands {n} times in the pin, not once')
    json.loads(text)
    return text


def proven(lines):
    """The newest release that one of our own repos runs with a green main; None when there is none."""
    done = [h['tag'] for h in map(json.loads, lines) if h['step'] == 'done' and re.fullmatch(r'v\d+\.\d+\.\d+', h['tag'])]
    return max(done, key=order, default=None)


def body(engine, file, old, tag):
    return (f'Moves the Bedrock pin in `{file}` from {old} to [{tag}](https://github.com/{engine}/releases/tag/{tag}). Only `ref` and `tag` change. '
            f"Our own repos already run it. [What is new since {old}](https://github.com/{engine}/compare/{old}...{tag}).\n\n"
            '**For the agent that lands changes here:** run your own Bedrock check on this branch. If a newer rule finds something, mend it or record it '
            'the way your page on the pin says, on this branch or your own, then land it. If it should not land, close it and say why: '
            f'this release will not come again. Until then nothing here changes for you.\n\n{SIGNED}')


class Hub:
    """GitHub, for one repo. `gh` runs the command and gives what it printed."""

    def __init__(self, gh, repo): self.gh, self.repo = gh, repo

    def api(self, path, *more, repo=None): return json.loads(self.gh('gh', 'api', f'repos/{repo or self.repo}/{path}', *more) or 'null')

    def file(self, path, at):
        got = self.api(f'contents/{quote(path)}?ref={quote(at, safe="")}')
        return base64.b64decode(got['content']).decode(), got['sha']

    def pulls(self): return self.api(f'pulls?state=all&per_page=10&head={self.repo.split("/")[0]}:{BRANCH}')

    def commit(self, engine, tag): return self.api(f'commits/{tag}', repo=engine)['sha']

    def main(self): return self.api('git/ref/heads/main')['object']['sha']

    def branch(self, sha):
        """The branch at `sha`, made anew. Only called with no open pull request on it."""
        if self.api(f'git/matching-refs/heads/{BRANCH}'):
            self.gh('gh', 'api', '-X', 'DELETE', f'repos/{self.repo}/git/refs/heads/{BRANCH}')
        self.api('git/refs', '-f', f'ref=refs/heads/{BRANCH}', '-f', f'sha={sha}')

    def write(self, path, text, blob, title):
        self.api(f'contents/{quote(path)}', '-X', 'PUT', '-f', f'message={title}', '-f', f'content={base64.b64encode(text.encode()).decode()}',
                 '-f', f'sha={blob}', '-f', f'branch={BRANCH}')

    def open(self, title, words): return self.api('pulls', '-f', f'title={title}', '-f', f'body={words}', '-f', f'head={BRANCH}', '-f', 'base=main')['number']


def advance(hub, engine, pin, row, tag, now, minutes):
    """One look at one client's pin. `row` is what is remembered of it."""
    if row.get('looked') and minutes(row['looked'], now) < LOOK_MIN:
        return
    text, blob = hub.file(pin['file'], 'main')
    has = json.loads(text)['tag']
    row.update(has=has, step='has it', why='', looked=now)
    if not tag or order(tag) <= order(has):
        return
    pulls = hub.pulls()
    if waits := next((p for p in pulls if p['state'] == 'open'), None):  # theirs to land: nothing is changed under their hands
        row.update(step='open', pr=waits['number'], why=f"for {round(minutes(waits['created_at'], now) / 60)} h, with their agents")
        return
    last = pulls[0] if pulls else None
    if last and minutes(last['created_at'], now) < pin['every_hours'] * 60:
        row.update(step='resting', pr=last['number'])
        return
    if last and not last['merged_at'] and last['title'].endswith(f' {tag}'):
        row.update(step='refused', pr=last['number'], why=f'they closed it; the release after {tag} is offered')
        return
    title = f'Bedrock {has} to {tag}'
    new = moved(text, tag, hub.commit(engine, tag))
    hub.branch(hub.main())
    hub.write(pin['file'], new, blob, title)
    row.update(step='open', pr=hub.open(title, body(engine, pin['file'], has, tag)), why='opened now')


def tick(gh, conf, state, lines, minutes, Failed):
    """Every pin, one after the other. Returns what did not answer."""
    trouble, now = [], datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    tag = proven(lines) if conf.get('pins') else None
    for pin in conf.get('pins', []):
        try:
            advance(Hub(gh, pin['repo']), conf['engine'], pin, state.setdefault('pins', {}).setdefault(pin['repo'], {}), tag, now, minutes)
        except (Failed, ValueError, KeyError, TypeError) as e:
            trouble.append(f"{pin['repo']} pin: {type(e).__name__}: {e}"[:300])
    return trouble


def status(state):
    return [f"  {repo}: its own pin, {row.get('has', '?')}, {row.get('step', 'not looked at')}" + (f" #{row['pr']}" if row.get('pr') and row['step'] != 'has it' else '')
            + (f" ({row['why']})" if row.get('why') else '') for repo, row in state.get('pins', {}).items()]
