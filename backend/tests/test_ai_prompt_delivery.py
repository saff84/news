from types import SimpleNamespace

from app.services import ai_client, report_generator


def test_call_provider_sends_prompt_separately_from_news(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200

        @staticmethod
        def json():
            return {"choices": [{"message": {"content": "ok"}}]}

    class FakeClient:
        def __init__(self, timeout):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            captured["context_exit"] = (exc_type, exc_value, traceback)
            return False

        def post(self, url, *, headers, json):
            captured["url"] = url
            captured["headers"] = headers
            captured["payload"] = json
            return FakeResponse()

    monkeypatch.setattr(ai_client.httpx, "Client", FakeClient)
    result = ai_client.call_provider(
        provider="openrouter",
        api_key="test-key",
        model="test-model",
        prompt="Strict instructions",
        data="News item data",
    )

    assert result == "ok"
    assert captured["payload"]["messages"] == [
        {"role": "system", "content": "Strict instructions"},
        {"role": "user", "content": "--- Данные ---\n\nNews item data"},
    ]


def test_report_json_instruction_is_not_appended_to_news(monkeypatch):
    captured = {}

    def fake_process_section_with_ai(**kwargs):
        captured.update(kwargs)
        return "not json"

    monkeypatch.setattr(report_generator, "process_section_with_ai", fake_process_section_with_ai)
    report_generator._process_ai_report_section(
        provider="openrouter",
        api_key="test-key",
        model="test-model",
        prompt="Base system prompt",
        data="Original news data",
    )

    assert captured["data"] == "Original news data"
    assert "Base system prompt" in captured["prompt"]
    assert "JSON" in captured["prompt"]
    assert "Original news data" not in captured["prompt"]


def test_region_data_is_not_described_as_competitor_context():
    item = SimpleNamespace(
        published_at=None,
        title="Объект введён во Владивостоке",
        url="https://example.test/news",
        snippet="Подтверждённое региональное событие",
        competitor_id=None,
        competitor_mentions=[],
    )

    data = report_generator._serialize_news_for_ai(
        [item],
        section_subject="Дальневосточный ФО",
        subject_instruction="Саммари относится только к этому региону.",
    )

    assert "Дальневосточный ФО" in data
    assert "Саммари относится только к этому региону" in data
    assert "конкуренту/компании" not in data
