"""Linux.do 自动登录、拟人阅读与 Connect 进度解析模块。"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from utils.browser import (
	launch_login_context,
	load_browser_login_settings,
	prepare_browser_page,
	save_login_screenshot,
)
from utils.config import parse_cookies
from utils.debug import debug_print

if TYPE_CHECKING:
	from playwright.async_api import BrowserContext, Page

LINUXDO_HOME_URL = 'https://linux.do/'
LINUXDO_LOGIN_URL = 'https://linux.do/login'
LINUXDO_CONNECT_URL = 'https://connect.linux.do/'
LINUXDO_DOMAIN = '.linux.do'
LINUXDO_AUTH_COOKIE_NAMES = frozenset({'_t', '_forum_session'})
LINUXDO_SHARED_COOKIE_NAMES = frozenset({'cf_clearance', '__cf_bm'})

DEFAULT_VISITED_FILE = 'linuxdo_visited.json'
MAX_VISITED_TOPICS = 1500
TOPIC_LIST_PATHS = ('/latest', '/new', '/top')

CF_CHALLENGE_RE = re.compile(
	r'just a moment|checking your browser|verify you are human|attention required|请稍候|正在验证',
	re.I,
)
TOPIC_ID_RE = re.compile(r'/t/(?:[^/]+/)?(\d+)')
TRUST_LEVEL_RE = re.compile(r'信任级别\s*(\d+)')
NUMBER_RE = re.compile(r'([0-9]+(?:\.[0-9]+)?)')

_LINUXDO_READY_JS = """() => {
	const title = document.title || '';
	const text = (document.body?.innerText || '').slice(0, 600);
	if (/just a moment|checking your browser|verify you are human|attention required|请稍候/i.test(title + ' ' + text)) {
		return false;
	}
	return Boolean(
		document.querySelector('#main-outlet, .topic-list, #login-form, #login-account-name, #current-user, .tl3-ring, table')
	);
}"""

_CHECK_LOGIN_JS = r"""async () => {
	let apiStatus = null;
	try {
		const resp = await fetch('/session/current.json', {
			credentials: 'same-origin',
			headers: {
				Accept: 'application/json',
				'X-Requested-With': 'XMLHttpRequest',
			},
		});
		apiStatus = resp.status;
		if (resp.ok) {
			const data = await resp.json();
			const user = data && data.current_user;
			if (user && user.username) {
				return { loggedIn: true, username: String(user.username), source: 'session_api', apiStatus };
			}
		}
	} catch (e) {}

	try {
		const preloadedEl = document.querySelector('#data-preloaded');
		const raw = preloadedEl?.getAttribute('data-preloaded') || preloadedEl?.dataset?.preloaded;
		if (raw) {
			const preloaded = JSON.parse(raw);
			if (preloaded && preloaded.currentUser) {
				const user =
					typeof preloaded.currentUser === 'string'
						? JSON.parse(preloaded.currentUser)
						: preloaded.currentUser;
				if (user && user.username) {
					return { loggedIn: true, username: String(user.username), source: 'preloaded', apiStatus };
				}
			}
		}
	} catch (e) {}

	const currentUserEl = document.querySelector('#current-user, .header-dropdown-toggle.current-user');
	if (currentUserEl) {
		const img = currentUserEl.querySelector('img[alt], img[title]');
		const btn = currentUserEl.querySelector('button[title], button[aria-label], a[title], a[aria-label]');
		const profileLink = currentUserEl.querySelector('a[href*="/u/"]');
		let name = (
			(img && (img.getAttribute('alt') || img.getAttribute('title'))) ||
			(btn && (btn.getAttribute('title') || btn.getAttribute('aria-label'))) ||
			''
		).trim();
		if (!name && profileLink) {
			const href = profileLink.getAttribute('href') || '';
			const match = href.match(/\/u\/([^/?#]+)/);
			if (match) name = match[1];
		}
		return { loggedIn: true, username: name || null, source: 'dom', apiStatus };
	}
	return { loggedIn: false, username: null, source: 'none', apiStatus };
}"""

_EXTRACT_TOPICS_JS = """() => {
	const rows = document.querySelectorAll('.topic-list-item, .latest-topic-list-item');
	const items = [];
	const seen = new Set();
	for (const row of rows) {
		const link = row.querySelector('a.title, a.raw-topic-link');
		if (!link || !link.href) continue;
		if (seen.has(link.href)) continue;
		seen.add(link.href);
		items.push({
			url: link.href,
			title: (link.textContent || '').trim(),
		});
	}
	const nextLink = document.querySelector('a[rel="next"], .pagination a.next, .load-more-topics a');
	return {
		topics: items,
		nextUrl: nextLink && nextLink.href ? nextLink.href : null,
	};
}"""

_TOPIC_METRICS_JS = """() => {
	const postEls = [...document.querySelectorAll('.topic-post')].filter((el) => el.querySelector('.cooked'));
	const vh = window.innerHeight || 900;
	const visiblePostNumbers = [];
	for (const el of postEls) {
		const rect = el.getBoundingClientRect();
		if (rect.bottom > 0 && rect.top < vh) {
			const article = el.querySelector('article[data-post-id]') || el;
			const rawNum =
				el.getAttribute('data-post-number') ||
				article.getAttribute('data-post-number') ||
				el.id?.replace(/^post_/, '') ||
				article.id?.replace(/^post_/, '');
			const num = parseInt(rawNum || '', 10);
			if (Number.isFinite(num) && num > 0 && !visiblePostNumbers.includes(num)) {
				visiblePostNumbers.push(num);
			}
		}
	}
	const topicEl = document.querySelector('#topic[data-topic-id], [data-topic-id]');
	const topicId = topicEl ? parseInt(topicEl.getAttribute('data-topic-id') || '', 10) : null;
	const scrollHeight = document.documentElement.scrollHeight || document.body.scrollHeight || 0;
	const atBottom = window.scrollY + window.innerHeight >= scrollHeight - 150;
	return {
		posts: postEls.length,
		scrollHeight,
		atBottom,
		visiblePostNumbers,
		topicId: Number.isFinite(topicId) ? topicId : null,
	};
}"""

_CONNECT_SNAPSHOT_JS = """() => {
	const rings = [];
	document.querySelectorAll('.tl3-ring').forEach((ring) => {
		const label = (ring.querySelector('.tl3-ring-label')?.textContent || '').trim();
		const current = (ring.querySelector('.tl3-ring-current')?.textContent || '').trim();
		const target = (ring.querySelector('.tl3-ring-target')?.textContent || '').trim();
		const circle = ring.querySelector('.tl3-ring-circle');
		const met = circle ? circle.classList.contains('met') : null;
		if (label || current) {
			rings.push({ label, current, target, met });
		}
	});

	const bars = [];
	document.querySelectorAll('.tl3-bar-item').forEach((item) => {
		const label = (item.querySelector('.tl3-bar-label')?.textContent || '').trim();
		const numsEl = item.querySelector('.tl3-bar-nums');
		const nums = (numsEl?.textContent || '').trim();
		const fillEl = item.querySelector('.tl3-bar-fill');
		let met = null;
		if (numsEl?.classList.contains('met') || fillEl?.classList.contains('met')) {
			met = true;
		} else if (numsEl?.classList.contains('unmet') || fillEl?.classList.contains('unmet')) {
			met = false;
		}
		if (label && nums) {
			bars.push({ label, nums, met });
		}
	});

	const quotas = [];
	document.querySelectorAll('.tl3-quota-card').forEach((card) => {
		const label = (card.querySelector('.tl3-quota-label')?.textContent || '').trim();
		const nums = (card.querySelector('.tl3-quota-nums')?.textContent || '').trim();
		let met = null;
		if (card.classList.contains('met')) met = true;
		else if (card.classList.contains('unmet')) met = false;
		if (label && nums) {
			quotas.push({ label, nums, met });
		}
	});

	const vetos = [];
	document.querySelectorAll('.tl3-veto-item').forEach((item) => {
		const face = item.querySelector('.tl3-veto-front') || item;
		const label = (face.querySelector('.tl3-veto-label')?.textContent || '').trim();
		const desc = (face.querySelector('.tl3-veto-desc')?.textContent || '').trim();
		const value = (face.querySelector('.tl3-veto-value')?.textContent || '').trim();
		let met = null;
		if (item.classList.contains('met')) met = true;
		else if (item.classList.contains('unmet')) met = false;
		if (label && value !== '') {
			vetos.push({ label, desc, value, met });
		}
	});

	const titleEl = document.querySelector('.card-header .card-title');
	const title = titleEl ? titleEl.textContent.trim() : null;

	const subtitleEl = document.querySelector('.card-subtitle');
	const subtitle = subtitleEl ? subtitleEl.textContent.trim() : null;

	const statusEl = document.querySelector('.status-met, .status-unmet');
	const statusText = statusEl ? statusEl.textContent.trim() : null;

	const userEl = document.querySelector('.user-menu-info .text-primary');
	const user = userEl ? userEl.textContent.trim() : null;

	let trustText = null;
	const infoDivs = document.querySelectorAll('.user-menu-info > div');
	if (infoDivs.length >= 2) {
		trustText = (infoDivs[1].textContent || '').trim();
	}

	const badgeEl = document.querySelector('.card-header .badge');
	const badge = badgeEl ? badgeEl.textContent.trim() : null;
	let badgeMet = null;
	if (badgeEl) {
		if (badgeEl.classList.contains('badge-success') || badgeEl.classList.contains('met')) {
			badgeMet = true;
		} else if (badgeEl.classList.contains('badge-danger') || badgeEl.classList.contains('unmet')) {
			badgeMet = false;
		}
	}

	const tableRows = [];
	document.querySelectorAll('table tr').forEach((row) => {
		const cells = [...row.querySelectorAll('td')].map((td) => (td.textContent || '').trim());
		if (cells.length >= 3) {
			tableRows.push(cells.slice(0, 3));
		}
	});

	return {
		rings,
		bars,
		quotas,
		vetos,
		title,
		subtitle,
		statusText,
		user,
		trustText,
		badge,
		badgeMet,
		tableRows,
	};
}"""


def _env_bool(name: str, default: bool) -> bool:
	raw = os.getenv(name)
	if raw is None or not raw.strip():
		return default
	return raw.strip().lower() not in {'0', 'false', 'no', 'off'}


def _env_int(name: str, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
	raw = os.getenv(name)
	if raw is None or not raw.strip():
		value = default
	else:
		try:
			value = int(raw.strip())
		except ValueError:
			print(f'[WARN] Invalid integer for {name}: {raw!r}, using default {default}')
			value = default
	if minimum is not None:
		value = max(minimum, value)
	if maximum is not None:
		value = min(maximum, value)
	return value


def _env_float(name: str, default: float, *, minimum: float | None = None, maximum: float | None = None) -> float:
	raw = os.getenv(name)
	if raw is None or not raw.strip():
		value = default
	else:
		try:
			value = float(raw.strip())
		except ValueError:
			print(f'[WARN] Invalid float for {name}: {raw!r}, using default {default}')
			value = default
	if minimum is not None:
		value = max(minimum, value)
	if maximum is not None:
		value = min(maximum, value)
	return value


def _parse_bool_value(value: Any, default: bool) -> bool:
	if isinstance(value, bool):
		return value
	if isinstance(value, str):
		stripped = value.strip().lower()
		if stripped in {'1', 'true', 'yes', 'on'}:
			return True
		if stripped in {'0', 'false', 'no', 'off'}:
			return False
	return default


def parse_linuxdo_cookies(cookies_data: dict[str, Any] | list[Any] | str | None) -> dict[str, str]:
	"""解析 Linux.do Cookies，兼容标准 Header 串、JSON 对象/数组与 DevTools Tab 表格复制文本。"""
	if cookies_data is None:
		return {}

	if isinstance(cookies_data, dict):
		return {
			str(k).strip(): str(v).strip()
			for k, v in cookies_data.items()
			if k is not None and str(k).strip() and v is not None and str(v).strip()
		}

	if isinstance(cookies_data, list):
		result: dict[str, str] = {}
		for item in cookies_data:
			if not isinstance(item, dict):
				continue
			name = str(item.get('name') or '').strip()
			value = str(item.get('value') or '').strip()
			if name and value:
				result[name] = value
		return result

	if not isinstance(cookies_data, str):
		return {}

	text = cookies_data.strip()
	if not text:
		return {}

	if text.lower().startswith('cookie:'):
		text = text[7:].strip()

	# 1. JSON 对象或 Cookie 插件导出的 JSON 数组
	if (text.startswith('{') and text.endswith('}')) or (text.startswith('[') and text.endswith(']')):
		try:
			parsed_json = json.loads(text)
			if isinstance(parsed_json, (dict, list)):
				parsed = parse_linuxdo_cookies(parsed_json)
				if parsed:
					return parsed
		except json.JSONDecodeError:
			pass

	# 2. Chrome DevTools Application -> Cookies 表格全选复制（Tab 分隔多行）
	if '\t' in text:
		tab_cookies: dict[str, str] = {}
		for raw_line in text.splitlines():
			line = raw_line.strip()
			if not line or '\t' not in line:
				continue
			parts = [p.strip() for p in raw_line.split('\t')]
			if len(parts) < 2:
				continue
			name, value = parts[0], parts[1]
			if not name or not value:
				continue
			if name.lower() == 'name' and value.lower() == 'value':
				continue
			tab_cookies[name] = value
		if tab_cookies:
			return tab_cookies

	# 3. 标准分号分隔（或逐行 name=value）
	normalized = text.replace('\r\n', ';').replace('\n', ';')
	return {k: v for k, v in parse_cookies(normalized).items() if k and v}


def _describe_cookie_shape(raw: str | None) -> str:
	"""返回不含明文的 Cookie 格式特征，便于排查配置错误。"""
	if not raw:
		return 'empty'
	lines = len(raw.splitlines())
	has_tab = '\t' in raw
	has_json_brace = '{' in raw or '[' in raw
	flags = [
		f'len={len(raw)}',
		f'lines={lines}',
		f'has_eq={"=" in raw}',
		f'has_semi={";" in raw}',
		f'has_tab={has_tab}',
		f'has_json_brace={has_json_brace}',
	]
	return ', '.join(flags)


@dataclass
class LinuxDoAccount:
	"""Linux.do 账号配置。"""

	name: str
	cookies: dict[str, Any] | list[Any] | str | None = None
	username: str | None = None
	password: str | None = None
	use_proxy: bool = False
	persist_profile: bool = True

	def parsed_cookies(self) -> dict[str, str]:
		return parse_linuxdo_cookies(self.cookies)

	def has_cookies(self) -> bool:
		return bool(self.parsed_cookies())

	def has_credentials(self) -> bool:
		return bool(self.username and self.password)


@dataclass(frozen=True)
class LinuxDoBrowseSettings:
	"""Linux.do 拟人阅读参数（整合 AutoReader 3.6 随机节奏策略）。"""

	browse_enabled: bool = False
	max_topics: int = 10
	max_duration_minutes: float = 8.0
	scroll_interval_min_ms: int = 1200
	scroll_interval_max_ms: int = 2600
	scroll_step_min_px: int = 300
	scroll_step_max_px: int = 600
	random_pause_chance: float = 0.15
	random_pause_min_ms: int = 2000
	random_pause_max_ms: int = 6000
	bottom_wait_seconds: float = 4.0
	max_scrolls_per_topic: int = 25
	like_probability: float = 0.0
	visited_file: Path = Path(DEFAULT_VISITED_FILE)

	def next_scroll_step(self) -> int:
		lo = min(self.scroll_step_min_px, self.scroll_step_max_px)
		hi = max(self.scroll_step_min_px, self.scroll_step_max_px)
		return random.randint(lo, hi)  # nosec B311

	def next_scroll_delay_seconds(self) -> float:
		lo = min(self.scroll_interval_min_ms, self.scroll_interval_max_ms)
		hi = max(self.scroll_interval_min_ms, self.scroll_interval_max_ms)
		delay_ms = random.randint(lo, hi)  # nosec B311
		if self.random_pause_chance > 0 and random.random() < self.random_pause_chance:  # nosec B311
			plo = min(self.random_pause_min_ms, self.random_pause_max_ms)
			phi = max(self.random_pause_min_ms, self.random_pause_max_ms)
			delay_ms += random.randint(plo, phi)  # nosec B311
		return delay_ms / 1000.0

	def next_bottom_wait_seconds(self) -> float:
		base = max(0.5, self.bottom_wait_seconds)
		return random.uniform(base, base * 2.0)  # nosec B311


@dataclass
class ConnectMetric:
	"""Connect 页面单条信任级别进度指标。"""

	label: str
	current: str
	target: str | None = None
	met: bool | None = None
	section: str | None = None
	desc: str | None = None
	kind: str = 'progress'


@dataclass
class ConnectProgress:
	"""connect.linux.do 信任级别进度摘要。"""

	user: str | None = None
	trust_level: str | None = None
	badge: str | None = None
	badge_met: bool | None = None
	title: str | None = None
	subtitle: str | None = None
	status_text: str | None = None
	metrics: list[ConnectMetric] = field(default_factory=list)
	source: str = 'unknown'

	def has_data(self) -> bool:
		return bool(self.metrics or self.user or self.trust_level or self.badge)


@dataclass
class BrowseStats:
	"""单次浏览阅读统计。"""

	topics_read: int = 0
	posts_seen: int = 0
	likes_given: int = 0
	timings_sent: int = 0
	elapsed_seconds: float = 0.0
	stopped_reason: str = ''


@dataclass
class LinuxDoRunResult:
	"""单个 Linux.do 账号的执行结果。"""

	account_name: str
	success: bool
	auth_method: str | None = None
	logged_in_user: str | None = None
	browse_stats: BrowseStats | None = None
	connect_progress: ConnectProgress | None = None
	connect_error: str | None = None
	error: str | None = None


def load_linuxdo_browse_settings() -> LinuxDoBrowseSettings:
	"""从环境变量加载浏览参数，兼容旧版 BROWSE_ENABLED（默认与点赞一致暂时关闭）。"""
	if os.getenv('LINUXDO_BROWSE_ENABLED') is not None:
		browse_enabled = _env_bool('LINUXDO_BROWSE_ENABLED', False)
	else:
		browse_enabled = _env_bool('BROWSE_ENABLED', False)

	interval_min = _env_int('LINUXDO_SCROLL_INTERVAL_MIN_MS', 1200, minimum=300, maximum=60000)
	interval_max = _env_int('LINUXDO_SCROLL_INTERVAL_MAX_MS', 2600, minimum=300, maximum=60000)
	if interval_max < interval_min:
		interval_min, interval_max = interval_max, interval_min

	step_min = _env_int('LINUXDO_SCROLL_STEP_MIN_PX', 300, minimum=50, maximum=5000)
	step_max = _env_int('LINUXDO_SCROLL_STEP_MAX_PX', 600, minimum=50, maximum=5000)
	if step_max < step_min:
		step_min, step_max = step_max, step_min

	pause_min = _env_int('LINUXDO_RANDOM_PAUSE_MIN_MS', 2000, minimum=0, maximum=60000)
	pause_max = _env_int('LINUXDO_RANDOM_PAUSE_MAX_MS', 6000, minimum=0, maximum=60000)
	if pause_max < pause_min:
		pause_min, pause_max = pause_max, pause_min

	visited_file = Path(os.getenv('LINUXDO_VISITED_FILE', DEFAULT_VISITED_FILE).strip() or DEFAULT_VISITED_FILE)

	return LinuxDoBrowseSettings(
		browse_enabled=browse_enabled,
		max_topics=_env_int('LINUXDO_MAX_TOPICS', 10, minimum=0, maximum=200),
		max_duration_minutes=_env_float('LINUXDO_MAX_DURATION_MINUTES', 8.0, minimum=0.5, maximum=120.0),
		scroll_interval_min_ms=interval_min,
		scroll_interval_max_ms=interval_max,
		scroll_step_min_px=step_min,
		scroll_step_max_px=step_max,
		random_pause_chance=_env_float('LINUXDO_RANDOM_PAUSE_CHANCE', 0.15, minimum=0.0, maximum=1.0),
		random_pause_min_ms=pause_min,
		random_pause_max_ms=pause_max,
		bottom_wait_seconds=_env_float('LINUXDO_BOTTOM_WAIT_SECONDS', 4.0, minimum=0.5, maximum=30.0),
		max_scrolls_per_topic=_env_int('LINUXDO_MAX_SCROLLS_PER_TOPIC', 25, minimum=1, maximum=200),
		like_probability=_env_float('LINUXDO_LIKE_PROBABILITY', 0.0, minimum=0.0, maximum=1.0),
		visited_file=visited_file,
	)


def _build_accounts_from_json_list(
	payload: list[Any], default_use_proxy: bool, env_name: str
) -> list[LinuxDoAccount] | None:
	"""从 JSON 数组构建多个 LinuxDoAccount（兼容账号对象列表或 Cookie 字符串列表）。"""
	accounts: list[LinuxDoAccount] = []
	for index, item in enumerate(payload):
		if isinstance(item, str):
			account = LinuxDoAccount(
				name=f'LinuxDo {index + 1}',
				cookies=item,
				use_proxy=default_use_proxy,
				persist_profile=True,
			)
			if not account.has_cookies():
				print(f'ERROR: {env_name} 第 {index + 1} 项 Cookie 格式无效')
				return None
			accounts.append(account)
			continue

		if not isinstance(item, dict):
			print(f'ERROR: {env_name} 第 {index + 1} 项必须是 JSON 对象或 Cookie 字符串')
			return None

		raw_name = item.get('name')
		if 'name' in item and (not isinstance(raw_name, str) or not raw_name.strip()):
			print(f'ERROR: {env_name} 第 {index + 1} 项 name 不能为空')
			return None
		name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else f'LinuxDo {index + 1}'

		username_val = item.get('username') or item.get('email')
		password_val = item.get('password')
		username = username_val.strip() if isinstance(username_val, str) and username_val.strip() else None
		password = password_val if isinstance(password_val, str) and password_val else None

		account = LinuxDoAccount(
			name=name,
			cookies=item.get('cookies'),
			username=username,
			password=password,
			use_proxy=_parse_bool_value(item.get('use_proxy'), default_use_proxy),
			persist_profile=_parse_bool_value(item.get('persist_profile'), True),
		)
		if not account.has_cookies() and not account.has_credentials():
			print(f'ERROR: {env_name} 第 {index + 1} 项至少需要 cookies 或 username+password')
			return None
		accounts.append(account)

	return accounts


def _try_parse_multi_accounts_from_cookies_env(
	cookies_str: str,
	default_use_proxy: bool,
) -> list[LinuxDoAccount] | None:
	"""容错识别误填在 LINUXDO_COOKIES 里的多账号格式（JSON 多账号数组或多行独立账号 Cookie）。"""
	text = cookies_str.strip()

	# 1. JSON 数组：仅当元素为账号对象（含 cookies/username/email）或字符串列表时视为多账号，
	#    避免把单账号浏览器扩展导出的 [{"name": "_t", "value": "..."}] 误判为多账号。
	if text.startswith('[') and text.endswith(']'):
		try:
			payload = json.loads(text)
		except json.JSONDecodeError:
			payload = None
		if isinstance(payload, list) and payload:
			is_str_list = all(isinstance(item, str) for item in payload)
			is_account_dict_list = all(
				isinstance(item, dict) and any(k in item for k in ('cookies', 'username', 'email', 'password'))
				for item in payload
			)
			if is_str_list or is_account_dict_list:
				return _build_accounts_from_json_list(payload, default_use_proxy, 'LINUXDO_COOKIES')

	# 2. 多行独立 Cookie 串：每行都含 _t= 或 _forum_session=（排除 DevTools Tab 表格）
	if '\t' not in text:
		non_empty_lines = [line.strip() for line in text.splitlines() if line.strip() and line.strip() != '---']
		if len(non_empty_lines) >= 2:
			parsed_lines = [parse_linuxdo_cookies(line) for line in non_empty_lines]
			if all(('_t' in ck or '_forum_session' in ck) for ck in parsed_lines):
				# 只有存在至少两份重复核心 Cookie 键（如两行都含 _t，或两行都含 _forum_session）时才拆分为多账号，
				# 防止把同一账号拆成两行写（一行 _t=...、下一行 _forum_session=...）误拆。
				t_count = sum(1 for ck in parsed_lines if '_t' in ck)
				sess_count = sum(1 for ck in parsed_lines if '_forum_session' in ck)
				if t_count >= 2 or sess_count >= 2:
					return [
						LinuxDoAccount(
							name=f'LinuxDo {idx + 1}',
							cookies=line,
							use_proxy=default_use_proxy,
							persist_profile=True,
						)
						for idx, line in enumerate(non_empty_lines)
					]

	return None


def load_linuxdo_accounts() -> list[LinuxDoAccount] | None:
	"""加载 Linux.do 账号配置。

	优先级：
	1. LINUXDO_ACCOUNTS（JSON 数组，支持多账号）
	2. 单账号环境变量 LINUXDO_COOKIES / LINUXDO_USERNAME / LINUXDO_PASSWORD（兼容旧版 USERNAME / PASSWORD，
	   并兼容在 LINUXDO_COOKIES 中填入多账号 JSON 数组或多行独立 Cookie）
	"""
	default_use_proxy = _env_bool('LINUXDO_USE_PROXY', False)
	accounts_raw = os.getenv('LINUXDO_ACCOUNTS', '').strip()

	if accounts_raw:
		try:
			payload = json.loads(accounts_raw)
		except json.JSONDecodeError as exc:
			print(f'ERROR: LINUXDO_ACCOUNTS JSON 解析失败: {exc}')
			return None

		if not isinstance(payload, list) or not payload:
			print('ERROR: LINUXDO_ACCOUNTS 必须为非空 JSON 数组 [...]')
			return None

		return _build_accounts_from_json_list(payload, default_use_proxy, 'LINUXDO_ACCOUNTS')

	cookies_str = os.getenv('LINUXDO_COOKIES', '').strip() or None
	username = os.getenv('LINUXDO_USERNAME', '').strip() or None
	password = os.getenv('LINUXDO_PASSWORD', '') or None

	if cookies_str:
		stripped_cookies = cookies_str.strip()
		if stripped_cookies.startswith(('[', '{')):
			try:
				json.loads(stripped_cookies)
			except json.JSONDecodeError as exc:
				print(
					f'ERROR: LINUXDO_COOKIES 检测到 JSON 格式但解析失败: {exc}。'
					'请检查是否包含未转义的英文双引号（建议只保留 _t 和 _forum_session）或多余逗号；多账号请使用 LINUXDO_ACCOUNTS'
				)
				return None

		multi_accounts = _try_parse_multi_accounts_from_cookies_env(cookies_str, default_use_proxy)
		if multi_accounts is not None:
			print(
				f'[INFO] 从 LINUXDO_COOKIES 自动识别到 {len(multi_accounts)} 个账号（多账号建议改用 LINUXDO_ACCOUNTS）'
			)
			return multi_accounts

	# 仅在未配置任何 LINUXDO_* 凭据且旧版 USERNAME+PASSWORD 成对存在时启用兼容，避免误读系统 USERNAME 变量。
	if not cookies_str and not username and not password:
		legacy_user = os.getenv('USERNAME', '').strip()
		legacy_pass = os.getenv('PASSWORD', '')
		if legacy_user and legacy_pass:
			username = legacy_user
			password = legacy_pass

	if not cookies_str and not (username and password):
		print(
			'ERROR: 未找到 Linux.do 账号配置，请设置 LINUXDO_ACCOUNTS 或 LINUXDO_COOKIES / LINUXDO_USERNAME + LINUXDO_PASSWORD'
		)
		return None

	display_name = username or 'LinuxDo 1'
	account = LinuxDoAccount(
		name=display_name,
		cookies=cookies_str,
		username=username,
		password=password,
		use_proxy=default_use_proxy,
		persist_profile=True,
	)
	if not account.has_cookies() and not account.has_credentials():
		shape = _describe_cookie_shape(cookies_str)
		print(
			'ERROR: LINUXDO_COOKIES 格式无效且未提供有效的用户名和密码 '
			f'({shape})。请使用 "name=value" 格式，例如: _t=你的_t值; _forum_session=你的_forum_session值'
		)
		return None
	return [account]


def extract_topic_id(url: str) -> str:
	"""从 Linux.do 话题 URL 中提取数字话题 ID。"""
	match = TOPIC_ID_RE.search(url or '')
	return match.group(1) if match else ''


def load_visited_topics(path: Path) -> dict[str, list[str]]:
	"""加载按账号分桶的已读话题 ID 记录。"""
	if not path.exists():
		return {}
	try:
		raw = json.loads(path.read_text(encoding='utf-8'))
	except Exception as exc:
		print(f'[WARN] 读取已读记录失败 ({path}): {exc}')
		return {}

	if isinstance(raw, list):
		return {'default': [str(item) for item in raw if item]}
	if isinstance(raw, dict):
		result: dict[str, list[str]] = {}
		for key, value in raw.items():
			if isinstance(key, str) and isinstance(value, list):
				result[key] = [str(item) for item in value if item][-MAX_VISITED_TOPICS:]
		return result
	return {}


def save_visited_topics(path: Path, visited_map: dict[str, list[str]]) -> None:
	"""保存已读话题记录到 JSON 文件。"""
	try:
		if path.parent and str(path.parent) not in {'', '.'}:
			path.parent.mkdir(parents=True, exist_ok=True)
		trimmed = {k: v[-MAX_VISITED_TOPICS:] for k, v in visited_map.items()}
		path.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2), encoding='utf-8')
	except Exception as exc:
		print(f'[WARN] 保存已读记录失败 ({path}): {exc}')


def record_visited_topic(visited: list[str], topic_id: str, max_items: int = MAX_VISITED_TOPICS) -> list[str]:
	"""去重追加已读话题 ID 并限制最大保存数量。"""
	if not topic_id:
		return visited
	if topic_id not in visited:
		visited.append(topic_id)
	if len(visited) > max_items:
		return visited[-max_items:]
	return visited


def _parse_number(text: str) -> float | None:
	cleaned = text.replace(',', '').strip()
	match = NUMBER_RE.search(cleaned)
	if not match:
		return None
	try:
		return float(match.group(1))
	except ValueError:
		return None


def _compute_met(current_text: str, target_text: str | None, explicit_met: bool | None) -> bool | None:
	if explicit_met is not None:
		return explicit_met
	if not target_text:
		return None
	cur = _parse_number(current_text)
	tgt = _parse_number(target_text)
	if cur is None or tgt is None:
		return None
	return cur >= tgt


def _split_ratio_text(text: str) -> tuple[str, str | None]:
	"""将 "2/10" 或 "0 / 5" 拆分为 (current, target)。"""
	cleaned = text.strip()
	if '/' not in cleaned:
		return cleaned, None
	left, _, right = cleaned.partition('/')
	return left.strip(), right.strip() or None


def _compute_quota_met(current_text: str, target_text: str | None, explicit_met: bool | None) -> bool | None:
	if explicit_met is not None:
		return explicit_met
	if not target_text:
		return None
	cur = _parse_number(current_text)
	tgt = _parse_number(target_text)
	if cur is None or tgt is None:
		return None
	return cur <= tgt


def parse_connect_snapshot(snapshot: dict[str, Any]) -> ConnectProgress | None:
	"""将页面采集到的 Connect DOM 快照转为结构化进度（完整覆盖活跃程度、互动参与、合规记录，兼容旧版 table）。"""
	if not isinstance(snapshot, dict):
		return None

	title_raw = snapshot.get('title')
	title = title_raw.strip() if isinstance(title_raw, str) and title_raw.strip() else None

	subtitle_raw = snapshot.get('subtitle')
	subtitle = subtitle_raw.strip() if isinstance(subtitle_raw, str) and subtitle_raw.strip() else None

	status_raw = snapshot.get('statusText')
	status_text = status_raw.strip() if isinstance(status_raw, str) and status_raw.strip() else None

	user = snapshot.get('user')
	user_str = user.strip() if isinstance(user, str) and user.strip() else None
	if not user_str and subtitle:
		# 例: "@username · 过去 100 天内的数据"
		head = subtitle.split('·', 1)[0].strip()
		if head.startswith('@') and len(head) > 1:
			user_str = head

	trust_level: str | None = None
	trust_text = snapshot.get('trustText')
	if isinstance(trust_text, str):
		match = TRUST_LEVEL_RE.search(trust_text)
		if match:
			trust_level = match.group(1)

	badge_raw = snapshot.get('badge')
	badge = badge_raw.strip() if isinstance(badge_raw, str) and badge_raw.strip() else None
	badge_met_raw = snapshot.get('badgeMet')
	badge_met: bool | None = badge_met_raw if isinstance(badge_met_raw, bool) else None
	if badge and badge_met is None:
		if '未达到' in badge:
			badge_met = False
		elif '达到' in badge:
			badge_met = True
	elif badge and badge_met is not True and '达到' in badge and '未达到' not in badge:
		badge_met = True

	metrics: list[ConnectMetric] = []
	source_parts: list[str] = []

	rings = snapshot.get('rings')
	if isinstance(rings, list) and rings:
		added = 0
		for ring in rings:
			if not isinstance(ring, dict):
				continue
			label = str(ring.get('label') or '').strip()
			current = str(ring.get('current') or '').strip()
			target_val = str(ring.get('target') or '').strip()
			target = target_val.lstrip('/').strip() if target_val else None
			explicit_met = ring.get('met') if isinstance(ring.get('met'), bool) else None
			if not label or not current:
				continue
			metrics.append(
				ConnectMetric(
					label=label,
					current=current,
					target=target or None,
					met=_compute_met(current, target, explicit_met),
					section='活跃程度',
					kind='progress',
				)
			)
			added += 1
		if added:
			source_parts.append('tl3-ring')

	bars = snapshot.get('bars')
	if isinstance(bars, list) and bars:
		added = 0
		for bar in bars:
			if not isinstance(bar, dict):
				continue
			label = str(bar.get('label') or '').strip()
			nums = str(bar.get('nums') or '').strip()
			explicit_met = bar.get('met') if isinstance(bar.get('met'), bool) else None
			if not label or not nums:
				continue
			current, target = _split_ratio_text(nums)
			metrics.append(
				ConnectMetric(
					label=label,
					current=current,
					target=target,
					met=_compute_met(current, target, explicit_met),
					section='互动参与',
					kind='progress',
				)
			)
			added += 1
		if added:
			source_parts.append('tl3-bars')

	quotas = snapshot.get('quotas')
	if isinstance(quotas, list) and quotas:
		added = 0
		for quota in quotas:
			if not isinstance(quota, dict):
				continue
			label = str(quota.get('label') or '').strip()
			nums = str(quota.get('nums') or '').strip()
			explicit_met = quota.get('met') if isinstance(quota.get('met'), bool) else None
			if not label or not nums:
				continue
			current, target = _split_ratio_text(nums)
			metrics.append(
				ConnectMetric(
					label=label,
					current=current,
					target=target,
					met=_compute_quota_met(current, target, explicit_met),
					section='合规记录',
					kind='quota',
				)
			)
			added += 1
		if added:
			source_parts.append('tl3-quota')

	vetos = snapshot.get('vetos')
	if isinstance(vetos, list) and vetos:
		added = 0
		for veto in vetos:
			if not isinstance(veto, dict):
				continue
			label = str(veto.get('label') or '').strip()
			desc = str(veto.get('desc') or '').strip() or None
			value = str(veto.get('value') if veto.get('value') is not None else '').strip()
			explicit_met = veto.get('met') if isinstance(veto.get('met'), bool) else None
			if not label or value == '':
				continue
			met = explicit_met
			if met is None:
				val_num = _parse_number(value)
				if val_num is not None:
					met = val_num == 0
			metrics.append(
				ConnectMetric(
					label=label,
					current=value,
					target=None,
					met=met,
					section='合规记录',
					desc=desc,
					kind='veto',
				)
			)
			added += 1
		if added:
			source_parts.append('tl3-veto')

	source = '+'.join(source_parts) if source_parts else 'unknown'

	if not metrics:
		table_rows = snapshot.get('tableRows')
		if isinstance(table_rows, list):
			for row in table_rows:
				if not isinstance(row, list) or len(row) < 3:
					continue
				label = str(row[0] or '').strip()
				current = str(row[1] or '').strip() or '0'
				target = str(row[2] or '').strip() or None
				if not label:
					continue
				metrics.append(
					ConnectMetric(
						label=label,
						current=current,
						target=target,
						met=_compute_met(current, target, None),
					)
				)
			if metrics:
				source = 'table'

	progress = ConnectProgress(
		user=user_str,
		trust_level=trust_level,
		badge=badge,
		badge_met=badge_met,
		title=title,
		subtitle=subtitle,
		status_text=status_text,
		metrics=metrics,
		source=source,
	)
	return progress if progress.has_data() else None


class _ConnectHTMLParser(HTMLParser):
	"""零第三方依赖的 Connect 页面 HTML 解析器（支持新版 tl3 全区块与旧版 table 回退）。"""

	def __init__(self) -> None:
		super().__init__()
		self.rings: list[dict[str, Any]] = []
		self.bars: list[dict[str, Any]] = []
		self.quotas: list[dict[str, Any]] = []
		self.vetos: list[dict[str, Any]] = []
		self.table_rows: list[list[str]] = []
		self.title: str | None = None
		self.subtitle: str | None = None
		self.status_text: str | None = None
		self.user: str | None = None
		self.trust_text: str | None = None
		self.badge: str | None = None
		self.badge_met: bool | None = None

		self._stack: list[tuple[str, set[str]]] = []
		self._current_ring: dict[str, Any] | None = None
		self._ring_field: str | None = None
		self._current_bar: dict[str, Any] | None = None
		self._bar_field: str | None = None
		self._current_quota: dict[str, Any] | None = None
		self._quota_field: str | None = None
		self._current_veto: dict[str, Any] | None = None
		self._veto_field: str | None = None
		self._in_veto_front = False
		self._in_td = False
		self._current_row: list[str] | None = None
		self._cell_buf: list[str] = []
		self._capture_target: str | None = None
		self._capture_buf: list[str] = []
		self._user_menu_div_index = 0

	def _inside_class(self, class_name: str) -> bool:
		return any(class_name in classes for _, classes in self._stack)

	def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
		attr_map = dict(attrs)
		classes = set((attr_map.get('class') or '').split())

		# 1. 活跃程度 (.tl3-ring)
		if 'tl3-ring' in classes:
			self._current_ring = {'label': '', 'current': '', 'target': '', 'met': None}
		elif self._current_ring is not None:
			if 'tl3-ring-circle' in classes:
				if 'met' in classes:
					self._current_ring['met'] = True
				elif 'unmet' in classes:
					self._current_ring['met'] = False
			elif 'tl3-ring-label' in classes:
				self._ring_field = 'label'
			elif 'tl3-ring-current' in classes:
				self._ring_field = 'current'
			elif 'tl3-ring-target' in classes:
				self._ring_field = 'target'

		# 2. 互动参与 (.tl3-bar-item)
		if 'tl3-bar-item' in classes:
			self._current_bar = {'label': '', 'nums': '', 'met': None}
		elif self._current_bar is not None:
			if 'tl3-bar-label' in classes:
				self._bar_field = 'label'
			elif 'tl3-bar-nums' in classes:
				self._bar_field = 'nums'
				if 'met' in classes:
					self._current_bar['met'] = True
				elif 'unmet' in classes:
					self._current_bar['met'] = False
			elif 'tl3-bar-fill' in classes and self._current_bar['met'] is None:
				if 'met' in classes:
					self._current_bar['met'] = True
				elif 'unmet' in classes:
					self._current_bar['met'] = False

		# 3. 合规记录-配额 (.tl3-quota-card)
		if 'tl3-quota-card' in classes:
			met_val: bool | None = True if 'met' in classes else (False if 'unmet' in classes else None)
			self._current_quota = {'label': '', 'nums': '', 'met': met_val}
		elif self._current_quota is not None:
			if 'tl3-quota-label' in classes:
				self._quota_field = 'label'
			elif 'tl3-quota-nums' in classes:
				self._quota_field = 'nums'

		# 4. 合规记录-一票否决 (.tl3-veto-item，仅采集 .tl3-veto-front 避免正反面重复)
		if 'tl3-veto-item' in classes:
			met_val = True if 'met' in classes else (False if 'unmet' in classes else None)
			self._current_veto = {'label': '', 'desc': '', 'value': '', 'met': met_val}
			self._in_veto_front = False
		elif self._current_veto is not None:
			if 'tl3-veto-front' in classes:
				self._in_veto_front = True
			elif self._in_veto_front:
				if 'tl3-veto-label' in classes:
					self._veto_field = 'label'
				elif 'tl3-veto-desc' in classes:
					self._veto_field = 'desc'
				elif 'tl3-veto-value' in classes:
					self._veto_field = 'value'

		# 5. 头部与状态文本
		if self._inside_class('user-menu-info'):
			if tag == 'div' and self._stack and 'user-menu-info' in self._stack[-1][1]:
				self._user_menu_div_index += 1
				if self._user_menu_div_index == 2 and self.trust_text is None:
					self._capture_target = 'trust'
					self._capture_buf = []
			if 'text-primary' in classes and self.user is None:
				self._capture_target = 'user'
				self._capture_buf = []

		if 'card-title' in classes and self._inside_class('card-header') and self.title is None:
			self._capture_target = 'title'
			self._capture_buf = []

		if 'card-subtitle' in classes and self.subtitle is None:
			self._capture_target = 'subtitle'
			self._capture_buf = []

		if ('status-met' in classes or 'status-unmet' in classes) and self.status_text is None:
			self._capture_target = 'status'
			self._capture_buf = []

		if 'badge' in classes and self._inside_class('card-header') and self.badge is None:
			self._capture_target = 'badge'
			self._capture_buf = []
			if 'badge-success' in classes or 'met' in classes:
				self.badge_met = True
			elif 'badge-danger' in classes or 'unmet' in classes:
				self.badge_met = False

		if tag == 'tr':
			self._current_row = []
		elif tag == 'td' and self._current_row is not None:
			self._in_td = True
			self._cell_buf = []

		self._stack.append((tag, classes))

	def handle_data(self, data: str) -> None:
		if self._current_ring is not None and self._ring_field is not None:
			self._current_ring[self._ring_field] += data
		if self._current_bar is not None and self._bar_field is not None:
			self._current_bar[self._bar_field] += data
		if self._current_quota is not None and self._quota_field is not None:
			self._current_quota[self._quota_field] += data
		if self._current_veto is not None and self._in_veto_front and self._veto_field is not None:
			self._current_veto[self._veto_field] += data
		if self._capture_target is not None:
			self._capture_buf.append(data)
		if self._in_td:
			self._cell_buf.append(data)

	def handle_endtag(self, tag: str) -> None:
		popped_classes: set[str] = set()
		if self._stack:
			_, popped_classes = self._stack.pop()

		if self._current_ring is not None:
			if (
				('tl3-ring-label' in popped_classes and self._ring_field == 'label')
				or ('tl3-ring-current' in popped_classes and self._ring_field == 'current')
				or ('tl3-ring-target' in popped_classes and self._ring_field == 'target')
			):
				self._ring_field = None
			if 'tl3-ring' in popped_classes:
				self.rings.append(
					{
						'label': self._current_ring['label'].strip(),
						'current': self._current_ring['current'].strip(),
						'target': self._current_ring['target'].strip(),
						'met': self._current_ring['met'],
					}
				)
				self._current_ring = None
				self._ring_field = None

		if self._current_bar is not None:
			if ('tl3-bar-label' in popped_classes and self._bar_field == 'label') or (
				'tl3-bar-nums' in popped_classes and self._bar_field == 'nums'
			):
				self._bar_field = None
			if 'tl3-bar-item' in popped_classes:
				self.bars.append(
					{
						'label': self._current_bar['label'].strip(),
						'nums': self._current_bar['nums'].strip(),
						'met': self._current_bar['met'],
					}
				)
				self._current_bar = None
				self._bar_field = None

		if self._current_quota is not None:
			if ('tl3-quota-label' in popped_classes and self._quota_field == 'label') or (
				'tl3-quota-nums' in popped_classes and self._quota_field == 'nums'
			):
				self._quota_field = None
			if 'tl3-quota-card' in popped_classes:
				self.quotas.append(
					{
						'label': self._current_quota['label'].strip(),
						'nums': self._current_quota['nums'].strip(),
						'met': self._current_quota['met'],
					}
				)
				self._current_quota = None
				self._quota_field = None

		if self._current_veto is not None:
			if (
				('tl3-veto-label' in popped_classes and self._veto_field == 'label')
				or ('tl3-veto-desc' in popped_classes and self._veto_field == 'desc')
				or ('tl3-veto-value' in popped_classes and self._veto_field == 'value')
			):
				self._veto_field = None
			if 'tl3-veto-front' in popped_classes:
				self._in_veto_front = False
			if 'tl3-veto-item' in popped_classes:
				self.vetos.append(
					{
						'label': self._current_veto['label'].strip(),
						'desc': self._current_veto['desc'].strip(),
						'value': self._current_veto['value'].strip(),
						'met': self._current_veto['met'],
					}
				)
				self._current_veto = None
				self._veto_field = None
				self._in_veto_front = False

		if self._capture_target == 'user' and 'text-primary' in popped_classes:
			self.user = ''.join(self._capture_buf).strip() or None
			self._capture_target = None
		elif self._capture_target == 'trust' and tag == 'div':
			self.trust_text = ''.join(self._capture_buf).strip() or None
			self._capture_target = None
		elif self._capture_target == 'title' and 'card-title' in popped_classes:
			self.title = ''.join(self._capture_buf).strip() or None
			self._capture_target = None
		elif self._capture_target == 'subtitle' and 'card-subtitle' in popped_classes:
			self.subtitle = ''.join(self._capture_buf).strip() or None
			self._capture_target = None
		elif self._capture_target == 'status' and ('status-met' in popped_classes or 'status-unmet' in popped_classes):
			self.status_text = ''.join(self._capture_buf).strip() or None
			self._capture_target = None
		elif self._capture_target == 'badge' and 'badge' in popped_classes:
			self.badge = ''.join(self._capture_buf).strip() or None
			self._capture_target = None

		if tag == 'td' and self._in_td and self._current_row is not None:
			self._current_row.append(''.join(self._cell_buf).strip())
			self._in_td = False
			self._cell_buf = []
		elif tag == 'tr' and self._current_row is not None:
			if len(self._current_row) >= 3:
				self.table_rows.append(self._current_row[:3])
			self._current_row = None


def parse_connect_html(html: str) -> ConnectProgress | None:
	"""解析 connect.linux.do HTML 文本。"""
	if not html or not html.strip():
		return None
	parser = _ConnectHTMLParser()
	parser.feed(html)
	return parse_connect_snapshot(
		{
			'rings': parser.rings,
			'bars': parser.bars,
			'quotas': parser.quotas,
			'vetos': parser.vetos,
			'title': parser.title,
			'subtitle': parser.subtitle,
			'statusText': parser.status_text,
			'user': parser.user,
			'trustText': parser.trust_text,
			'badge': parser.badge,
			'badgeMet': parser.badge_met,
			'tableRows': parser.table_rows,
		}
	)


async def _safe_page_title(page: Page) -> str:
	if not hasattr(page, 'title'):
		return ''
	try:
		title = await page.title()
		return str(title or '').strip()
	except Exception:
		return ''


def _redact_url_for_log(url: str) -> str:
	"""返回不含 query/fragment 敏感参数的 host+path，便于安全排障。"""
	if not url:
		return ''
	parts = urlsplit(url)
	if not parts.netloc:
		return parts.path[:120]
	return f'{parts.scheme}://{parts.netloc}{parts.path}'


async def wait_for_linuxdo_ready(page: Page, timeout_ms: int = 30_000) -> bool:
	"""等待 Linux.do 页面或 Cloudflare 盾放行（遇到 Turnstile 时自动尝试一次点击过盾）。"""
	try:
		await page.wait_for_load_state('domcontentloaded', timeout=min(timeout_ms, 30_000))
	except Exception:  # nosec B110
		pass

	first_wait_ms = min(timeout_ms, 20_000)
	try:
		await page.wait_for_function(_LINUXDO_READY_JS, timeout=first_wait_ms)
		return True
	except Exception:  # nosec B110
		pass

	# 首次等待未放行时，若检测到 Cloudflare Turnstile 验证框，尝试点击后给一段二次等待窗口
	if await _try_click_cf_turnstile(page):
		debug_print('[INFO] Linux.do 页面检测到 Cloudflare 验证框，已尝试点击并继续等待')
		try:
			await page.wait_for_function(_LINUXDO_READY_JS, timeout=min(timeout_ms, 15_000))
			return True
		except Exception:  # nosec B110
			pass

	await asyncio.sleep(2)
	title = await _safe_page_title(page)
	if title and CF_CHALLENGE_RE.search(title):
		return False
	try:
		return bool(await page.evaluate(_LINUXDO_READY_JS))
	except Exception:
		return not bool(CF_CHALLENGE_RE.search(title)) if title else False


async def check_linuxdo_logged_in(page: Page) -> tuple[bool, str | None]:
	"""通过 Discourse /session/current.json、#data-preloaded 与 DOM 校验登录状态。"""
	try:
		info = await page.evaluate(_CHECK_LOGIN_JS)
	except Exception as exc:
		debug_print(f'[WARN] Linux.do 登录状态检查异常: {exc}')
		return False, None

	if isinstance(info, dict) and info.get('loggedIn'):
		username = info.get('username')
		source = info.get('source')
		api_status = info.get('apiStatus')
		if source and source != 'session_api' and api_status not in (None, 200):
			print(f'[WARN] Linux.do /session/current.json 返回 HTTP {api_status}，已通过 {source} 确认登录态')
		return True, str(username).strip() if username else None
	return False, None


async def _add_linuxdo_cookies(context: BrowserContext, cookies_dict: dict[str, str]) -> int:
	"""先清理同名旧认证 Cookie（保留 Cloudflare 盾 Cookie），再以 host-only 作用域注入，避免双 _forum_session 触发 CSRF 失败。"""
	valid_items = [(name, value) for name, value in cookies_dict.items() if name and value]
	if not valid_items:
		return 0

	# 仅清理可能冲突的认证/同名 Cookie，完整保留 cf_clearance 等 Cloudflare Cookie
	if hasattr(context, 'clear_cookies'):
		clear_names = {name for name, _ in valid_items} | set(LINUXDO_AUTH_COOKIE_NAMES)
		for cookie_name in clear_names:
			try:
				await context.clear_cookies(name=cookie_name)
			except TypeError:
				# 兼容仅支持无参 clear_cookies() 的测试 mock，不误清全部 Cookie
				break
			except Exception:  # nosec B110
				pass

	cookie_items: list[dict[str, Any]] = []
	for name, value in valid_items:
		if name in LINUXDO_SHARED_COOKIE_NAMES:
			cookie_items.append(
				{
					'name': name,
					'value': value,
					'domain': LINUXDO_DOMAIN,
					'path': '/',
					'secure': True,
				}
			)
		else:
			item: dict[str, Any] = {
				'name': name,
				'value': value,
				'url': LINUXDO_HOME_URL,
				'secure': True,
				'sameSite': 'Lax',
			}
			if name in LINUXDO_AUTH_COOKIE_NAMES:
				item['httpOnly'] = True
			cookie_items.append(item)

	await context.add_cookies(cookie_items)  # type: ignore[arg-type]
	return len(cookie_items)


async def _fill_form_input_verified(locator: Any, value: str) -> None:
	"""填写表单输入并校验值是否已写入（防止拟人 fill 未触发 Ember 输入绑定）。"""
	await locator.fill(value)
	if not hasattr(locator, 'input_value'):
		return
	try:
		if await locator.input_value(timeout=2000) == value:
			return
	except Exception:
		return
	try:
		await locator.evaluate(
			"""(el, v) => {
				const setter = Object.getOwnPropertyDescriptor(
					window.HTMLInputElement.prototype, 'value'
				)?.set;
				setter?.call(el, v);
				el.dispatchEvent(new Event('input', { bubbles: true }));
				el.dispatchEvent(new Event('change', { bubbles: true }));
			}""",
			value,
		)
	except Exception:  # nosec B110
		pass


async def _wait_for_turnstile_token(page: Page, max_wait_s: float = 8.0) -> bool:
	"""轮询检查页面 Turnstile 隐藏 token 是否已生成。"""
	end = time.monotonic() + max_wait_s
	while time.monotonic() < end:
		try:
			solved = bool(
				await page.evaluate(
					"""() => {
						const inputs = document.querySelectorAll(
							'input[name="cf-turnstile-response"], input[name*="turnstile"]'
						);
						for (const inp of inputs) {
							if (inp.value && inp.value.trim().length > 10) return true;
						}
						return false;
					}"""
				)
			)
			if solved:
				return True
		except Exception:  # nosec B110
			pass
		await asyncio.sleep(0.5)
	return False


async def _inspect_login_page_state(page: Page) -> dict[str, Any]:
	"""采集脱敏后的登录页诊断信息（不含密码/token），用于定位表单提交卡点。"""
	try:
		state = await page.evaluate(
			"""() => {
				const alerts = [...document.querySelectorAll(
					'#modal-alert, .alert-error, .alert.alert-danger, [role="alert"], .popup-tip.bad'
				)]
					.map((el) => (el.innerText || '').trim())
					.filter(Boolean);
				const hasSecondFactor = Boolean(
					document.querySelector('#login-second-factor, input[name="second_factor_token"], .second-factor')
				);
				const captchaIframes = [...document.querySelectorAll('iframe')]
					.map((f) => (f.src || f.title || '').toLowerCase())
					.filter((s) => /turnstile|cloudflare|hcaptcha|recaptcha|captcha|challenge/.test(s));
				const turnstileInput = document.querySelector('input[name="cf-turnstile-response"]');
				const hasTurnstileEl = Boolean(
					turnstileInput || document.querySelector('.cf-turnstile, #turnstile-wrapper, [id*="turnstile"]')
				);
				const turnstileSolved = Boolean(turnstileInput && turnstileInput.value && turnstileInput.value.trim().length > 10);
				const submitBtn = document.querySelector('#login-button, button[type="submit"].btn-primary');
				const submitDisabled = Boolean(submitBtn && submitBtn.disabled);
				return {
					alerts: alerts.slice(0, 2),
					hasSecondFactor,
					hasCaptcha: hasTurnstileEl || captchaIframes.length > 0,
					turnstileSolved,
					submitDisabled,
				};
			}"""
		)
		if isinstance(state, dict):
			return state
	except Exception:  # nosec B110
		pass
	return {}


class _LoginSessionCapture:
	"""监听 Discourse POST /session 登录响应（仅记录状态码与脱敏错误/2FA 字段）。"""

	def __init__(self, page: Page) -> None:
		self._page = page
		self.statuses: list[int] = []
		self.error_text: str | None = None
		self.requires_2fa = False
		self._attached = False
		self._on_response = self._handle_response

	def attach(self) -> None:
		if hasattr(self._page, 'on'):
			try:
				self._page.on('response', self._on_response)
				self._attached = True
			except Exception:  # nosec B110
				pass

	def detach(self) -> None:
		if self._attached and hasattr(self._page, 'remove_listener'):
			try:
				self._page.remove_listener('response', self._on_response)
			except Exception:  # nosec B110
				pass
			self._attached = False

	async def _handle_response(self, response: Any) -> None:
		try:
			url = str(getattr(response, 'url', '') or '')
			path = urlsplit(url).path.rstrip('/')
			if path not in {'/session', '/session.json'}:
				return
			request = getattr(response, 'request', None)
			method = str(getattr(request, 'method', '') or '').upper()
			if method != 'POST':
				return
			status = int(getattr(response, 'status', 0) or 0)
			if status > 0:
				self.statuses.append(status)
			if hasattr(response, 'json'):
				data = await response.json()
				if isinstance(data, dict):
					if data.get('totp_enabled') or data.get('security_key_challenge') or data.get('backup_enabled'):
						self.requires_2fa = True
					err = data.get('error') or data.get('reason')
					if isinstance(err, str) and err.strip():
						self.error_text = err.strip()[:160]
					elif isinstance(data.get('errors'), list) and data['errors']:
						first = str(data['errors'][0]).strip()
						if first:
							self.error_text = first[:160]
		except Exception:  # nosec B110
			pass


async def _login_with_form(page: Page, account: LinuxDoAccount, timeout_ms: int) -> tuple[bool, str | None, str | None]:
	"""通过浏览器页面表单登录 Linux.do（支持 Turnstile 人机验证点击与 POST /session 响应诊断）。"""
	assert account.username is not None and account.password is not None
	print(f'[PROCESSING] {account.name}: 尝试使用账号密码通过浏览器登录 Linux.do...')
	await page.goto(LINUXDO_LOGIN_URL, wait_until='domcontentloaded', timeout=timeout_ms)
	ready = await wait_for_linuxdo_ready(page, timeout_ms)
	if not ready:
		await save_login_screenshot(page, 'linuxdo', account.name, 'login-cf-blocked')
		return False, None, '登录页面被 Cloudflare 拦截或加载超时'

	# 如果跳转登录页后发现已有会话，直接返回
	already_logged_in, current_user = await check_linuxdo_logged_in(page)
	if already_logged_in:
		return True, current_user, None

	username_selector = '#login-account-name, input[name="login"]'
	password_selector = '#login-account-password, input[name="password"], input[type="password"]'  # nosec B105
	submit_selector = '#login-button, button[type="submit"].btn-primary'

	try:
		user_input = page.locator(username_selector).first
		await user_input.wait_for(state='visible', timeout=min(timeout_ms, 20_000))
		pass_input = page.locator(password_selector).first
		await pass_input.wait_for(state='visible', timeout=min(timeout_ms, 10_000))
		submit_btn = page.locator(submit_selector).first
		await submit_btn.wait_for(state='visible', timeout=min(timeout_ms, 10_000))
	except Exception as exc:
		await save_login_screenshot(page, 'linuxdo', account.name, 'login-form-missing')
		return False, None, f'未找到登录表单: {exc}'

	capture = _LoginSessionCapture(page)
	capture.attach()
	try:
		await _fill_form_input_verified(user_input, account.username)
		await asyncio.sleep(random.uniform(0.3, 0.8))  # nosec B311
		await _fill_form_input_verified(pass_input, account.password)
		await asyncio.sleep(random.uniform(0.6, 1.2))  # nosec B311

		# 若输入完账密后页面已出现人机验证框，先尝试点击验证并等待 token 生成
		turnstile_clicks = 0
		last_turnstile_at = 0.0
		if await _try_click_cf_turnstile(page):
			turnstile_clicks += 1
			last_turnstile_at = time.monotonic()
			print(f'[INFO] {account.name}: 登录页检测到人机验证框，已尝试点击验证 ({turnstile_clicks}/3)')
			await _wait_for_turnstile_token(page, max_wait_s=8.0)

		await submit_btn.click()

		deadline = time.monotonic() + min(timeout_ms / 1000.0, 40.0)
		while time.monotonic() < deadline:
			await asyncio.sleep(1.0)
			logged_in, logged_user = await check_linuxdo_logged_in(page)
			if logged_in:
				return True, logged_user, None

			if capture.requires_2fa:
				await save_login_screenshot(page, 'linuxdo', account.name, 'login-2fa-required')
				return False, None, '账号开启了 2FA 两步验证，无法通过纯账号密码自动登录'

			state = await _inspect_login_page_state(page)
			if state.get('hasSecondFactor'):
				await save_login_screenshot(page, 'linuxdo', account.name, 'login-2fa-required')
				return False, None, '页面要求输入 2FA 两步验证码，无法通过纯账号密码自动登录'

			alerts = state.get('alerts')
			if isinstance(alerts, list) and alerts:
				alert_text = ' | '.join(str(a) for a in alerts if a)[:160]
				if alert_text:
					await save_login_screenshot(page, 'linuxdo', account.name, 'login-rejected')
					return False, None, f'账号密码登录被拒绝: {alert_text}'

			if capture.error_text and not any(
				kw in capture.error_text.lower() for kw in ('captcha', 'turnstile', 'verify', '验证')
			):
				await save_login_screenshot(page, 'linuxdo', account.name, 'login-rejected')
				return False, None, f'账号密码登录被拒绝: {capture.error_text}'

			# 点击提交后才弹出人机验证，或先前验证尚未通过时，尝试再次点击验证并补点提交
			now = time.monotonic()
			if turnstile_clicks < 3 and (now - last_turnstile_at) >= 6.0 and not state.get('turnstileSolved'):
				if await _try_click_cf_turnstile(page):
					turnstile_clicks += 1
					last_turnstile_at = time.monotonic()
					print(f'[INFO] {account.name}: 登录后检测到人机验证框，已尝试点击验证 ({turnstile_clicks}/3)')
					solved = await _wait_for_turnstile_token(page, max_wait_s=6.0)
					if solved or not capture.statuses:
						try:
							if await submit_btn.is_visible() and not await submit_btn.is_disabled():
								await submit_btn.click()
						except Exception:  # nosec B110
							pass

		await save_login_screenshot(page, 'linuxdo', account.name, 'login-timeout')
		final_state = await _inspect_login_page_state(page)
		final_title = await _safe_page_title(page)
		final_url = _redact_url_for_log(str(getattr(page, 'url', '') or ''))
		diag_parts: list[str] = []
		if final_state.get('hasCaptcha') or turnstile_clicks > 0:
			solved_flag = '已通过' if final_state.get('turnstileSolved') else '未通过'
			diag_parts.append(f'人机验证{solved_flag}(点击{turnstile_clicks}次)')
		if capture.statuses:
			diag_parts.append(f'POST /session={capture.statuses}')
		if capture.error_text:
			diag_parts.append(f'返回: {capture.error_text}')
		if final_state.get('submitDisabled'):
			diag_parts.append('登录按钮处于禁用状态')
		if final_title:
			diag_parts.append(f'title={final_title!r}')
		if final_url:
			diag_parts.append(f'url={final_url}')
		detail = '；'.join(diag_parts) if diag_parts else '未收到登录成功会话'
		return False, None, f'账号密码登录超时（{detail}）'
	finally:
		capture.detach()


async def ensure_linuxdo_login(
	context: BrowserContext,
	page: Page,
	account: LinuxDoAccount,
	timeout_ms: int,
) -> tuple[bool, str | None, str | None, str | None]:
	"""执行多策略登录：Profile 复用 -> Cookie 注入 -> 账号密码表单。

	返回: (success, auth_method, logged_in_user, error_message)
	"""
	# 1. 若启用持久化 Profile，先检查现有会话是否有效
	if account.persist_profile:
		print(f'[PROCESSING] {account.name}: 检查持久化浏览器会话...')
		await page.goto(LINUXDO_HOME_URL, wait_until='domcontentloaded', timeout=timeout_ms)
		await wait_for_linuxdo_ready(page, timeout_ms)
		logged_in, logged_user = await check_linuxdo_logged_in(page)
		if logged_in:
			if (
				account.username
				and '@' not in account.username
				and logged_user
				and logged_user.casefold() != account.username.casefold()
			):
				print(f'[WARN] {account.name}: Profile 登录用户与配置不一致，清理后重新登录')
				await context.clear_cookies()
			else:
				print(f'[SUCCESS] {account.name}: 复用已有浏览器会话登录成功')
				return True, 'browser profile', logged_user, None

	# 2. Cookie 注入登录（推荐，优先级最高）
	cookie_error: str | None = None
	if account.has_cookies():
		cookies_dict = account.parsed_cookies()
		print(f'[PROCESSING] {account.name}: 注入 {len(cookies_dict)} 个 Cookie 并验证登录态...')
		await _add_linuxdo_cookies(context, cookies_dict)
		await page.goto(LINUXDO_HOME_URL, wait_until='domcontentloaded', timeout=timeout_ms)
		ready = await wait_for_linuxdo_ready(page, timeout_ms)
		if ready:
			logged_in, logged_user = await check_linuxdo_logged_in(page)
			if logged_in:
				print(f'[SUCCESS] {account.name}: Cookie 登录验证成功')
				return True, 'cookies', logged_user, None
			cookie_error = 'Cookie 已过期或无效（未通过会话验证）'
		else:
			cookie_error = '访问首页时被 Cloudflare 拦截或超时'
		print(f'[WARN] {account.name}: {cookie_error}')
		await save_login_screenshot(page, 'linuxdo', account.name, 'cookie-login-failed')

	# 3. 账号密码浏览器表单登录
	if account.has_credentials():
		ok, logged_user, form_error = await _login_with_form(page, account, timeout_ms)
		if ok:
			print(f'[SUCCESS] {account.name}: 账号密码登录验证成功')
			return True, 'credentials', logged_user, None
		return False, None, None, form_error or cookie_error or '账号密码登录失败'

	return False, None, None, cookie_error or '未提供可用的登录凭据'


async def _try_like_topic(page: Page, account_name: str) -> bool:
	"""可选点赞：仅在明确未点赞状态下点击，避免误取消点赞。"""
	try:
		clicked = await page.evaluate(
			"""() => {
				const buttons = document.querySelectorAll('.discourse-reactions-reaction-button, button.toggle-like');
				for (const btn of buttons) {
					if (
						btn.classList.contains('has-like') ||
						btn.classList.contains('my-likes') ||
						btn.getAttribute('aria-pressed') === 'true'
					) {
						continue;
					}
					const title = (btn.getAttribute('title') || btn.getAttribute('aria-label') || '').toLowerCase();
					if (title.includes('撤销') || title.includes('undo') || title.includes('remove')) {
						continue;
					}
					btn.click();
					return true;
				}
				return false;
			}"""
		)
		if clicked:
			print(f'[INFO] {account_name}: 已为当前话题点赞')
			await asyncio.sleep(random.uniform(1.0, 2.0))  # nosec B311
			return True
	except Exception as exc:
		debug_print(f'[WARN] {account_name}: 点赞操作跳过: {exc}')
	return False


class _TopicTimingsTracker:
	"""监听页面真实发出的 Discourse POST /topics/timings 请求与响应，完整观测记账状态与失败原因。"""

	def __init__(self, page: Page) -> None:
		self._page = page
		self.count = 0
		self.requests_sent = 0
		self.failed_statuses: list[int] = []
		self.request_failures: list[str] = []
		self.event = asyncio.Event()
		self._attached = False
		self._on_request = self._handle_request
		self._on_response = self._handle_response
		self._on_request_failed = self._handle_request_failed

	@property
	def attached(self) -> bool:
		return self._attached

	def attach(self) -> None:
		if hasattr(self._page, 'on'):
			try:
				self._page.on('request', self._on_request)
				self._page.on('response', self._on_response)
				self._page.on('requestfailed', self._on_request_failed)
				self._attached = True
			except Exception:  # nosec B110
				pass

	def detach(self) -> None:
		if self._attached and hasattr(self._page, 'remove_listener'):
			for event_name, handler in (
				('request', self._on_request),
				('response', self._on_response),
				('requestfailed', self._on_request_failed),
			):
				try:
					self._page.remove_listener(event_name, handler)
				except Exception:  # nosec B110
					pass
			self._attached = False

	def _handle_request(self, request: Any) -> None:
		try:
			url = str(getattr(request, 'url', '') or '')
			if '/topics/timings' not in url:
				return
			method = str(getattr(request, 'method', 'POST') or 'POST').upper()
			if method == 'POST':
				self.requests_sent += 1
		except Exception:  # nosec B110
			pass

	def _handle_response(self, response: Any) -> None:
		try:
			url = str(getattr(response, 'url', '') or '')
			if '/topics/timings' not in url:
				return
			request = getattr(response, 'request', None)
			method = str(getattr(request, 'method', 'POST') or 'POST').upper()
			if method != 'POST':
				return
			status = int(getattr(response, 'status', 0) or 0)
			if 200 <= status < 300:
				self.count += 1
				self.event.set()
			elif status > 0:
				self.failed_statuses.append(status)
		except Exception:  # nosec B110
			pass

	def _handle_request_failed(self, request: Any) -> None:
		try:
			url = str(getattr(request, 'url', '') or '')
			if '/topics/timings' not in url:
				return
			failure = getattr(request, 'failure', None)
			if failure:
				self.request_failures.append(str(failure))
		except Exception:  # nosec B110
			pass


async def _activate_reading_focus(page: Page) -> tuple[bool | None, str | None]:
	"""激活标签页真实窗口焦点（应对无 WM 的 Xvfb 环境），返回 (has_focus, visibility_state)。"""
	if hasattr(page, 'bring_to_front'):
		try:
			await page.bring_to_front()
		except Exception:  # nosec B110
			pass

	mouse = getattr(page, 'mouse', None)
	if mouse is not None and hasattr(mouse, 'move'):
		try:
			x = random.randint(480, 960)  # nosec B311
			y = random.randint(260, 560)  # nosec B311
			await mouse.move(x, y)
		except Exception:  # nosec B110
			pass

	# 点击页面非交互空白区域以触发真实浏览器 window focus，避免 Xvfb 下 document.hasFocus() 恒为 false
	if mouse is not None and hasattr(mouse, 'click'):
		try:
			safe_point = await page.evaluate(
				"""() => {
					const candidates = [
						[16, 220],
						[16, 400],
						[Math.max(20, window.innerWidth - 20), 260],
					];
					for (const [cx, cy] of candidates) {
						const el = document.elementFromPoint(cx, cy);
						if (!el || !el.closest('a, button, input, textarea, select, [role="button"]')) {
							return { x: cx, y: cy };
						}
					}
					return null;
				}"""
			)
			if isinstance(safe_point, dict) and 'x' in safe_point and 'y' in safe_point:
				await mouse.click(float(safe_point['x']), float(safe_point['y']))
		except Exception:  # nosec B110
			pass

	try:
		focus_state = await page.evaluate(
			"""() => {
				try { window.focus(); } catch (e) {}
				return {
					hasFocus: typeof document.hasFocus === 'function' ? Boolean(document.hasFocus()) : null,
					visibilityState: document.visibilityState || null,
				};
			}"""
		)
		if isinstance(focus_state, dict):
			has_focus = focus_state.get('hasFocus')
			vis = focus_state.get('visibilityState')
			return (
				has_focus if isinstance(has_focus, bool) else None,
				str(vis) if isinstance(vis, str) else None,
			)
	except Exception:  # nosec B110
		pass
	return None, None


async def _scroll_like_human(page: Page, step: int) -> None:
	"""优先使用真实鼠标滚轮滚动并穿插轻微鼠标移动，触发 Discourse 阅读追踪器；不可用时回退 scrollBy。"""
	mouse = getattr(page, 'mouse', None)
	if mouse is not None and hasattr(mouse, 'wheel'):
		try:
			if hasattr(mouse, 'move') and random.random() < 0.35:  # nosec B311
				await mouse.move(random.randint(420, 1080), random.randint(220, 680))  # nosec B311
			await mouse.wheel(0, step)
			return
		except Exception:  # nosec B110
			pass
	await page.evaluate('(s) => window.scrollBy({ top: s, behavior: "smooth" })', step)


async def _flush_topic_timings_via_spa(page: Page, tracker: _TopicTimingsTracker, timeout_s: float = 3.5) -> bool:
	"""通过 Discourse 站内 SPA 路由切换离开话题，触发前端 ScreenTrack 自动 flush /topics/timings。"""
	before_count = tracker.count
	tracker.event.clear()

	# 1. 点击头部 Logo / 首页链接，触发 Ember 路由 willTransition -> screenTrack.flush()
	navigated_spa = False
	try:
		navigated_spa = bool(
			await page.evaluate(
				"""() => {
					const selectors = [
						'.d-header .home-logo-wrapper-outlet a',
						'header .title a[href="/"]',
						'header a#site-logo',
						'.d-header .title a',
						'a[data-auto-route="true"][href="/"]',
					];
					for (const sel of selectors) {
						const el = document.querySelector(sel);
						if (el && typeof el.click === 'function') {
							el.click();
							return true;
						}
					}
					return false;
				}"""
			)
		)
	except Exception:
		navigated_spa = False

	if not tracker.attached:
		return navigated_spa

	if navigated_spa:
		try:
			await asyncio.wait_for(tracker.event.wait(), timeout=timeout_s)
			return True
		except TimeoutError:
			pass

	# 2. 若未触发过上报且未能通过 SPA 点击触发，短等一次后台上报窗口
	if tracker.count == before_count and before_count == 0:
		try:
			await asyncio.wait_for(tracker.event.wait(), timeout=min(1.5, timeout_s))
		except TimeoutError:
			pass

	return navigated_spa


async def _submit_topic_timings_fallback(
	page: Page,
	topic_id: int,
	post_timings: dict[int, int],
	topic_time_ms: int,
) -> tuple[bool, int | None, str | None]:
	"""当 Discourse 前端 ScreenTrack 未自动发送 /topics/timings 时，使用同源真实 CSRF Token 补发本次实际阅读楼层时长。"""
	if topic_id <= 0 or not post_timings:
		return False, None, 'empty_timings'

	payload = {
		'topicId': int(topic_id),
		'topicTime': max(1000, min(int(topic_time_ms), 600_000)),
		'timings': {str(post_num): max(1000, min(int(ms), 60_000)) for post_num, ms in sorted(post_timings.items())},
	}
	try:
		result = await page.evaluate(
			"""async (data) => {
				try {
					let csrf = document.querySelector('meta[name="csrf-token"]')?.getAttribute('content') || '';
					if (!csrf) {
						const csrfResp = await fetch('/session/csrf.json', {
							credentials: 'same-origin',
							headers: {
								Accept: 'application/json',
								'X-Requested-With': 'XMLHttpRequest',
							},
						});
						if (csrfResp.ok) {
							const csrfJson = await csrfResp.json();
							csrf = (csrfJson && csrfJson.csrf) || '';
						}
					}
					if (!csrf) {
						return { ok: false, status: null, error: 'missing_csrf_token' };
					}

					const params = new URLSearchParams();
					params.set('topic_id', String(data.topicId));
					params.set('topic_time', String(data.topicTime));
					for (const [postNum, ms] of Object.entries(data.timings)) {
						params.set(`timings[${postNum}]`, String(ms));
					}

					const resp = await fetch('/topics/timings', {
						method: 'POST',
						credentials: 'same-origin',
						headers: {
							'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
							'X-CSRF-Token': csrf,
							'X-Requested-With': 'XMLHttpRequest',
							'Discourse-Logged-In': 'true',
							'Discourse-Present': 'true',
						},
						body: params.toString(),
					});
					return { ok: resp.ok, status: resp.status, error: resp.ok ? null : `http_${resp.status}` };
				} catch (err) {
					return { ok: false, status: null, error: String(err) };
				}
			}""",
			payload,
		)
	except Exception as exc:
		return False, None, str(exc)

	if isinstance(result, dict):
		ok = bool(result.get('ok'))
		status_raw = result.get('status')
		status = int(status_raw) if isinstance(status_raw, int) else None
		err = str(result.get('error')) if result.get('error') else None
		return ok, status, err
	return False, None, 'unexpected_result'


async def _open_topic_with_retry(
	page: Page,
	topic_url: str,
	*,
	account_name: str,
	timeout_ms: int,
	deadline: float,
) -> bool:
	"""打开话题页并在遭遇 Cloudflare 拦截/超时时打印告警并重试一次。"""
	tid = extract_topic_id(topic_url) or topic_url
	for attempt in range(2):
		if attempt > 0 and time.monotonic() >= deadline:
			return False
		try:
			await page.goto(topic_url, wait_until='domcontentloaded', timeout=timeout_ms)
			ready = await wait_for_linuxdo_ready(page, timeout_ms)
			if ready:
				return True
			title = await _safe_page_title(page)
			reason = 'Cloudflare 验证未通过' if CF_CHALLENGE_RE.search(title) else '页面加载超时'
			print(f'[WARN] {account_name}: 话题 #{tid} {reason} (尝试 {attempt + 1}/2, title={title!r})')
		except Exception as exc:
			print(f'[WARN] {account_name}: 打开话题失败 ({topic_url}, 尝试 {attempt + 1}/2): {exc}')

		if attempt == 0 and time.monotonic() + 4.0 < deadline:
			await asyncio.sleep(random.uniform(2.0, 3.5))  # nosec B311
	return False


async def read_single_topic(
	page: Page,
	topic_url: str,
	settings: LinuxDoBrowseSettings,
	deadline: float,
	*,
	account_name: str,
	timeout_ms: int = 30_000,
	timings_counter: list[int] | None = None,
) -> tuple[bool, int, bool]:
	"""按 AutoReader 3.6 拟人节奏阅读单个话题，并在离开前触发 Discourse timings 上报（含真实 CSRF 补发兜底）。

	返回: (opened_ok, posts_seen, liked)
	"""
	tracker = _TopicTimingsTracker(page)
	tracker.attach()
	try:
		opened = await _open_topic_with_retry(
			page,
			topic_url,
			account_name=account_name,
			timeout_ms=timeout_ms,
			deadline=deadline,
		)
		if not opened:
			return False, 0, False

		has_focus, vis_state = await _activate_reading_focus(page)
		if has_focus is False:
			debug_print(
				f'[WARN] {account_name}: 页面窗口未获得系统焦点 (hasFocus=False, visibility={vis_state})，'
				'Discourse 前端 ScreenTrack 可能暂停计时'
			)

		await asyncio.sleep(random.uniform(0.8, 1.8))  # nosec B311
		liked = False
		if settings.like_probability > 0 and random.random() < settings.like_probability:  # nosec B311
			liked = await _try_like_topic(page, account_name)

		max_posts_seen = 0
		topic_id_num = int(extract_topic_id(topic_url) or 0)
		seen_post_timings: dict[int, int] = {}
		reading_started = time.monotonic()
		last_sample_at = reading_started

		def _record_visible_posts(metrics_obj: Any, elapsed_ms: int) -> None:
			nonlocal topic_id_num
			if not isinstance(metrics_obj, dict):
				return
			raw_tid = metrics_obj.get('topicId')
			if isinstance(raw_tid, int) and raw_tid > 0 and topic_id_num <= 0:
				topic_id_num = raw_tid
			visible_nums = metrics_obj.get('visiblePostNumbers')
			if isinstance(visible_nums, list):
				per_step_ms = max(1000, min(elapsed_ms, 15_000))
				for num in visible_nums:
					if isinstance(num, int) and num > 0:
						seen_post_timings[num] = min(60_000, seen_post_timings.get(num, 0) + per_step_ms)

		for _ in range(settings.max_scrolls_per_topic):
			if time.monotonic() >= deadline:
				break

			now = time.monotonic()
			step_elapsed_ms = max(1000, int((now - last_sample_at) * 1000))
			last_sample_at = now

			metrics = await page.evaluate(_TOPIC_METRICS_JS)
			posts_now = int(metrics.get('posts', 0)) if isinstance(metrics, dict) else 0
			scroll_height = int(metrics.get('scrollHeight', 0)) if isinstance(metrics, dict) else 0
			at_bottom = bool(metrics.get('atBottom', False)) if isinstance(metrics, dict) else False
			max_posts_seen = max(max_posts_seen, posts_now)
			_record_visible_posts(metrics, step_elapsed_ms)

			if at_bottom:
				remaining = deadline - time.monotonic()
				if remaining <= 0:
					break
				wait_s = min(settings.next_bottom_wait_seconds(), remaining)
				await asyncio.sleep(wait_s)

				after_now = time.monotonic()
				after_elapsed_ms = max(1000, int((after_now - last_sample_at) * 1000))
				last_sample_at = after_now

				after_metrics = await page.evaluate(_TOPIC_METRICS_JS)
				after_posts = int(after_metrics.get('posts', 0)) if isinstance(after_metrics, dict) else 0
				after_height = int(after_metrics.get('scrollHeight', 0)) if isinstance(after_metrics, dict) else 0
				max_posts_seen = max(max_posts_seen, after_posts)
				_record_visible_posts(after_metrics, after_elapsed_ms)

				grew = after_height > scroll_height + 40 or after_posts > posts_now
				if not grew:
					break
				continue

			step = settings.next_scroll_step()
			await _scroll_like_human(page, step)

			remaining = deadline - time.monotonic()
			if remaining <= 0:
				break
			delay_s = min(settings.next_scroll_delay_seconds(), remaining)
			await asyncio.sleep(delay_s)

		if max_posts_seen > 0 and time.monotonic() < deadline + 5.0:
			await _flush_topic_timings_via_spa(page, tracker)

		# 若前端 ScreenTrack 未自动完成 2xx 上报，但已实际浏览到楼层，使用页面真实 CSRF Token 补发一次 timings
		fallback_err: str | None = None
		fallback_status: int | None = None
		timings_total = tracker.count
		if max_posts_seen > 0 and timings_total == 0 and topic_id_num > 0 and seen_post_timings:
			topic_time_ms = max(1000, int((time.monotonic() - reading_started) * 1000))
			before_fallback_count = tracker.count
			fb_ok, fallback_status, fallback_err = await _submit_topic_timings_fallback(
				page,
				topic_id_num,
				seen_post_timings,
				topic_time_ms,
			)
			if fb_ok:
				# 若 Playwright response 监听器已捕获该请求，直接沿用 tracker.count，否则计 1 次
				timings_total = tracker.count if tracker.count > before_fallback_count else before_fallback_count + 1

		if timings_counter is not None:
			timings_counter.append(timings_total)

		if max_posts_seen > 0 and timings_total == 0:
			print(
				f'[WARN] {account_name}: 话题 #{topic_id_num or "?"} 未成功上报 /topics/timings '
				f'(requests={tracker.requests_sent}, failed_statuses={tracker.failed_statuses}, '
				f'failures={tracker.request_failures}, has_focus={has_focus}, '
				f'fallback_status={fallback_status}, fallback_err={fallback_err})'
			)
		else:
			debug_print(
				f'[INFO] {account_name}: 话题阅读结束 (加载 {max_posts_seen} 楼, '
				f'/topics/timings 上报 {timings_total} 次)'
			)
		return True, max_posts_seen, liked
	finally:
		tracker.detach()


async def _collect_unread_topics(
	page: Page,
	visited: set[str],
	limit: int,
	timeout_ms: int,
) -> list[dict[str, str]]:
	"""从 /latest -> /new -> /top 收集未读话题（自动跳过已读，支持翻页）。"""
	candidates: list[dict[str, str]] = []
	seen_ids: set[str] = set()

	for path in TOPIC_LIST_PATHS:
		if len(candidates) >= limit:
			break
		next_url: str | None = urljoin(LINUXDO_HOME_URL, path)
		visited_list_pages = 0

		while next_url and len(candidates) < limit and visited_list_pages < 2:
			visited_list_pages += 1
			try:
				await page.goto(next_url, wait_until='domcontentloaded', timeout=timeout_ms)
				if not await wait_for_linuxdo_ready(page, timeout_ms):
					title = await _safe_page_title(page)
					print(
						f'[WARN] 读取话题列表未就绪 ({_redact_url_for_log(next_url)}, title={title!r})，切换下一个列表'
					)
					break
				await asyncio.sleep(random.uniform(0.8, 1.5))  # nosec B311
				extracted = await page.evaluate(_EXTRACT_TOPICS_JS)
			except Exception as exc:
				debug_print(f'[WARN] 读取话题列表失败 ({next_url}): {exc}')
				break

			raw_topics = extracted.get('topics', []) if isinstance(extracted, dict) else []
			for item in raw_topics:
				if not isinstance(item, dict):
					continue
				url = str(item.get('url') or '').strip()
				if not url:
					continue
				tid = extract_topic_id(url)
				if not tid or tid in visited or tid in seen_ids:
					continue
				seen_ids.add(tid)
				candidates.append({'id': tid, 'url': url, 'title': str(item.get('title') or '').strip()})

			raw_next = extracted.get('nextUrl') if isinstance(extracted, dict) else None
			if isinstance(raw_next, str) and raw_next and urlsplit(raw_next).netloc.endswith('linux.do'):
				next_url = raw_next
			else:
				next_url = None

	return candidates


async def browse_linuxdo_topics(
	page: Page,
	visited_list: list[str],
	settings: LinuxDoBrowseSettings,
	*,
	account_name: str,
	timeout_ms: int = 30_000,
) -> tuple[BrowseStats, list[str]]:
	"""执行拟人化帖子阅读任务，返回阅读统计与更新后的已读 ID 列表。"""
	if not settings.browse_enabled or settings.max_topics <= 0:
		return BrowseStats(stopped_reason='browse disabled'), visited_list

	started_at = time.monotonic()
	deadline = started_at + settings.max_duration_minutes * 60.0
	visited = list(visited_list)
	visited_set = set(visited)

	candidates = await _collect_unread_topics(page, visited_set, settings.max_topics * 2, timeout_ms)
	if not candidates:
		print(f'[WARN] {account_name}: 未找到未读话题，跳过浏览')
		return BrowseStats(elapsed_seconds=time.monotonic() - started_at, stopped_reason='no unread topics'), visited

	sample_count = min(settings.max_topics, len(candidates))
	selected = random.sample(candidates, sample_count)  # nosec B311
	print(f'[INFO] {account_name}: 发现 {len(candidates)} 个未读话题，本次计划阅读 {sample_count} 篇')

	stats = BrowseStats()
	for idx, topic in enumerate(selected, start=1):
		if time.monotonic() >= deadline:
			stats.stopped_reason = 'duration budget reached'
			print(f'[INFO] {account_name}: 已达到本次阅读时长预算 ({settings.max_duration_minutes} 分钟)，结束阅读')
			break

		title_preview = (topic['title'] or topic['id'])[:40]
		print(f'[PROCESSING] {account_name}: 阅读话题 ({idx}/{sample_count}) #{topic["id"]} {title_preview}')
		topic_timings: list[int] = []
		opened, posts_seen, liked = await read_single_topic(
			page,
			topic['url'],
			settings,
			deadline,
			account_name=account_name,
			timeout_ms=timeout_ms,
			timings_counter=topic_timings,
		)
		if opened:
			stats.topics_read += 1
			stats.posts_seen += posts_seen
			stats.timings_sent += sum(topic_timings)
			if liked:
				stats.likes_given += 1
			visited = record_visited_topic(visited, topic['id'])

		if idx < sample_count and time.monotonic() < deadline:
			gap = min(random.uniform(1.0, 2.5), max(0.0, deadline - time.monotonic()))  # nosec B311
			if gap > 0:
				await asyncio.sleep(gap)

	if not stats.stopped_reason:
		stats.stopped_reason = 'completed'
	stats.elapsed_seconds = time.monotonic() - started_at
	print(
		f'[SUCCESS] {account_name}: 阅读完成 ({stats.topics_read} 篇话题, '
		f'已加载 {stats.posts_seen} 楼, timings 上报 {stats.timings_sent} 次, 耗时 {stats.elapsed_seconds:.1f}s)'
	)
	return stats, visited


async def _click_turnstile_box(page: Page, box: Mapping[str, Any]) -> bool:
	width = float(box.get('width', 0) or 0)
	height = float(box.get('height', 0) or 0)
	if width <= 0 or height <= 0:
		return False
	mouse = getattr(page, 'mouse', None)
	if mouse is None or not hasattr(mouse, 'click'):
		return False
	# Turnstile 复选框通常位于验证框左侧约 28~35px、垂直居中位置
	click_x = float(box['x']) + min(32.0, width * 0.15)
	click_y = float(box['y']) + height / 2.0
	if hasattr(mouse, 'move'):
		try:
			await mouse.move(click_x, click_y)
		except Exception:  # nosec B110
			pass
	await mouse.click(click_x, click_y)
	return True


async def _try_click_cf_turnstile(page: Page) -> bool:
	"""检测 Cloudflare Turnstile 验证框（含 Closed Shadow DOM / 子 frame 与容器回退）并点击复选框区域。"""
	try:
		if hasattr(page, 'locator'):
			for selector in (
				'iframe[src*="challenges.cloudflare.com"]',
				'iframe[title*="Cloudflare"]',
				'iframe[title*="challenge"]',
			):
				iframe = page.locator(selector).first
				if await iframe.count() == 0 or not await iframe.is_visible():
					continue
				box = await iframe.bounding_box()
				if box and await _click_turnstile_box(page, box):
					return True

		# 穿透 Closed Shadow DOM：枚举 Playwright frames 中已加载的 Cloudflare challenge 帧
		frames = getattr(page, 'frames', None)
		if isinstance(frames, list):
			for frame in frames:
				frame_url = str(getattr(frame, 'url', '') or '')
				if 'challenges.cloudflare.com' not in frame_url:
					continue
				try:
					frame_el = await frame.frame_element()
					box = await frame_el.bounding_box()
					if box and await _click_turnstile_box(page, box):
						return True
				except Exception:  # nosec B112
					continue

		# 回退：定位主文档中的 Turnstile 外层宿主容器（Closed Shadow DOM 宿主元素）
		if hasattr(page, 'locator'):
			for container_selector in (
				'.cf-turnstile',
				'#turnstile-wrapper',
				'[id*="turnstile"]',
				'div:has(> input[name="cf-turnstile-response"])',
			):
				container = page.locator(container_selector).first
				if await container.count() == 0 or not await container.is_visible():
					continue
				box = await container.bounding_box()
				if box and box.get('width', 0) >= 120 and box.get('height', 0) >= 35:
					if await _click_turnstile_box(page, box):
						return True
	except Exception:  # nosec B110
		pass
	return False


async def _try_approve_connect_oauth(page: Page) -> bool:
	"""检测 connect.linux.do 跳转至 linux.do OAuth 授权确认页时自动点击允许按钮。"""
	current_url = str(getattr(page, 'url', '') or '')
	parts = urlsplit(current_url)
	if not parts.netloc.endswith('linux.do') or '/oauth2/authorize' not in parts.path:
		return False
	try:
		clicked = bool(
			await page.evaluate(
				"""() => {
					const buttons = [...document.querySelectorAll('button, input[type="submit"], a.btn')];
					for (const btn of buttons) {
						const text = (btn.innerText || btn.value || btn.getAttribute('aria-label') || '').trim();
						if (/允许|授权|同意|authorize|approve|allow/i.test(text)) {
							btn.click();
							return true;
						}
					}
					return false;
				}"""
			)
		)
		return clicked
	except Exception:
		return False


async def fetch_connect_progress(
	page: Page,
	*,
	account_name: str,
	timeout_ms: int = 60_000,
	error_out: list[str] | None = None,
) -> ConnectProgress | None:
	"""使用已登录浏览器访问 connect.linux.do 并解析信任级别进度。"""
	print(f'[PROCESSING] {account_name}: 获取 connect.linux.do 浏览进度...')
	try:
		await page.goto(LINUXDO_CONNECT_URL, wait_until='domcontentloaded', timeout=timeout_ms)
	except Exception as exc:
		print(f'[WARN] {account_name}: 访问 connect.linux.do 失败: {exc}')
		if error_out is not None:
			error_out.append(f'访问失败: {str(exc)[:100]}')
		return None

	started_at = time.monotonic()
	max_wait_s = min(timeout_ms / 1000.0, 60.0)
	deadline = started_at + max_wait_s
	turnstile_clicks = 0
	last_turnstile_click_at = 0.0
	oauth_approved = False
	reloaded = False
	saw_cf_challenge = False

	while time.monotonic() < deadline:
		try:
			snapshot = await page.evaluate(_CONNECT_SNAPSHOT_JS)
			progress = parse_connect_snapshot(snapshot)
			if progress is not None:
				print(
					f'[INFO] {account_name}: Connect 进度解析成功 '
					f'(模式: {progress.source}, 指标数: {len(progress.metrics)})'
				)
				return progress
		except Exception:  # nosec B110
			pass

		if not oauth_approved and await _try_approve_connect_oauth(page):
			oauth_approved = True
			print(f'[INFO] {account_name}: 检测到 connect.linux.do OAuth 授权确认页，已点击允许')
			await asyncio.sleep(2.5)
			continue

		now = time.monotonic()
		if turnstile_clicks < 2 and (now - last_turnstile_click_at) >= 8.0:
			if await _try_click_cf_turnstile(page):
				saw_cf_challenge = True
				turnstile_clicks += 1
				last_turnstile_click_at = time.monotonic()
				print(
					f'[INFO] {account_name}: 检测到 connect.linux.do Cloudflare 验证框，'
					f'已尝试点击验证 ({turnstile_clicks}/2)'
				)
				await asyncio.sleep(3.5)
				continue

		# 仅在等待超过 35s 且仍有充足剩余时间时刷新一次，避免打断进行中的 Cloudflare 自动验证
		elapsed = now - started_at
		if not reloaded and elapsed >= 35.0 and (deadline - now) >= 10.0:
			reloaded = True
			try:
				title = await _safe_page_title(page)
				if CF_CHALLENGE_RE.search(title):
					saw_cf_challenge = True
				await page.reload(wait_until='domcontentloaded', timeout=15_000)
			except Exception:  # nosec B110
				pass

		await asyncio.sleep(1.0)

	try:
		html = await page.content()
		if CF_CHALLENGE_RE.search(html or ''):
			saw_cf_challenge = True
		progress = parse_connect_html(html)
		if progress is not None:
			return progress
	except Exception:  # nosec B110
		pass

	final_title = await _safe_page_title(page)
	if CF_CHALLENGE_RE.search(final_title):
		saw_cf_challenge = True
	final_url = _redact_url_for_log(str(getattr(page, 'url', '') or ''))

	await save_login_screenshot(page, 'linuxdo', account_name, 'connect-unavailable')
	if saw_cf_challenge:
		reason = '被 Cloudflare 人机验证拦截，建议开启代理并设置 LINUXDO_USE_PROXY=true'
		print(
			f'[WARN] {account_name}: connect.linux.do 被 Cloudflare 人机验证拦截 '
			f'(url={final_url}, title={final_title!r}，建议开启代理并设置 LINUXDO_USE_PROXY=true)'
		)
	else:
		page_hint = final_title or final_url or '未知页面'
		reason = f'未能解析到进度，当前页面: {page_hint}'
		print(
			f'[WARN] {account_name}: 未能解析到 connect.linux.do 进度 '
			f'(url={final_url}, title={final_title!r}，新号可能暂无数据或需 OAuth 登录)'
		)
	if error_out is not None:
		error_out.append(reason)
	return None


def _format_single_metric(metric: ConnectMetric) -> str:
	label = f'{metric.label} ({metric.desc})' if metric.desc else metric.label
	target_part = f' / {metric.target}' if metric.target else ''

	if metric.kind in {'quota', 'veto'}:
		if metric.met is True:
			suffix = ' ✅'
		elif metric.met is False:
			suffix = ' ❌'
		else:
			suffix = ''
		return f'      - {label}: {metric.current}{target_part}{suffix}'

	suffix = ''
	if metric.met is True:
		suffix = ' ✅'
	elif metric.target:
		cur_num = _parse_number(metric.current)
		tgt_num = _parse_number(metric.target)
		if cur_num is not None and tgt_num and tgt_num > 0:
			pct = min(100, round((cur_num / tgt_num) * 100))
			suffix = f' ({pct}%)'
	elif metric.met is False:
		suffix = ' ❌'

	return f'      - {label}: {metric.current}{target_part}{suffix}'


def format_connect_progress(progress: ConnectProgress) -> list[str]:
	"""将 ConnectProgress 按分组完整格式化为可读文本行（不省略任何指标）。"""
	lines: list[str] = []
	header_parts: list[str] = []
	if progress.user:
		header_parts.append(progress.user)
	if progress.trust_level:
		header_parts.append(f'信任级别 {progress.trust_level}')
	elif progress.title:
		header_parts.append(progress.title)
	if progress.badge:
		header_parts.append(progress.badge)
	if header_parts:
		lines.append('  Connect: ' + ' · '.join(header_parts))
	if progress.subtitle:
		lines.append(f'    {progress.subtitle}')

	has_sections = any(metric.section for metric in progress.metrics)
	if not has_sections:
		for metric in progress.metrics:
			lines.append(_format_single_metric(metric).replace('      -', '    -', 1))
	else:
		section_order: list[str] = []
		grouped: dict[str, list[ConnectMetric]] = {}
		for metric in progress.metrics:
			sec = metric.section or '其他'
			if sec not in grouped:
				section_order.append(sec)
				grouped[sec] = []
			grouped[sec].append(metric)

		for sec in section_order:
			lines.append(f'    [{sec}]')
			for metric in grouped[sec]:
				lines.append(_format_single_metric(metric))

	if progress.status_text:
		lines.append(f'    状态: {progress.status_text}')
	return lines


def format_linuxdo_result(result: LinuxDoRunResult) -> str:
	"""格式化单个 Linux.do 账号的通知内容。"""
	status_tag = '[SUCCESS]' if result.success else '[FAIL]'
	lines = [f'{status_tag} {result.account_name}']

	if result.logged_in_user:
		lines.append(f'  用户: {result.logged_in_user}')
	if result.auth_method:
		lines.append(f'  登录方式: {result.auth_method}')

	if not result.success:
		lines.append(f'  错误: {result.error or "未知错误"}')
		return '\n'.join(lines)

	if result.browse_stats is not None:
		if result.browse_stats.stopped_reason == 'browse disabled':
			lines.append('  浏览任务: 已关闭')
		else:
			browse_line = (
				f'  浏览任务: 阅读 {result.browse_stats.topics_read} 篇话题 / {result.browse_stats.posts_seen} 楼'
			)
			if result.browse_stats.timings_sent > 0:
				browse_line += f' / 上报 {result.browse_stats.timings_sent} 次'
			browse_line += f' ({result.browse_stats.elapsed_seconds:.0f}s)'
			if result.browse_stats.likes_given > 0:
				browse_line += f' / 点赞 {result.browse_stats.likes_given}'
			lines.append(browse_line)

	if result.connect_progress and result.connect_progress.has_data():
		lines.extend(format_connect_progress(result.connect_progress))
	elif result.connect_error:
		lines.append(f'  Connect: 获取失败（{result.connect_error}）')

	return '\n'.join(lines)


async def run_linuxdo_account(
	account: LinuxDoAccount,
	settings: LinuxDoBrowseSettings,
	visited_list: list[str],
) -> tuple[LinuxDoRunResult, list[str]]:
	"""执行单个 Linux.do 账号的登录、拟人阅读和 Connect 进度采集。"""
	print(f'\n[PROCESSING] 开始处理 Linux.do 账号: {account.name}')
	browser_settings = load_browser_login_settings(
		account.name,
		'linuxdo',
		persist_profile=account.persist_profile,
	)
	timeout_ms = browser_settings.wait_timeout_ms

	debug_print(
		f'[INFO] {account.name}: profile={browser_settings.profile_dir}, '
		f'persist={browser_settings.persist_profile}, headless={browser_settings.headless}, '
		f'humanize={browser_settings.humanize}, use_proxy={account.use_proxy}'
	)

	try:
		context = await launch_login_context(browser_settings, use_proxy=account.use_proxy)
	except Exception as exc:
		msg = f'浏览器启动失败: {exc}'
		print(f'[FAILED] {account.name}: {msg}')
		return LinuxDoRunResult(account_name=account.name, success=False, error=msg), visited_list

	page: Page | None = None
	updated_visited = list(visited_list)
	try:
		page = await context.new_page()
		await prepare_browser_page(page)

		logged_in, auth_method, logged_user, login_error = await ensure_linuxdo_login(
			context,
			page,
			account,
			timeout_ms,
		)
		if not logged_in:
			print(f'[FAILED] {account.name}: 登录失败 - {login_error}')
			return (
				LinuxDoRunResult(
					account_name=account.name,
					success=False,
					error=login_error or '登录验证失败',
				),
				updated_visited,
			)

		browse_stats, updated_visited = await browse_linuxdo_topics(
			page,
			updated_visited,
			settings,
			account_name=account.name,
			timeout_ms=timeout_ms,
		)

		connect_errors: list[str] = []
		connect_progress = await fetch_connect_progress(
			page,
			account_name=account.name,
			timeout_ms=timeout_ms,
			error_out=connect_errors,
		)

		return (
			LinuxDoRunResult(
				account_name=account.name,
				success=True,
				auth_method=auth_method,
				logged_in_user=logged_user,
				browse_stats=browse_stats,
				connect_progress=connect_progress,
				connect_error=connect_errors[0] if connect_progress is None and connect_errors else None,
			),
			updated_visited,
		)
	except Exception as exc:
		print(f'[FAILED] {account.name}: 执行异常: {exc}')
		if page is not None:
			await save_login_screenshot(page, 'linuxdo', account.name, 'unexpected-error')
		return (
			LinuxDoRunResult(
				account_name=account.name,
				success=False,
				error=str(exc)[:120],
			),
			updated_visited,
		)
	finally:
		try:
			await context.close()
		except Exception:  # nosec B110
			pass
