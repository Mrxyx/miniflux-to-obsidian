"""Claude AI 文章分析"""

import json
import logging
import re
import string


# ---- AI 异常分级 ----

class AIError(Exception):
    """AI 调用错误基类"""
    pass


class AIAuthError(AIError):
    """鉴权/权限错误（401/403），切换模型无效，应立即熔断整轮任务"""
    pass


class AITransientError(AIError):
    """网关 5xx、限流 429、超时、网络异常或所有候选模型均不可用（可下轮重试）"""
    pass


class AIInterruptedError(AITransientError):
    """任务收到退出信号或超时中断（不计入模型故障次数）"""
    pass


def is_claude_configured(claude_config, default_enabled=False):
    """检查 Claude 配置是否已启用且包含有效 API Key。"""
    if not isinstance(claude_config, dict):
        return False
    enabled = claude_config.get('enabled', default_enabled)
    if not enabled:
        return False
    api_key = claude_config.get('api_key', '')
    return bool(api_key and api_key != 'your_api_key_here')


def normalize_model_list(primary_model, fallback_models=None):
    """合并主模型和备选模型并去重，保持顺序。"""
    candidates = []
    if isinstance(primary_model, str) and primary_model.strip():
        candidates.append(primary_model.strip())

    if isinstance(fallback_models, str):
        fallback_items = [fallback_models]
    elif isinstance(fallback_models, (list, tuple)):
        fallback_items = fallback_models
    else:
        fallback_items = []

    for model in fallback_items:
        if isinstance(model, str):
            m = model.strip()
            if m and m not in candidates:
                candidates.append(m)

    return candidates


def create_client(claude_config):
    """创建 Anthropic 客户端"""
    import anthropic

    api_key = claude_config.get('api_key', '')
    base_url = claude_config.get('base_url', '')
    timeout = claude_config.get('timeout', 60)
    max_retries = claude_config.get('max_retries')
    if max_retries is None:
        max_retries = 1

    kwargs = {
        'api_key': api_key,
        'timeout': timeout,
        'max_retries': max_retries,
    }
    if base_url:
        kwargs['base_url'] = base_url

    return anthropic.Anthropic(**kwargs)


def extract_message_text(message):
    """从 Anthropic Message 响应中提取文本内容，兼容 ThinkingBlock 等多块结构。"""
    blocks = getattr(message, 'content', None) or []
    parts = []
    for block in blocks:
        if isinstance(block, dict):
            if block.get('type') == 'text' and isinstance(block.get('text'), str):
                parts.append(block['text'])
            continue

        block_type = getattr(block, 'type', None)
        if block_type == 'text' or (block_type is None and hasattr(block, 'text')):
            text = getattr(block, 'text', None)
            if isinstance(text, str) and text:
                parts.append(text)

    return '\n'.join(parts).strip()


def _classify_api_error(exc):
    """对 Anthropic/网关异常进行分类：
    - 'auth': 401/403，切换模型无效，立即熔断整轮
    - 'model_unavailable': 404，当前模型立即置灰并切换备选模型
    - 'retryable': 5xx/429/超时/网络错误/400 等，计入模型连续失败次数并尝试备选模型
    """
    status_code = getattr(exc, 'status_code', None)
    cls_name = type(exc).__name__
    if status_code in (401, 403) or cls_name in ('AuthenticationError', 'PermissionDeniedError'):
        return 'auth'
    if status_code == 404 or cls_name == 'NotFoundError':
        return 'model_unavailable'
    return 'retryable'


class AIRunner:
    """管理单轮任务内的 Claude 客户端复用、模型级降级与故障熔断。"""

    def __init__(
        self,
        claude_config,
        primary_model=None,
        fallback_models=None,
        model_fail_threshold=3,
        run_fail_threshold=3,
        should_stop=None,
    ):
        self.claude_config = claude_config or {}
        if primary_model is None:
            primary_model = self.claude_config.get('model', 'claude-opus-4-5')
        if fallback_models is None:
            fallback_models = self.claude_config.get('fallback_models', [])

        self.models = normalize_model_list(primary_model, fallback_models)
        self.model_fail_threshold = max(1, int(model_fail_threshold))
        self.run_fail_threshold = max(1, int(run_fail_threshold))
        self.should_stop = should_stop

        self._client = None
        self._model_consecutive_errors = {m: 0 for m in self.models}
        self._disabled_models = set()
        self._run_consecutive_failures = 0
        self._fatal_error = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    def close(self):
        if self._client is not None:
            close_fn = getattr(self._client, 'close', None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            self._client = None

    @property
    def is_tripped(self):
        if self._fatal_error is not None:
            return True
        if not self.models or len(self._disabled_models) >= len(self.models):
            return True
        return self._run_consecutive_failures >= self.run_fail_threshold

    @property
    def trip_reason(self):
        if self._fatal_error is not None:
            return f"鉴权失败: {self._fatal_error}"
        if not self.models:
            return "未配置可用模型"
        if len(self._disabled_models) >= len(self.models):
            return f"所有候选模型均已不可用 ({', '.join(self.models)})"
        if self._run_consecutive_failures >= self.run_fail_threshold:
            return f"连续 {self._run_consecutive_failures} 篇调用失败"
        return ""

    def _get_client(self):
        if self._client is None:
            self._client = create_client(self.claude_config)
        return self._client

    def call_text(self, prompt, max_tokens=800):
        """按候选模型顺序发起请求，返回 (text, stop_reason, model_used)。"""
        if self._fatal_error is not None:
            raise AIAuthError(f"熔断已触发: {self.trip_reason}")
        if self.is_tripped:
            raise AITransientError(f"熔断已触发: {self.trip_reason}")

        client = self._get_client()
        active_models = [m for m in self.models if m not in self._disabled_models]
        last_error = None

        for idx, model in enumerate(active_models):
            if self.should_stop and self.should_stop():
                raise AIInterruptedError("任务超时或收到退出信号，中止 AI 请求")

            try:
                message = client.messages.create(
                    model=model,
                    max_tokens=max_tokens,
                    messages=[{"role": "user", "content": prompt}],
                )
                text = extract_message_text(message)
                stop_reason = getattr(message, 'stop_reason', None)

                # 本次调用成功，重置当前模型和整轮连续失败计数
                self._model_consecutive_errors[model] = 0
                self._run_consecutive_failures = 0
                if idx > 0:
                    logging.info(f"已降级至备选模型 {model} 调用成功")
                return text, stop_reason, model

            except Exception as e:
                last_error = e
                category = _classify_api_error(e)

                if category == 'auth':
                    self._fatal_error = str(e)
                    logging.error(f"Claude API 鉴权/权限失败（模型 {model}），触发立即熔断: {e}")
                    raise AIAuthError(str(e)) from e

                if category == 'model_unavailable':
                    self._disabled_models.add(model)
                    logging.warning(f"模型 {model} 不可用 (404)，本轮置灰: {e}")
                    continue

                self._model_consecutive_errors[model] += 1
                err_count = self._model_consecutive_errors[model]
                if err_count >= self.model_fail_threshold:
                    self._disabled_models.add(model)
                    logging.warning(
                        f"模型 {model} 连续失败 {err_count} 次，本轮置灰: {e}"
                    )
                elif idx + 1 < len(active_models):
                    logging.warning(
                        f"模型 {model} 调用失败，尝试降级备选模型: {e}"
                    )

        self._run_consecutive_failures += 1
        raise AITransientError(str(last_error) if last_error else "无可用模型") from last_error


# ---- 公共 JSON 解析 ----

_NEXT_OBJECT_KEY_RE = re.compile(r'^,\s*(?:\}|"[^"\n\\]+"\s*:)')
_COLON_VALUE_START_RE = re.compile(r'^:\s*(?:["{\[\-\d]|true\b|false\b|null\b)')


def _fix_json_quotes(s):
    """修复 AI 返回 JSON 中值内未转义的双引号。
    结合容器上下文（对象 key / 对象 value / 数组元素）与成对引号状态机，
    将字符串值内部的裸双引号替换为中文引号（\u201c / \u201d）使 json.loads 能通过。
    """
    result = []
    i = 0
    n = len(s)
    in_string = False
    escape_next = False
    inner_quote_open = False
    string_is_key = False

    # 容器栈：元素为 '{' 或 '['；object_expect_key 记录栈顶对象当前是否处于 key 位置
    containers = []
    object_expect_key = []

    while i < n:
        c = s[i]
        if escape_next:
            result.append(c)
            escape_next = False
            i += 1
            continue

        if in_string:
            if c == '\\':
                result.append(c)
                escape_next = True
                i += 1
                continue

            if c == '"':
                rest = s[i + 1:].lstrip()
                is_closing = False

                if not rest:
                    is_closing = True
                elif string_is_key:
                    # 对象 key 结束引号后必然紧跟冒号和合法 JSON 值起始符
                    is_closing = bool(_COLON_VALUE_START_RE.match(rest))
                elif containers and containers[-1] == '{':
                    # 对象 value 结束引号后只能是 '}' 或 ', "next_key":' / ', }'
                    is_closing = rest[0] == '}' or bool(_NEXT_OBJECT_KEY_RE.match(rest))
                elif containers and containers[-1] == '[':
                    # 数组元素结束引号后只能是 ']' 或 ','
                    if rest[0] == ']':
                        is_closing = True
                    elif rest[0] == ',':
                        # 若当前已有未闭合的内部引号且逗号后不是换行分隔的新元素，优先视为内部右引号
                        after_comma = s[i + 1:].lstrip()[1:]
                        if inner_quote_open and '\n' not in after_comma[:4]:
                            is_closing = False
                        else:
                            is_closing = True
                else:
                    is_closing = rest[0] in ':,}]'

                if is_closing:
                    in_string = False
                    inner_quote_open = False
                    string_is_key = False
                    result.append(c)
                else:
                    result.append('\u201d' if inner_quote_open else '\u201c')
                    inner_quote_open = not inner_quote_open
                i += 1
                continue

            result.append(c)
            i += 1
            continue

        # 字符串外部：追踪 JSON 容器与 key/value 位置
        if c == '{':
            containers.append('{')
            object_expect_key.append(True)
        elif c == '}':
            if containers and containers[-1] == '{':
                containers.pop()
                object_expect_key.pop()
        elif c == '[':
            containers.append('[')
        elif c == ']':
            if containers and containers[-1] == '[':
                containers.pop()
        elif c == ':':
            if containers and containers[-1] == '{' and object_expect_key:
                object_expect_key[-1] = False
        elif c == ',':
            if containers and containers[-1] == '{' and object_expect_key:
                object_expect_key[-1] = True
        elif c == '"':
            in_string = True
            inner_quote_open = False
            string_is_key = bool(
                containers and containers[-1] == '{' and object_expect_key and object_expect_key[-1]
            )

        result.append(c)
        i += 1

    return ''.join(result)


def _decode_first_json_dict(text):
    """使用 JSONDecoder.raw_decode 从文本中解析第一个顶层 JSON dict。"""
    decoder = json.JSONDecoder(strict=False)
    pos = 0
    while True:
        idx = text.find('{', pos)
        if idx == -1:
            return None
        try:
            obj, _ = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        pos = idx + 1


def _extract_balanced_object(text):
    """从文本中提取第一个花括号成对闭合的 {...} 片段（用于修复前截取，避免贪婪匹配越界）。"""
    start = text.find('{')
    if start == -1:
        return None
    depth = 0
    for idx in range(start, len(text)):
        ch = text[idx]
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                return text[start:idx + 1]
    end = text.rfind('}')
    if end > start:
        return text[start:end + 1]
    return None


def parse_ai_json(text):
    """解析 AI 返回的 JSON 对象，三层兜底：
    1. 清理格式后直接 json.loads(strict=False)
    2. JSONDecoder.raw_decode 提取第一个合法 JSON 对象（非贪婪）
    3. 提取对象片段后经 _fix_json_quotes 修复裸引号再解析
    严格返回 dict 或 None。
    """
    if not text or not isinstance(text, str):
        return None

    s = text.strip()
    # 清理 ```json ... ``` 包裹（含前导空格/换行）
    s = re.sub(r'^\s*```(?:json)?\s*\n?', '', s)
    s = re.sub(r'\n?\s*```\s*$', '', s)
    # 清理裸 json 前缀
    s = re.sub(r'^\s*json\s*\n', '', s)
    s = s.strip()

    # 第一层：直接解析
    try:
        obj = json.loads(s, strict=False)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 第二层：使用 raw_decode 提取第一个合法 JSON 对象（避免贪婪正则匹配到后续补充说明里的 '}'）
    obj = _decode_first_json_dict(s)
    if obj is not None:
        return obj

    # 第三层：截取 {...} 片段并修复未转义双引号后再解析
    candidates = []
    balanced = _extract_balanced_object(s)
    if balanced:
        candidates.append(balanced)
    start, end = s.find('{'), s.rfind('}')
    if start != -1 and end > start:
        outermost = s[start:end + 1]
        if outermost not in candidates:
            candidates.append(outermost)

    last_err = None
    for candidate in candidates:
        fixed = _fix_json_quotes(candidate)
        try:
            obj = json.loads(fixed, strict=False)
            if isinstance(obj, dict):
                return obj
            logging.warning(f"AI 返回 JSON 非对象类型 ({type(obj).__name__}), raw: {text[:200]}")
            return None
        except json.JSONDecodeError as e:
            last_err = e

    if last_err is not None:
        logging.warning(f"AI JSON 解析失败（已尝试修复）: {last_err}, raw: {text[:200]}")
        return None

    logging.warning(f"AI 返回中未找到 JSON: {text[:200]}")
    return None


# ---- 收藏同步 AI 分析 ----

_ANALYZE_PROMPT = string.Template("""分析以下 RSS 文章，返回 JSON 格式结果：

标题：$title
来源：$feed_title
内容：
$content

请返回以下 JSON 格式（直接返回 JSON，不要 markdown 代码块）：
{
    "smart_title": "简洁的中文标题（15字以内，适合做文件名）",
    "summary": "一两句话概括文章核心内容",
    "topics": ["主题1", "主题2"],
    "reason": "猜测用户收藏这篇文章的原因"
}

主题参考：AI/LLM、编程/开发、工具/效率、提示词工程、技术架构、个人成长、产品设计、行业动态、开源项目、教程指南
""")


def analyze_with_claude(config, title, content, feed_title, runner=None, raise_on_transient=False):
    """使用 Claude API 分析文章内容。
    当 raise_on_transient=True 时，网关临时故障/鉴权失败会向上抛出 AIError，
    供调用方决定是否保留收藏等待下轮重试；单篇解析失败等永久问题仍返回 None 降级处理。
    """
    claude_config = config.get('claude', {})

    if not is_claude_configured(claude_config, default_enabled=False):
        if claude_config.get('enabled', False):
            logging.debug("Claude API Key 未配置，跳过 AI 分析")
        return None

    content_preview = (content or '')[:3000]
    prompt = _ANALYZE_PROMPT.safe_substitute(
        title=title,
        feed_title=feed_title,
        content=content_preview,
    )

    own_runner = runner is None
    active_runner = runner if runner is not None else AIRunner(
        claude_config,
        primary_model=claude_config.get('model', 'claude-opus-4-5'),
        fallback_models=claude_config.get('fallback_models', []),
    )

    try:
        text, stop_reason, _model = active_runner.call_text(prompt, max_tokens=800)
        if not text:
            logging.warning("Claude API 返回空内容")
            if raise_on_transient:
                raise AITransientError("Claude API 返回空内容")
            return None

        result = parse_ai_json(text)
        if result:
            logging.debug(f"AI 分析完成: {result.get('smart_title', '')}")
            return result

        if stop_reason == 'max_tokens':
            logging.warning("AI 分析输出被 max_tokens 截断，JSON 不完整")
            if raise_on_transient:
                raise AITransientError("AI 输出被 max_tokens 截断")
        return None

    except AIError as e:
        logging.warning(f"Claude API 调用失败: {e}")
        if raise_on_transient:
            raise
        return None
    except Exception as e:
        logging.warning(f"Claude API 调用失败: {e}")
        if raise_on_transient:
            raise AITransientError(str(e)) from e
        return None
    finally:
        if own_runner:
            active_runner.close()
