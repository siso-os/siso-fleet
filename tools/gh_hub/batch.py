"""Many pull requests in one GraphQL question: 25 of them cost one point, where `gh` or REST pays for each check and review."""
from __future__ import annotations

import json
import re

MOST = 25
REF = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100})#([1-9][0-9]{0,8})")
URL = re.compile(r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)(?:[/?#].*)?")
CHECKS = 100
FIELDS = """number title url state isDraft mergeable mergeStateStatus headRefName headRefOid baseRefName reviewDecision
autoMergeRequest { mergeMethod }
latestReviews(first: 20) { nodes { state author { login } } }
commits(last: 1) { nodes { commit { oid statusCheckRollup { state contexts(first: %d) { totalCount nodes {
  __typename ... on CheckRun { name status conclusion detailsUrl } ... on StatusContext { context state targetUrl } } } } } } }""" % CHECKS


def parse(ref: str) -> tuple[str, str, int]:
    found = REF.fullmatch(URL.sub(r"\1/\2#\3", ref.strip()))
    if not found:
        raise ValueError(f"not a pull request: {ref!r}. Write owner/repo#number")
    return found[1], found[2], int(found[3])


def question(refs) -> str:
    """One query, a repository named once however many of its pull requests are asked for. `parse` let only safe names through."""
    repos: dict = {}
    for place, (owner, repo, number) in enumerate(refs):
        repos.setdefault((owner, repo), []).append(f"p{place}: pullRequest(number: {number}) {{ ...pr }}")
    inner = "\n".join(f'r{at}: repository(owner: "{owner}", name: "{repo}") {{ {" ".join(asks)} }}' for at, ((owner, repo), asks) in enumerate(repos.items()))
    return f"query siso_batch_prs {{ rateLimit {{ cost remaining }}\n{inner} }}\nfragment pr on PullRequest {{ {FIELDS} }}"


def _check(node: dict) -> dict:
    if node["__typename"] == "CheckRun":
        return {"name": node["name"], "state": node["conclusion"] or node["status"], "url": node["detailsUrl"]}
    return {"name": node["context"], "state": node["state"], "url": node["targetUrl"]}


def row(ref, pr: dict | None, why: str = "") -> dict:
    name = f"{ref[0]}/{ref[1]}#{ref[2]}"
    if not pr:
        return {"ref": name, "error": why or "GitHub shows no such pull request to this login"}
    commit = (pr["commits"]["nodes"] or [{"commit": {}}])[0]["commit"]
    rollup = commit.get("statusCheckRollup") or {}
    contexts = rollup.get("contexts") or {"totalCount": 0, "nodes": []}
    return {
        "ref": name, "title": pr["title"], "url": pr["url"], "state": pr["state"], "draft": pr["isDraft"], "mergeable": pr["mergeable"],
        "merge_state": pr["mergeStateStatus"], "branch": pr["headRefName"], "head_sha": pr["headRefOid"], "base": pr["baseRefName"],
        "auto_merge": (pr["autoMergeRequest"] or {}).get("mergeMethod"), "review_decision": pr["reviewDecision"],
        "reviews": [{"by": (review["author"] or {}).get("login"), "state": review["state"]} for review in pr["latestReviews"]["nodes"]],
        # `rollup` covers every check. The list stops at 100, and says so.
        "rollup": rollup.get("state"), "checks_total": contexts["totalCount"], "checks_complete": contexts["totalCount"] <= len(contexts["nodes"]),
        "checks": [_check(node) for node in contexts["nodes"]],
    }


def run(hub, who, refs: list[str]) -> dict:
    """Rows in the order asked. Owners with an App are asked through it; all the rest share the login's question."""
    parsed = [parse(ref) for ref in refs]
    apps = {app.owner for app in hub.pool.apps}
    groups: dict = {}
    for ref in dict.fromkeys(parsed):
        owner = ref[0].lower()
        groups.setdefault(owner if owner in apps else "", []).append(ref)
    rows, asked, points = {}, 0, 0
    for owner, group in groups.items():
        for start in range(0, len(group), MOST):
            part = group[start:start + MOST]
            answer = hub.read(who, "/graphql", "", {"content-type": "application/json"}, json.dumps({"query": question(part)}).encode(), owner)
            hub.tally(answer)
            asked += answer.how != "joined"
            try:
                got = json.loads(answer.body)
            except ValueError:
                got = {}
            data = got.get("data") or {}
            points += (data.get("rateLimit") or {}).get("cost", 0)
            found = {place: pr for alias, repo in data.items() if alias[0] == "r" and alias != "rateLimit" and repo for place, pr in repo.items()}
            why = "" if data else f"GitHub answered {answer.status}: {got.get('message') or [e.get('message') for e in got.get('errors') or []]}"
            rows.update({ref: row(ref, found.get(f"p{place}"), why) for place, ref in enumerate(part)})
    return {"prs": [rows[ref] for ref in parsed], "requests": asked, "points": points}
