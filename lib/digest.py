"""AI 导读生成 — 为 Miniflux 文章生成中文导读区块"""

import html
import logging
import re
import string

import html2text

from .ai import (
    AIAuthError,
    AIError,
    AIRunner,
    is_claude_configured,
    parse_ai_json,
)


DIGEST_PROMPT_TEMPLATE = string.Template("""你是一个专业的技术文章分析助手。请分析以下 RSS 文章，生成中文导读。

标题：$title
来源：$feed_title
内容：
$content

请返回以下 JSON 格式（直接返回 JSON，不要 markdown 代码块）：
{
    "category": "大类 → 小类",
    "core_point": "一句话说清楚文章的核心观点或结论",
    "key_points": ["要点1", "要点2", "要点3"],
    "analysis_scope": "这篇文章对哪些领域或方面进行了分析",
    "impact": "可能带来的收益、影响或启发",
    "read_time_min": 8,
    "read_advice": "精读/扫读/跳过"
}

分类参考（大类 → 小类）：
- AI/LLM → 模型训练、推理优化、Agent、RAG、提示词工程、多模态
- 编程/开发 → 前端、后端、移动端、架构设计、性能优化、DevOps
- 工具/效率 → 开发工具、自动化、工作流
- 系统/底层 → 操作系统、网络、数据库、分布式、计算机组成
- 产品/商业 → 产品设计、增长、商业模式、行业分析
- 个人成长 → 职业发展、学习方法、思维模型
- 开源/社区 → 开源项目、技术社区、开发者生态
- 其他 → 不属于以上分类的（含推广/通知）

阅读建议判断标准：
- 精读：有深度洞察、独特观点、对读者方向直接相关
- 扫读：有参考价值但不需要逐字读，看要点就够
- 跳过：信息密度低、纯广告/促销/活动通知、或与读者方向关系不大，看核心观点即可

要点提炼要求：每个要点一句话，抓住文章骨架，不要泛泛而谈。
注意：即使文章属于课程促销、广告、活动通知或非技术内容，也必须严格返回上述 JSON 格式（category 填"其他 → 推广/通知"，read_advice 填"跳过"），不要输出任何额外说明或拒答文字。
""")

# 导读幂等标记（Miniflux SanitizeHTML 全版本白名单均保留 sup 标签及其 id 属性）
DIGEST_DONE_ID = 'ai-digest-done'
DIGEST_SKIP_ID = 'ai-digest-skip'
DIGEST_DONE_MARKER = f'<sup id="{DIGEST_DONE_ID}"></sup>'
DIGEST_SKIP_MARKER = f'<sup id="{DIGEST_SKIP_ID}"></sup>'

# 兼容旧版标记（保留检测以防重复写入历史已处理文章）
DIGEST_MARKER_ATTR = 'data-ai-digest="done"'
DIGEST_SKIP_ATTR = 'data-ai-digest="skip"'

# 导读 HTML 模板（仅使用 Miniflux SanitizeHTML 白名单支持的 blockquote / p / strong / br / sup 标签）
DIGEST_HTML = f"""<blockquote>{DIGEST_DONE_MARKER}
<p><strong>📌 AI 导读</strong><br/>
<strong>分类：</strong>{{category}}<br/>
<strong>核心观点：</strong>{{core_point}}<br/>
<strong>关键要点：</strong><br/>
{{key_points_html}}<strong>涉及领域：</strong>{{analysis_scope}}<br/>
<strong>收益/影响：</strong>{{impact}}<br/>
<strong>⏱ 预估 {{read_time_min}} 分钟 | 建议：{{read_advice}}</strong></p>
</blockquote>
<hr/>
"""

_SKIP_MARKER_RE = re.compile(
    r'^(?:\s*<sup\s+id=["\']ai-digest-skip["\']\s*>\s*</sup>\s*|\s*<span\s+data-ai-digest=["\']skip["\']\s*>\s*</span>\s*)+'
)


def _html_to_text(html_content):
    """将 HTML 转为纯文本，避免截断时切在标签中间"""
    if not html_content:
        return ""
    h = html2text.HTML2Text()
    h.ignore_links = True
    h.ignore_images = True
    h.body_width = 0
    return h.handle(html_content)


class DigestError(Exception):
    """导读生成错误基类"""
    pass


class DigestSkipError(DigestError):
    """AI 判断内容无法处理（永久失败，应标记跳过）"""
    pass


class DigestRetryError(DigestError):
    """临时失败（网络/限流/网关 5xx 等，下轮重试）"""
    pass


class DigestAuthError(DigestRetryError):
    """鉴权/权限错误（401/403），应立即终止本轮任务"""
    pass


def resolve_digest_models(claude_config, digest_config=None):
    """解析导读使用的主模型和备选模型列表（支持 digest 独立覆盖 claude 配置）。"""
    claude_cfg = claude_config or {}
    digest_cfg = digest_config or {}

    primary_model = (
        digest_cfg.get('model')
        or claude_cfg.get('model')
        or 'claude-haiku-4-5'
    )
    if 'fallback_models' in digest_cfg and digest_cfg.get('fallback_models') is not None:
        fallback_models = digest_cfg.get('fallback_models')
    else:
        fallback_models = claude_cfg.get('fallback_models', [])

    return primary_model, fallback_models


def generate_digest(claude_config, title, content, feed_title, runner=None, digest_config=None):
    """调用 AI 生成导读 JSON。
    返回 dict 或 None。
    抛出 DigestSkipError 表示永久失败（内容为空/无法解析等），应标记跳过。
    抛出 DigestAuthError 表示鉴权失败，应立即中止本轮。
    抛出 DigestRetryError 表示临时失败（网络/限流/网关 5xx/截断等），下轮重试。
    """
    if not is_claude_configured(claude_config, default_enabled=True):
        logging.debug("Claude 未启用或 API Key 未配置，跳过导读生成")
        return None

    # HTML → 纯文本后再截取，避免切在标签中间；纯图/纯链接转文本后为空直接跳过
    plain_text = _html_to_text(content).strip()
    if not plain_text:
        raise DigestSkipError("文章转换纯文本后内容为空（可能为纯图或纯链接）")

    content_preview = plain_text[:5000]
    prompt = DIGEST_PROMPT_TEMPLATE.safe_substitute(
        title=title,
        feed_title=feed_title,
        content=content_preview,
    )

    own_runner = runner is None
    if own_runner:
        primary_model, fallback_models = resolve_digest_models(claude_config, digest_config)
        active_runner = AIRunner(
            claude_config,
            primary_model=primary_model,
            fallback_models=fallback_models,
        )
    else:
        active_runner = runner

    try:
        text, stop_reason, model_used = active_runner.call_text(prompt, max_tokens=1200)
        if not text:
            if stop_reason == 'max_tokens':
                raise DigestRetryError(f"模型 {model_used} 输出因 max_tokens 被截断且无文本")
            raise DigestRetryError(f"模型 {model_used} 返回空内容")

        result = parse_ai_json(text)
        if result:
            logging.debug(f"导读生成完成 ({model_used}): {title[:40]}")
            return result

        if stop_reason == 'max_tokens':
            raise DigestRetryError(f"模型 {model_used} 输出因 max_tokens 被截断，JSON 不完整")

        # AI 正常返回了文本但解析不出 JSON → 内容不足等永久问题
        raise DigestSkipError("AI 返回内容无法解析为 JSON")

    except DigestError:
        raise
    except AIAuthError as e:
        raise DigestAuthError(str(e)) from e
    except AIError as e:
        raise DigestRetryError(str(e)) from e
    except Exception as e:
        # 兜底：网络超时、意外 SDK 错误等按临时失败处理
        raise DigestRetryError(str(e)) from e
    finally:
        if own_runner:
            active_runner.close()


def _normalize_str_list(value):
    """将可能为 list / str / None 的字段规范化为非空字符串列表。"""
    if isinstance(value, str):
        s = value.strip()
        return [s] if s else []
    if isinstance(value, list):
        items = []
        for item in value:
            if item is None:
                continue
            s = str(item).strip()
            if s:
                items.append(s)
        return items
    return []


def build_digest_html(digest_result):
    """将导读 JSON 转为 HTML 区块，所有字段做 HTML 转义防 XSS
    注意：key_points_html 是 pre-escaped 的 trusted HTML，不会被二次转义。
    """
    if not isinstance(digest_result, dict) or not digest_result:
        return ""

    key_points = _normalize_str_list(digest_result.get('key_points'))
    key_points_html = ''.join(
        f'&nbsp;&nbsp;• {html.escape(p)}<br/>' for p in key_points
    )

    category = digest_result.get('category')
    core_point = digest_result.get('core_point')
    analysis_scope = digest_result.get('analysis_scope')
    impact = digest_result.get('impact')
    read_time_min = digest_result.get('read_time_min')
    read_advice = digest_result.get('read_advice')

    return DIGEST_HTML.format(
        category=html.escape(str(category if category not in (None, '') else '未分类')),
        core_point=html.escape(str(core_point if core_point is not None else '')),
        key_points_html=key_points_html,
        analysis_scope=html.escape(str(analysis_scope if analysis_scope is not None else '')),
        impact=html.escape(str(impact if impact is not None else '')),
        read_time_min=html.escape(str(read_time_min if read_time_min not in (None, '') else '?')),
        read_advice=html.escape(str(read_advice if read_advice not in (None, '') else '扫读')),
    )


def has_done_digest(content):
    """检查文章是否已有成功生成的导读。"""
    c = content or ''
    return f'id="{DIGEST_DONE_ID}"' in c \
        or f"id='{DIGEST_DONE_ID}'" in c \
        or DIGEST_MARKER_ATTR in c \
        or '📌 AI 导读</b>' in c \
        or '📌 AI 导读</strong>' in c


def has_skip_digest(content):
    """检查文章是否已被标记为永久跳过。"""
    c = content or ''
    return f'id="{DIGEST_SKIP_ID}"' in c \
        or f"id='{DIGEST_SKIP_ID}'" in c \
        or DIGEST_SKIP_ATTR in c


def has_digest(content):
    """检查文章是否已有导读或已标记为跳过。
    精确匹配 done 和 skip 两种状态，同时兼容旧版标记。
    """
    return has_done_digest(content) or has_skip_digest(content)


def build_skip_html():
    """生成失败标记 HTML（空 sup，不可见且会被 Miniflux SanitizeHTML 白名单保留）"""
    return DIGEST_SKIP_MARKER


def strip_skip_marker(content):
    """移除文章顶部的跳过标记，供手动补跑时复用原正文。"""
    return _SKIP_MARKER_RE.sub('', content or '')
