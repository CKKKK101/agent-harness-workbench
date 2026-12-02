"""Exercise the real ChatOpenAI adapter against an in-memory HTTP transport, not an LLM."""

import json

import httpx


def test_compatible_api_round_trip_locates_file_from_search(service, monkeypatch):
    import langchain_openai

    real_class = langchain_openai.ChatOpenAI
    requests = []
    implementation = "lib/settlement_rules.py"
    test_file = "test_checkout.py"
    files = {
        implementation: (
            "# Settlement policy\n\ndef payable_total(price, fee):\n    return price - fee\n"
        ),
        "lib/presentation.py": "def render_price(price):\n    return f'{price:.2f}'\n",
        test_file: (
            "import unittest\nfrom lib.settlement_rules import payable_total\n\n"
            "class CheckoutTests(unittest.TestCase):\n"
            "    def test_fee(self):\n        self.assertEqual(payable_total(12, 3), 15)\n"
        ),
    }

    def reply(request: httpx.Request):
        assert request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        requests.append(payload)
        tool_results = [m for m in payload["messages"] if m["role"] == "tool"]
        if not tool_results:
            name, arguments = "search_code", {"query": "def payable_total"}
        elif len(tool_results) == 1:
            hits = json.loads(tool_results[-1]["content"])["matches"]
            assert len(hits) == 1
            hit = hits[0]
            assert hit["path"] == implementation
            name, arguments = (
                "inspect_file",
                {
                    "path": hit["path"],
                    "start_line": hit["line"],
                    "end_line": hit["line"] + 1,
                },
            )
        elif len(tool_results) == 2:
            inspected = json.loads(tool_results[-1]["content"])
            assert inspected["start_line"] == 3
            assert inspected["content"].startswith("def payable_total")
            name, arguments = (
                "replace_text",
                {
                    "path": inspected["path"],
                    "expected_sha256": inspected["sha256"],
                    "old": "return price - fee",
                    "new": "return price + fee",
                },
            )
        elif len(tool_results) == 3:
            name, arguments = "run_tests", {"target": test_file}
        else:
            name, arguments = None, {}
        message = {"role": "assistant", "content": "Done" if not name else None}
        if name:
            message["tool_calls"] = [
                {
                    "id": f"http_call_{len(tool_results)}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ]
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-{len(requests)}",
                "object": "chat.completion",
                "created": 1,
                "model": "fixture-api-model",
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls" if name else "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        monkeypatch.setattr(
            langchain_openai,
            "ChatOpenAI",
            lambda **kwargs: real_class(http_client=client, **kwargs),
        )
        monkeypatch.setenv("OPENAI_API_KEY", "fixture-not-a-secret")
        monkeypatch.setenv("OPENAI_MODEL", "fixture-api-model")
        monkeypatch.setenv("OPENAI_BASE_URL", "https://fixture.invalid/v1")
        task = service.create_task(
            "At checkout, a service fee should increase the payable amount.", files, mode="openai"
        )
        final = service.run_sync(task["id"])
    assert final["status"] == "succeeded"
    assert service.files(task["id"]) == files | {
        implementation: files[implementation].replace("price - fee", "price + fee")
    }
    assert len(requests) == 5
    llm = service.telemetry.report(task["id"])["llm"]
    assert llm["count"] == llm["usage_reported"] == 5
    assert (llm["input_tokens"], llm["output_tokens"], llm["total_tokens"]) == (50, 25, 75)
    assert llm["mean_ms"] > 0
    assert {tool["function"]["name"] for tool in requests[0]["tools"]} == {
        "search_code",
        "inspect_file",
        "replace_text",
        "run_tests",
    }
