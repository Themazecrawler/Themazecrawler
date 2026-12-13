"""Refresh public GNOME GitLab totals and the native contribution calendar.

Commits are distinct authored SHAs across public contributed/owned repositories
and MR source repositories. Shared fork/upstream SHAs are counted once. Commit
revisions with different SHAs remain distinct, as in Git's object model.
Projects use GNOME's contributed-projects list plus authored MR targets and
previously observed contributed projects, rather than counting personal forks.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import random
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

BASE = 'https://gitlab.gnome.org'
USERNAME = 'themazecrawler'
ROOT = Path(__file__).resolve().parents[1]
START = '<!-- GNOME-ACTIVITY:START -->'
END = '<!-- GNOME-ACTIVITY:END -->'


def get_url(url, attempts=6):
    request = Request(
        url,
        headers={
            'User-Agent': 'GNOME-profile-activity/1.0',
            'Accept': 'application/json, */*;q=0.8',
        },
    )
    # gitlab.gnome.org occasionally returns transient responses for repository
    # and calendar queries. Scheduled jobs must outlive brief endpoint quirks
    # rather than abandoning the entire daily refresh.
    for attempt in range(attempts):
        try:
            with urlopen(request, timeout=40) as response:
                return json.load(response), response.headers.get('X-Next-Page', '')
        except (HTTPError, URLError, TimeoutError) as error:
            code = error.code if isinstance(error, HTTPError) else None
            retryable = code in (406, 429) or (code is not None and code >= 500) or not isinstance(error, HTTPError)
            if not retryable or attempt == attempts - 1:
                raise
            delay = min(30, 3 * (2 ** attempt)) + random.random()
            print(f'GitLab request failed ({error}); retrying in {delay:.1f}s: {url}', flush=True)
            time.sleep(delay)


def get(path, attempts=6, **params):
    return get_url(BASE + '/api/v4' + path + ('?' + urlencode(params) if params else ''), attempts)


def pages(path, attempts=6, **params):
    result = []
    page = '1'
    seen = set()
    while page:
        if page in seen or len(seen) >= 200:
            raise RuntimeError('Pagination did not finish; retaining previous stats')
        seen.add(page)
        items, next_page = get(path, attempts, **params, per_page=100, page=page)
        if not isinstance(items, list):
            raise RuntimeError('Expected a GitLab list response')
        result.extend(items)
        page = next_page or (str(int(page) + 1) if len(items) == 100 else '')
    return result


def profile_projects(kind):
    """List a user's projects via the public profile tabs.

    gitlab.gnome.org now rejects anonymous /api/v4/users/* requests with 406,
    so read the profile's project list and resolve each path to an id.
    """
    paths = []
    for page in range(1, 51):
        html = get_url(BASE + f'/users/{USERNAME}/{kind}.json?page={page}')[0].get('html', '')
        found = [p for p in re.findall(r'class="project" href="/([^"]+)"', html) if p not in paths]
        if not found:
            break
        paths.extend(found)
    projects = []
    for path in paths:
        try:
            projects.append(get('/projects/' + quote(path, safe=''))[0])
        except HTTPError as error:
            if error.code != 404:
                raise
            print(f'Skipping unavailable GitLab project {path}', flush=True)
    return projects


def main():
    now = datetime.now(timezone.utc)
    old_path = ROOT / 'assets' / 'gnome-activity.json'
    old = json.loads(old_path.read_text()) if old_path.exists() else {}

    # The /users API is blocked for anonymous clients (HTTP 406), so filter by
    # username and take the account details from authored MRs/issues instead.
    with ThreadPoolExecutor(max_workers=5) as pool:
        mr_job = pool.submit(pages, '/merge_requests', scope='all', state='all', author_username=USERNAME)
        issue_job = pool.submit(pages, '/issues', scope='all', state='all', author_username=USERNAME)
        project_job = pool.submit(profile_projects, 'contributed')
        owned_job = pool.submit(profile_projects, 'projects')
        calendar_job = pool.submit(get_url, BASE + f'/users/{USERNAME}/calendar.json')
        mrs = mr_job.result()
        issues = issue_job.result()
        projects = project_job.result()
        owned = owned_job.result()
        try:
            calendar = calendar_job.result()[0]
        except (HTTPError, URLError, TimeoutError) as error:
            code = error.code if isinstance(error, HTTPError) else None
            if code in (406, 429) or (code is not None and code >= 500):
                print(f'Using cached GitLab calendar because the public calendar endpoint failed: {error}', flush=True)
                calendar = old.get('calendar', {})
            else:
                raise

    if not isinstance(calendar, dict) or any(not isinstance(v, int) or v < 0 for v in calendar.values()):
        if old.get('calendar'):
            print('GitLab calendar failed validation; using last known calendar', flush=True)
            calendar = old['calendar']
        else:
            raise RuntimeError('Invalid native contribution calendar')

    authored = [i['author'] for i in mrs + issues if i.get('author', {}).get('username') == USERNAME]
    user = authored[0] if authored else old.get('user')
    if not user:
        raise RuntimeError('Could not determine the GNOME GitLab account')

    contributed_ids = {p['id'] for p in projects} | {m['target_project_id'] for m in mrs} | set(old.get('contributed_project_ids', []))
    repo_ids = contributed_ids | {p['id'] for p in owned} | {m['source_project_id'] for m in mrs if m.get('source_project_id')}
    authors = {USERNAME, user['name']}
    names = {name.casefold() for name in authors}

    # An unbounded all-branch author search walks the whole history of large
    # repositories (e.g. GNOME/mutter) and times out server-side as HTTP 500
    # on every attempt. Bounding it to a year before the account's first
    # public activity keeps every relevant commit while letting GitLab stop
    # the walk early.
    first_seen = min(
        [date.fromisoformat(i['created_at'][:10]) for i in mrs + issues]
        + [date.fromisoformat(day) for day in calendar]
        + [now.date()]
    )
    since = (first_seen - timedelta(days=365)).isoformat() + 'T00:00:00Z'
    degraded = []

    def commits_for(job):
        pid, author = job
        path = f'/projects/{pid}/repository/commits'
        try:
            try:
                return pages(path, attempts=3, author=author, all='true', since=since)
            except HTTPError as error:
                # If even the bounded search keeps failing, count the default
                # branch rather than abandoning the whole refresh.
                if error.code < 500:
                    raise
                print(f'All-branch commit search failed for project {pid}; using default branch', flush=True)
                degraded.append(pid)
                return pages(path, author=author, since=since)
        except HTTPError as error:
            # Source forks can be deleted or made private after an MR is
            # opened. Their commits are normally still present upstream, so
            # an unavailable repository must not block every future refresh.
            if error.code == 404:
                print(f'Skipping unavailable GitLab project {pid}', flush=True)
                return []
            raise

    jobs = [(pid, author) for pid in sorted(repo_ids) for author in sorted(authors)]
    commit_ids = set()
    # Keep pressure on the public GNOME GitLab API low. Higher concurrency
    # caused repeatable HTTP 500s in scheduled GitHub Actions runs.
    with ThreadPoolExecutor(max_workers=2) as pool:
        for commits in pool.map(commits_for, jobs):
            commit_ids.update(c['id'] for c in commits if c['author_name'].casefold() in names)

    # Fetch everything before touching generated files, so API failure retains
    # the previous successful public snapshot.
    commit_total = len(commit_ids)
    if degraded and commit_total < old.get('metrics', {}).get('commits', 0):
        # A default-branch fallback misses unmerged MR revisions; never let a
        # partial fetch shrink the published total.
        commit_total = old['metrics']['commits']
        print(f'Keeping previous commit total {commit_total} after partial fetch', flush=True)
    metrics = {'mrs': len(mrs), 'issues': len(issues), 'projects': len(contributed_ids), 'commits': commit_total}
    readme = ROOT / 'README.md'
    original = readme.read_text()
    # The README may embed the SVGs directly; only rewrite it when the
    # optional marker pair is present.
    updated = original
    if original.count(START) == 1 and original.count(END) == 1:
        section = """[![GNOME GitLab Stats](./assets/gnome-stats.svg)](https://gitlab.gnome.org/themazecrawler)

[![GitLab Contribution Calendar](./assets/gnome-calendar.svg)](https://gitlab.gnome.org/themazecrawler)
"""
        before, remainder = original.split(START, 1)
        _, after = remainder.split(END, 1)
        updated = before + START + '\n' + section + END + after

    from render_gnome_card import render_card, render_calendar

    render_card(ROOT, metrics)
    render_calendar(ROOT, calendar, now.date())
    old_path.write_text(
        json.dumps(
            {
                'username': USERNAME,
                'user': {'id': user['id'], 'name': user['name']},
                'updated': now.strftime('%Y-%m-%d'),
                'metrics': metrics,
                'contributed_project_ids': sorted(contributed_ids),
                'calendar': calendar,
            },
            indent=2,
        )
        + '\n'
    )
    if updated != original:
        readme.write_text(updated)
    print(json.dumps(metrics))


if __name__ == '__main__':
    main()
