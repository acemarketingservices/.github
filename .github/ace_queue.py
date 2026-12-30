"""Use authorized dispatches on main as a short-lived, ordered priority log.

Only the original attempt counts. GitHub assigns run_number at dispatch, so a
slow older request or a rerun cannot take priority back. A finish names the
original run ID, never the person alone. No task, branch or label stores state.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from urllib.parse import quote


def github(*args):
    result = subprocess.run(['gh', *args], capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError('Could not read the repository or queue configuration.')
    return result.stdout.strip()


REPO = os.environ.get('GITHUB_REPOSITORY') or github('repo', 'view', '--json', 'nameWithOwner', '--jq', '.nameWithOwner')
if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', REPO):
    raise SystemExit('Choose the GitHub repository first.')

ROOT = f'repos/{REPO}'
WORKFLOW = os.environ.get('ACE_QUEUE_WORKFLOW', '.github/workflows/ace-queue.yml')
configured = os.environ.get('ACE_QUEUE_OWNERS', '')
if not os.environ.get('GITHUB_ACTIONS') and not configured:
    configured = github('variable', 'get', 'ACE_QUEUE_OWNERS', '--repo', REPO)
if not re.fullmatch(r'[1-9][0-9]*(?:,[1-9][0-9]*)*', configured):
    raise SystemExit('Ace Queue needs a list of authorized GitHub account IDs.')
OWNERS = {int(value) for value in configured.split(',')}
WINDOW = dt.timedelta(minutes=45)
POLL = 30
MAX_WAIT = 90 * 60


@dataclass(frozen=True)
class Claim:
    pr: int
    actor_id: int
    run_id: int
    expires: dt.datetime
    run_number: int


def api(path, *args):
    try:
        done = subprocess.run(['gh', 'api', path, *args], capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('GitHub did not respond in time.') from exc
    if done.returncode:
        raise RuntimeError(f'GitHub request failed for {path}: {done.stderr.strip()[:200]}')
    return json.loads(done.stdout) if done.stdout.strip() else {}


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def timestamp(value):
    return dt.datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc)


def recent(now):
    # Only manual requests during the active window can affect this change.
    since = quote((now - WINDOW).strftime('%Y-%m-%dT%H:%M:%SZ'), safe='')
    pages = api(f'{ROOT}/actions/runs?branch=main&event=workflow_dispatch&created=%3E%3D{since}&per_page=100',
                '--paginate', '--slurp')
    rows = {row['id']: row for page in pages for row in page['workflow_runs']}
    if not pages or len(rows) < pages[0]['total_count']:
        raise RuntimeError('GitHub returned an incomplete priority history.')
    return rows.values()


def latest(runs, now):
    finished = set()
    ordered = sorted((r for r in runs if r['path'] == WORKFLOW and r['head_branch'] == 'main'
                      and r['event'] == 'workflow_dispatch'), key=lambda r: r['run_number'], reverse=True)
    for run in ordered:
        actor = run['actor']['id']
        if actor not in OWNERS:
            continue
        match = re.fullmatch(r'Ace Queue (claim|finish) ([1-9][0-9]{0,18})', run['display_title'])
        if not match:
            continue
        # A rerun may now say "failure" or "in progress". Its original request
        # keeps the same position and original expiry.
        first = run if run['run_attempt'] == 1 else api(f"{ROOT}/actions/runs/{run['id']}/attempts/1")
        action, target = match[1], int(match[2])
        # A claim is visible even when there is no free runner for the receipt.
        # Validate the same ownership and target constraints here in that case.
        # A failed attempt cannot win. A finish must pass before releasing work.
        if first['conclusion'] != 'success':
            if (action != 'claim' or first['conclusion'] is not None
                    or first.get('status') not in {'requested', 'queued', 'pending', 'waiting', 'in_progress'}
                    or not eligible(api(f'{ROOT}/pulls/{target}'), actor)):
                continue
        if action == 'finish':
            finished.add((actor, target))
            continue
        expires = timestamp(run['created_at']) + WINDOW
        if (actor, run['id']) in finished or expires <= now:
            return None  # Never resurrect the request this one superseded.
        return Claim(target, actor, run['id'], expires, run['run_number'])
    return None


def eligible(pr, actor):
    return (pr['state'] == 'open' and pr['base']['ref'] == 'main'
            and pr['base']['repo']['full_name'] == REPO and pr['user']['id'] == actor
            and (pr['head']['repo'] or {}).get('full_name') == REPO)


def active():
    now = utcnow()
    claim = latest(recent(now), now)
    if claim:
        pr = api(f'{ROOT}/pulls/{claim.pr}')
        if eligible(pr, claim.actor_id):
            # Reopening a closed PR must not resume an abandoned claim.
            start = claim.expires - WINDOW
            if pr.get('updated_at') and timestamp(pr['updated_at']) >= start:
                pages = api(f'{ROOT}/issues/{claim.pr}/events?per_page=100', '--paginate', '--slurp')
                if any(event['event'] in {'closed', 'converted_to_draft'} and timestamp(event['created_at']) >= start
                       for page in pages for event in page):
                    return None
            return claim
    return None


def record(command, target):
    if command == 'status':
        print(active() or 'No active priority request.')
        return
    actor = int(os.environ['GITHUB_ACTOR_ID'])
    if actor not in OWNERS or not re.fullmatch(r'[1-9][0-9]{0,18}', target):
        raise ValueError('Use your own GitHub account and a positive number.')
    if command == 'claim':
        if not eligible(api(f'{ROOT}/pulls/{target}'), actor):
            raise ValueError('Choose your own open pull request to main.')
        print(f'Ace Queue granted priority for #{target} for up to 45 minutes.')
    elif command == 'finish':
        claim = active()
        if not claim or (actor, int(target)) != (claim.actor_id, claim.run_id):
            raise ValueError('Only the owner can finish the current request using its original run ID.')
        print(f'Ace Queue finished request {target}.')
    else:
        raise ValueError('Unknown priority command.')


def wait(number, clock=time.monotonic, sleep=time.sleep):
    """Recheck after each pause. An obsolete head must never merge."""
    deadline = clock() + MAX_WAIT
    failures = 0
    while clock() < deadline:
        try:
            sha = os.environ.get('CHECKED_HEAD')
            if sha:
                pr = api(f'{ROOT}/pulls/{number}')
                if pr['state'] != 'open' or pr['draft'] or pr['head']['sha'] != sha:
                    raise SystemExit('The pull request changed. Stop this run.')
            current = active()
            failures = 0
        except (RuntimeError, KeyError, TypeError, ValueError) as error:
            failures += 1
            if failures >= 3:
                raise RuntimeError('Could not confirm Ace Queue after three attempts.') from error
            sleep(10)
            continue
        if not current or current.pr == number:
            print(f'Ace Queue cleared #{number}.')
            return
        print(f'#{current.pr} has priority until {current.expires.isoformat()} or until it closes.', flush=True)
        sleep(POLL)
    raise RuntimeError('Successive requests held this change for 90 minutes. Retry the job.')


READ_ERRORS = (RuntimeError, OSError, KeyError, ValueError, TypeError)
DISPATCH = f'repos/{REPO}/actions/workflows/ace-queue.yml/dispatches'


def show(current):
    if current is None:
        print('No pull request has priority.')
    else:
        print(f'Ace Queue gives priority to #{current.pr} until '
              f'{current.expires:%Y-%m-%d %H:%M:%S} UTC. Claim ID {current.run_id}.')


def command_line(argv):
    try:
        if argv == ['status']:
            show(active())
            return 0
        if (len(argv) != 2 or argv[0] not in ('claim', 'finish')
                or not re.fullmatch(r'[1-9][0-9]{0,18}', argv[1])):
            print('Use ace_queue.py claim PR_NUMBER, finish RUN_ID or status.')
            return 1

        command, target = argv
        actor = api('user')['id']
        if actor not in OWNERS:
            print('Only authorized queue owners can change priority.')
            return 1
        if command == 'claim':
            pull = api(f'repos/{REPO}/pulls/{target}')
            if not (pull['number'] == int(target) and pull['state'] == 'open'
                    and pull['user']['id'] == actor and pull['base']['ref'] == 'main'
                    and pull['base']['repo']['full_name'] == pull['head']['repo']['full_name'] == REPO):
                print('Use your own open pull request from this repository into main.')
                return 1
        else:
            current = active()
            if not current or current.actor_id != actor or current.run_id != int(target):
                print('You can only finish your own current claim by its exact ID.')
                show(current)
                return 1
    except READ_ERRORS:
        print('Could not verify priority or ownership on GitHub. No request sent.')
        return 1

    # Never retry a write. A lost reply can mean the request already took effect.
    try:
        result = api(DISPATCH, '--method', 'POST', '-H', 'X-GitHub-Api-Version: 2026-03-10',
                     '-f', 'ref=main', '-f', f'inputs[command]={command}', '-f', f'inputs[target]={target}')
        run_id = result['workflow_run_id']
        if type(run_id) is not int or run_id <= 0:
            raise ValueError('Missing run ID')
    except READ_ERRORS:
        print('GitHub did not confirm the request. Check status before taking any further action.')
        return 1

    confirmed = confirm(command, int(target), actor, run_id)
    if command == 'claim' and confirmed == 0:
        try:
            state = api(f'repos/{REPO}/pulls/{target}').get('mergeable_state')
        except READ_ERRORS:
            state = 'unknown'
        if state == 'behind':
            print(f'#{target} is behind main. Refresh it with gh pr update-branch {target} --repo {REPO}.')
        elif state == 'dirty':
            print(f'Resolve the conflicts with main on #{target} before merging.')
        elif state == 'unknown':
            print(f'Check whether #{target} needs an update from main before merging.')
    return confirmed


def confirm(command, target, actor, run_id):
    """A queued claim can already hold priority. Finishes need a successful first attempt."""
    deadline = time.monotonic() + 90
    for poll in range(19):
        if poll:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(5, remaining))
        try:
            attempt = api(f'repos/{REPO}/actions/runs/{run_id}/attempts/1')
            if attempt['id'] != run_id or attempt['run_attempt'] != 1:
                print(f'GitHub did not return the first attempt for request {run_id}. Check status.')
                return 1
            if attempt['status'] == 'completed' and attempt['conclusion'] != 'success':
                print(f'Priority request {run_id} did not pass. See https://github.com/{REPO}/actions/runs/{run_id}')
                return 1

            current = active()
            if current and current.run_number > attempt['run_number']:
                print(f'A newer request replaced request {run_id}.')
                show(current)
                return 1
            if command == 'claim':
                if (current and current.run_id == run_id and current.actor_id == actor
                        and current.pr == target and current.run_number == attempt['run_number']):
                    show(current)
                    if attempt['status'] != 'completed':
                        print('Priority is active now. The GitHub workflow has not finished yet.')
                    return 0
            elif attempt['status'] == 'completed' and (current is None or current.run_id != target):
                print(f'Claim {target} is no longer active.')
                show(current)
                return 0
        except READ_ERRORS:
            continue

    print(f'Could not confirm request {run_id}. Check status. Do not automatically repeat the request.')
    return 1


if __name__ == '__main__':
    args = sys.argv[1:]
    try:
        if len(args) == 2 and args[0] == 'wait' and int(args[1]) > 0:
            wait(int(args[1]))
        elif len(args) == 3 and args[0] == 'record':
            record(args[1], args[2])
        else:
            sys.exit(command_line(args))
    except (RuntimeError, KeyError, ValueError, TypeError, OSError) as error:
        sys.exit(str(error))
