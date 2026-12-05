"""Decode bounded server-sent events into complete vendor responses."""

import json
import re
import time

import httpx

from .base import ProviderFailure, _receipt_identifier


MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_LINE_END = re.compile(rb"[\r\n]")
_ANTHROPIC_BILLING_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_GOOGLE_TOKEN_FIELDS = (
    "promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount", "toolUsePromptTokenCount", "totalTokenCount",
)


def valid_token_count(value: object) -> bool:
    return type(value) is int and 0 <= value <= 2 ** 63 - 1


def anthropic_usage_allows_standard_rates(usage: dict) -> bool:
    created = usage.get("cache_creation_input_tokens", 0)
    read = usage.get("cache_read_input_tokens", 0)
    if not valid_token_count(created) or created != 0 or not valid_token_count(read):
        return False
    breakdown = usage.get("cache_creation")
    # The flat cache-write count represents the sum of the two TTL counts.
    # Reads can use the input upper bound; every unpriced write must be zero.
    return breakdown is None or (isinstance(breakdown, dict)
                                 and set(breakdown) <= {"ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"}
                                 and all(valid_token_count(count) and count == 0 for count in breakdown.values()))


def google_usage_output_tokens(usage) -> int | None:
    """Price the visible and thinking counts of a consistent text-only receipt."""
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("promptTokenCount")
    candidates = usage.get("candidatesTokenCount", 0)
    thoughts = usage.get("thoughtsTokenCount", 0)
    tools = usage.get("toolUsePromptTokenCount", 0)
    total = usage.get("totalTokenCount")
    if not all(valid_token_count(value) for value in (prompt, candidates, thoughts, tools, total)):
        return None
    if tools or total != prompt + candidates + thoughts:
        return None
    return candidates + thoughts


def bounded_response_chunks(response, deadline):
    size = 0
    for chunk in response.iter_bytes():
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES or time.monotonic() > deadline:
            raise ProviderFailure("response_limit", retryable=True)
        yield chunk


def _events(chunks):
    pending = bytearray()
    data = []
    scanned = 0
    first_line = True
    skip_line_feed = False
    for chunk in chunks:
        pending.extend(chunk)
        start = 0
        while match := _LINE_END.search(pending, scanned):
            line = pending[start:match.start()]
            start = scanned = match.end()
            delimiter = match.group()
            if skip_line_feed and not line and delimiter == b"\n":
                skip_line_feed = False
                continue
            skip_line_feed = delimiter == b"\r"
            if first_line:
                line = line.removeprefix(b"\xef\xbb\xbf")
                first_line = False
            if line == b"data":
                data.append(b"")
            elif line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
            elif not line and data:
                payload = b"\n".join(data)
                data.clear()
                if payload == b"[DONE]":
                    return
                event = json.loads(payload.decode("utf-8"))
                if not isinstance(event, dict):
                    raise ValueError("Invalid provider stream event")
                yield event
        scanned = len(pending) - start
        del pending[:start]
    if data or pending:
        raise ValueError("Incomplete provider stream event")


def _observe_model(snapshot, field, observed, invalid):
    if field not in snapshot:
        return observed, invalid
    candidate = _receipt_identifier(snapshot[field])
    conflict = candidate is None or observed not in (None, candidate)
    return observed or candidate, invalid or conflict


def _observe_bound_model(snapshot, field, response_id, models):
    if response_id is not None:
        models[response_id] = _observe_model(snapshot, field, *models.get(response_id, (None, False)))


def _bound_model(models, response_id, local, field):
    model, invalid = (models.get(response_id, (None, False)) if response_id is not None
                      else _observe_model(local, field, None, False))
    return None if invalid else model


def _openai_response(events):
    terminals = {"response.completed": "completed", "response.incomplete": "incomplete", "response.failed": "failed"}
    models = {}
    for event in events:
        kind = event.get("type")
        if kind == "error":
            raise ValueError("Provider stream error")
        response = event.get("response")
        if isinstance(response, dict):
            response_id = _receipt_identifier(response.get("id"))
            _observe_bound_model(response, "model", response_id, models)
        if kind in terminals:
            if not isinstance(response, dict) or response.get("status") != terminals[kind]:
                raise ValueError("Invalid provider terminal event")
            return {**response, "model": _bound_model(models, response_id, response, "model")}
    raise ValueError("Incomplete provider stream")


def _record_cumulative_counts(snapshot, observed, fields):
    if not isinstance(snapshot, dict):
        return False
    for field in fields:
        if field in snapshot:
            count = snapshot[field]
            if not valid_token_count(count) or count < observed.get(field, 0):
                return False
            observed[field] = count
    return True


def _reasoning_count(snapshot, field):
    count = snapshot.get(field) if isinstance(snapshot, dict) else None
    return count if valid_token_count(count) else None


def _anthropic_response(events):
    message = None
    text_blocks = {}
    seen_blocks = set()
    open_blocks = set()
    stop_reason = None
    usage = {}
    observed_counts = {}
    trusted_usage = True
    reasoning_tokens = None
    for event in events:
        kind = event.get("type")
        if kind == "error":
            raise ValueError("Provider stream error")
        if kind == "message_start":
            if message is not None or not isinstance(event.get("message"), dict):
                raise ValueError("Invalid provider stream start")
            message = event["message"]
            initial_usage = message.get("usage")
            if isinstance(initial_usage, dict):
                # Output counts at message_start are provisional.
                usage = {key: value for key, value in initial_usage.items() if not key.startswith("output_tokens")}
                trusted_usage = (_record_cumulative_counts(usage, observed_counts, _ANTHROPIC_BILLING_FIELDS)
                                 and anthropic_usage_allows_standard_rates(usage))
        elif kind in {"content_block_start", "content_block_delta", "content_block_stop"}:
            index = event["index"]
            if message is None or stop_reason is not None or type(index) is not int or index < 0:
                raise ValueError("Invalid provider content block")
            if kind == "content_block_start":
                if index in seen_blocks:
                    raise ValueError("Duplicate provider content block")
                seen_blocks.add(index)
                open_blocks.add(index)
                block = event["content_block"]
                if block["type"] == "text":
                    text_blocks[index] = [block.get("text", "")]
            elif index not in open_blocks:
                raise ValueError("Unexpected provider content delta")
            elif kind == "content_block_stop":
                open_blocks.remove(index)
            elif index in text_blocks and event["delta"]["type"] == "text_delta":
                text_blocks[index].append(event["delta"]["text"])
        elif kind == "message_delta":
            if message is None or open_blocks:
                raise ValueError("Invalid provider message delta")
            supplied_stop = event["delta"].get("stop_reason")
            if supplied_stop is not None:
                if stop_reason is not None or not isinstance(supplied_stop, str) or not supplied_stop:
                    raise ValueError("Invalid provider stop reason")
                stop_reason = supplied_stop
            if "usage" in event:
                snapshot = event["usage"]
                trusted_usage = (trusted_usage
                                 and _record_cumulative_counts(snapshot, observed_counts, _ANTHROPIC_BILLING_FIELDS)
                                 and anthropic_usage_allows_standard_rates(snapshot))
                if stop_reason is not None and isinstance(snapshot, dict):
                    usage.update(snapshot)
                    reasoning_tokens = _reasoning_count(snapshot.get("output_tokens_details"), "thinking_tokens")
        elif kind == "message_stop":
            if message is None or open_blocks or stop_reason is None:
                raise ValueError("Invalid provider terminal event")
            content = [{"type": "text", "text": "".join(text_blocks[index])} for index in sorted(text_blocks)]
            if not trusted_usage or any(usage.get(field, 0) < count for field, count in observed_counts.items()):
                usage = {}
            return {"id": message.get("id"), "model": message.get("model"),
                    "stop_reason": stop_reason, "content": content, "usage": usage,
                    "_round_robin_reasoning_tokens": reasoning_tokens}
    raise ValueError("Incomplete provider stream")


def _google_response(events):
    parts = []
    terminal = None
    terminal_usage = None
    observed_counts = {}
    trusted_usage = True
    response_id = None
    usage_response_id = None
    content_identity = None
    models = {}
    reasoning = {}
    terminal_id = None

    def observe_reasoning(snapshot, identity, present):
        if identity is not None and present:
            state = reasoning.setdefault(identity, {"counts": {}, "trusted": True, "current": None})
            state["trusted"] = state["trusted"] and _record_cumulative_counts(snapshot, state["counts"], ("thoughtsTokenCount",))
            state["current"] = _reasoning_count(snapshot, "thoughtsTokenCount") if state["trusted"] else None

    def bound_reasoning(snapshot, identity):
        if identity is None:
            return _reasoning_count(snapshot, "thoughtsTokenCount")
        state = reasoning.get(identity)
        return state["current"] if state is not None and state["trusted"] else None

    def content_metadata(event, usage):
        identity = content_identity
        # Metadata on accepted terminal content is local to that response,
        # including when its ID appeared on an earlier content chunk.
        _observe_bound_model(event, "modelVersion", identity, models)
        observe_reasoning(usage, identity, "usageMetadata" in event)
        return {"modelVersion": _bound_model(models, identity, event, "modelVersion"),
                "_round_robin_reasoning_tokens": bound_reasoning(usage, identity)}

    events = iter(events)
    while True:
        try:
            event = next(events)
        except StopIteration:
            break
        except (httpx.HTTPError, ProviderFailure, ValueError, RecursionError):
            if terminal is None:
                raise
            # A framing or transport failure can lose usage after content has
            # completed. Parsed events still have to agree with that terminal.
            return terminal
        if "error" in event:
            raise ValueError("Provider stream error")
        usage = event.get("usageMetadata")
        event_id = event.get("responseId")
        metadata_id = _receipt_identifier(event_id)
        _observe_bound_model(event, "modelVersion", metadata_id, models)
        observe_reasoning(usage, metadata_id, "usageMetadata" in event)
        has_content = bool(event.get("candidates") or event.get("promptFeedback"))
        if terminal is None and has_content and metadata_id is not None:
            content_identity = metadata_id
        if usage is not None:
            trusted_usage = trusted_usage and _record_cumulative_counts(usage, observed_counts, _GOOGLE_TOKEN_FIELDS)
            if event_id is not None:
                if not isinstance(event_id, str) or not event_id or usage_response_id not in (None, event_id):
                    trusted_usage = False
                elif usage_response_id is None:
                    usage_response_id = event_id
        if terminal is not None:
            if has_content:
                raise ValueError("Provider sent content after final candidate")
            if "usageMetadata" in event:
                terminal_usage = usage
            if terminal_id is not None and metadata_id == terminal_id:
                terminal["modelVersion"] = _bound_model(models, terminal_id, {}, "modelVersion")
                if "usageMetadata" in event:
                    terminal["_round_robin_reasoning_tokens"] = bound_reasoning(usage, terminal_id)
            continue
        if (has_content or usage is None) and isinstance(event_id, str) and event_id:
            if response_id not in (None, event_id):
                raise ValueError("Provider sent conflicting response content")
            response_id = event_id
        if (event.get("promptFeedback") or {}).get("blockReason"):
            terminal = {"promptFeedback": event["promptFeedback"], "responseId": response_id,
                        **content_metadata(event, usage)}
            terminal_id = content_identity
            terminal_usage = usage
            continue
        candidates = event.get("candidates") or []
        if not candidates:
            continue
        if len(candidates) != 1 or candidates[0].get("index", 0) != 0:
            raise ValueError("Unexpected provider candidate")
        candidate = candidates[0]
        parts.extend(
            {"text": part["text"]}
            for part in (candidate.get("content") or {}).get("parts", [])
            if "text" in part and not part.get("thought")
        )
        reason = candidate.get("finishReason")
        if isinstance(reason, str) and reason not in {"", "FINISH_REASON_UNSPECIFIED"}:
            terminal = {
                "responseId": response_id,
                **content_metadata(event, usage),
                "candidates": [{"finishReason": reason, "content": {"parts": parts}}],
            }
            terminal_id = content_identity
            terminal_usage = usage
    if terminal is None:
        raise ValueError("Incomplete provider stream")
    matching_identity = response_id is None or usage_response_id in (None, response_id)
    if (trusted_usage and matching_identity and google_usage_output_tokens(terminal_usage) is not None
            and all(terminal_usage.get(field, 0) >= count for field, count in observed_counts.items())):
        terminal["usageMetadata"] = terminal_usage
    return terminal


def read_stream_response(provider, chunks):
    readers = {"openai": _openai_response, "anthropic": _anthropic_response, "google": _google_response}
    return readers[provider](_events(chunks))
