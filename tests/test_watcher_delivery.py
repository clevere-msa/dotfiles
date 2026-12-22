import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

WATCHER = Path(__file__).resolve().parents[1] / 'bin/herdr-assigned-pr-watch'

_text = WATCHER.read_text()
HELPERS = 'api_pages() {' + _text.split('api_pages() {', 1)[1].split('# END revalidation helpers', 1)[0]
DELIVER = _text.split('deliver_pending() {', 1)[1].rsplit('\ndeliver_pending', 1)[0]

def deliver(event, live, teams=None, gh_fails=False):
    """Run deliver_pending against a stubbed gh; return (status, messages)."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = dict(os.environ, STATE=json.dumps({'outbox': {'one': event}}), LIVE=json.dumps(live),
                   TEAMS=json.dumps(teams if teams is not None else [[]]), GHFAIL='1' if gh_fails else '',
                   OUTPUT=str(root / 'output'), RECEIPTS=str(root / 'receipts'))
        script = '''set -eu
state="$STATE"
dry_run=false
gh_bin=gh_fixture
chief_msg_bin=msg_fixture
login=me
''' + HELPERS + '''
resolve_chief() { echo chief; }
write_state() { printf '%s' "$state" > "$OUTPUT"; }
gh_fixture() {
  [ -z "$GHFAIL" ] || return 1
  case "$*" in *user/teams*) printf '%s' "$TEAMS" ;; *) printf '%s' "$LIVE" ;; esac
}
msg_fixture() { echo "$*" >> "$RECEIPTS"; echo delivered; }
triage_event() { :; }
deliver_pending() {''' + DELIVER + '\ndeliver_pending\n'
        subprocess.run(['bash', '-c', script], env=env, check=True, capture_output=True, text=True)
        status = json.loads((root / 'output').read_text())['outbox']['one']['delivery_status'] if (root / 'output').exists() else 'pending'
        msgs = (root / 'receipts').read_text() if (root / 'receipts').exists() else ''
        return status, msgs

def pr(state='open', sha='abc', reviewers=(), teams=()):
    return {'state': state, 'head': {'sha': sha}, 'requested_reviewers': [{'login': r} for r in reviewers], 'requested_teams': [{'id': t} for t in teams]}

def ev(type_, **kw):
    base = {'type': type_, 'repository': 'org/repo', 'number': 1, 'delivery_status': 'pending', 'url': 'https://github.com/org/repo/pull/1', 'item': {}}
    base.update(kw)
    return base

class StaleGateTest(unittest.TestCase):
    def test_authored_review_and_attention_need_open_pr_only(self):
        events = {'authored_review': ev('authored_review', observed_head='abc', item={'state': 'APPROVED', 'review_url': 'u', 'review_commit': 'c', 'reviewer': 'r'}),
                  'reviewer_attention': ev('reviewer_attention', work_id='w', agent_name='a', reason='r')}
        for name, event in events.items():
            cases = [('merged', pr('closed'), 'not_applicable', False), ('open', pr('open'), 'sent', True),
                     ('open, head moved', pr('open', sha='different'), 'sent', True)]
            for label, live, expected, delivered in cases:
                with self.subTest(type=name, case=label):
                    status, msgs = deliver(event, live)
                    self.assertEqual(status, expected)
                    self.assertEqual(bool(msgs), delivered)

    def test_review_requested_requires_user_still_requested(self):
        event = ev('incoming_review_requested', head_sha='abc', title='t', author='a', draft=False, request_age='1h')
        cases = [('user removed', pr(reviewers=['other']), None, 'not_applicable'),
                 ('user requested', pr(reviewers=['ME']), None, 'sent'),
                 ('member team requested', pr(teams=[7]), [[{'id': 7}]], 'sent'),
                 ('foreign team only', pr(teams=[9]), [[{'id': 7}]], 'not_applicable'),
                 ('no reviewers', pr(), None, 'not_applicable')]
        for label, live, teams, expected in cases:
            with self.subTest(case=label):
                status, msgs = deliver(event, live, teams)
                self.assertEqual(status, expected)
                self.assertEqual(bool(msgs), expected == 'sent')

    def test_api_failure_keeps_event_pending(self):
        for event in (ev('authored_review', observed_head='abc'), ev('reviewer_attention', work_id='w', agent_name='a', reason='r'),
                      ev('incoming_review_requested', head_sha='abc', title='t', author='a', draft=False, request_age='1h')):
            with self.subTest(type=event['type']):
                status, msgs = deliver(event, pr(reviewers=['me']), gh_fails=True)
                self.assertEqual((status, msgs), ('pending', ''))

    def test_team_lookup_failure_keeps_review_requested_pending(self):
        event = ev('incoming_review_requested', head_sha='abc', title='t', author='a', draft=False, request_age='1h')
        status, msgs = deliver(event, pr(teams=[7]), teams={'not': 'pages'})
        self.assertEqual((status, msgs), ('pending', ''))

class RevalidatePendingTest(unittest.TestCase):
    def run_mode(self, args, prs, events, teams=(7,)):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        root = Path(tmp.name); fix = root / 'fix'; fix.mkdir()
        for n, body in prs.items():
            (fix / f'pr-{n}.json').write_text(json.dumps(body))
        (fix / 'teams.json').write_text(json.dumps([[{'id': t} for t in teams]]))
        gh = root / 'gh'
        gh.write_text('''#!/usr/bin/env bash
case "$*" in
  "api user --jq .login") echo me ;;
  *user/teams*) cat "$FIX/teams.json" ;;
  *repos/org/repo/pulls/*) n="${!#}"; f="$FIX/pr-${n##*/}.json"; [ -f "$f" ] || exit 1; cat "$f"; echo x >> "$FIX/calls" ;;
  *) exit 1 ;;
esac
''')
        gh.chmod(0o755)
        state_dir = root / 'state' / 'herdr-pr-review-watch'; state_dir.mkdir(parents=True)
        state_file = state_dir / 'me.json'
        state_file.write_text(json.dumps({'schema_version': 4, 'initialized': True, 'review_request_baseline_complete': True, 'seen_authored': {}, 'review_jobs': {}, 'outbox': events}))
        env = dict(os.environ, FIX=str(fix), GH_BIN_PATH=str(gh), XDG_STATE_HOME=str(root / 'state'), HERDR_BIN_PATH='/bin/true', MSG_BIN_PATH='/bin/true',
                   HERDR_CHIEF_MSG_BIN='/bin/true', HERDR_ROSTER_BIN_PATH='/bin/true', PR_REVIEW_WORKFLOW_BIN_PATH='/bin/true')
        result = subprocess.run([str(WATCHER), '--revalidate-pending', *args], env=env, capture_output=True, text=True)
        return result, state_file, state_dir, fix

    def events(self):
        return {'a': ev('authored_review', id='a', observed_head='abc'),
                'b': ev('reviewer_attention', id='b', work_id='w', agent_name='a', reason='r', number=None, repository=None, url='https://github.com/org/repo/pull/2'),
                'c': ev('incoming_review_requested', id='c', number=3, head_sha='abc', title='t', author='a', draft=False, request_age='1h', url='https://github.com/org/repo/pull/3'),
                'd': ev('authored_review', id='d', number=4, observed_head='abc', url='https://github.com/org/repo/pull/4'),
                'e': ev('authored_review', id='e', number=5, observed_head='abc', url='https://github.com/org/repo/pull/5'),
                'f': ev('authored_review', id='f', observed_head='abc', delivery_status='sent')}

    def prs(self):
        return {1: pr('closed'), 2: pr('open'), 3: pr('open', reviewers=['other']), 4: pr('open', sha='moved')}  # PR 5 unreadable

    def test_dry_run_reports_and_writes_nothing(self):
        result, state_file, state_dir, fix = self.run_mode([], self.prs(), self.events())
        before = state_file.read_text()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Distinct PRs to fetch: 5', result.stdout)
        self.assertRegex(result.stdout, r'authored_review\s+not_applicable=1 applicable=1 unknown=1')
        self.assertRegex(result.stdout, r'reviewer_attention\s+not_applicable=0 applicable=1 unknown=0')
        self.assertRegex(result.stdout, r'incoming_review_requested\s+not_applicable=1 applicable=0 unknown=0')
        self.assertIn('Total that would become not_applicable: 2', result.stdout)
        self.assertEqual(state_file.read_text(), before)
        self.assertEqual([p.name for p in state_dir.iterdir() if p.name.startswith('me.json.')], [])
        self.assertEqual(len((fix / 'calls').read_text().split()), 4)  # one fetch per readable distinct PR

    def test_apply_backs_up_then_marks_only_stale_events(self):
        events = self.events()
        result, state_file, state_dir, fix = self.run_mode(['--apply'], self.prs(), events)
        self.assertEqual(result.returncode, 0, result.stderr)
        backups = [p for p in state_dir.iterdir() if p.name.startswith('me.json.bak-')]
        self.assertEqual(len(backups), 1)
        self.assertEqual(json.loads(backups[0].read_text())['outbox'], events)
        status = {k: v['delivery_status'] for k, v in json.loads(state_file.read_text())['outbox'].items()}
        self.assertEqual(status, {'a': 'not_applicable', 'b': 'pending', 'c': 'not_applicable', 'd': 'pending', 'e': 'pending', 'f': 'sent'})

    def test_apply_with_nothing_stale_writes_no_backup(self):
        prs = {n: pr('open', reviewers=['me']) for n in range(1, 6)}
        result, state_file, state_dir, _ = self.run_mode(['--apply'], prs, self.events())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([p.name for p in state_dir.iterdir() if '.bak-' in p.name], [])

    def test_rejects_unknown_flag(self):
        result, *_ = self.run_mode(['--bogus'], {}, {})
        self.assertEqual(result.returncode, 64)

class DeliveryTest(unittest.TestCase):
    def test_delivery_checks_live_pr(self):
        source = WATCHER.read_text().split('deliver_pending() {', 1)[1].rsplit('\ndeliver_pending', 1)[0]
        for event_type in ('incoming_review_requested', 'incoming_review_comment'):
            for live_state, live_head, expected in [('closed', 'abc', 'not_applicable'), ('open', 'new', 'not_applicable'), ('open', 'abc', 'sent')]:
                with self.subTest(event_type=event_type, state=live_state, head=live_head), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    event = {'type': event_type, 'repository': 'org/repo', 'number': 1, 'head_sha': 'abc', 'observed_head': 'abc', 'delivery_status': 'pending', 'triage_status': 'uncertain', 'item': {}, 'url': 'https://example.test/pr/1'}
                    env = dict(os.environ, STATE=json.dumps({'outbox': {'one': event}}), LIVE=json.dumps({'state': live_state, 'merged_at': '2026-12-21T00:00:00Z' if live_state == 'closed' else None, 'head': {'sha': live_head}, 'requested_reviewers': [{'login': 'me'}]}), OUTPUT=str(root / 'output'), RECEIPTS=str(root / 'receipts'))
                    script = '''set -eu
state="$STATE"
dry_run=false
gh_bin=gh_fixture
chief_msg_bin=msg_fixture
login=me
''' + HELPERS + '''
resolve_chief() { echo chief; }
write_state() { printf '%s' "$state" > "$OUTPUT"; }
gh_fixture() { printf '%s' "$LIVE"; }
msg_fixture() { echo "$*" >> "$RECEIPTS"; echo delivered; }
triage_event() { :; }
deliver_pending() {''' + source + '\ndeliver_pending\n'
                    subprocess.run(['bash', '-c', script], env=env, check=True, capture_output=True, text=True)
                    self.assertEqual(json.loads((root / 'output').read_text())['outbox']['one']['delivery_status'], expected)
                    self.assertEqual((root / 'receipts').exists(), expected == 'sent')

if __name__ == '__main__': unittest.main()
