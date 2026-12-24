#!/usr/bin/env python3
"""
Linux.do 自动签到与拟人阅读脚本
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime

if hasattr(sys.stdout, 'reconfigure'):
	sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, 'reconfigure'):
	sys.stderr.reconfigure(line_buffering=True)

from dotenv import load_dotenv

from utils.browser import take_pending_screenshots
from utils.debug import is_debug_enabled
from utils.linuxdo import (
	format_linuxdo_result,
	load_linuxdo_accounts,
	load_linuxdo_browse_settings,
	load_visited_topics,
	run_linuxdo_account,
	save_visited_topics,
)
from utils.notify import notify

load_dotenv()


async def main() -> None:
	"""Linux.do 多账号自动登录与阅读主入口。"""
	if is_debug_enabled():
		print('[INFO] DEBUG_MODE enabled')
		proxy_server = os.getenv('CHECKIN_PROXY_URL', '').strip()
		if proxy_server:
			print(f'[INFO] Proxy endpoint available: {proxy_server}')
		else:
			print('[INFO] CHECKIN_PROXY_URL not set')
	else:
		print('[INFO] Debug mode disabled (set DEBUG_MODE=true to enable screenshots and verbose logs)')

	print('[SYSTEM] Linux.do auto check-in & reader script started')
	print(f'[TIME] Execution time: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}')

	accounts = load_linuxdo_accounts()
	if not accounts:
		error_msg = '[FAILED] 无法加载 Linux.do 账号配置，任务终止'
		print(error_msg)
		notify.push_message('AnyRouter | Linux.do Check-in Alert', error_msg, msg_type='text')
		sys.exit(1)

	settings = load_linuxdo_browse_settings()
	print(
		f'[INFO] 已加载 {len(accounts)} 个 Linux.do 账号 '
		f'(browse={settings.browse_enabled}, max_topics={settings.max_topics}, '
		f'max_duration={settings.max_duration_minutes}m)'
	)

	visited_map = load_visited_topics(settings.visited_file)

	success_count = 0
	total_count = len(accounts)
	notification_blocks: list[str] = []

	for account in accounts:
		account_visited = visited_map.get(account.name, visited_map.get('default', []))
		result, updated_visited = await run_linuxdo_account(account, settings, account_visited)
		visited_map[account.name] = updated_visited
		if result.success:
			success_count += 1
		notification_blocks.append(format_linuxdo_result(result))

	save_visited_topics(settings.visited_file, visited_map)

	summary = [
		'[STATS] Linux.do 任务统计:',
		f'[SUCCESS] 成功: {success_count}/{total_count}',
		f'[FAIL] 失败: {total_count - success_count}/{total_count}',
	]
	if success_count == total_count:
		summary.append('[SUCCESS] 全部账号执行成功!')
	elif success_count > 0:
		summary.append('[WARN] 部分账号执行成功')
	else:
		summary.append('[ERROR] 全部账号执行失败')

	time_info = f'[TIME] Execution time: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'
	sections = [time_info, '\n\n'.join(notification_blocks), '\n'.join(summary)]

	screenshot_paths = take_pending_screenshots() if is_debug_enabled() else []
	if screenshot_paths:
		github_run_id = os.getenv('GITHUB_RUN_ID', '').strip()
		github_repo = os.getenv('GITHUB_REPOSITORY', '').strip()
		screenshot_hint = f'[SCREENSHOT] 已保存 {len(screenshot_paths)} 张调试截图'
		if github_run_id and github_repo:
			run_url = f'https://github.com/{github_repo}/actions/runs/{github_run_id}'
			screenshot_hint += f'，可在 Actions 下载 artifact `linuxdo-screenshots-{github_run_id}`: {run_url}'
		else:
			screenshot_hint += ' 至 `checkin_screenshots/`'
		sections.append(screenshot_hint)

	notify_content = '\n\n'.join(sections)
	print('\n' + notify_content)
	notify.push_message('AnyRouter | Linux.do Check-in', notify_content, msg_type='text')

	sys.exit(0 if success_count > 0 else 1)


def run_main() -> None:
	try:
		asyncio.run(main())
	except KeyboardInterrupt:
		print('\n[WARNING] Program interrupted by user')
		sys.exit(1)
	except Exception as exc:
		print(f'\n[FAILED] Error occurred during program execution: {exc}')
		sys.exit(1)


if __name__ == '__main__':
	run_main()
