import pytest
import requests

from stratum_open.model import Model, _billions


class FakeResponse:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.ok = data, status, status < 400

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, routes):
        self.routes = routes  # (method, url) -> data, or an exception to raise

    def _answer(self, method, url):
        found = self.routes.get((method, url))
        if isinstance(found, Exception):
            raise found
        return FakeResponse(found if found is not None else {}, 200 if found is not None else 404)

    def get(self, url, **kwargs):
        return self._answer("GET", url)

    def post(self, url, **kwargs):
        return self._answer("POST", url)


def test_ollama_reports_size_and_context():
    session = FakeSession({
        ("GET", "http://localhost:11434/api/version"): {"version": "0.40.13"},
        ("POST", "http://localhost:11434/api/show"): {
            "details": {"parameter_size": "7.6B"}, "model_info": {"qwen2.context_length": 32768, "general.architecture": "qwen2"},
        },
    })
    info = Model("http://localhost:11434/v1", "qwen2.5-coder:7b", session=session).describe()
    assert (info.billions, info.context, info.local) == (7.6, 32768, True)



@pytest.mark.parametrize("name, size, profile", [("gpt-oss:20b", "20.9B", "small"), ("codestral:22b", "22.2B", "large")])
def test_gpt_oss_20b_gets_the_small_profile_from_the_size_ollama_reports(name, size, profile):
    """Ollama reports gpt-oss:20b as 20.9B. The README's setup for it was
    measured on the small profile, so `auto` picks small; a 22B model stays large."""
    from stratum_open.engine import effective_policy
    from stratum_open.policy import parse_policy

    session = FakeSession({
        ("GET", "http://localhost:11434/api/version"): {"version": "0.40.13"},
        ("POST", "http://localhost:11434/api/show"): {"details": {"parameter_size": size}},
    })
    model = Model("http://localhost:11434/v1", name, session=session)
    policy, chosen, _ = effective_policy(parse_policy("review:\n  reasoning: low\n  verify: strict\n"), model)
    assert chosen == profile
    if profile == "small":
        assert (policy.review.file_reviews, policy.review.lens_files, policy.review.walkthrough) == (0, 0, False)

def test_a_hosted_server_reports_context_and_the_name_gives_the_size():
    session = FakeSession({
        ("GET", "https://openrouter.ai/api/version"): requests.ConnectionError(),
        ("GET", "https://openrouter.ai/api/v1/models"): {"data": [{"id": "google/gemma-4-31b-it:free", "context_length": 131072}]},
    })
    info = Model("https://openrouter.ai/api/v1", "google/gemma-4-31b-it:free", session=session).describe()
    assert (info.billions, info.context, info.local) == (31, 131072, False)


def test_a_vllm_server_reports_its_context_as_max_model_len():
    session = FakeSession({
        ("GET", "http://gpu.example:8000/api/version"): requests.ConnectionError(),
        ("GET", "http://gpu.example:8000/v1/models"): {"data": [{"id": "Qwen/Qwen2.5-Coder-32B-Instruct", "max_model_len": 16384}]},
    })
    info = Model("http://gpu.example:8000/v1", "Qwen/Qwen2.5-Coder-32B-Instruct", session=session).describe()
    assert (info.billions, info.context, info.local) == (32, 16384, False)


def test_describe_never_fails():
    session = FakeSession({("GET", "https://example.invalid/api/version"): requests.ConnectionError(),
                           ("GET", "https://example.invalid/v1/models"): requests.ConnectionError()})
    info = Model("https://example.invalid/v1", "mystery", session=session).describe()
    assert (info.billions, info.context, info.local) == (None, None, False)


class Down:
    def get(self, url, **kwargs):
        raise requests.ConnectionError()

    post = get


def test_an_unreachable_model_error_leaves_out_credentials_in_the_endpoint():
    for endpoint, shown in (("https://bob:s3cretpass@gpu.example.org:8443/v1", "https://gpu.example.org:8443/v1"),
                            ("https://gpu.example.org/v1?key=AIzaSyD-abcdef0123456789", "https://gpu.example.org/v1")):
        reply = Model(endpoint, "m", session=Down()).complete("s", "u")
        assert reply.error == f"couldn't reach the model at {shown}: ConnectionError"


class Slow(Down):
    def post(self, url, **kwargs):
        raise requests.ReadTimeout("read timed out")


def test_a_model_slower_than_the_timeout_is_reported_as_slow_not_unreachable():
    reply = Model("http://127.0.0.1:11434/v1", "m", timeout=1, session=Slow()).complete("s", "u")
    assert reply.error == "the model at http://127.0.0.1:11434/v1 took longer than 1 s to answer (ReadTimeout)"
    assert reply.repeats is True


@pytest.mark.parametrize("endpoint", ["bob:s3cretpass@gpu.example.org/v1", "localhost:11434/v1", "http://[::1/v1"])
def test_an_endpoint_without_a_scheme_is_named_by_a_fixed_phrase(endpoint):
    reply = Model(endpoint, "m", session=Down()).complete("s", "u")
    assert reply.error == "couldn't reach the model at an endpoint that isn't a valid http:// or https:// URL: ConnectionError"


def test_parameter_sizes():
    assert _billions("7.6B") == 7.6
    assert _billions("8x7B") == 56
    assert _billions("500M") == 0.5
    assert _billions("") is None


@pytest.mark.parametrize("policy, env", [
    ("review:\n  endpoint: off\n", {}),  # YAML reads an unquoted `off` as false
    ("review:\n  endpoint: \"off\"\n", {}),
    ("review:\n  endpoint: \" OFF \"\n", {}),
    ("", {"STRATUM_MODEL_ENDPOINT": "off"}),  # the Action's `model-endpoint: off`, or the App's environment
    # The policy's `off` holds against the environment's server: under the App, whose operator always sets
    # STRATUM_MODEL_ENDPOINT, a repo could otherwise never keep its code from the model.
    ("review:\n  endpoint: off\n", {"STRATUM_MODEL_ENDPOINT": "http://gpu.example:8000/v1"}),
    ("review:\n  endpoint: http://gpu.example:8000/v1\n", {"STRATUM_MODEL_ENDPOINT": "off"}),
])
def test_an_endpoint_of_off_builds_no_model(policy, env):
    from stratum_open.model import model_from_policy
    from stratum_open.policy import parse_policy
    parsed = parse_policy(policy)
    assert parsed.errors == () and model_from_policy(parsed, env=env) is None


def test_any_other_endpoint_still_builds_a_model_with_the_environment_first():
    from stratum_open.model import model_from_policy
    from stratum_open.policy import parse_policy
    policy = parse_policy("review:\n  endpoint: http://gpu.example:8000/v1\n")
    assert model_from_policy(policy, env={}).endpoint == "http://gpu.example:8000/v1"
    assert model_from_policy(policy, env={"STRATUM_MODEL_ENDPOINT": "http://localhost:11434/v1"}).endpoint == "http://localhost:11434/v1"
    assert model_from_policy(parse_policy(""), env={"STRATUM_MODEL_ENDPOINT": ""}).endpoint == "http://localhost:11434/v1"


# ── a hosted model (review.model: hosted) ────────────────────────────────

HOSTED = "review:\n  model: hosted\n  model_name: some/model\n"
KEY = "k3y-" + "for-the-fake-provider"


def hosted(policy, env=None):
    from stratum_open.model import model_from_policy
    from stratum_open.policy import parse_policy

    parsed = parse_policy(policy)
    assert parsed.errors == ()
    return model_from_policy(parsed, env={"STRATUM_MODEL_API_KEY": KEY} if env is None else env)


class Recorder(FakeSession):
    """Answers every call with one status and text, and records them."""

    def __init__(self, status=200, text="{}"):
        self.asked, self.response = [], requests.Response()
        self.response.status_code, self.response._content = status, text.encode()

    def _answer(self, method, url):
        self.asked.append((method, url))
        return self.response


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "mistral", "openrouter", "groq", "deepseek", "together"])
def test_a_provider_is_asked_at_its_own_address_and_never_whether_its_ollama(provider):
    from stratum_open.policy import PROVIDERS

    company, address = PROVIDERS[provider]
    model = hosted(HOSTED + f"  provider: {provider}\n")
    model.session = Recorder(text='{"choices": [{"message": {"content": "Hi."}}]}')
    assert model.describe().local is False and model.complete("s", "u").text == "Hi."
    assert model.session.asked == [("GET", f"{address}/models"), ("POST", f"{address}/chat/completions")]
    assert address.startswith("https://") and model.hosted_by == company


def test_the_providers_are_the_ones_the_docs_and_data_md_name():
    from pathlib import Path

    from stratum_open.policy import PROVIDERS

    root = Path(__file__).parent.parent
    data, models = " ".join((root / "DATA.md").read_text(encoding="utf-8").split()), (root / "docs" / "models.md").read_text(encoding="utf-8")
    for name, (company, address) in PROVIDERS.items():
        host = address.split("/")[2]
        assert f"{company} ({host}" in data
        assert f"| `{name}` | {company}" in models and f"| `{host}` |" in models


def test_a_provider_without_a_key_is_never_called():
    model = hosted(HOSTED + "  provider: groq\n", env={"STRATUM_MODEL_API_KEY": " \n"})
    model.session = Recorder()
    model.describe()
    assert model.complete("s", "u").error == "there's no key for Groq, so it wasn't asked; set STRATUM_MODEL_API_KEY (`model-api-key` in the Action)"
    assert model.session.asked == []


@pytest.mark.parametrize("policy", ["", HOSTED + "  provider: groq\n"])
def test_a_company_the_environment_names_is_said_to_host_the_model(policy):
    """How docs/github-app.md has an App's operator set up a hosted model, whatever the repo's policy says."""
    for endpoint, company in (("https://openrouter.ai/api/v1/", "OpenRouter"), ("https://api.deepseek.com/v1", "DeepSeek"), ("https://openrouter.ai.example.com/v1", "")):
        assert hosted(policy, env={"STRATUM_MODEL_ENDPOINT": endpoint, "STRATUM_MODEL_NAME": "ours"}).hosted_by == company


def test_an_error_whose_message_isnt_text_is_still_the_servers():
    reply = Model("https://api.example.com/v1", "m", session=Recorder(text='{"error": {"message": {"detail": "Overloaded"}}}')).complete("s", "u")
    assert reply.error == "the model server reported an error: {'detail': 'Overloaded'}"


def test_the_environments_server_isnt_said_to_be_the_policys():
    for where in ("  provider: groq\n", "  endpoint: https://api.example.com/v1\n"):
        model = hosted(HOSTED + where, env={"STRATUM_MODEL_ENDPOINT": "http://gpu.example:8000/v1", "STRATUM_MODEL_NAME": "ours"})
        assert (model.endpoint, model.name, model.hosted_by) == ("http://gpu.example:8000/v1", "ours", "")


@pytest.mark.parametrize("policy, by", [
    (HOSTED + "  endpoint: https://bob:s3cretpass@api.example.com/v1?key=abc\n", "api.example.com"),
    (HOSTED + "  endpoint: http://[::1/v1\n", ""),
    ("review:\n  endpoint: https://api.example.com/v1\n", ""),  # `local`, the default: the maintainers' own server
])
def test_another_hosted_endpoint_is_named_by_its_host(policy, by):
    assert hosted(policy).hosted_by == by


def test_mistral_reports_its_context_as_max_context_length():
    model = Model("https://api.mistral.ai/v1", "codestral-latest", api_key=KEY, provider="Mistral", session=FakeSession({
        ("GET", "https://api.mistral.ai/v1/models"): {"data": [{"id": "codestral-latest", "max_context_length": 256000}]}}))
    assert model.describe().context == 256000


@pytest.mark.parametrize("key, status, text, error", [
    (KEY, 401, f"Incorrect API key provided: {KEY}", "it doesn't accept the key; check STRATUM_MODEL_API_KEY (`model-api-key` in the Action)"),
    (None, 401, "Missing bearer token", "it needs a key; set STRATUM_MODEL_API_KEY (`model-api-key` in the Action), and with the App STRATUM_MODEL_ENDPOINT too: Missing bearer token"),
    (None, 403, "Origin not allowed", "Origin not allowed"),  # with no key sent, not about one
    (KEY, 402, "Add credits", "the account has no credit left, or a problem with its billing: Add credits"),
    (KEY, 403, "Not in your region", "it doesn't allow this for the key, its account or what was sent: Not in your region"),
    (KEY, 404, f"Nothing for {KEY} here", "Nothing for [redacted] here"),
    (KEY, 404, "Nothing for k3y-*****************ider here", "Nothing for [redacted] here"),
    (KEY, 404, "x" * 150 + f" {KEY}", "x" * 150 + " [redacted"),  # cleaned before it's cut to 160
    ("none", 404, "none of the models", "none of the models"),  # a stand-in for a server that wants no key
])
def test_a_refusal_says_what_its_status_means_and_never_shows_the_key(key, status, text, error):
    reply = Model("https://api.example.com/v1", "m", api_key=key, session=Recorder(status, text)).complete("s", "u")
    assert reply.error == f"the model server answered {status}: {error}"
