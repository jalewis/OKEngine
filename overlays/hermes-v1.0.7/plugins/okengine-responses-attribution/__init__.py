"""OKEngine attribution headers on Responses traffic (retires carried patch 21).

Registers one ``llm_request`` middleware. For every main-loop request on the Responses wire
(``api_mode == "codex_responses"``) it adds, without overriding a caller-set header
(case-insensitive):

- ``X-Client-Id: okengine/<OKENGINE_PACK>[/<OKENGINE_LLM_COMPONENT>]`` (``unknown`` when the pack is
  unset or not header-safe);
- ``X-Conversation-Id: <session id>`` or, with no session, ``X-Oneshot: 1``.

Values are bounded to 96 characters and header-safe; an unusual value is replaced by a stable
``sha256:`` digest. The headers ride the request's ``extra_headers``, so the OpenAI SDK repeats
them on its own physical retries.

Accepted limits (attribution, not a safety guard):
- Hermes runs ``llm_request`` middleware fail-open (``agent/turn_api_request.py``): if this callback
  raises, the request is sent without the headers. Malformed caller ``extra_headers`` therefore
  drop attribution instead of failing the request, as patch 21 did.
- Iteration-summary and compaction requests call the transport directly and skip ``llm_request``
  middleware, so they carry no conversation id. The static client id should also be set at the
  client level (``model.default_headers``), which those requests do carry.
- Hermes' safe-worker mode disables all middleware.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from typing import Any

RESPONSES_API_MODE = "codex_responses"
_TOKEN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:/-]*\Z")
LIMIT = 96


def bounded_token(raw: object, *, limit: int = LIMIT) -> str:
    """Header-safe stable identity; hash unusual or long values, never emit controls."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    value = raw.strip()
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    if not _TOKEN.fullmatch(value):
        return "sha256:" + digest[:min(48, limit - 7)]
    if len(value) <= limit:
        return value
    suffix = "-" + digest[:16]
    return value[:limit - len(suffix)] + suffix


def client_id() -> str:
    pack = os.environ.get("OKENGINE_PACK", "").strip()
    component = os.environ.get("OKENGINE_LLM_COMPONENT", "").strip()
    pack = pack if _TOKEN.fullmatch(pack) else "unknown"
    component = component if _TOKEN.fullmatch(component) else ""
    return bounded_token("okengine/" + pack + ("/" + component if component else ""))


def attributed_request(request: dict, session_id: object) -> dict:
    """*request* with OKEngine identities in ``extra_headers``; the input is never mutated."""
    raw_headers = request.get("extra_headers")
    if raw_headers is not None and not isinstance(raw_headers, Mapping):
        raise ValueError("Responses extra_headers must be a mapping")
    headers = dict(raw_headers or {})

    def has(name: str) -> bool:
        return any(isinstance(key, str) and key.casefold() == name.casefold() for key in headers)

    if not has("X-Client-Id"):
        headers["X-Client-Id"] = client_id()
    conversation = bounded_token(session_id)
    if conversation:
        if not has("X-Conversation-Id"):
            headers["X-Conversation-Id"] = conversation
    elif not has("X-Conversation-Id") and not has("X-Oneshot"):
        headers["X-Oneshot"] = "1"
    return {**request, "extra_headers": headers}


def responses_attribution(request: Any = None, api_mode: Any = None, session_id: Any = None,
                          **_context: Any) -> dict | None:
    """``llm_request`` middleware: rewrite Responses requests only; leave every other wire alone."""
    if api_mode != RESPONSES_API_MODE or not isinstance(request, dict):
        return None
    return {"request": attributed_request(request, session_id),
            "source": "okengine-responses-attribution", "reason": "attribution headers"}


def register(ctx) -> None:
    ctx.register_middleware("llm_request", responses_attribution)
