"""OpenRouter API client for making LLM requests."""

import asyncio
import math
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional

import httpx

from . import run_ledger
from .config import (
    OPENROUTER_API_KEY,
    OPENROUTER_API_URL,
    OPENROUTER_MAX_CONTEXT_CALLS,
    OPENROUTER_MAX_CONTINUATIONS,
    OPENROUTER_MAX_RETRIES,
    OPENROUTER_MAX_TOKENS,
    OPENROUTER_RETRY_BASE_SECONDS,
    OPENROUTER_RETRY_JITTER,
    OPENROUTER_RETRY_MAX_SECONDS,
)
from .model_context import fit_messages, model_limits, token_bound
from .trace import TraceCollector


def _is_retryable_status(status_code: Optional[int]) -> bool:
    if status_code is None:
        return False
    if status_code in {408, 425, 429}:
        return True
    return 500 <= status_code <= 599


def _backoff_seconds(retry_index: int) -> float:
    backoff = OPENROUTER_RETRY_BASE_SECONDS * (2**retry_index)
    backoff = min(backoff, OPENROUTER_RETRY_MAX_SECONDS)
    if OPENROUTER_RETRY_JITTER > 0:
        jitter = backoff * OPENROUTER_RETRY_JITTER
        backoff += random.uniform(0, jitter)
    return backoff


def _retry_after_seconds(value: Optional[str]) -> Optional[float]:
    """Read a standard Retry-After delay without accepting invalid numeric values."""
    if not value:
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdigit():
            delay = float(value)
        else:
            retry_at = parsedate_to_datetime(value)
            # Obsolete HTTP asctime dates have no explicit zone but imply GMT.
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            delay = max(0.0, retry_at.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return None
    return delay if math.isfinite(delay) else None


def _content_length(value: Any) -> int:
    """Return a text length estimate without preserving the text itself."""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_content_length(item) for item in value)
    if isinstance(value, dict):
        return sum(_content_length(item) for item in value.values())
    return len(str(value))


def _summarize_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Summarize message payloads without storing prompt contents."""
    summary = []
    for message in messages:
        content = message.get("content")
        summary.append(
            {
                "role": message.get("role"),
                "content_length": _content_length(content),
            }
        )
    return summary


def _sanitize_headers(headers: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Keep only non-sensitive, useful header metadata for traces."""
    if not headers:
        return headers
    allowed = {
        "content-type",
        "x-request-id",
        "x-ratelimit-limit",
        "x-ratelimit-remaining",
        "x-ratelimit-reset",
    }
    sanitized = {}
    for key, value in headers.items():
        key_lower = key.lower()
        if key_lower in allowed:
            sanitized[key] = value
    return sanitized


def _summarize_request_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Summarize outbound provider request metadata without prompt text."""
    return {
        "model": payload.get("model"),
        "max_tokens": payload.get("max_tokens"),
        "reasoning": payload.get("reasoning"),
        "message_count": len(payload.get("messages") or []),
        "messages": _summarize_messages(payload.get("messages") or []),
    }


def _summarize_response_body(
    body: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Summarize provider response metadata without completion text."""
    if body is None:
        return None
    if not isinstance(body, dict):
        return {"type": type(body).__name__}

    summary: Dict[str, Any] = {
        "id": body.get("id"),
        "model": body.get("model"),
        "object": body.get("object"),
        "created": body.get("created"),
        "usage": body.get("usage"),
    }
    if "error" in body and isinstance(body["error"], dict):
        error = body["error"]
        summary["error"] = {
            "code": error.get("code"),
            "type": error.get("type"),
            "message_length": _content_length(error.get("message")),
        }
    if "raw_text" in body:
        summary["raw_text_length"] = _content_length(body.get("raw_text"))

    choices_summary = []
    for choice in body.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message") or {}
        choices_summary.append(
            {
                "index": choice.get("index"),
                "finish_reason": choice.get("finish_reason"),
                "message_role": message.get("role"),
                "content_length": _content_length(message.get("content")),
                "reasoning_details_count": len(message.get("reasoning_details") or []),
            }
        )
    if choices_summary:
        summary["choices"] = choices_summary
    return {key: value for key, value in summary.items() if value is not None}


def _extract_message_content(message: Dict[str, Any]) -> Optional[str]:
    """Normalize provider message payloads to plain text content."""
    content = message.get("content")
    if isinstance(content, str):
        # Empty completions are failures, but retain formatting of usable answers.
        return content if content.strip() else None
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
                continue
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
        normalized = "".join(parts).strip()
        return normalized or None
    return None


async def _query_model_once(
    model: str,
    messages: List[Dict[str, str]],
    timeout: float = 120.0,
    trace: Optional[TraceCollector] = None,
    trace_stage: Optional[str] = None,
    trace_context: Optional[Dict[str, Any]] = None,
    *,
    max_tokens: int = OPENROUTER_MAX_TOKENS,
    reasoning: bool = True,
    effort: str = "high",
) -> Optional[Dict[str, Any]]:
    """
    Query a single model via OpenRouter API.

    Args:
        model: OpenRouter model identifier (e.g., "openai/gpt-4o")
        messages: List of message dicts with 'role' and 'content'
        timeout: Request timeout in seconds
        trace: Optional TraceCollector to record request/response metadata
        trace_stage: Optional stage label for trace grouping
        trace_context: Optional context metadata for trace entries

    Returns:
        Response dict with 'content' and optional 'reasoning_details', or None if failed
    """
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }

    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
    }

    if reasoning:
        payload["reasoning"] = {"effort": effort}

    total_attempts = max(1, OPENROUTER_MAX_RETRIES + 1)
    if run_ledger.active.get() is not None:
        # A CLI run asks its user before repeating a request that may be billed.
        # ponytail: also asks after a plain 429; retry known rejections if that annoys.
        total_attempts = 1

    retry_after = 0.0
    for attempt in range(total_attempts):
        if attempt > 0:
            # A provider cooldown is a minimum, not the exponential backoff cap.
            await asyncio.sleep(max(_backoff_seconds(attempt - 1), retry_after))
        retry_after = 0.0

        started_at = time.perf_counter()
        started_at_iso = None
        response_status = None
        response_headers = None
        response_body: Optional[Dict[str, Any]] = None
        error_message = None

        attempt_context = dict(trace_context or {})
        attempt_context["attempt"] = attempt + 1
        attempt_context["max_attempts"] = total_attempts

        try:
            if trace:
                started_at_iso = datetime.utcnow().isoformat()

            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    OPENROUTER_API_URL, headers=headers, json=payload
                )
                response_status = response.status_code
                response_headers = dict(response.headers)
                try:
                    data = response.json()
                except Exception:
                    data = {"raw_text": response.text}
                response_body = data

                if response_status >= 400:
                    response.raise_for_status()

                # A 200 response can still carry a provider error. Do not use
                # its partial output as evidence or repeat an uncertain request.
                if isinstance(data, dict) and data.get("error") is not None:
                    error_message = (
                        f"Provider reported an unsuccessful outcome for {model}"
                    )
                    print(error_message)
                    return None

                # Validate response structure before accessing nested keys
                choices = data.get("choices") if isinstance(data, dict) else None
                if not isinstance(choices, list) or not choices:
                    error_message = f"Unexpected API response structure from {model}"
                    if attempt + 1 < total_attempts:
                        continue
                    print(error_message)
                    return None

                choice = choices[0]
                if not isinstance(choice, dict):
                    error_message = f"Unexpected choice structure from {model}"
                    if attempt + 1 < total_attempts:
                        continue
                    print(error_message)
                    return None

                # These are terminal outcomes, not token-limit continuations.
                # In particular, never retry filtered output or pretend an
                # unresolved tool call is a finished text-only council answer.
                if choice.get("error") is not None or choice.get("finish_reason") in (
                    "content_filter",
                    "error",
                    "tool_calls",
                ):
                    error_message = (
                        f"Provider reported an unsuccessful outcome for {model}"
                    )
                    print(error_message)
                    return None

                message = choice.get("message") or {}
                if not isinstance(message, dict) or not message:
                    error_message = f"No message in API response from {model}"
                    if attempt + 1 < total_attempts:
                        continue
                    print(error_message)
                    return None

                if message.get("tool_calls"):
                    error_message = (
                        f"Provider returned unresolved tool calls for {model}"
                    )
                    print(error_message)
                    return None

                content = _extract_message_content(message)
                if content is None:
                    error_message = f"No text content in API response from {model}"
                    if attempt + 1 < total_attempts:
                        continue
                    print(error_message)
                    return None

                return {
                    "content": content,
                    "reasoning_details": message.get("reasoning_details"),
                    "finish_reason": choice.get("finish_reason"),
                    "usage": data.get("usage"),
                }

        except httpx.HTTPStatusError as e:
            error_message = str(e)
            response = e.response
            response_status = response.status_code if response else None
            response_headers = dict(response.headers) if response else None
            try:
                response_body = response.json() if response else None
            except Exception:
                response_body = {"raw_text": response.text} if response else None
            if _is_retryable_status(response_status) and attempt + 1 < total_attempts:
                retry_after = (
                    _retry_after_seconds(response.headers.get("Retry-After")) or 0.0
                )
                continue
            print(f"Error querying model {model}: {e}")
            return None
        except httpx.RequestError as e:
            error_message = str(e)
            if attempt + 1 < total_attempts:
                continue
            print(f"Error querying model {model}: {e}")
            return None
        except Exception as e:
            error_message = str(e)
            print(f"Error querying model {model}: {e}")
            return None
        finally:
            if trace:
                ended_at_iso = datetime.utcnow().isoformat()
                duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
                trace_headers = dict(headers)
                if "Authorization" in trace_headers:
                    trace_headers["Authorization"] = "Bearer ***redacted***"

                trace.add_event(
                    "llm_call",
                    stage=trace_stage,
                    model=model,
                    context=attempt_context,
                    request={
                        "url": OPENROUTER_API_URL,
                        "headers": _sanitize_headers(trace_headers),
                        "payload": _summarize_request_payload(payload),
                        "timeout": timeout,
                    },
                    response={
                        "status_code": response_status,
                        "headers": _sanitize_headers(response_headers),
                        "body": _summarize_response_body(response_body),
                    },
                    timing={
                        "started_at": started_at_iso or ended_at_iso,
                        "ended_at": ended_at_iso,
                        "duration_ms": duration_ms,
                    },
                    error=error_message,
                )

    return None


async def query_model(
    model: str,
    messages: List[Dict[str, str]],
    timeout: float = 120.0,
    trace: Optional[TraceCollector] = None,
    trace_stage: Optional[str] = None,
    trace_context: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Budget every request for its model; condense long inputs and finish prose."""
    # Saved with the run: other limits after a restart would change its requests.
    limits = await run_ledger.call(
        "limits", model, None, lambda: model_limits(model), billed=False
    )
    context_window = limits["context_length"]
    output_budget = min(
        OPENROUTER_MAX_TOKENS, limits["max_completion_tokens"], context_window // 4
    )
    input_budget = context_window - output_budget - max(256, context_window // 20)
    reasoning = "reasoning" in limits.get("supported_parameters", [])
    usage: Dict[str, Any] = {}
    context_calls = 0

    def add_usage(response: Dict[str, Any]) -> None:
        for key, value in (response.get("usage") or {}).items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                usage[key] = usage.get(key, 0) + value

    async def summarize(parts: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        nonlocal context_calls
        if context_calls >= OPENROUTER_MAX_CONTEXT_CALLS:
            raise ValueError("Context reduction call limit reached.")
        context_calls += 1
        response = await run_ledger.call(
            trace_stage,
            model,
            parts,
            lambda: _query_model_once(
                model,
                parts,
                timeout,
                trace,
                trace_stage,
                {**(trace_context or {}), "kind": "context_reduction"},
                max_tokens=min(output_budget, 2048),
                reasoning=reasoning,
                effort="low",
            ),
        )
        if response:
            add_usage(response)
        return response

    prose_stages = {
        "stage1",
        "stage3",
        "deliberation",
        "side_chat",
        "directions",
        "brainstorm",
        "grooming",
        "shortlist",
    }
    current = [dict(message) for message in messages]
    content_parts: List[str] = []
    try:
        for turn in range(OPENROUTER_MAX_CONTINUATIONS + 1):
            current, calls = await fit_messages(current, input_budget, summarize)
            if trace:
                trace.add_event(
                    "context_budget",
                    stage=trace_stage,
                    model=model,
                    context_window=context_window,
                    input_budget=input_budget,
                    input_token_bound=token_bound(current),
                    output_budget=output_budget,
                    reduction_calls=calls,
                    continuation=turn,
                )
            response = await run_ledger.call(
                trace_stage,
                model,
                current,
                lambda: _query_model_once(
                    model,
                    current,
                    timeout,
                    trace,
                    trace_stage,
                    {**(trace_context or {}), "continuation": turn},
                    max_tokens=output_budget,
                    reasoning=reasoning,
                ),
            )
            if response is None:
                return None
            add_usage(response)
            content_parts.append(response["content"])
            if response.get("finish_reason") not in {
                "length",
                "max_tokens",
                "token_limit",
            }:
                return {
                    **response,
                    "content": "".join(content_parts),
                    "usage": usage,
                    "context_calls": context_calls,
                    "continuations": turn,
                }
            if trace_stage not in prose_stages or turn >= OPENROUTER_MAX_CONTINUATIONS:
                raise ValueError(
                    "Model output remained incomplete at the continuation limit."
                )
            assistant = {"role": "assistant", "content": response["content"]}
            if response.get("reasoning_details"):
                assistant["reasoning_details"] = response["reasoning_details"]
            current.extend(
                [
                    assistant,
                    {
                        "role": "user",
                        "content": "Continue exactly where the previous answer stopped. Do not repeat earlier text or add a new introduction. Complete the requested answer.",
                    },
                ]
            )
    except ValueError as error:
        if trace:
            trace.add_event(
                "context_error", stage=trace_stage, model=model, error=str(error)
            )
        return None
    return None


async def query_models_parallel(
    models: List[str],
    messages: List[Dict[str, str]],
    trace: Optional[TraceCollector] = None,
    trace_stage: Optional[str] = None,
    trace_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Optional[Dict[str, Any]]]:
    """
    Query multiple models in parallel.

    Args:
        models: List of OpenRouter model identifiers
        messages: List of message dicts to send to each model
        trace: Optional TraceCollector to record request/response metadata
        trace_stage: Optional stage label for trace grouping
        trace_context: Optional context metadata for trace entries

    Returns:
        Dict mapping model identifier to response dict (or None if failed)
    """
    import asyncio

    # Create tasks for all models
    tasks = [
        query_model(
            model,
            messages,
            trace=trace,
            trace_stage=trace_stage,
            trace_context=trace_context,
        )
        for model in models
    ]

    # Wait for all to complete
    responses = await asyncio.gather(*tasks)

    # Map models to their responses
    return {model: response for model, response in zip(models, responses)}
