import pytest

from mcp_vcr.redaction import Redactor

# Fake credentials are assembled at runtime so no secret-shaped literal lives in the repo.
GH = "gh" + "p_" + "A1b2C3d4" * 5
OPENAI = "sk-" + "proj-" + "x" * 32
ANTHROPIC = "sk-" + "ant-" + "api03-" + "y" * 30
AWS = "AKIA" + "IOSFODNN7EXAMPLE"
JWT = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjMifQ" + "." + "c2lnbmF0dXJlX3h5eg"
SLACK = "xox" + "b-" + "123456789012-abcdefghij"


@pytest.fixture
def r() -> Redactor:
    return Redactor()


@pytest.mark.parametrize(
    ("secret", "rule"),
    [
        (GH, "github_token"),
        (OPENAI, "openai_key"),
        (ANTHROPIC, "anthropic_key"),
        (AWS, "aws_access_key_id"),
        (JWT, "jwt"),
        (SLACK, "slack_token"),
    ],
)
def test_value_rules_scrub_inside_text(r: Redactor, secret: str, rule: str) -> None:
    text, n = r.redact_text(f"token was {secret} ok")
    assert secret not in text
    assert f"[REDACTED:{rule}]" in text and text.endswith(" ok") and n == 1


def test_bearer_keeps_scheme(r: Redactor) -> None:
    text, n = r.redact_text("Authorization: Bearer abcdefgh12345678")
    assert text == "Authorization: Bearer [REDACTED:bearer]" and n == 1


def test_private_key_block(r: Redactor) -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEabc\n-----END RSA PRIVATE KEY-----"
    text, _ = r.redact_text(f"key: {pem}")
    assert "MIIE" not in text


@pytest.mark.parametrize(
    "key", ["api_key", "apiKey", "X-Api-Key", "password", "client_secret", "access_token", "Cookie"]
)
def test_sensitive_keys_masked(r: Redactor, key: str) -> None:
    out, n = r.redact({"outer": {key: "hunter2"}})
    assert out["outer"][key].startswith("[REDACTED:") and n == 1


@pytest.mark.parametrize("key", ["max_tokens", "token_count", "input_tokens", "secretary", "name"])
def test_harmless_keys_kept(r: Redactor, key: str) -> None:
    out, n = r.redact({key: "value"})
    assert out == {key: "value"} and n == 0


def test_redact_returns_copy_and_is_idempotent(r: Redactor) -> None:
    original = {"params": {"arguments": {"note": f"use {GH}"}, "token": "abc"}}
    once, n1 = r.redact(original)
    twice, n2 = r.redact(once)
    assert original["params"]["token"] == "abc"
    assert once == twice and n1 == 2 and n2 == 0


def test_lists_and_non_strings(r: Redactor) -> None:
    out, n = r.redact([1, None, True, {"password": None}, [GH]])
    assert out[:4] == [1, None, True, {"password": None}]
    assert out[4] == ["[REDACTED:github_token]"] and n == 1


def test_custom_keys_and_patterns() -> None:
    r = Redactor(extra_keys=["tenant"], extra_patterns=[("ticket", r"TKT-\d{6}"), r"internal-\w+"])
    out, n = r.redact({"tenant": "acme", "msg": "see TKT-123456 at internal-host"})
    assert out == {
        "tenant": "[REDACTED:tenant]",
        "msg": "see [REDACTED:ticket] at [REDACTED:custom_1]",
    }
    assert n == 3


def test_builtin_rules_can_be_disabled() -> None:
    r = Redactor(use_builtin_rules=False, use_builtin_keys=False)
    data = {"password": "x", "t": GH}
    assert r.redact(data) == (data, 0)
