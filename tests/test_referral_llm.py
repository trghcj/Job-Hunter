"""Referral message: the prompt, strict reply checking, and the Gemini call."""

import json

import httpx
import pytest

from jobhunter.llm.client import (
    MAX_REFERRAL_MESSAGE,
    MAX_REFERRAL_NOTE,
    RELATIONS,
    JobForReview,
    LLMError,
    Referral,
    build_referral_prompt,
    parse_referral,
)
from tests.test_drafts_llm import JOB, KEY, client, gemini_reply


def test_relations_are_fixed():
    assert RELATIONS == ("none", "college", "colleague", "friend")


def test_prompt_has_rules_relation_and_untrusted_job():
    prompt = build_referral_prompt("Python, FastAPI",
                                   JobForReview(1, "Dev", "Acme", "Pune", "x" * 5000), "college")
    assert "Python, FastAPI" in prompt and "untrusted" in prompt
    assert "300 characters" in prompt and "[Name]" in prompt and "[Your name]" in prompt
    assert "same college" in prompt and "Never invent" in prompt
    assert "x" * 3000 in prompt and "x" * 3001 not in prompt


def test_prompt_rejects_unknown_relation():
    with pytest.raises(ValueError):
        build_referral_prompt("Python", JOB, "boss")


def test_parse_referral_good():
    raw = json.dumps({"note": "  Hi [Name],  saw the role ", "message": " Hi [Name],\n\nI am "})
    assert parse_referral(raw) == Referral("Hi [Name], saw the role", "Hi [Name],\n\nI am")


def test_note_cut_at_word_boundary():
    raw = json.dumps({"note": "word " * 100, "message": "Hi"})
    note = parse_referral(raw).note
    assert len(note) <= MAX_REFERRAL_NOTE and note.endswith("word")
    assert MAX_REFERRAL_NOTE == 300


def test_message_capped():
    raw = json.dumps({"note": "Hi", "message": "m" * 5000})
    assert len(parse_referral(raw).message) == MAX_REFERRAL_MESSAGE == 1200


@pytest.mark.parametrize("raw", [
    "not json", "[]", '{"note": "Hi"}', '{"note": " ", "message": "Hi"}',
    '{"note": "Hi", "message": 5}'])
def test_parse_referral_rejects(raw):
    with pytest.raises(LLMError):
        parse_referral(raw)


def test_gemini_referral_ok():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return gemini_reply('{"note": "Hi [Name]", "message": "Hello [Name]"}')

    assert client(handler).referral("Python", JOB, "none") == Referral("Hi [Name]",
                                                                       "Hello [Name]")
    schema = seen["body"]["generationConfig"]["responseSchema"]
    assert schema["required"] == ["note", "message"]
    assert "Django and REST APIs" in seen["body"]["contents"][0]["parts"][0]["text"]
    assert KEY not in json.dumps(seen["body"])


def test_gemini_referral_http_error_hides_key():
    with pytest.raises(LLMError, match=r"Gemini answered HTTP 500\.") as err:
        client(lambda r: httpx.Response(500, text=f"boom {KEY}")).referral("Python", JOB, "none")
    assert KEY not in str(err.value)
