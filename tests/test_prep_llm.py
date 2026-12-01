"""Interview prep: the prompt, strict reply checking, and the Gemini call."""

import json

import httpx
import pytest

from jobhunter.llm.client import (
    JobForReview,
    LLMError,
    PrepQuestion,
    build_prep_prompt,
    parse_prep,
)
from tests.test_drafts_llm import JOB, KEY, client, gemini_reply


def q(kind="technical", question="What is a REST API?", points=("Built REST APIs",), gap=False):
    return {"kind": kind, "question": question, "points": list(points), "gap": gap}


def test_prompt_has_profile_rules_and_untrusted_job():
    prompt = build_prep_prompt("Python, FastAPI",
                               JobForReview(1, "Dev", "Acme", "Pune", "x" * 5000))
    assert "Python, FastAPI" in prompt and "untrusted" in prompt
    assert "8 to 10" in prompt and '"gap"' in prompt
    for kind in ("technical", "projects", "behavioural"):
        assert kind in prompt
    assert "Never invent" in prompt
    assert "x" * 3000 in prompt and "x" * 3001 not in prompt


def test_parse_prep_good():
    raw = json.dumps({"questions": [
        q(question="  Explain   indexes ", points=[" B-tree  index ", 3, ""]),
        q("projects", "Walk me through JobHunter", ["Daily pipeline"]),
        q("behavioural", "Why Acme?", ["Product interest"], gap=True)]})
    assert parse_prep(raw) == (
        PrepQuestion("technical", "Explain indexes", ("B-tree index",)),
        PrepQuestion("projects", "Walk me through JobHunter", ("Daily pipeline",)),
        PrepQuestion("behavioural", "Why Acme?", ("Product interest",), gap=True))


def test_parse_prep_drops_bad_items():
    raw = json.dumps({"questions": [
        q(kind="trick"), q(question="  "), q(points=[]), "text", {"kind": "technical"},
        {**q(), "points": "x"}, {**q(), "gap": "yes"}]})
    assert parse_prep(raw) == (PrepQuestion("technical", "What is a REST API?",
                                            ("Built REST APIs",), gap=False),)


def test_parse_prep_caps():
    raw = json.dumps({"questions": [q(question="Q" * 400, points=["p" * 300] * 5)] * 12})
    prep = parse_prep(raw)
    assert len(prep) == 10
    assert len(prep[0].question) == 300 and len(prep[0].points) == 3
    assert len(prep[0].points[0]) == 250


@pytest.mark.parametrize("raw", [
    "not json", "[]", '{"questions": "x"}', '{"questions": []}',
    json.dumps({"questions": [q(kind="trick")]})])
def test_parse_prep_rejects(raw):
    with pytest.raises(LLMError):
        parse_prep(raw)


def test_gemini_prep_ok():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return gemini_reply(json.dumps({"questions": [q()]}))

    assert client(handler).prep("Python", JOB) == (
        PrepQuestion("technical", "What is a REST API?", ("Built REST APIs",)),)
    config = seen["body"]["generationConfig"]
    assert config["responseSchema"]["properties"]["questions"]["type"] == "ARRAY"
    assert "Django and REST APIs" in seen["body"]["contents"][0]["parts"][0]["text"]
    assert KEY not in json.dumps(seen["body"])


def test_gemini_prep_http_error_hides_key():
    with pytest.raises(LLMError, match=r"Gemini answered HTTP 500\.") as err:
        client(lambda r: httpx.Response(500, text=f"boom {KEY}")).prep("Python", JOB)
    assert KEY not in str(err.value)
