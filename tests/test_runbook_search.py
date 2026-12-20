"""Unit tests for the runbook search tool: input validation, errors, formatting and the description."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from chromadb.errors import NotFoundError
from langchain_core.documents import Document
from langchain_core.tools import ToolException
from pydantic import ValidationError

from src.agent.retrieval import runbooks
from src.agent.retrieval.runbooks import RunbookSearchInput, runbook_search, tool_description


class TestRunbookSearchInput:
    def test_default_num_results(self) -> None:
        inp = RunbookSearchInput(query="DNS troubleshooting")
        assert inp.num_results == 4

    def test_custom_num_results(self) -> None:
        inp = RunbookSearchInput(query="UPS battery", num_results=2)
        assert inp.num_results == 2

    def test_max_num_results(self) -> None:
        inp = RunbookSearchInput(query="NFS shares", num_results=10)
        assert inp.num_results == 10

    def test_rejects_zero_results(self) -> None:
        with pytest.raises(ValidationError):
            RunbookSearchInput(query="test", num_results=0)

    def test_rejects_over_max(self) -> None:
        with pytest.raises(ValidationError):
            RunbookSearchInput(query="test", num_results=11)


# --- Failures are tool errors (#52 item 1) ---

LOADER = "src.agent.retrieval.runbooks.load_vector_store"


def _store(results: list[tuple[Document, float]], ids: list[str]) -> MagicMock:
    store = MagicMock()
    store.similarity_search_with_relevance_scores.return_value = results
    store.get.return_value = {"ids": ids}
    return store


def _search(query: str = "restart DNS") -> str:
    """Call the raw function, as the registry's ``run_tool`` does for /mcp."""
    assert runbook_search.func is not None
    return runbook_search.func(query=query, num_results=4)


class TestRunbookSearchErrors:
    def test_store_failure_raises_tool_exception(self) -> None:
        with (
            patch(LOADER, side_effect=PermissionError("read-only persist dir")),
            pytest.raises(ToolException, match="PermissionError"),
        ):
            _search()

    def test_missing_index_raises_tool_exception_saying_it_is_not_built(self) -> None:
        missing = NotFoundError("Collection [runbooks] does not exist")
        with patch(LOADER, side_effect=[missing, missing]), pytest.raises(ToolException, match="not built"):
            _search()

    def test_empty_index_raises_tool_exception(self) -> None:
        with patch(LOADER, return_value=_store([], ids=[])), pytest.raises(ToolException, match="empty"):
            _search()

    def test_no_match_in_a_populated_index_is_an_answer(self) -> None:
        with patch(LOADER, return_value=_store([], ids=["chunk-1"])):
            assert "No relevant runbook content found" in _search()

    def test_agent_surface_gets_the_message_as_text(self) -> None:
        """The LangGraph agent calls ``invoke``; handle_tool_error turns the exception into its message."""
        with patch(LOADER, side_effect=PermissionError("read-only persist dir")):
            result = runbook_search.invoke({"query": "restart DNS"})
        assert "Runbook search failed" in result

    def test_results_are_formatted(self) -> None:
        metadata = {"source": "dns.md", "title": "DNS", "section": "Restart"}
        doc = Document(page_content="Restart AdGuard.", metadata=metadata)
        with patch(LOADER, return_value=_store([(doc, 0.91)], ids=["chunk-1"])):
            result = _search()
        assert "Found 1 relevant runbook chunk" in result
        assert "[dns.md] DNS > Restart (relevance: 0.91)" in result


# --- The description lists what is indexed (#60) ---


class TestToolDescription:
    def test_lists_the_title_of_every_document_in_every_source_dir(self, tmp_path: Path) -> None:
        first = tmp_path / "runbooks"
        second = tmp_path / "private"
        first.mkdir()
        second.mkdir()
        (first / "dns.md").write_text("# DNS Stack\n\nAdGuard.\n")
        (second / "loki.md").write_text("Intro line\n\n# Loki Logging\n")
        (second / "untitled.md").write_text("No heading here.\n")
        (second / "notes.txt").write_text("# Not indexed\n")

        description = tool_description([first, second])

        assert "DNS Stack" in description
        assert "Loki Logging" in description
        assert "untitled" in description  # no H1: the loader titles it by its file name
        assert "Not indexed" not in description

    def test_missing_dirs_and_no_documents_say_so(self, tmp_path: Path) -> None:
        description = tool_description([tmp_path / "absent"])
        assert "no documents" in description.lower()

    def test_names_no_folder(self, tmp_path: Path) -> None:
        (tmp_path / "a.md").write_text("# A\n")
        assert "runbooks/" not in tool_description([tmp_path])

    def test_the_tool_carries_the_description_of_its_source_dirs(self, request: pytest.FixtureRequest) -> None:
        if request.config.getoption("--run-e2e"):
            pytest.skip("with --run-e2e the description is built from .env at import, but each test runs without it")
        assert runbook_search.description == tool_description(runbooks.source_dirs())
