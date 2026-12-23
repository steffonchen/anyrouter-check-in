import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest

import linuxdo_checkin
from utils import linuxdo
from utils.linuxdo import (
	BrowseStats,
	ConnectMetric,
	ConnectProgress,
	LinuxDoAccount,
	LinuxDoBrowseSettings,
	LinuxDoRunResult,
	browse_linuxdo_topics,
	ensure_linuxdo_login,
	extract_topic_id,
	format_linuxdo_result,
	load_linuxdo_accounts,
	load_linuxdo_browse_settings,
	load_visited_topics,
	parse_connect_html,
	parse_connect_snapshot,
	parse_linuxdo_cookies,
	read_single_topic,
	record_visited_topic,
	save_visited_topics,
)

if TYPE_CHECKING:
	from playwright.async_api import BrowserContext, Page


def _clear_linuxdo_env(monkeypatch: pytest.MonkeyPatch) -> None:
	for key in (
		'LINUXDO_ACCOUNTS',
		'LINUXDO_COOKIES',
		'LINUXDO_USERNAME',
		'LINUXDO_PASSWORD',
		'USERNAME',
		'PASSWORD',
		'LINUXDO_USE_PROXY',
		'LINUXDO_BROWSE_ENABLED',
		'BROWSE_ENABLED',
		'LINUXDO_MAX_TOPICS',
		'LINUXDO_MAX_DURATION_MINUTES',
		'LINUXDO_SCROLL_INTERVAL_MIN_MS',
		'LINUXDO_SCROLL_INTERVAL_MAX_MS',
		'LINUXDO_SCROLL_STEP_MIN_PX',
		'LINUXDO_SCROLL_STEP_MAX_PX',
		'LINUXDO_RANDOM_PAUSE_CHANCE',
		'LINUXDO_BOTTOM_WAIT_SECONDS',
		'LINUXDO_MAX_SCROLLS_PER_TOPIC',
		'LINUXDO_LIKE_PROBABILITY',
		'LINUXDO_VISITED_FILE',
	):
		monkeypatch.delenv(key, raising=False)


def test_load_linuxdo_accounts_from_json_array(monkeypatch):
	_clear_linuxdo_env(monkeypatch)
	monkeypatch.setenv('LINUXDO_USE_PROXY', 'true')
	monkeypatch.setenv(
		'LINUXDO_ACCOUNTS',
		json.dumps(
			[
				{'name': '主号', 'cookies': '_t=abc; _forum_session=xyz'},
				{'email': 'user@example.com', 'password': 'secret', 'use_proxy': False, 'persist_profile': False},
			]
		),
	)

	accounts = load_linuxdo_accounts()
	assert accounts is not None
	assert len(accounts) == 2

	assert accounts[0].name == '主号'
	assert accounts[0].has_cookies() is True
	assert accounts[0].parsed_cookies() == {'_t': 'abc', '_forum_session': 'xyz'}
	assert accounts[0].use_proxy is True
	assert accounts[0].persist_profile is True

	assert accounts[1].name == 'LinuxDo 2'
	assert accounts[1].username == 'user@example.com'
	assert accounts[1].has_credentials() is True
	assert accounts[1].use_proxy is False
	assert accounts[1].persist_profile is False


def test_load_linuxdo_accounts_rejects_invalid_json_and_missing_creds(monkeypatch):
	_clear_linuxdo_env(monkeypatch)
	monkeypatch.setenv('LINUXDO_ACCOUNTS', '{not-json')
	assert load_linuxdo_accounts() is None

	monkeypatch.setenv('LINUXDO_ACCOUNTS', json.dumps([{'name': '空号'}]))
	assert load_linuxdo_accounts() is None

	monkeypatch.setenv('LINUXDO_ACCOUNTS', json.dumps([{'name': '', 'cookies': '_t=1'}]))
	assert load_linuxdo_accounts() is None


def test_load_linuxdo_accounts_legacy_env_and_ignores_os_username(monkeypatch):
	_clear_linuxdo_env(monkeypatch)
	monkeypatch.setenv('USERNAME', 'os_user_only')
	assert load_linuxdo_accounts() is None

	monkeypatch.setenv('LINUXDO_COOKIES', '_t=token123; _forum_session=sess456')
	accounts = load_linuxdo_accounts()
	assert accounts is not None
	assert len(accounts) == 1
	assert accounts[0].has_cookies() is True
	assert accounts[0].has_credentials() is False

	_clear_linuxdo_env(monkeypatch)
	monkeypatch.setenv('USERNAME', 'legacy_user')
	monkeypatch.setenv('PASSWORD', 'legacy_pass')
	accounts = load_linuxdo_accounts()
	assert accounts is not None
	assert accounts[0].name == 'legacy_user'
	assert accounts[0].has_credentials() is True


def test_load_browse_settings_clamping_and_fallback(monkeypatch, tmp_path):
	_clear_linuxdo_env(monkeypatch)
	monkeypatch.setenv('BROWSE_ENABLED', 'false')
	monkeypatch.setenv('LINUXDO_SCROLL_INTERVAL_MIN_MS', '3000')
	monkeypatch.setenv('LINUXDO_SCROLL_INTERVAL_MAX_MS', '1500')
	monkeypatch.setenv('LINUXDO_LIKE_PROBABILITY', '2.5')
	monkeypatch.setenv('LINUXDO_VISITED_FILE', str(tmp_path / 'visited.json'))

	settings = load_linuxdo_browse_settings()
	assert settings.browse_enabled is False
	assert settings.scroll_interval_min_ms == 1500
	assert settings.scroll_interval_max_ms == 3000
	assert settings.like_probability == 1.0
	assert settings.visited_file == tmp_path / 'visited.json'


def test_extract_topic_id_and_visited_persistence(tmp_path):
	assert extract_topic_id('https://linux.do/t/topic/123456/2') == '123456'
	assert extract_topic_id('https://linux.do/t/789012') == '789012'
	assert extract_topic_id('https://linux.do/latest') == ''

	visited_path = tmp_path / 'nested' / 'linuxdo_visited.json'
	items: list[str] = []
	for i in range(1, 6):
		items = record_visited_topic(items, str(i), max_items=3)
	assert items == ['3', '4', '5']
	# 重复加入不会改变列表
	assert record_visited_topic(items, '4', max_items=3) == ['3', '4', '5']

	save_visited_topics(visited_path, {'主号': items})
	loaded = load_visited_topics(visited_path)
	assert loaded == {'主号': ['3', '4', '5']}

	# 兼容旧版 list 结构
	visited_path.write_text(json.dumps(['10', '20']), encoding='utf-8')
	assert load_visited_topics(visited_path) == {'default': ['10', '20']}


def test_parse_connect_html_supports_tl3_rings_and_legacy_table():
	modern_html = """
	<html><body>
		<div class="user-menu-info">
			<div class="text-primary">alice</div>
			<div>信任级别 2</div>
		</div>
		<div class="card-header"><span class="badge badge-success">已达到 TL3 要求</span></div>
		<div class="tl3-ring">
			<div class="tl3-ring-circle met"></div>
			<div class="tl3-ring-label">访问天数</div>
			<div class="tl3-ring-current">55</div>
			<div class="tl3-ring-target">/ 50</div>
		</div>
		<div class="tl3-ring">
			<div class="tl3-ring-circle"></div>
			<div class="tl3-ring-label">浏览话题</div>
			<div class="tl3-ring-current">400</div>
			<div class="tl3-ring-target">/ 500</div>
		</div>
	</body></html>
	"""
	progress = parse_connect_html(modern_html)
	assert progress is not None
	assert progress.source == 'tl3-ring'
	assert progress.user == 'alice'
	assert progress.trust_level == '2'
	assert progress.badge == '已达到 TL3 要求'
	assert progress.badge_met is True
	assert len(progress.metrics) == 2
	assert progress.metrics[0] == ConnectMetric(label='访问天数', current='55', target='50', met=True)
	assert progress.metrics[1] == ConnectMetric(label='浏览话题', current='400', target='500', met=False)

	legacy_html = """
	<table>
		<tr><th>项目</th><th>当前</th><th>要求</th></tr>
		<tr><td>访问天数</td><td>30</td><td>50</td></tr>
		<tr><td>浏览帖子</td><td>20000</td><td>20000</td></tr>
	</table>
	"""
	legacy_progress = parse_connect_html(legacy_html)
	assert legacy_progress is not None
	assert legacy_progress.source == 'table'
	assert len(legacy_progress.metrics) == 2
	assert legacy_progress.metrics[0].met is False
	assert legacy_progress.metrics[1].met is True

	assert parse_connect_html('<html><body>Just a moment...</body></html>') is None
	assert parse_connect_snapshot({}) is None


@pytest.mark.asyncio
async def test_ensure_linuxdo_login_cookie_fallback_to_failure(monkeypatch):
	class FakeContext:
		def __init__(self):
			self.added_cookies = []
			self.cleared = False

		async def add_cookies(self, items):
			self.added_cookies.extend(items)

		async def clear_cookies(self):
			self.cleared = True

	class FakePage:
		def __init__(self, login_states):
			self.login_states = list(login_states)
			self.goto_urls = []

		async def goto(self, url, **kwargs):
			self.goto_urls.append(url)

		async def wait_for_load_state(self, *args, **kwargs):
			return None

		async def wait_for_function(self, *args, **kwargs):
			return True

		async def evaluate(self, script, *args):
			if 'current.json' in script:
				return self.login_states.pop(0)
			return None

	monkeypatch.setattr(linuxdo, 'save_login_screenshot', AsyncMock())

	# 1. Profile 未登录，Cookie 注入后成功
	ctx = FakeContext()
	page = FakePage(
		[
			{'loggedIn': False, 'username': None},
			{'loggedIn': True, 'username': 'alice'},
		]
	)
	account = LinuxDoAccount(name='主号', cookies='_t=valid; _forum_session=abc', persist_profile=True)
	ok, method, user, err = await ensure_linuxdo_login(cast('BrowserContext', ctx), cast('Page', page), account, 5000)
	assert ok is True
	assert method == 'cookies'
	assert user == 'alice'
	assert err is None
	assert len(ctx.added_cookies) == 2

	# 2. Cookie 失效且无账密时，必须返回失败（不得假装成功）
	ctx2 = FakeContext()
	page2 = FakePage([{'loggedIn': False, 'username': None}])
	account2 = LinuxDoAccount(name='过期号', cookies='_t=expired', persist_profile=False)
	ok2, method2, user2, err2 = await ensure_linuxdo_login(
		cast('BrowserContext', ctx2), cast('Page', page2), account2, 5000
	)
	assert ok2 is False
	assert method2 is None
	assert user2 is None
	assert err2 is not None and '过期' in err2


@pytest.mark.asyncio
async def test_browse_topics_dedup_lazy_load_and_safe_sample(monkeypatch):
	monkeypatch.setattr(linuxdo.asyncio, 'sleep', AsyncMock())

	class FakePage:
		def __init__(self):
			self.visited_urls: list[str] = []
			self.scroll_calls = 0
			self.metric_calls = 0

		async def goto(self, url, **kwargs):
			self.visited_urls.append(url)

		async def wait_for_load_state(self, *args, **kwargs):
			return None

		async def wait_for_function(self, *args, **kwargs):
			return True

		async def evaluate(self, script, *args):
			if '.topic-list-item' in script:
				return {
					'topics': [
						{'url': 'https://linux.do/t/topic/100', 'title': '已读帖子'},
						{'url': 'https://linux.do/t/topic/200', 'title': '未读帖子 A'},
						{'url': 'https://linux.do/t/topic/300', 'title': '未读帖子 B'},
					],
					'nextUrl': None,
				}
			if 'scrollBy' in script:
				self.scroll_calls += 1
				return None
			if '.topic-post' in script:
				# 第一次未到底 -> 滚动一次 -> 触底后懒加载增长 -> 再次触底无增长结束
				self.metric_calls += 1
				seq = [
					{'posts': 3, 'scrollHeight': 1000, 'atBottom': False},
					{'posts': 3, 'scrollHeight': 1000, 'atBottom': True},
					{'posts': 5, 'scrollHeight': 1600, 'atBottom': False},
					{'posts': 5, 'scrollHeight': 1600, 'atBottom': True},
					{'posts': 5, 'scrollHeight': 1600, 'atBottom': True},
				]
				return seq[min(self.metric_calls - 1, len(seq) - 1)]
			return None

	settings = LinuxDoBrowseSettings(
		browse_enabled=True,
		max_topics=10,  # 大于候选数 2，验证不会触发 ValueError
		max_duration_minutes=5.0,
		max_scrolls_per_topic=6,
		like_probability=0.0,
	)

	page = FakePage()
	stats, updated_visited = await browse_linuxdo_topics(
		cast('Page', page),
		['100'],
		settings,
		account_name='主号',
		timeout_ms=5000,
	)

	assert stats.topics_read == 2
	assert stats.posts_seen >= 5
	assert page.scroll_calls >= 1
	assert '100' in updated_visited
	assert '200' in updated_visited
	assert '300' in updated_visited
	assert 'https://linux.do/t/topic/100' not in page.visited_urls


@pytest.mark.asyncio
async def test_read_single_topic_respects_deadline(monkeypatch):
	monkeypatch.setattr(linuxdo.asyncio, 'sleep', AsyncMock())

	class FakePage:
		async def goto(self, url, **kwargs):
			return None

		async def wait_for_load_state(self, *args, **kwargs):
			return None

		async def wait_for_function(self, *args, **kwargs):
			return True

		async def evaluate(self, script, *args):
			return {'posts': 2, 'scrollHeight': 2000, 'atBottom': False}

	settings = LinuxDoBrowseSettings(max_scrolls_per_topic=10, like_probability=0.0)
	opened, posts, liked = await read_single_topic(
		cast('Page', FakePage()),
		'https://linux.do/t/topic/999',
		settings,
		deadline=0.0,  # 已过期，循环应立即退出
		account_name='测试号',
	)
	assert opened is True
	assert posts == 0
	assert liked is False


def test_format_linuxdo_result_success_and_failure():
	ok_res = LinuxDoRunResult(
		account_name='主号',
		success=True,
		auth_method='cookies',
		logged_in_user='alice',
		browse_stats=BrowseStats(topics_read=10, posts_seen=120, likes_given=0, elapsed_seconds=45.2),
		connect_progress=ConnectProgress(
			user='alice',
			trust_level='2',
			badge='未达到要求',
			metrics=[
				ConnectMetric(label='访问天数', current='52', target='50', met=True),
				ConnectMetric(label='浏览话题', current='250', target='500', met=False),
			],
		),
	)
	ok_text = format_linuxdo_result(ok_res)
	assert '[SUCCESS] 主号' in ok_text
	assert '阅读 10 篇话题 / 120 楼' in ok_text
	assert '访问天数: 52 / 50 ✅' in ok_text
	assert '浏览话题: 250 / 500 (50%)' in ok_text

	fail_res = LinuxDoRunResult(account_name='备用号', success=False, error='Cookie 已过期')
	fail_text = format_linuxdo_result(fail_res)
	assert '[FAIL] 备用号' in fail_text
	assert 'Cookie 已过期' in fail_text


@pytest.mark.asyncio
async def test_linuxdo_checkin_main_exits_and_notifies(monkeypatch, tmp_path):
	pushed: list[tuple[str, str]] = []
	monkeypatch.setattr(
		linuxdo_checkin.notify,
		'push_message',
		lambda title, content, msg_type='text': pushed.append((title, content)),
	)
	monkeypatch.setattr(
		linuxdo_checkin,
		'load_linuxdo_accounts',
		lambda: [LinuxDoAccount(name='主号', cookies='_t=abc')],
	)
	visited_file = tmp_path / 'visited.json'
	monkeypatch.setattr(
		linuxdo_checkin,
		'load_linuxdo_browse_settings',
		lambda: LinuxDoBrowseSettings(visited_file=visited_file),
	)

	async def fake_run_account(account, settings, visited_list):
		return (
			LinuxDoRunResult(
				account_name=account.name,
				success=True,
				auth_method='cookies',
				logged_in_user='alice',
				browse_stats=BrowseStats(topics_read=3, posts_seen=20, elapsed_seconds=12.0),
			),
			visited_list + ['42'],
		)

	monkeypatch.setattr(linuxdo_checkin, 'run_linuxdo_account', fake_run_account)

	with pytest.raises(SystemExit) as exc_info:
		await linuxdo_checkin.main()

	assert exc_info.value.code == 0
	assert len(pushed) == 1
	assert pushed[0][0] == 'Linux.do Check-in'
	assert '阅读 3 篇话题' in pushed[0][1]
	assert json.loads(visited_file.read_text(encoding='utf-8')) == {'主号': ['42']}

	# 全部失败时应退出码 1 且发送失败通知
	pushed.clear()

	async def fake_run_failed(account, settings, visited_list):
		return (
			LinuxDoRunResult(account_name=account.name, success=False, error='登录失败'),
			visited_list,
		)

	monkeypatch.setattr(linuxdo_checkin, 'run_linuxdo_account', fake_run_failed)
	with pytest.raises(SystemExit) as exc_fail:
		await linuxdo_checkin.main()

	assert exc_fail.value.code == 1
	assert len(pushed) == 1
	assert '[FAIL] 主号' in pushed[0][1]


def test_invalid_raw_cookie_prints_redacted_hint(monkeypatch, capsys):
	_clear_linuxdo_env(monkeypatch)
	secret_value = 'super_secret_raw_session_token_value'
	monkeypatch.setenv('LINUXDO_COOKIES', secret_value)

	assert load_linuxdo_accounts() is None
	out = capsys.readouterr().out
	assert 'has_eq=False' in out
	assert '_t=' in out
	assert secret_value not in out


def test_parse_linuxdo_cookies_supports_multiple_browser_formats():
	# 1. 标准 Cookie header 串（含 Cookie: 前缀和换行）
	assert parse_linuxdo_cookies('Cookie: _t=abc; _forum_session=xyz\nfoo=bar') == {
		'_t': 'abc',
		'_forum_session': 'xyz',
		'foo': 'bar',
	}

	# 2. JSON 对象字符串
	assert parse_linuxdo_cookies('{"_t": "tok1", "_forum_session": "sess1"}') == {
		'_t': 'tok1',
		'_forum_session': 'sess1',
	}

	# 3. Cookie 插件导出的 JSON 数组
	exported = json.dumps(
		[
			{'name': '_t', 'value': 'tok2', 'domain': '.linux.do'},
			{'name': '_forum_session', 'value': 'sess2', 'domain': 'linux.do'},
			{'name': 'empty_val', 'value': ''},
		]
	)
	assert parse_linuxdo_cookies(exported) == {'_t': 'tok2', '_forum_session': 'sess2'}

	# 4. Chrome DevTools Application -> Cookies 表格全选复制（Tab 分隔）
	devtools_tsv = 'Name\tValue\tDomain\tPath\n_t\ttok3\tlinux.do\t/\n_forum_session\tsess3\tlinux.do\t/\n'
	assert parse_linuxdo_cookies(devtools_tsv) == {'_t': 'tok3', '_forum_session': 'sess3'}

	# 5. 非法纯文本应返回空字典
	assert parse_linuxdo_cookies('just-a-random-string-without-equals') == {}


def test_parse_connect_snapshot_handles_partial_and_badge_text():
	snap = {
		'user': 'bob',
		'trustText': '当前 信任级别 3',
		'badge': '已达到要求',
		'badgeMet': False,
		'rings': [{'label': '访问天数', 'current': '60', 'target': '/ 50', 'met': None}],
	}
	res = parse_connect_snapshot(snap)
	assert res is not None
	assert res.trust_level == '3'
	assert res.badge_met is True
	assert res.metrics[0].met is True
	assert isinstance(SimpleNamespace(ok=True), SimpleNamespace)
