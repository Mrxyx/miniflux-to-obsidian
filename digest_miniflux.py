#!/usr/bin/env python3
"""
Miniflux AI 导读服务
按最新未读优先扫描未处理文章，生成中文导读并回写到文章内容顶部
"""

import argparse
import fcntl
import logging
import signal
import sys
import time
from pathlib import Path

from lib.ai import AIInterruptedError, AIRunner, is_claude_configured
from lib.config import load_config, setup_logging
from lib.digest import (
    DigestAuthError,
    DigestRetryError,
    DigestSkipError,
    build_digest_html,
    build_skip_html,
    generate_digest,
    has_digest,
    has_done_digest,
    resolve_digest_models,
    strip_skip_marker,
)
from lib.miniflux import MinifluxClient


LOCK_FILE = Path(__file__).resolve().parent / "digest.lock"

# 软超时 5 分钟
MAX_RUNTIME_SEC = 300

# 优雅退出标志
_shutdown = False


def handle_sigterm(sig, frame):
    global _shutdown
    logging.info("收到 SIGTERM，准备优雅退出")
    _shutdown = True


def scan_unread_entries(client, start_time):
    """按最新优先（id DESC）全量扫描所有未读文章，返回需要处理的 entry 列表。
    使用 before_entry_id 游标分页（不持久化，仅用于单次扫描翻页），
    确保最新文章优先进入处理批次，不被历史失败积压阻塞。
    """
    todo = []
    last_id = None
    page_size = 100
    # 扫描阶段最多用一半时间
    scan_timeout = MAX_RUNTIME_SEC * 0.5

    while True:
        if _shutdown:
            break
        if time.monotonic() - start_time > scan_timeout:
            logging.warning("扫描阶段超时，使用已扫描结果")
            break

        entries = client.get_entries(
            limit=page_size,
            status="unread",
            before_entry_id=last_id,
            direction="desc",
        )
        if entries is None:
            logging.error("API 请求失败，终止扫描")
            return None
        if not entries:
            break

        last_id = entries[-1]['id']

        for entry in entries:
            content = entry.get('content') or ''
            if has_digest(content):
                continue
            if not content.strip():
                continue
            todo.append(entry)

        if len(entries) < page_size:
            break

    return todo


def process_entries(config, client, entries, start_time, is_manual=False):
    """逐篇处理文章，生成导读并回写。支持模型降级、故障熔断以及超时/SIGTERM 优雅退出。"""
    claude_config = config.get('claude') or {}
    digest_config = config.get('digest') or {}
    primary_model, fallback_models = resolve_digest_models(claude_config, digest_config)
    threshold = digest_config.get('circuit_breaker_threshold', 3)

    success = 0
    skipped = 0
    fail = 0

    def _should_stop():
        return _shutdown or time.monotonic() - start_time > MAX_RUNTIME_SEC

    runner = AIRunner(
        claude_config,
        primary_model=primary_model,
        fallback_models=fallback_models,
        model_fail_threshold=threshold,
        run_fail_threshold=threshold,
        should_stop=_should_stop,
    )

    with runner:
        for idx, entry in enumerate(entries):
            # 超时或退出信号检查
            if _should_stop():
                logging.info("超时或收到退出信号，停止处理")
                break

            if runner.is_tripped:
                logging.warning(f"⚡ 触发 AI 熔断（{runner.trip_reason}），提前结束本轮处理")
                break

            entry_id = entry['id']
            title = entry.get('title', 'Untitled')
            content = entry.get('content') or ''
            feed_title = (entry.get('feed') or {}).get('title', '')

            # 二次检查：已有成功导读不再重复写入
            if has_done_digest(content):
                continue
            if is_manual:
                content = strip_skip_marker(content)
            elif has_digest(content):
                continue

            if not content.strip():
                logging.info(f"跳过（内容为空）: {title[:50]}")
                skipped += 1
                continue

            try:
                digest_result = generate_digest(
                    claude_config,
                    title,
                    content,
                    feed_title,
                    runner=runner,
                    digest_config=digest_config,
                )
            except DigestSkipError as e:
                logging.warning(f"导读生成失败（永久跳过）: {title[:50]} - {e}")
                # 给失败文章打 skip 标记（Miniflux 白名单保留的空 sup），下轮扫描自动跳过
                try:
                    skip_html = build_skip_html()
                    if not client.update_entry_content(entry_id, skip_html + content):
                        logging.warning(f"skip 标记回写失败: {entry_id}")
                except Exception:
                    logging.exception(f"skip 标记回写异常: {entry_id}")
                skipped += 1
                continue
            except DigestAuthError as e:
                logging.error(f"导读生成鉴权失败（立即终止本轮）: {title[:50]} - {e}")
                fail += 1
                break
            except DigestRetryError as e:
                if isinstance(e.__cause__, AIInterruptedError):
                    logging.info("超时或收到退出信号，停止处理")
                    break
                logging.warning(f"导读生成失败（临时，下轮重试）: {title[:50]} - {e}")
                fail += 1
                if _should_stop():
                    logging.info("超时或收到退出信号，停止处理")
                    break
                if runner.is_tripped:
                    logging.warning(f"⚡ 触发 AI 熔断（{runner.trip_reason}），提前结束本轮处理")
                    break
                continue

            if not digest_result:
                continue

            digest_html = build_digest_html(digest_result)
            if not digest_html:
                logging.warning(f"导读 HTML 构建为空，跳过回写: {title[:50]}")
                fail += 1
                continue

            new_content = digest_html + content

            if client.update_entry_content(entry_id, new_content):
                logging.info(f"✅ 导读已写入: {title[:50]}")
                success += 1
            else:
                logging.error(f"❌ 回写失败: {title[:50]}")
                fail += 1

            # 限速（最后一篇或已触发退出时无需等待）
            if idx + 1 < len(entries) and not _should_stop():
                time.sleep(1)

    return success, skipped, fail


def run_digest(config, entry_ids=None):
    """主逻辑：最新优先扫描未读（或按 --entry-id 补跑）→ 生成导读 → 回写"""
    claude_config = config.get('claude') or {}
    if claude_config.get('enabled') is False:
        logging.info("Claude 已禁用 (claude.enabled=false)，跳过导读生成")
        return 0
    if not is_claude_configured(claude_config, default_enabled=True):
        logging.warning("Claude API Key 未配置，跳过导读生成")
        return 0

    miniflux_config = config['miniflux']
    digest_config = config.get('digest') or {}
    max_process = digest_config.get('max_process_per_run', 30)

    client = MinifluxClient(
        host=miniflux_config['host'],
        api_key=miniflux_config['api_key']
    )

    start_time = time.monotonic()

    # 手动按 entry_id 补跑模式（支持已读文章及此前标记 skip 的文章）
    if entry_ids:
        manual_entries = []
        fetch_fail = 0
        for eid in entry_ids:
            entry = client.get_entry(eid)
            if entry is None:
                fetch_fail += 1
                continue
            content = entry.get('content', '')
            if has_done_digest(content):
                logging.info(f"跳过（已有导读）: id={eid} {entry.get('title', '')[:50]}")
                continue
            manual_entries.append(entry)

        if not manual_entries:
            logging.info("手动补跑无待处理文章")
            return 0 if fetch_fail == 0 else 1

        success, skipped, fail = process_entries(
            config, client, manual_entries, start_time, is_manual=True
        )
        total_fail = fetch_fail + fail
        logging.info(f"手动补跑完成: 成功 {success}, 跳过 {skipped}, 失败 {total_fail}")
        return 0 if total_fail == 0 else 1

    # 阶段 1：按最新优先全量扫描，筛选出需要处理的未读文章
    logging.info("扫描未读文章...")
    todo = scan_unread_entries(client, start_time)

    if todo is None:
        return 1
    if not todo:
        logging.info("所有未读文章均已有导读")
        return 0

    # 截取本轮最多处理的数量（优先最新未读）
    batch = todo[:max_process]
    scan_time = time.monotonic() - start_time

    logging.info(f"扫描完成 ({scan_time:.1f}s): 待处理 {len(todo)} 篇, 本轮处理 {len(batch)} 篇")

    # 阶段 2：逐篇生成导读并回写
    success, skipped, fail = process_entries(config, client, batch, start_time)

    remaining = max(0, len(todo) - success - skipped)
    logging.info(f"本轮完成: 成功 {success}, 跳过 {skipped}, 失败 {fail}, 剩余待处理 {remaining}")
    return 0 if fail == 0 else 1


def main():
    parser = argparse.ArgumentParser(description='Miniflux AI 导读生成服务')
    parser.add_argument('-c', '--config', help='配置文件路径', default=None)
    parser.add_argument(
        '--entry-id',
        dest='entry_ids',
        action='append',
        type=int,
        help='手动补跑指定文章 ID（可重复传参，支持已读文章）',
    )
    args = parser.parse_args()

    config = load_config(args.config)

    # 导读服务使用独立日志文件
    digest_config = config.get('digest', {})
    digest_log = digest_config.get('log_file', '')
    if digest_log:
        config = dict(config)
        config['logging'] = dict(config.get('logging', {}))
        config['logging']['file'] = digest_log

    setup_logging(config)

    # 注册 SIGTERM 处理
    signal.signal(signal.SIGTERM, handle_sigterm)

    # 文件锁：防止多个实例并发运行
    lock_fd = open(LOCK_FILE, 'w')
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logging.info("另一个实例正在运行，跳过本轮")
        lock_fd.close()
        sys.exit(0)

    try:
        logging.info("=" * 40)
        logging.info("Miniflux AI 导读服务开始")

        exit_code = run_digest(config, entry_ids=args.entry_ids)

        logging.info("Miniflux AI 导读服务结束")
        logging.info("=" * 40)

        sys.exit(exit_code)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


if __name__ == "__main__":
    main()
