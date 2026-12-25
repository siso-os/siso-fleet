"""Files a partial checkout leaves off the disk.

`git sparse-checkout` keeps a checkout small. siso's had 2,663 of its 13,572 code files on disk, so search said "0
results" for code that existed, and agents wrote it again (23 Dec 2026). Every index run copies the code such a checkout
leaves out from Git into `absent/<repo>` beside the index. Readers look there when the checkout has no such file.
"""
import json, os, shutil, subprocess
from . import config, filters


def folder(con, repo):
    db = con.execute('PRAGMA database_list').fetchone()[2] or config.db_path()
    return os.path.join(os.path.dirname(db), 'absent', repo)


def left_out(root):
    """{relpath: blob id} of the tracked files `root` leaves off the disk on purpose. A deleted file is not one."""
    git = config._checkout(root)[1]
    if not git or not os.path.exists(os.path.join(git, 'info', 'sparse-checkout')):
        return {}
    r = subprocess.run(['git', '-C', root, 'ls-files', '-t', '-s', '-z'], capture_output=True, timeout=60,
                       env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})
    out = {}
    for entry in r.stdout.decode('utf-8', 'surrogateescape').split('\0'):
        if entry.startswith('S '):   # "S <mode> <blob> <stage>\t<path>"
            head, rel = entry.split('\t', 1)
            out[rel] = head.split()[2]
    return out


def _download(root, blobs):
    """In a clone that fetches file contents on demand, ask for all of `blobs` at once: one by one is a trip each."""
    git, env = ['git', '-C', root], {**os.environ, 'GIT_NO_LAZY_FETCH': '1', 'GIT_TERMINAL_PROMPT': '0'}
    if subprocess.run(git + ['config', '--get', 'remote.origin.promisor'], capture_output=True, text=True, timeout=10,
                      env=env).stdout.strip() != 'true':
        return
    # What is here, not what is missing: Git before 2.45 gives up at the first object it lacks.
    here = set(subprocess.run(git + ['cat-file', '--batch-all-objects', '--unordered', '--batch-check=%(objectname)'],
                              text=True, capture_output=True, timeout=120, env=env).stdout.split())
    need = [blob for blob in blobs if blob not in here]
    if need:
        subprocess.run(git + ['-c', 'fetch.negotiationAlgorithm=noop', 'fetch', 'origin', '--no-tags', '--no-write-fetch-head',
                              '--recurse-submodules=no', '--filter=blob:none', '--stdin'], input='\n'.join(need) + '\n',
                       text=True, capture_output=True, timeout=300, env=env)


def sync(con, repo, root, names):
    """Bring `absent/<repo>` up to date for the files in `names`. -> {relpath: its path there}."""
    place = folder(con, repo)
    listed = place + '.json'
    try:
        with open(listed, encoding='utf-8') as f:
            have = json.load(f)
    except (OSError, ValueError):
        have = {}
    names = set(names)
    want = {rel: blob for rel, blob in left_out(root).items() if rel in names and filters.is_code(rel)}
    if want != have:
        new = [rel for rel in want if have.get(rel) != want[rel]]
        for rel in have.keys() - want.keys():
            try:
                os.remove(os.path.join(place, rel))
            except OSError:
                pass
        done = True
        if new:
            os.makedirs(place, exist_ok=True)
            _download(root, sorted({want[rel] for rel in new}))
            done = subprocess.run(
                ['git', '-C', root, 'checkout-index', '-f', '-q', '-z', '--stdin', '--ignore-skip-worktree-bits',
                 '--prefix=' + place + '/'], input='\0'.join(new).encode('utf-8', 'surrogateescape'), timeout=300,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'GIT_NO_LAZY_FETCH': '1'}).returncode == 0
        if done:   # not all of them (offline, or main moved meanwhile): the next run tries again
            with open(listed + '.new', 'w', encoding='utf-8') as f:
                json.dump(want, f)
            os.replace(listed + '.new', listed)
    return {rel: os.path.join(place, rel) for rel in want}


def drop(con, repo):
    place = folder(con, repo)
    shutil.rmtree(place, ignore_errors=True)
    if os.path.exists(place + '.json'):
        os.remove(place + '.json')
