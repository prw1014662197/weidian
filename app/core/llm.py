"""DeepSeek LLM 调用底座（JSON 模式 + 严格校验 + 解析失败重试）。

设计要点：
- DeepSeek 兼容 OpenAI 协议，使用 openai SDK 指向 DEEPSEEK_BASE_URL；
- 强制 `response_format={"type": "json_object"}`（JSON 模式）；
- 每次输出都做三步解析：剥离 markdown 代码块 → json.loads → jsonschema 校验；
- 任一步失败（含业务校验器不通过）都追加纠错消息重试，最多重试 2 次（共 3 次调用）；
- 本模块不依赖 LangChain / LangGraph，可脱离图编排单独测试。
"""

# chat_json 封装、强制 JSON、剥离 markdown、Schema 校验、重试、401/402/403 故障分级

from __future__ import annotations

import json
import logging
import re
import time
from json import JSONDecodeError
from typing import Any, Callable

import jsonschema
from openai import APIStatusError, AuthenticationError, OpenAI, PermissionDeniedError

from app.core.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()

# 解析失败重试 2 次（首次调用 + 2 次重试）
JSON_RETRIES = 2
DEFAULT_MAX_ATTEMPTS = JSON_RETRIES + 1

_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*\n?(.*?)\n?```", re.DOTALL)


class LLMError(RuntimeError):
    """LLM 调用异常基类。"""


class LLMFatalError(LLMError):
    """全局不可用错误：鉴权失败、余额不足、批量调用整体不可用等。

    这类错误不得被业务降级兜底吞掉，必须让任务失败并保留失败原因。
    """


class LLMConfigError(LLMFatalError):
    """配置/鉴权错误（如未配置 DEEPSEEK_API_KEY、401/403 鉴权失败）。"""


class LLMQuotaError(LLMFatalError):
    """额度不足（如 HTTP 402）。"""


class LLMUnavailableError(LLMFatalError):
    """连续多批调用失败，判定模型服务整体不可用。"""


class LLMResponseError(LLMError):
    """多次重试后仍无法得到符合 Schema 的 JSON（单批/局部失败，可兜底）。"""


_client: OpenAI | None = None


def get_client() -> OpenAI:
    """懒加载 DeepSeek 客户端（单例）。"""
    global _client
    if _client is None:
        if not settings.DEEPSEEK_API_KEY:
            raise LLMConfigError("未配置 DEEPSEEK_API_KEY，请在 .env 中填写 DeepSeek Key")
        _client = OpenAI(
            api_key=settings.DEEPSEEK_API_KEY,
            base_url=settings.DEEPSEEK_BASE_URL,
            timeout=settings.LLM_TIMEOUT_SECONDS,
            max_retries=0,  # 重试逻辑由本模块控制，避免双重重试
        )
    return _client


def strip_markdown_code(text: str) -> str:
    """剥离 markdown 代码块，返回纯文本；没有代码块时原样返回。"""
    text = (text or "").strip()
    match = _FENCE_RE.search(text)
    if match:
        return match.group(1).strip()
    return text


def _load_json_object(raw: str) -> dict:
    """把模型输出解析为 JSON 对象；失败抛 ValueError。"""
    text = strip_markdown_code(raw)
    try:
        data = json.loads(text)
    except JSONDecodeError:
        # 兜底：截取第一个 { 到最后一个 }，兼容前后带解释文字的输出
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError(f"输出中找不到 JSON 对象：{text[:200]!r}") from None
        try:
            data = json.loads(text[start : end + 1])
        except JSONDecodeError as exc:
            raise ValueError(f"JSON 解析失败：{exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"输出不是 JSON 对象，而是 {type(data).__name__}")
    return data


def chat_json(
    system_prompt: str,
    user_prompt: str,
    schema: dict[str, Any] | None = None,
    *,
    schema_name: str = "result",
    temperature: float = 0.1,
    max_tokens: int = 1024,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    validator: Callable[[dict], None] | None = None,
) -> dict[str, Any]:
    """调用 DeepSeek 并返回解析后的 dict。

    Args:
        system_prompt: 系统提示词（须包含“JSON”字样，JSON 模式要求）。
        user_prompt: 业务输入。
        schema: 期望输出的 JSON Schema；传 None 时只做 JSON 解析，
            不做 jsonschema 校验（适合需要模型自由发挥、后续自行归一化的场景）。
        schema_name: Schema 名称，仅用于日志/异常信息。
        validator: 可选业务校验器，抛异常视为本次输出不合格并重试。

    Raises:
        LLMConfigError: Key 未配置或无权限。
        LLMResponseError: 重试耗尽仍失败。
    """
    client = get_client()
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    last_error: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        logger.info("DeepSeek 调用 [%s] 第 %d/%d 次", schema_name, attempt, max_attempts)
        try:
            response = client.chat.completions.create(
                model=settings.DEEPSEEK_MODEL,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
            )
        except (AuthenticationError, PermissionDeniedError) as exc:
            raise LLMConfigError(
                f"DeepSeek 鉴权失败，请检查 DEEPSEEK_API_KEY：{exc}"
            ) from exc
        except APIStatusError as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code == 402:
                raise LLMQuotaError(
                    f"DeepSeek 余额不足（HTTP 402），请充值后重试：{exc}"
                ) from exc
            if status_code in (401, 403):
                raise LLMConfigError(
                    f"DeepSeek 鉴权失败（HTTP {status_code}），请检查 DEEPSEEK_API_KEY：{exc}"
                ) from exc
            # 429 / 5xx 等瞬时/局部失败允许重试，最终失败由业务降级兜底
            last_error = exc
            logger.warning("DeepSeek 请求失败（第 %d 次，HTTP %s）：%s", attempt, status_code, exc)
            if attempt < max_attempts:
                time.sleep(settings.RETRY_BACKOFF_BASE_SECONDS * attempt)
            continue
        except Exception as exc:  # noqa: BLE001 - 超时/网络等瞬时错误允许重试
            last_error = exc
            logger.warning("DeepSeek 请求失败（第 %d 次）：%s", attempt, exc)
            if attempt < max_attempts:
                time.sleep(settings.RETRY_BACKOFF_BASE_SECONDS * attempt)
            continue

        raw = (response.choices[0].message.content or "").strip()
        usage = response.usage
        if usage:
            logger.info(
                "DeepSeek 返回 [%s] tokens: prompt=%s completion=%s",
                schema_name, usage.prompt_tokens, usage.completion_tokens,
            )

        try:
            data = _load_json_object(raw)
            if schema is not None:
                jsonschema.validate(instance=data, schema=schema)
            if validator is not None:
                validator(data)
            return data
        except (ValueError, jsonschema.ValidationError) as exc:
            last_error = exc
            logger.warning("输出不合格（第 %d 次）[%s]：%s", attempt, schema_name, exc)
            if attempt >= max_attempts:
                break

            if schema is not None:
                requirement = (
                    "请重新输出，只输出一个符合下面 JSON Schema 的 JSON 对象。"
                    "不要使用 markdown 代码块，不要输出任何解释文字，"
                    "不要缺少必填字段，也不要添加 Schema 之外的字段。\n"
                    f"JSON Schema：\n{json.dumps(schema, ensure_ascii=False)}"
                )
            else:
                requirement = (
                    "请重新输出一个严格的 JSON 对象，不要使用 markdown 代码块，"
                    "不要输出任何解释文字。"
                )
            messages.append({"role": "assistant", "content": raw})
            messages.append(
                {
                    "role": "user",
                    "content": f"你上一次的输出不合格：{exc}\n{requirement}",
                }
            )
            time.sleep(settings.RETRY_BACKOFF_BASE_SECONDS * attempt)

    raise LLMResponseError(
        f"{schema_name} 重试 {max_attempts} 次后仍失败：{last_error}"
    ) from last_error
