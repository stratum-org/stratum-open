"""The model: any OpenAI-compatible chat server, local by default.

When the endpoint is Ollama, its own `/api/chat` is used instead of the
OpenAI-compatible one, because only the native API takes `num_ctx`. Without
it Ollama runs with a small default window and silently drops the start of a
long prompt, which is where the instructions are.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Iterator, Mapping
from urllib.parse import urlparse

import requests
import yaml

from stratum_open.policy import PROVIDERS, Policy, endpoint_off
from stratum_open.util import REDACTED, redact, retry_after

RETRY_STATUSES = {408, 429, 500, 502, 503, 504, 529}  # 529: Anthropic's API is overloaded
# A server refusing the request itself (too big for its context, say): sending the same input again gets the same.
REFUSED_STATUSES = {400, 413, 422}
# Added to the limit on each answer from a server with a key, a company's as a rule: most of their models think first unless
# told not to, and that counts against the limit. With the answer's own room alone, many send nothing back. What's written is
# billed, not the limit.
THINKING_TOKENS = 8192
# These two companies' own APIs turn thinking off by another field, `thinking`. Anthropic's ignores `reasoning_effort`.
_THINKING_FIELD = {"api.anthropic.com", "api.deepseek.com"}
NO_KEY = "there's no key"  # how the error of a call that was never made starts
THE_KEY = "STRATUM_MODEL_API_KEY (`model-api-key` in the Action)"
_STARRED = re.compile(r"(?<!\S)\S*?\*{3,}\S*")  # a key with its middle starred out, which still shows how it starts and ends
# What a model thought before it answered, on a server that leaves it in the reply. Only where the reply opens it: a lone
# `</think>` is no reason to drop what's before it, which may be the answer. Cut off while it still thinks, a reply has no answer
# in it. One that ends with an object or a code block wasn't cut off: the model never closed the thought, or answered in it.
_THOUGHT = re.compile(r"\A\s*<think>(?:.*?</think>(?=\s*\S)|(?!.*(?:\}|```)\s*(?:</think>\s*)?\Z).*)", re.DOTALL)
_FENCE_ANYWHERE = re.compile(r"```[a-zA-Z]*[ \t]*\n(?:(.*?)\n[ \t]*```|.*)", re.DOTALL)  # no group: a fence that never closes
_TRAILING_COMMA = re.compile(r",\s*([}\]])")
# An escape of JSON's (the group), or else a backslash the model left as it is in the regex or Windows path it quotes. `\b` and
# `\f` are taken for the latter: no review means a backspace or a form feed. In `\'` the model escaped a quote JSON has no need to.
_BACKSLASH = re.compile(r"""(\\(?:["\\/nrt]|u[0-9a-fA-F]{4}))|\\('?)""")


@dataclass
class Reply:
    text: str
    model: str
    seconds: float
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    error: str = ""
    # The call failed in a way likely to repeat for the same input: the server took the request
    # but didn't answer within the time limit, or refused it (REFUSED_STATUSES). Not a server
    # that couldn't be reached, or one that kept failing (an outage, which passes).
    repeats: bool = False
    # From Ollama only. Its prompt_tokens includes the cached ones, which it had no need to read again.
    cached_tokens: int | None = None
    read_seconds: float | None = None  # on the rest of the prompt
    write_seconds: float | None = None
    thought_too_long: bool = False  # a hosted model that was free to think and used up its room

    @property
    def ok(self) -> bool:
        return not self.error

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model, "seconds": round(self.seconds, 1), "ok": self.ok, "error": self.error,
            "prompt_tokens": self.prompt_tokens, "output_tokens": self.output_tokens, "repeats": self.repeats,
            "cached_tokens": self.cached_tokens, "read_seconds": self.read_seconds, "write_seconds": self.write_seconds,
        }


class Model:
    def __init__(
        self,
        endpoint: str,
        name: str,
        *,
        api_key: str | None = None,
        context_tokens: int = 16384,
        timeout: float = 900,
        retries: int = 2,
        session: requests.Session | None = None,
        reasoning: str = "default",
        provider: str = "",
        hosted_by: str = "",
    ):
        self.endpoint = endpoint.rstrip("/")
        self.name = name
        self.api_key = api_key
        self.context_tokens = context_tokens
        self.timeout = timeout
        self.retries = retries
        self.reasoning = reasoning  # default | low | off, for models that think before they answer
        self._may_think = True  # until a hosted model uses up its room; not kept in `reasoning`, which each review sets again
        self.session = session or requests.Session()
        self.hosted_by = provider or hosted_by  # who runs the server, when the maintainers don't
        # A provider is a company of policy.PROVIDERS: its API isn't Ollama's, and it's never called without a key.
        self._no_key = bool(provider) and not api_key
        self._ollama: str | None | bool = None if provider else False  # False = not checked yet
        self._info = None  # what describe() learned; a model doesn't change during a run

    def complete(self, system: str, user: str, *, max_tokens: int = 2048, json_mode: bool = True) -> Reply:
        if self._no_key:
            return Reply("", self.name, 0, error=f"{NO_KEY} for {self.hosted_by}, so it wasn't asked; set {THE_KEY}")
        started = time.monotonic()
        try:
            base = self._ollama_base()
            if base:
                reply = self._ollama_chat(base, system, user, max_tokens, json_mode)
            else:
                reply = self._openai_chat(system, user, max_tokens, json_mode)
        except requests.ReadTimeout as exc:
            # The server took the request and was still working on it, so it was reached: say so, not "couldn't reach".
            reply = Reply("", self.name, 0, error=f"the model at {_shown(self.endpoint)} took longer than {self.timeout:g} s to answer ({type(exc).__name__})",
                          repeats=True)  # it took the request: not an outage
        except requests.RequestException as exc:
            reply = Reply("", self.name, 0, error=f"couldn't reach the model at {_shown(self.endpoint)}: {type(exc).__name__}")
        except ModelError as exc:
            reply = Reply("", self.name, 0, error=str(exc), repeats=exc.status in REFUSED_STATUSES)
        reply.text = _THOUGHT.sub("", reply.text)
        if reply.thought_too_long:
            self._may_think = False
            again = self.complete(system, user, max_tokens=max_tokens, json_mode=json_mode)
            counts = [(first or 0) + (second or 0) or None for first, second in (
                (reply.prompt_tokens, again.prompt_tokens), (reply.output_tokens, again.output_tokens))]
            if again.text.strip() or not reply.text.strip():
                reply = again
            reply.prompt_tokens, reply.output_tokens = counts  # both calls are billed
        reply.seconds = time.monotonic() - started
        return reply

    def describe(self):
        """The model's size and context window, as far as its server says,
        for `review.profile: auto`. Never fails: what it can't learn is None."""
        from stratum_open.profiles import ModelInfo, size_from_name

        if self._info is not None:
            return self._info
        billions = context = None
        base = self._ollama_base()
        local = base is not None or _host(self.endpoint) in LOCAL_HOSTS
        try:
            if base:
                data = self.session.post(f"{base}/api/show", json={"model": self.name}, timeout=10).json()
                billions = _billions((data.get("details") or {}).get("parameter_size"))
                context = next((int(v) for k, v in (data.get("model_info") or {}).items()
                                if k.endswith(".context_length") and isinstance(v, (int, float))), None)
            elif not self._no_key:
                data = self.session.get(f"{self.endpoint}/models", headers=self._auth(), timeout=10).json()
                entry = next((m for m in data.get("data", []) if isinstance(m, dict) and m.get("id") == self.name), {})
                found = entry.get("context_length") or entry.get("context_window") or (entry.get("top_provider") or {}).get("context_length") or entry.get("max_model_len") or entry.get("max_context_length")
                context = int(found) if isinstance(found, (int, float)) else None
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            pass
        self._info = ModelInfo(billions if billions is not None else size_from_name(self.name), context, local)
        return self._info

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def _ollama_base(self) -> str | None:
        if self._ollama is False:
            base = re.sub(r"/v1$", "", self.endpoint)
            try:
                response = self.session.get(f"{base}/api/version", timeout=3)
                data = response.json() if response.ok else None
                found = isinstance(data, dict) and "version" in data
            except (requests.RequestException, ValueError):
                found = False
            self._ollama = base if found else None
        return self._ollama or None

    def _ollama_chat(self, base: str, system: str, user: str, max_tokens: int, json_mode: bool) -> Reply:
        body: dict[str, Any] = {
            "model": self.name,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "options": {"num_ctx": self.context_tokens, "temperature": 0.1, "num_predict": max_tokens},
        }
        if json_mode:
            body["format"] = "json"
        # A thinking model (gpt-oss, Qwen3) spends its output budget on thinking first; on a CPU
        # that can leave no room for the answer. Ollama's `think` takes a level or false.
        if self.reasoning in ("low", "off"):
            body["think"] = "low" if self.reasoning == "low" else False
        try:
            data = self._post(f"{base}/api/chat", body)
        except ModelError as exc:
            if not ("think" in body and exc.status == 400):
                raise
            del body["think"]  # a model or an Ollama that doesn't take it
            data = self._post(f"{base}/api/chat", body)
        message = data.get("message")
        content = message.get("content") if isinstance(message, dict) else message if isinstance(message, str) else ""
        return Reply(
            content if isinstance(content, str) else "", str(data.get("model") or self.name), 0,
            _count(data.get("prompt_eval_count")), _count(data.get("eval_count")), cached_tokens=_count(data.get("prompt_eval_cached_count")),
            read_seconds=_seconds(data.get("prompt_eval_duration")), write_seconds=_seconds(data.get("eval_duration")),
        )

    def _openai_chat(self, system: str, user: str, max_tokens: int, json_mode: bool) -> Reply:
        # Read once: another thread's call can turn thinking off while this one is under way.
        reasoning = self.reasoning if self._may_think else "off"
        hosted = self.hosted_by and self.api_key  # without a key, it's more likely someone's vLLM or llama-server
        limit = "max_tokens"
        body: dict[str, Any] = {
            "model": self.name,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0.1,
            limit: max_tokens + (THINKING_TOKENS if self.api_key else 0),
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if reasoning == "low":
            body["reasoning_effort"] = "low"
        elif reasoning == "off" and _host(self.endpoint) in _THINKING_FIELD:
            body["thinking"] = {"type": "disabled"}
        elif reasoning == "off" and hosted:
            body["reasoning_effort"] = "none"
        elif reasoning == "off":  # vLLM and llama-server hand this to the model's chat template (Qwen3, ZAYA)
            body["chat_template_kwargs"] = {"enable_thinking": False}
        # A server that refuses an optional field gets the call again without it, one at a time.
        while True:
            try:
                data = self._post(f"{self.endpoint}/chat/completions", body)
                break
            except ModelError as exc:
                # OpenAI's reasoning models refuse max_tokens and name the field they take instead. It's sent only to a
                # server that names it: one that doesn't know it may ignore it, and answer with no limit at all.
                if exc.status in (400, 422) and limit == "max_tokens" and "max_completion_tokens" in exc.said:
                    limit = "max_completion_tokens"
                    body[limit] = body.pop("max_tokens")
                    continue
                # `thinking` is last, since an error about another field can hold the word too, in a link to the docs say.
                optional = [key for key in ("reasoning_effort", "chat_template_kwargs", "response_format", "temperature", "thinking") if key in body]
                named = next((key for key in optional if key in exc.said), None)
                # A model that can't write that much, or an account that can't pay for it (OpenRouter's 402) or have it within its tokens
                # a minute (Groq's 413, OpenAI's 429). An error that names another field may only list `max_tokens` among those it takes.
                if exc.status in REFUSED_STATUSES | {402, 429} and body[limit] > max_tokens and "token" in exc.said.lower() and not named:
                    body[limit] = max_tokens
                    continue
                # 400, or 422 from an API that checks the fields it's sent (Mistral's)
                if exc.status not in (400, 422) or not optional:
                    raise
                # The one the error names goes first: dropping `reasoning_effort` over a refused temperature lets the model think at length.
                refused = named or optional[0]
                if body[refused] == "none":  # a model that always thinks, such as gpt-oss: without the field, it would think more than with `low`
                    body[refused] = "low"
                else:
                    del body[refused]
        choices = data.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else None
        message = first.get("message") if isinstance(first, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):  # Mistral's, from a model that thinks: a chunk of its thinking, then its answer
            content = "".join(str(chunk.get("text") or "") for chunk in content if isinstance(chunk, dict) and chunk.get("type") == "text")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return Reply(
            content if isinstance(content, str) else "", str(data.get("model") or self.name), 0,
            _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens")),
            thought_too_long=bool(hosted and reasoning != "off" and body[limit] > max_tokens and isinstance(first, dict) and first.get("finish_reason") == "length"),
        )

    def _post(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        """One call with bounded retries. Everything a server can send that
        isn't a JSON object (an HTML error page with a 200, an empty body,
        `null`, a list) is a ModelError, never a traceback."""
        headers = {"Content-Type": "application/json", **self._auth()}
        server = self.hosted_by or "the model server"
        for attempt in range(self.retries + 1):
            try:
                response = self.session.post(url, json=body, headers=headers, timeout=self.timeout)
            except (UnicodeEncodeError, requests.exceptions.InvalidHeader):
                raise ModelError(f"the key has a character that can't be sent, such as a line break or an invisible one; check {THE_KEY}", 0) from None
            if response.status_code in RETRY_STATUSES and attempt < self.retries:
                time.sleep(min(30.0, retry_after(response.headers.get("Retry-After"), 2 * 3**attempt)))
                continue
            if not response.ok:
                raise ModelError(f"{server} answered {response.status_code}: {self._refusal(response)}", response.status_code, self._excerpt(response.text, 500))
            if not response.content.strip():
                raise ModelError(f"{server} sent an empty reply", response.status_code)
            try:
                data = response.json()
            except ValueError:
                raise ModelError(f"{server} sent something that isn't JSON: {self._excerpt(response.text)}", response.status_code) from None
            if not isinstance(data, dict):
                raise ModelError(f"{server} sent JSON that isn't an object: {self._excerpt(response.text)}", response.status_code)
            if isinstance(data.get("error"), (str, dict)) and not data.get("choices") and not data.get("message"):
                error = data["error"]
                raise ModelError(f"{server} reported an error: {self._excerpt(error if isinstance(error, str) else str(error.get('message') or json.dumps(error)))}", response.status_code)
            return data
        raise ModelError("the model server kept failing", 0)  # pragma: no cover

    def _refusal(self, response: requests.Response) -> str:
        """Why the server refused a call: what a status about the key or the account means, then its own words."""
        said = self._excerpt(response.text)
        if not self.api_key:
            return f"it needs a key; set {THE_KEY}, and with the App STRATUM_MODEL_ENDPOINT too: {said}" if response.status_code == 401 else said
        if response.status_code == 401:  # not its words, which often quote the key, or part of it
            return f"it doesn't accept the key; check {THE_KEY}"
        # A 403 isn't always about the key: OpenRouter's is also for a prompt its moderation flags.
        return {402: "the account has no credit left, or a problem with its billing: ",
                403: "it doesn't allow this for the key, its account or what was sent: "}.get(response.status_code, "") + said

    def _excerpt(self, text: str, limit: int = 160) -> str:
        """The start of a server's error text, which ends up in a PR comment and can quote the request back, API key
        included. Cleaned before it's cut: what's left of a key at the cut no longer looks like one."""
        text = " ".join((text or "").split())
        if self.api_key and len(self.api_key) >= 8:  # not a stand-in such as `none`, which can be part of a word
            text = text.replace(self.api_key, REDACTED)
        return _STARRED.sub(REDACTED, redact(text))[:limit]


class ModelError(Exception):
    def __init__(self, message: str, status: int, said: str = ""):
        super().__init__(message)
        self.status = status
        self.said = said  # more of the server's words than the message has: a proxy such as LiteLLM puts its own first


def is_model_failure(exc: BaseException, model: Any = None) -> bool:
    """Whether an exception raised by a model object means the model or the
    network failed, as opposed to a bug in Stratum: a `ModelError`, a
    `requests` error, any `OSError` (sockets, urllib, aiohttp), or a type the
    model lists in `failure_types` (a client built on another library, httpx
    say, names its own there)."""
    declared = tuple(t for t in getattr(model, "failure_types", ()) or () if isinstance(t, type))
    return isinstance(exc, (ModelError, requests.RequestException, OSError) + declared)


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _seconds(nanoseconds: Any) -> float | None:
    count = _count(nanoseconds)
    return None if count is None else round(count / 1e9, 3)


def named(name: str, hosted_by: str = "") -> str:
    """The model as every text that names it does, with who hosts it when the maintainers don't."""
    return f"`{name}`" + (f", hosted by {hosted_by}" if hosted_by else "")


def _host(endpoint: str) -> str:
    try:
        return urlparse(endpoint).hostname or ""
    except ValueError:  # an unclosed [IPv6 address
        return ""


def _shown(endpoint: str) -> str:
    """The endpoint without a user:password or query string, which can hold a key."""
    try:
        url = urlparse(endpoint)
    except ValueError:  # an unclosed [IPv6 address
        url = None
    # Without a scheme, urlparse reads `user:pass@host` as scheme `user` and a path holding the password.
    if url is None or url.scheme not in ("http", "https") or not url.netloc:
        return "an endpoint that isn't a valid http:// or https:// URL"
    return f"{url.scheme}://{url.netloc.rpartition('@')[2]}{url.path}"


def model_off(policy: Policy, env: Mapping[str, str] = os.environ) -> bool:
    """Whether the policy or the environment sets the endpoint to `off`, for
    the checks alone. Either one is enough: the environment's server wins
    over the policy's otherwise, but under the App, whose operator always
    sets one, a repo's `off` would then never keep its code from the model."""
    return endpoint_off(policy.review.endpoint) or endpoint_off(env.get("STRATUM_MODEL_ENDPOINT"))


def with_env_off(policy: Policy, env: Mapping[str, str] = os.environ) -> Policy:
    """The policy, with its endpoint `off` when the environment turns the model
    off, so what reads only the policy (the summary, the command replies)
    can tell a model turned off from one never set up."""
    if endpoint_off(policy.review.endpoint) or not endpoint_off(env.get("STRATUM_MODEL_ENDPOINT")):
        return policy
    return replace(policy, review=replace(policy.review, endpoint="off"))


def model_from_policy(policy: Policy, env: Mapping[str, str] = os.environ) -> Model | None:
    """The policy names the model and its server or `review.provider`; the
    environment can point at a different server (the Action's own Ollama, or a
    GPU box), which is then said to be hosted only by a company whose address
    it is, never by the policy's, and carries the API key, which never goes in
    the policy file. A model whose family needs its own
    reasoning level (gpt-oss) gets it here too, for the commands that call it
    without a review. None when the endpoint is `off`: every caller then runs
    the checks only, as `review --no-model` does."""
    from stratum_open.profiles import for_model

    if model_off(policy, env):
        return None
    endpoint, provider, hosted_by = env.get("STRATUM_MODEL_ENDPOINT") or "", "", ""
    if endpoint:
        hosted_by = next((company for company, address in PROVIDERS.values() if _host(address) == _host(endpoint)), "")
    else:
        provider, endpoint = PROVIDERS[policy.review.provider] if policy.review.provider else ("", policy.review.endpoint)
        hosted_by = _host(endpoint) if policy.review.model == "hosted" else ""
    name = env.get("STRATUM_MODEL_NAME") or policy.model_name
    api_key = (env.get("STRATUM_MODEL_API_KEY") or "").strip() or None  # a secret is often saved with a line break after it
    return Model(endpoint, name, api_key=api_key, context_tokens=policy.review.context_tokens,
                 reasoning=for_model(policy, name)[0].review.reasoning, provider=provider, hosted_by=hosted_by)


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal"}
_PARAMS = re.compile(r"^\s*(?:(\d+)\s*x\s*)?(\d+(?:\.\d+)?)\s*([bm])\s*$", re.IGNORECASE)


def _billions(text: Any) -> float | None:
    """Ollama's "7.6B", "8x7B" or "500M", in billions."""
    match = _PARAMS.match(str(text or ""))
    if not match:
        return None
    count, size, unit = match.groups()
    value = float(size) * (int(count) if count else 1)
    return value / 1000 if unit.lower() == "m" else value


def repair_text(text: str, *, straighten: bool = False) -> str:
    """Undo double-encoded UTF-8 ("lowâ€‘severity" for "low‑severity"),
    which models' replies pick up in transit, and drop U+FFFD, which marks
    bytes lost for good. ftfy only touches text that shows the signature.
    `straighten` also turns curly quotes and full-width signs into plain ones."""
    if not text:
        return text
    try:
        import ftfy

        # Without the steps that straighten quotes, decode &quot; and the like: they break valid JSON, or change the
        # code in it. The others also drop raw control characters, which JSON can't hold.
        text = ftfy.fix_text(text, unescape_html=False, uncurl_quotes=straighten, fix_latin_ligatures=False,
                             fix_character_width=straighten, fix_line_breaks=False, normalization=None)
    except ImportError:  # pragma: no cover  (a dependency; kept optional for embedders)
        pass
    return text.replace("�", "")


_LINE_BRACE = re.compile(r"^[ \t]*\{", re.MULTILINE)
_FILLED = r'"%s"\s*:\s*+\[?\s*(?=\{)'  # a key that holds an object, in a list or without one


def _double_backslashes(text: str) -> str:
    return _BACKSLASH.sub(lambda match: match[1] or match[2] or r"\\", text)


def _readings(body: str) -> Iterator[str]:
    yield body
    yield _TRAILING_COMMA.sub(r"\1", body)
    # Curly quotes or full-width signs where JSON's own belong. After those, because inside a string they're the model's text.
    yield _TRAILING_COMMA.sub(r"\1", repair_text(body, straighten=True))
    yield _TRAILING_COMMA.sub(r"\1", _double_backslashes(body))  # after the one above, which makes a quote of `\“`


def parse_json(text: str, key: str = "") -> Any | None:
    """The first JSON object in a model's reply. Small models wrap it in
    fences (sometimes with prose around them), add a sentence after it, leave
    a trailing comma, or write near-JSON (single quotes, unquoted keys) that
    YAML still reads. Only an object is ever returned, and an object with
    keys beats a stray `{}` in the prose before the answer. With `key`, one
    that has something in it beats one where it's empty, and that beats one
    without it: JSON quoted before the answer, or an object wrapped around it."""
    if not isinstance(text, str):
        return None
    text = repair_text(text).strip()
    blocks = [m.group(1) for m in _FENCE_ANYWHERE.finditer(text) if "{" in (m.group(1) or "")] + [text]
    decoder = json.JSONDecoder()
    other: dict | None = None
    for block in blocks:
        start = block.find("{")
        tries, broken = 0, -1
        named = re.search(rf"""\b{key}\b["']?\s*:""", block) if key else None
        while start >= 0 and tries < 50:
            # A complete but empty object here is a "{}" in the prose before the answer: look past it.
            # A broken object is the answer itself, cut off or near-JSON: stop here and let YAML, then
            # `salvage`, have it, rather than mistake one of its complete inner objects for the answer.
            # Unless it's code in the prose, as in `{user_id}`: an answer after it starts its own line and is the first to name the key.
            tries += 1
            body = block[start:]
            decoded = None
            for candidate in _readings(body):
                try:
                    decoded, _ = decoder.raw_decode(candidate)
                    break
                except (ValueError, RecursionError):
                    continue
            if decoded is None:
                broken = start if broken < 0 else broken
                line = _LINE_BRACE.search(block, start + 1, named.start()) if named else None
                start = line.end() - 1 if line else -1
                continue
            if isinstance(decoded, dict) and decoded and (not key or decoded.get(key)):
                return decoded
            if isinstance(decoded, dict) and (not other and broken < 0 or key in decoded and key not in (other or {})):
                other = decoded
            start = block.find("{", start + 1)
        end = block.rfind("}")
        if 0 <= broken < end:
            near = block[broken: end + 1]
            try:
                depth = 0
                for event in yaml.parse(near):
                    depth += isinstance(event, yaml.CollectionStartEvent) - isinstance(event, yaml.CollectionEndEvent)
                    # JSON has no aliases, and nested ones can stand for far more than the reply holds. Deep nesting
                    # is slow to read as YAML and ends in a RecursionError; an answer has three or four brackets open.
                    if isinstance(event, yaml.AliasEvent) or depth > 50:
                        raise yaml.YAMLError
                value = yaml.safe_load(near)
            except Exception:  # not only YAMLError: a date like 2024-13-45, `!!int ''`, `!!bool x`
                value = None
            if isinstance(value, dict) and value and (not key or value.get(key) or key in value and key not in (other or {})):
                return value
            other = other or (value if isinstance(value, dict) else None)
    # When what the key holds is in an object that didn't parse, that's the answer, cut off, and `other` was only quoted before it.
    return None if key and re.search(_FILLED % key, text) else other


def salvage(text: str) -> dict[str, Any] | None:
    """What can still be used from a reply that isn't one valid object,
    usually because the model ran out of tokens mid-answer: the short text
    fields, and every complete finding before the break. None if there's
    nothing."""
    text = _double_backslashes(repair_text(text or ""))
    decoder = json.JSONDecoder(strict=False)  # a model that pastes code as it is leaves its line breaks as they are too
    out: dict[str, Any] = {}
    for key in ("summary", "matches_description", "mismatch", "change_summary", "why_it_matters"):
        match = re.search(rf'"{key}"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
        if match:
            out[key] = decoder.decode(f'"{match.group(1)}"')
    findings: list[dict[str, Any]] = []
    start = re.search(_FILLED % "findings", text) or re.match(r"[^{]*\[(?=\s*\{)", text)  # or a list with no object around it
    if start:
        index = start.end()
        while True:
            while index < len(text) and text[index] in " \t\r\n,":
                index += 1
            if index >= len(text) or text[index] != "{":
                break
            try:
                item, index = decoder.raw_decode(text, index)
            except (ValueError, RecursionError):
                break
            if isinstance(item, dict):
                findings.append(item)
    if not out and not findings:
        return None
    out["findings"] = findings
    return out
