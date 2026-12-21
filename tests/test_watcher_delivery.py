import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

WATCHER = Path(__file__).resolve().parents[1] / 'bin/herdr-assigned-pr-watch'

class DeliveryTest(unittest.TestCase):
    def test_delivery_checks_live_pr(self):
        source = WATCHER.read_text().split('deliver_pending() {', 1)[1].rsplit('\ndeliver_pending', 1)[0]
        for event_type in ('incoming_review_requested', 'incoming_review_comment'):
            for live_state, live_head, expected in [('closed', 'abc', 'not_applicable'), ('open', 'new', 'not_applicable'), ('open', 'abc', 'sent')]:
                with self.subTest(event_type=event_type, state=live_state, head=live_head), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    event = {'type': event_type, 'repository': 'org/repo', 'number': 1, 'head_sha': 'abc', 'observed_head': 'abc', 'delivery_status': 'pending', 'triage_status': 'uncertain', 'item': {}, 'url': 'https://example.test/pr/1'}
                    env = dict(os.environ, STATE=json.dumps({'outbox': {'one': event}}), LIVE=json.dumps({'state': live_state, 'merged_at': '2026-12-21T00:00:00Z' if live_state == 'closed' else None, 'head': {'sha': live_head}}), OUTPUT=str(root / 'output'), RECEIPTS=str(root / 'receipts'))
                    script = '''set -eu
state="$STATE"
dry_run=false
gh_bin=gh_fixture
chief_msg_bin=msg_fixture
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
