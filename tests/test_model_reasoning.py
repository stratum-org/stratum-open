import json as jsonlib

import pytest

from stratum_open.engine import effective_policy
from stratum_open.model import Model
from stratum_open.policy import parse_policy


class Response:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.ok = data, status, status < 400
        self.text = jsonlib.dumps(data)
        self.content = self.text.encode()

    def json(self):
        return self._data


class Recorder:
    """Records each posted body; refuses with `status` a body that holds any of `refuse`."""

    def __init__(self, reply, refuse=(), status=400, error="unknown field"):
        self.reply, self.refuse, self.status, self.error, self.bodies = reply, set(refuse), status, error, []

    def get(self, url, **kwargs):
        if url.startswith("http://localhost:11434") and url.endswith("/api/version"):
            return Response({"version": "0.40.13"})
        return Response({}, 404)

    def post(self, url, json=None, **kwargs):
        self.bodies.append(dict(json))
        if self.refuse & set(json):
            return Response({"error": self.error}, self.status)
        return Response(self.reply)


OLLAMA_REPLY = {"model": "gpt-oss:20b", "message": {"role": "assistant", "content": '{"findings": []}'}}
OPENAI_REPLY = {"model": "m", "choices": [{"message": {"content": '{"findings": []}'}}]}


@pytest.mark.parametrize("reasoning, think", [("default", None), ("low", "low"), ("off", False)])
def test_ollama_gets_the_think_level(reasoning, think):
    session = Recorder(OLLAMA_REPLY)
    model = Model("http://localhost:11434/v1", "gpt-oss:20b", session=session, reasoning=reasoning)
    assert model.complete("s", "u").ok
    assert session.bodies[-1].get("think", None) == think


def test_an_ollama_that_refuses_think_is_asked_again_without_it():
    session = Recorder(OLLAMA_REPLY, refuse={"think"})
    reply = Model("http://localhost:11434/v1", "qwen2.5-coder:7b", session=session, reasoning="off").complete("s", "u")
    assert reply.ok and reply.text == '{"findings": []}'
    assert ["think" in body for body in session.bodies] == [True, False]


def test_an_openai_server_gets_reasoning_effort_and_drops_what_it_refuses():
    session = Recorder(OPENAI_REPLY)
    Model("https://api.example.com/v1", "m", session=session, reasoning="low").complete("s", "u")
    assert session.bodies[-1]["reasoning_effort"] == "low"
    # A server refusing both optional fields gets one retry per field, reasoning_effort first.
    session = Recorder(OPENAI_REPLY, refuse={"reasoning_effort", "response_format"})
    reply = Model("https://api.example.com/v1", "m", session=session, reasoning="low").complete("s", "u")
    assert reply.ok
    assert [sorted(k for k in body if k in ("reasoning_effort", "response_format")) for body in session.bodies] == [
        ["reasoning_effort", "response_format"], ["response_format"], []]


@pytest.mark.parametrize("reasoning, sent", [("low", "reasoning_effort"), ("off", "chat_template_kwargs")])
@pytest.mark.parametrize("refused", ["response_format", "temperature", None])  # None: the reasoning field itself
def test_a_field_the_error_names_is_the_only_one_dropped(refused, reasoning, sent):
    refused = refused or sent

    class Names(Recorder):
        def post(self, url, json=None, **kwargs):
            response = super().post(url, json, **kwargs)
            others = "messages, model, max_tokens, response_format, temperature" if refused == sent else ""  # named, not refused
            message = f"Unsupported value: '{refused}' is not supported with this model. {others}"
            return response if response.ok else Response({"error": {"message": message, "param": refused}}, 400)

    session = Names(OPENAI_REPLY, refuse={refused})
    assert Model("https://api.example.com/v1", "o3", session=session, reasoning=reasoning).complete("s", "u").ok
    assert len(session.bodies) == 2
    assert session.bodies[1].keys() == {"model", "messages", "max_tokens", "response_format", "temperature", sent} - {refused}


@pytest.mark.parametrize("reasoning, kwargs", [("default", None), ("low", None), ("off", {"enable_thinking": False})])
def test_an_openai_server_is_told_not_to_think(reasoning, kwargs):
    session = Recorder(OPENAI_REPLY)
    assert Model("https://gpu.example.com/v1", "m", session=session, reasoning=reasoning).complete("s", "u").ok
    assert session.bodies[-1].get("chat_template_kwargs") == kwargs


def test_ollama_isnt_sent_chat_template_kwargs():
    session = Recorder(OLLAMA_REPLY)
    Model("http://localhost:11434/v1", "qwen3:14b", session=session, reasoning="off").complete("s", "u")
    assert session.bodies[-1]["think"] is False and "chat_template_kwargs" not in session.bodies[-1]


@pytest.mark.parametrize("status", [400, 422])
def test_an_openai_server_that_refuses_chat_template_kwargs_is_asked_again_without_it(status):
    session = Recorder(OPENAI_REPLY, refuse={"chat_template_kwargs"}, status=status)
    reply = Model("https://api.example.com/v1", "m", session=session, reasoning="off").complete("s", "u")
    assert reply.ok and reply.text == '{"findings": []}'
    assert ["chat_template_kwargs" in body for body in session.bodies] == [True, False]
    assert "response_format" in session.bodies[-1]  # only the refused field goes


def test_a_server_that_refuses_json_mode_and_temperature_is_asked_again_without_them():
    # Claude 4.7 and later, through Anthropic's OpenAI-compatible endpoint
    session = Recorder(OPENAI_REPLY, refuse={"response_format", "temperature"})
    assert Model("https://api.example.com/v1", "m", session=session).complete("s", "u").ok
    assert session.bodies[-1].keys() == {"model", "messages", "max_tokens"}


class ReasoningModel(Recorder):
    """OpenAI's rules for its reasoning models, with the errors it sends."""

    def post(self, url, json=None, **kwargs):
        response = super().post(url, json, **kwargs)
        if "max_tokens" in json:
            message = "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."
            return Response({"error": {"message": message, "type": "invalid_request_error", "param": "max_tokens", "code": "unsupported_parameter"}}, 400)
        if json.get("temperature", 1) != 1:
            message = "Unsupported value: 'temperature' does not support 0.1 with this model. Only the default (1) value is supported."
            return Response({"error": {"message": message, "type": "invalid_request_error", "param": "temperature", "code": "unsupported_value"}}, 400)
        return response


def test_an_openai_reasoning_model_gets_the_limit_under_its_new_name():
    session = ReasoningModel(OPENAI_REPLY)
    reply = Model("https://api.example.com/v1", "o3", session=session).complete("s", "u", max_tokens=700)
    assert reply.ok and reply.text == '{"findings": []}'
    # Renamed at the first refusal, and no call goes without a limit, which could run up a bill.
    assert [(body.get("max_tokens"), body.get("max_completion_tokens")) for body in session.bodies] == [(700, None)] + [(None, 700)] * 2


def test_the_new_name_is_found_in_an_error_that_a_proxy_wraps():
    message = "litellm.BadRequestError: AzureException BadRequestError - Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."
    session = Recorder(OPENAI_REPLY, refuse={"max_tokens"}, error=message)
    assert Model("https://api.example.com/v1", "m", session=session).complete("s", "u", max_tokens=700).ok
    assert [(body.get("max_tokens"), body.get("max_completion_tokens")) for body in session.bodies] == [(700, None), (None, 700)]


def test_a_refusal_that_keeps_naming_both_limits_renames_it_once():
    # vLLM 0.10.1 to 0.17.1, when the prompt fits its context but the prompt and the limit together don't
    error = "'max_tokens' or 'max_completion_tokens' is too large: 700. This model's maximum context length is 8192 tokens"
    session = Recorder(OPENAI_REPLY, refuse={"messages"}, error=error)
    reply = Model("https://api.example.com/v1", "m", session=session).complete("s", "u", max_tokens=700)
    assert not reply.ok and reply.repeats and error in reply.error
    assert [(body.get("max_tokens"), body.get("max_completion_tokens")) for body in session.bodies] == [(700, None)] + [(None, 700)] * 3


@pytest.mark.parametrize("status", [400, 422])
def test_a_request_refused_whatever_its_fields_is_likely_to_be_refused_again(status):
    session = Recorder(OPENAI_REPLY, refuse={"messages"}, status=status)  # too big for its context, say
    reply = Model("https://api.example.com/v1", "m", session=session, reasoning="off").complete("s", "u")
    assert not reply.ok and reply.repeats
    assert len(session.bodies) == 4  # with every optional field, then without one more each time


def test_the_policy_sets_it_on_the_model():
    model = Model("http://localhost:11434/v1", "gpt-oss:20b", session=Recorder(OLLAMA_REPLY))
    effective_policy(parse_policy("review:\n  profile: small\n  reasoning: low\n"), model)
    assert model.reasoning == "low"
    assert parse_policy("review:\n  reasoning: lots\n").review.reasoning == "default"


def test_a_model_built_from_the_policy_has_its_reasoning_level():
    # Commands like `/stratum explain` use model_from_policy() without effective_policy().
    from stratum_open.model import model_from_policy
    model = model_from_policy(parse_policy("review:\n  reasoning: off\n"), env={})
    assert model.reasoning == "off"


@pytest.mark.parametrize("policy, name, reasoning", [
    ("", "gpt-oss:20b", "low"),  # gpt-oss gets `low` without being told, for the commands too
    ("review:\n  reasoning: off\n", "gpt-oss:20b", "off"),  # the policy file's own value wins
    ("", "hf.co/Zyphra/ZAYA1.5-8B-Diffusion-GGUF:Q4_K_M", "off"),
    ("", "Zyphra/ZAYA1.5-8B-Diffusion", "off"),  # vLLM's name for it
    ("review:\n  reasoning: low\n", "Zyphra/ZAYA1.5-8B-Diffusion", "low"),
    ("", "hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M", "off"),
    ("", "openbmb/MiniCPM5-15B-A2.5B", "off"),  # vLLM's name for it
    ("", "qwen2.5-coder:7b", "default"),
    ("review:\n  model_name: gpt-oss:20b\n", None, "low"),  # named in the policy rather than by the Action
])
def test_a_model_built_from_the_policy_gets_its_familys_reasoning(policy, name, reasoning):
    from stratum_open.model import model_from_policy
    model = model_from_policy(parse_policy(policy), env={"STRATUM_MODEL_NAME": name} if name else {})
    assert model.reasoning == reasoning


def test_the_review_sets_gpt_oss_reasoning_on_the_model_without_a_policy_setting():
    model = Model("http://localhost:11434/v1", "gpt-oss:20b", session=Recorder(OLLAMA_REPLY))
    policy, _, _ = effective_policy(parse_policy("review:\n  profile: small\n"), model)
    assert model.reasoning == "low" and (policy.review.reasoning, policy.review.verify) == ("low", "strict")


def test_an_answer_in_chunks_is_read_without_the_thinking():
    # Mistral's API, for a model that thinks
    content = [{"type": "thinking", "thinking": [{"type": "text", "text": "Is `{user_id}` safe?"}]}, {"type": "text", "text": '{"findings": []}'}]
    session = Recorder({"model": "m", "choices": [{"message": {"role": "assistant", "content": content}}]})
    assert Model("https://api.example.com/v1", "m", session=session).complete("s", "u").text == '{"findings": []}'


@pytest.mark.parametrize("text, answer", [
    ('<think>\nMaybe {"findings": [{}]}? No, `{user_id}` is an int.\n</think>\n\n{"findings": []}', '{"findings": []}'),
    ("<think>\nLine 3, then.\n</think>\n\nIt skips the last item.", "It skips the last item."),
    ('<think>\nMaybe {"findings": [{}]}? But is', ""),  # cut off before its answer
    ('<think>\nIt looks right.\n\n{"findings": []}', None),
    ('<think>\n{"findings": []}\n</think>\n', None),
    ('Maybe {"findings": [{}]}.\n</think>\n\n{"findings": []}', None),
    ('Here it is: {"findings": [], "summary": "Reads up to `</think>` now."}', None),
    ("It prints:\n```\n<think>\nHm.\n</think>\n```\n", None),
], ids=["thinks", "thinks-then-prose", "cut-off", "never-closed", "answers-in-the-thought", "only-closes", "quoted-in-json", "quoted-in-code"])
@pytest.mark.parametrize("endpoint", ["http://localhost:11434/v1", "https://api.example.com/v1"])
def test_what_a_model_thought_isnt_its_answer(endpoint, text, answer):
    message = {"role": "assistant", "content": text}
    reply = Model(endpoint, "m", session=Recorder({"message": message, "choices": [{"message": message}]})).complete("s", "u")
    assert reply.text.strip() == (text if answer is None else answer).strip()
