from unittest.mock import AsyncMock

from assistant.backend.pipeline.task_router import (
    TaskType,
    classify,
    classify_with_llm,
    route,
)


def _llm(content: str) -> AsyncMock:
    mock_llm = AsyncMock()
    mock_llm.chat.return_value.content = content
    mock_llm.utility_model = "qwen2.5:3b"
    return mock_llm


async def test_llm_classify_introspective():
    result = await classify_with_llm(
        "What do you think about X?", _llm('{"task_type": "introspective"}')
    )
    assert result.task_type == TaskType.INTROSPECTIVE
    assert result.wants_search is None  # field absent -> unknown


async def test_llm_classify_functional():
    result = await classify_with_llm(
        "How does X work?", _llm('{"task_type": "functional"}')
    )
    assert result.task_type == TaskType.FUNCTIONAL


async def test_llm_classify_malformed_falls_back_to_functional():
    result = await classify_with_llm("blah", _llm("not json"))
    assert result.task_type == TaskType.FUNCTIONAL


async def test_route_parses_wants_search():
    """Storage statements carry wants_search=false in the same LLM pass."""
    result = await route(
        "Remember that my guitar has 6 strings.",
        _llm('{"task_type": "functional", "wants_search": false}'),
    )
    assert result.task_type == TaskType.FUNCTIONAL
    assert result.wants_search is False


async def test_route_wants_search_invalid_type_becomes_none():
    result = await route(
        "Explain photosynthesis",
        _llm('{"task_type": "functional", "wants_search": "maybe"}'),
    )
    assert result.wants_search is None


async def test_route_always_asks_the_model_even_for_an_introspective_cue():
    """One LLM call per routing decision; there is no heuristic fast-path."""
    mock_llm = _llm('{"task_type": "introspective", "wants_search": false}')
    result = await route("What do you remember about dogs?", mock_llm)
    assert result.task_type == TaskType.INTROSPECTIVE
    assert result.wants_search is False
    mock_llm.chat.assert_called_once()


async def test_classify_returns_the_route_task_type():
    mock_llm = _llm('{"task_type": "introspective"}')
    assert await classify("What do you remember about dogs?", mock_llm) == (
        TaskType.INTROSPECTIVE
    )
    mock_llm.chat.assert_called_once()


async def test_classify_handles_llm_exception_by_falling_back_to_functional():
    mock_llm = AsyncMock()
    mock_llm.utility_model = "qwen2.5:3b"
    mock_llm.chat.side_effect = RuntimeError("LLM unavailable")

    result = await classify("Explain quantum computing", mock_llm)
    assert result == TaskType.FUNCTIONAL
