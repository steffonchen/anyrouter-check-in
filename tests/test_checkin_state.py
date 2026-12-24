import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from checkin import DEFAULT_NOTIFY_TITLE, generate_balance_hash, get_notify_title, get_screenshot_artifact_prefix


def test_balance_hash_changes_when_quota_changes():
	before = {'account_1': {'quota': 100.0, 'used': 20.0}}
	after = {'account_1': {'quota': 125.0, 'used': 20.0}}

	assert generate_balance_hash(before) != generate_balance_hash(after)


def test_balance_hash_changes_when_used_quota_changes():
	before = {'account_1': {'quota': 100.0, 'used': 20.0}}
	after = {'account_1': {'quota': 100.0, 'used': 21.0}}

	assert generate_balance_hash(before) != generate_balance_hash(after)


def test_balance_hash_is_stable_for_equivalent_balances():
	left = {
		'account_2': {'quota': 50.0, 'used': 1.0},
		'account_1': {'quota': 100.0, 'used': 20.0},
	}
	right = {
		'account_1': {'used': 20.0, 'quota': 100.0},
		'account_2': {'used': 1.0, 'quota': 50.0},
	}

	assert generate_balance_hash(left) == generate_balance_hash(right)


def test_notify_title_and_artifact_prefix_env_override(monkeypatch):
	monkeypatch.delenv('CHECKIN_NOTIFY_TITLE', raising=False)
	monkeypatch.delenv('CHECKIN_SCREENSHOT_ARTIFACT_PREFIX', raising=False)
	assert get_notify_title() == DEFAULT_NOTIFY_TITLE
	assert get_screenshot_artifact_prefix() == 'checkin-screenshots'

	monkeypatch.setenv('CHECKIN_NOTIFY_TITLE', '  AnyRouter | AgentRouter Check-in  ')
	monkeypatch.setenv('CHECKIN_SCREENSHOT_ARTIFACT_PREFIX', 'agentrouter-screenshots')
	assert get_notify_title() == 'AnyRouter | AgentRouter Check-in'
	assert get_screenshot_artifact_prefix() == 'agentrouter-screenshots'

	monkeypatch.setenv('CHECKIN_NOTIFY_TITLE', '   ')
	assert get_notify_title() == DEFAULT_NOTIFY_TITLE
