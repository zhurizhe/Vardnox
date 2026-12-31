"""Controlled model transport with strict protocol completeness checks.

Only Responses and Chat Completions text calls are supported. A request is
successful only when the provider response is structurally complete; partial
streams, empty answers, refusals, dangling tool calls and protocol errors are
never treated as answers and never enter conversation history.
"""

from email.utils import parsedate_to_datetime
import hashlib
import http.client
import ipaddress
import math
import json
import os
import time
from urllib.parse import urlsplit

from . import quota

MAX_RESPONSE_BYTES = 1_000_000


class TransportError(RuntimeError):
    def __init__(self, code: str, message: str, *, retry_after: int | None = None,
                 billed_unknown: bool = False, trusted_switch: bool = False,
                 http_status: int | None = None, request_id: str | None = None):
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.billed_unknown = billed_unknown
        self.trusted_switch = trusted_switch
        self.http_status = http_status
        self.request_id = request_id
        super().__init__(f"[{code}] {message}")


def _retry_after_seconds(headers, now: float) -> int:
    value = headers.get("retry-after") if headers else None
    if isinstance(value, str):
        value = value.strip()
        if value.isdigit() and 1 <= int(value) <= 1_000_000:
            return int(value)
        try:
            parsed = parsedate_to_datetime(value)
            if parsed is not None:
                delta = int(parsed.timestamp() - now + 0.999)
                if 1 <= delta <= 1_000_000:
                    return delta
        except (TypeError, ValueError, OverflowError):
            pass
    return 60


def _headers_dict(message) -> dict:
    return {k.lower(): v for k, v in message.items()}


def _send_request(candidate, prompt: str, *, stream: bool, timeout: float,
                  max_bytes: int, now: float):
    provider = candidate.provider_config
    base = provider.base_url.rstrip("/")
    parsed = urlsplit(base)
    path = (parsed.path.rstrip("/") or "") + (
        "/responses" if provider.wire_api == "responses" else "/chat/completions")
    if parsed.query:
        path += "?" + parsed.query
    if provider.wire_api == "responses":
        body = {"model": candidate.model, "input": prompt, "stream": bool(stream)}
    else:
        body = {"model": candidate.model,
                "messages": [{"role": "user", "content": prompt}], "stream": bool(stream)}
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    credential = os.environ.get(candidate.credential, "")
    if not credential:
        raise TransportError("missing_credential", "Credential environment variable is empty")
    headers = {
        "Authorization": "Bearer " + credential,
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "Connection": "close",
    }
    connection_cls = (http.client.HTTPSConnection if parsed.scheme == "https"
                      else http.client.HTTPConnection)
    conn = connection_cls(parsed.hostname, parsed.port, timeout=timeout)
    deadline = time.monotonic() + timeout
    try:
        conn.request("POST", path, body=data, headers=headers)
        response = conn.getresponse()
        status = response.status
        response_headers = _headers_dict(response.headers)
        if stream and status == 200:
            chunks = []
            total = 0
            while True:
                if time.monotonic() > deadline:
                    raise TransportError("timeout", "Response stream timed out",
                                         billed_unknown=True)
                line = response.readline(65536)
                if not line:
                    break
                total += len(line)
                if total > max_bytes:
                    raise TransportError("response_too_large", "Response exceeded size limit",
                                         billed_unknown=True)
                chunks.append(line)
            return status, response_headers, b"".join(chunks)
        raw = response.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise TransportError("response_too_large", "Response exceeded size limit",
                                 billed_unknown=True)
        return status, response_headers, raw
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _decode(raw: bytes, headers: dict) -> str:
    content_type = headers.get("content-type", "")
    charset = "utf-8"
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value:
            charset = value.strip().strip('"').lower()
    if charset not in ("utf-8", "utf8", "us-ascii", "ascii"):
        raise TransportError("unsupported_encoding", "Unsupported response encoding",
                             billed_unknown=True)
    try:
        return raw.decode(charset)
    except UnicodeDecodeError:
        raise TransportError("invalid_utf8", "Response is not valid text",
                             billed_unknown=True) from None


def _extract_responses_payload(payload) -> dict:
    if not isinstance(payload, dict):
        raise TransportError("invalid_json", "Response body must be an object", billed_unknown=True)
    if payload.get("error"):
        raise TransportError("provider_error", "Provider reported an error", billed_unknown=True)
    if payload.get("status") != "completed":
        raise TransportError("incomplete", "Response status is not completed", billed_unknown=True)
    if payload.get("incomplete_details"):
        raise TransportError("incomplete", "Response has incomplete details", billed_unknown=True)
    response_id = payload.get("id")
    if not isinstance(response_id, str) or not response_id:
        raise TransportError("invalid_response", "Response id is missing", billed_unknown=True)
    output = payload.get("output")
    if not isinstance(output, list):
        raise TransportError("invalid_response", "Response output is missing", billed_unknown=True)
    texts = []
    assistant_seen = False
    for item in output:
        if not isinstance(item, dict):
            raise TransportError("invalid_response", "Invalid output item", billed_unknown=True)
        if item.get("type") == "message" and item.get("role") == "assistant":
            assistant_seen = True
            if item.get("status") not in (None, "completed"):
                raise TransportError("incomplete", "Assistant message is not complete",
                                     billed_unknown=True)
            content = item.get("content")
            if not isinstance(content, list):
                raise TransportError("invalid_response", "Message content is missing",
                                     billed_unknown=True)
            for part in content:
                if not isinstance(part, dict):
                    raise TransportError("invalid_response", "Invalid content part",
                                         billed_unknown=True)
                kind = part.get("type")
                if kind in ("output_text", "text"):
                    text = part.get("text")
                    if not isinstance(text, str):
                        raise TransportError("invalid_response", "Text part is invalid",
                                             billed_unknown=True)
                    texts.append(text)
                elif kind in ("refusal", "tool_call"):
                    raise TransportError("refusal", "Response contains refusal or tool call",
                                         billed_unknown=True)
    if not assistant_seen:
        raise TransportError("invalid_response", "No final assistant message", billed_unknown=True)
    text = "".join(texts)
    if not text.strip():
        raise TransportError("empty", "Response text is empty", billed_unknown=True)
    return {"text": text, "response_id": response_id, "usage": payload.get("usage")}


def _parse_sse(raw: str) -> list[dict]:
    events = []
    data_lines = []
    event_name = None

    def flush():
        nonlocal data_lines, event_name
        if not data_lines:
            event_name = None
            return
        data = "\n".join(data_lines)
        events.append({"event": event_name, "data": data})
        data_lines = []
        event_name = None

    for line in raw.splitlines():
        if line == "":
            flush()
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            data_lines.append(value)
        elif field == "event":
            event_name = value
        # id/retry fields are ignored for protocol validation.
    flush()
    return events


def _extract_responses_stream(raw: str, headers: dict) -> dict:
    content_type = headers.get("content-type", "")
    if "text/event-stream" not in content_type:
        raise TransportError("invalid_content_type", "Stream response must be text/event-stream",
                             billed_unknown=True)
    events = _parse_sse(raw)
    if not events:
        raise TransportError("incomplete", "Stream contained no events", billed_unknown=True)
    expected_seq = None
    response_id = None
    delta_parts = []
    done_text = None
    completed = None
    completed_seen = False
    for entry in events:
        data_text = entry["data"].strip()
        if not data_text:
            continue
        if data_text == "[DONE]":
            continue
        try:
            data = json.loads(data_text)
        except ValueError:
            raise TransportError("invalid_json", "Stream event is not valid JSON",
                                 billed_unknown=True) from None
        if not isinstance(data, dict):
            raise TransportError("invalid_json", "Stream event must be an object",
                                 billed_unknown=True)
        event_type = data.get("type") or entry["event"]
        if "sequence_number" in data:
            seq = data["sequence_number"]
            if type(seq) is not int:
                raise TransportError("invalid_sequence", "Sequence number must be an integer",
                                     billed_unknown=True)
            if expected_seq is None:
                expected_seq = seq
            elif seq != expected_seq:
                raise TransportError("invalid_sequence", "Stream sequence is broken",
                                     billed_unknown=True)
            expected_seq += 1
        if completed_seen:
            # Only usage or metadata events may follow a completed response.
            if event_type in ("response.output_text.delta", "response.output_text.done",
                              "response.output_item.done", "response.content_part.done"):
                raise TransportError("contradictory_terminal", "Content after completion",
                                     billed_unknown=True)
            continue
        if event_type in ("response.created", "response.in_progress"):
            response = data.get("response")
            if isinstance(response, dict) and isinstance(response.get("id"), str):
                if response_id is None:
                    response_id = response["id"]
                elif response_id != response["id"]:
                    raise TransportError("mismatched_response_id", "Response id changed",
                                         billed_unknown=True)
        elif event_type == "response.output_text.delta":
            delta = data.get("delta")
            if not isinstance(delta, str):
                raise TransportError("invalid_response", "Delta must be text", billed_unknown=True)
            delta_parts.append(delta)
        elif event_type == "response.output_text.done":
            text = data.get("text")
            if not isinstance(text, str):
                raise TransportError("invalid_response", "Done event text is invalid",
                                     billed_unknown=True)
            if done_text is not None and done_text != text:
                raise TransportError("contradictory_text", "Conflicting done text",
                                     billed_unknown=True)
            done_text = text
        elif event_type == "response.completed":
            response = data.get("response")
            if not isinstance(response, dict):
                raise TransportError("invalid_response", "Completed event has no response",
                                     billed_unknown=True)
            if response_id is not None and response.get("id") != response_id:
                raise TransportError("mismatched_response_id", "Completed response id differs",
                                     billed_unknown=True)
            completed = _extract_responses_payload(response)
            completed_seen = True
        elif event_type in ("response.failed", "response.incomplete", "error"):
            raise TransportError("incomplete", "Stream reported failure or incomplete response",
                                 billed_unknown=True)
    if not completed_seen or completed is None:
        raise TransportError("incomplete", "Missing response.completed event", billed_unknown=True)
    delta_text = "".join(delta_parts)
    if not delta_parts:
        raise TransportError("incomplete", "Stream had no text deltas", billed_unknown=True)
    if done_text is not None and done_text != delta_text:
        raise TransportError("contradictory_text", "Done text differs from deltas",
                             billed_unknown=True)
    if completed["text"] != delta_text:
        raise TransportError("contradictory_text", "Completed text differs from deltas",
                             billed_unknown=True)
    return completed


def _extract_chat_payload(payload) -> dict:
    if not isinstance(payload, dict):
        raise TransportError("invalid_json", "Response body must be an object", billed_unknown=True)
    if payload.get("error"):
        raise TransportError("provider_error", "Provider reported an error", billed_unknown=True)
    response_id = payload.get("id")
    if not isinstance(response_id, str) or not response_id:
        raise TransportError("invalid_response", "Response id is missing", billed_unknown=True)
    choices = payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise TransportError("invalid_response", "Chat response must have one choice",
                             billed_unknown=True)
    choice = choices[0]
    if not isinstance(choice, dict) or choice.get("index") not in (0, None):
        raise TransportError("invalid_response", "Invalid choice", billed_unknown=True)
    if choice.get("finish_reason") != "stop":
        raise TransportError("incomplete", "Chat finish_reason is not stop", billed_unknown=True)
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise TransportError("invalid_response", "Missing assistant message", billed_unknown=True)
    if message.get("refusal"):
        raise TransportError("refusal", "Chat response is a refusal", billed_unknown=True)
    if message.get("tool_calls"):
        raise TransportError("dangling_tool_call", "Chat response has tool calls",
                             billed_unknown=True)
    text = message.get("content")
    if not isinstance(text, str) or not text.strip():
        raise TransportError("empty", "Chat response text is empty", billed_unknown=True)
    return {"text": text, "response_id": response_id, "usage": payload.get("usage")}


def _extract_chat_stream(raw: str, headers: dict) -> dict:
    content_type = headers.get("content-type", "")
    if "text/event-stream" not in content_type:
        raise TransportError("invalid_content_type", "Stream response must be text/event-stream",
                             billed_unknown=True)
    events = _parse_sse(raw)
    if not events:
        raise TransportError("incomplete", "Stream contained no events", billed_unknown=True)
    response_id = None
    parts = []
    stop_seen = False
    done_seen = False
    usage = None
    for entry in events:
        data_text = entry["data"].strip()
        if not data_text:
            continue
        if data_text == "[DONE]":
            done_seen = True
            continue
        if done_seen:
            raise TransportError("trailing_data", "Data after [DONE]", billed_unknown=True)
        try:
            data = json.loads(data_text)
        except ValueError:
            raise TransportError("invalid_json", "Stream chunk is not valid JSON",
                                 billed_unknown=True) from None
        if not isinstance(data, dict):
            raise TransportError("invalid_json", "Stream chunk must be an object",
                                 billed_unknown=True)
        if data.get("error"):
            raise TransportError("provider_error", "Provider reported an error",
                                 billed_unknown=True)
        chunk_id = data.get("id")
        if not isinstance(chunk_id, str) or not chunk_id:
            raise TransportError("invalid_response", "Chunk id is missing", billed_unknown=True)
        if response_id is None:
            response_id = chunk_id
        elif response_id != chunk_id:
            raise TransportError("mismatched_response_id", "Chunk id changed",
                                 billed_unknown=True)
        if data.get("usage") is not None:
            usage = data.get("usage")
        choices = data.get("choices")
        if choices is None:
            choices = []
        if not isinstance(choices, list):
            raise TransportError("invalid_response", "Choices must be a list", billed_unknown=True)
        if not choices:
            if usage is None and not stop_seen:
                raise TransportError("invalid_response", "Chunk has no choices",
                                     billed_unknown=True)
            continue
        if len(choices) != 1:
            raise TransportError("invalid_response", "Multiple choices are not supported",
                                 billed_unknown=True)
        choice = choices[0]
        if not isinstance(choice, dict) or choice.get("index") not in (0, None):
            raise TransportError("invalid_response", "Invalid choice index", billed_unknown=True)
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict):
            raise TransportError("invalid_response", "Invalid delta", billed_unknown=True)
        if delta.get("role") not in (None, "assistant"):
            raise TransportError("invalid_response", "Unexpected role", billed_unknown=True)
        if delta.get("refusal"):
            raise TransportError("refusal", "Chat stream is a refusal", billed_unknown=True)
        if delta.get("tool_calls"):
            raise TransportError("dangling_tool_call", "Chat stream has tool calls",
                                 billed_unknown=True)
        content = delta.get("content")
        if content is not None:
            if not isinstance(content, str):
                raise TransportError("invalid_response", "Delta content must be text",
                                     billed_unknown=True)
            if stop_seen:
                raise TransportError("contradictory_terminal", "Content after stop",
                                     billed_unknown=True)
            parts.append(content)
        finish = choice.get("finish_reason")
        if finish is not None:
            if finish != "stop":
                raise TransportError("incomplete", "Chat stream finish_reason is not stop",
                                     billed_unknown=True)
            stop_seen = True
    if not done_seen:
        raise TransportError("incomplete", "Stream ended without [DONE]", billed_unknown=True)
    if not stop_seen:
        raise TransportError("incomplete", "Stream ended without finish_reason stop",
                             billed_unknown=True)
    text = "".join(parts)
    if not text.strip():
        raise TransportError("empty", "Chat stream text is empty", billed_unknown=True)
    return {"text": text, "response_id": response_id, "usage": usage}


def _usage_amount(usage) -> int | None:
    if isinstance(usage, dict):
        for key in ("cost", "total_cost", "amount"):
            value = usage.get(key)
            if type(value) is int and value >= 0:
                return value
    return None


def _receipt(provider, status, headers, *, usage=None):
    """Persist only bounded transport observations, never a billing assertion."""
    host = urlsplit(provider.base_url).hostname or ""
    try:
        local = not ipaddress.ip_address(host).is_global
    except ValueError:
        local = host.lower() == "localhost" or host.lower().endswith(".localhost")
    receipt = {"schema":1, "http_status":status,
               "origin":"gateway_or_loopback" if local else "configured_endpoint",
               "billing_evidence":"unverified"}
    # Untrusted headers may contain secrets; preserve only a digest for correlation.
    for key in ("x-request-id", "request-id"):
        value = headers.get(key)
        if isinstance(value, str) and 0 < len(value) <= 512:
            receipt["request_id_sha256"] = hashlib.sha256(value.encode("utf-8")).hexdigest()
            break
    if isinstance(usage, dict):
        counts = {k:usage[k] for k in ("input_tokens","output_tokens","total_tokens",
                                      "prompt_tokens","completion_tokens")
                  if type(usage.get(k)) is int and 0 <= usage[k] <= 10**12}
        if counts:
            receipt["reported_tokens"] = counts
        cost = usage.get("cost")
        if type(cost) in (int, float) and 0 <= cost <= 10**12 and math.isfinite(cost):
            receipt["reported_cost_unverified_units"] = cost
    return json.dumps(receipt, sort_keys=True, separators=(",",":"))


def call_model(state, config: dict, candidate, prompt: str, *, timeout: float = 60,
               data_class: str = "personal", stream: bool = False,
               run_id=None, task_id=None, step_id=None, plan_revision=None,
               input_digest=None, approval_id=None, amount: int | None = None,
               tools=None, max_bytes: int = MAX_RESPONSE_BYTES,
               idempotency_key: str | None = None, now: float | None = None) -> dict:
    """Send one validated request for a single candidate.

    Raises TransportError with a stable code. Callers decide whether a
    retryable/switchable failure moves to another candidate; this function
    never retries on its own.
    """
    now = time.time() if now is None else now
    if tools:
        raise TransportError("unsupported_tools", "Tool calls are not enabled for this route")
    if not candidate.enabled:
        raise TransportError("candidate_disabled", "Candidate is disabled")
    if not candidate.credential_present:
        raise TransportError("missing_credential", "Candidate credential is missing")
    if not candidate.allows(data_class):
        raise TransportError("data_class_not_allowed", "Candidate does not allow this data class")
    provider = candidate.provider_config
    if provider is None:
        raise TransportError("legacy_not_supported", "Legacy route is not a controlled transport")
    try:
        request_id = quota.reserve(
            state, candidate, config, now=now, run_id=run_id, task_id=task_id,
            step_id=step_id, plan_revision=plan_revision, input_digest=input_digest,
            approval_id=approval_id, amount=amount, wire_api=provider.wire_api,
            stream=stream, idempotency_key=idempotency_key)
    except quota.QuotaError as exc:
        raise TransportError(exc.code, exc.message, retry_after=exc.retry_after,
                             request_id=None) from None
    quota.mark_sending(state, request_id, time.time())
    try:
        status, headers, raw = _send_request(candidate, prompt, stream=stream,
                                             timeout=timeout, max_bytes=max_bytes, now=now)
    except TransportError as exc:
        quota.settle_failure(state, request_id, exc.code, billed_unknown=exc.billed_unknown,
                             retry_after=exc.retry_after, trusted_switch=exc.trusted_switch,
                             now=time.time())
        exc.request_id = request_id
        raise
    except (OSError, TimeoutError, http.client.HTTPException):
        quota.settle_failure(state, request_id, "network", billed_unknown=True,
                             now=time.time())
        raise TransportError("network", "Transport connection failed", billed_unknown=True,
                             request_id=request_id) from None
    content_type = headers.get("content-type", "")
    receipt = _receipt(provider, status, headers)
    if status != 200:
        now2 = time.time()
        error_code = None
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict):
                error_obj = parsed.get("error")
                if isinstance(error_obj, dict):
                    error_code = error_obj.get("code") or error_obj.get("type")
                elif isinstance(error_obj, str):
                    error_code = error_obj
        except Exception:
            parsed = None
        trusted_endpoint = isinstance(parsed, dict)
        retry_after = _retry_after_seconds(headers, now2)
        if status == 429 and trusted_endpoint:
            quota.settle_failure(state, request_id, "rate_limit", trusted_switch=True,
                                 retry_after=retry_after, provider_receipt=receipt, now=now2)
            raise TransportError("rate_limit", "Provider rate limit", retry_after=retry_after,
                                 trusted_switch=True, http_status=status, request_id=request_id)
        if status in (402, 403) and trusted_endpoint and (
                error_code in ("insufficient_quota", "quota_exceeded", "quota")):
            quota.settle_failure(state, request_id, "quota", trusted_switch=True,
                                 retry_after=retry_after if "retry-after" in headers else None,
                                 provider_receipt=receipt, now=now2)
            raise TransportError("quota", "Provider quota exhausted",
                                 retry_after=retry_after if "retry-after" in headers else None,
                                 trusted_switch=True, http_status=status, request_id=request_id)
        code = ("auth" if status == 401 else
                "server_error" if 500 <= status < 600 else "http_error")
        quota.settle_failure(state, request_id, code, billed_unknown=False, provider_receipt=receipt, now=now2)
        raise TransportError(code, "Provider rejected the request", http_status=status,
                             request_id=request_id)
    try:
        if stream:
            if "text/event-stream" not in content_type:
                raise TransportError("invalid_content_type", "Expected event stream",
                                     billed_unknown=True)
            text = _decode(raw, headers)
            parsed = (_extract_responses_stream(text, headers) if provider.wire_api == "responses"
                      else _extract_chat_stream(text, headers))
        else:
            if "json" not in content_type.lower():
                raise TransportError("invalid_content_type", "Expected JSON response",
                                     billed_unknown=True)
            text = _decode(raw, headers)
            try:
                payload = json.loads(text)
            except ValueError:
                raise TransportError("invalid_json", "Response is not valid JSON",
                                     billed_unknown=True) from None
            parsed = (_extract_responses_payload(payload) if provider.wire_api == "responses"
                      else _extract_chat_payload(payload))
    except TransportError as exc:
        quota.settle_failure(state, request_id, exc.code, billed_unknown=exc.billed_unknown,
                             provider_receipt=receipt, now=time.time())
        exc.request_id = request_id
        raise
    usage = parsed.get("usage")
    settled = 0 if getattr(candidate, "pricing", "unknown") == "free" else _usage_amount(usage)
    quota.settle_success(state, request_id, usage_amount=settled,
                         response_id=parsed.get("response_id"), provider_receipt=_receipt(provider,status,headers,usage=usage),
                         now=time.time())
    return {
        "text": parsed["text"], "response_id": parsed.get("response_id"),
        "request_id": request_id, "candidate": candidate.alias, "model": candidate.model,
        "wire_api": provider.wire_api, "usage": usage,
    }
