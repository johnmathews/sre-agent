"""LangChain tool for retrieving relevant runbook content via RAG."""

import logging
from pathlib import Path

from chromadb.errors import NotFoundError
from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_core.tools import ToolException, tool  # pyright: ignore[reportUnknownVariableType]
from pydantic import BaseModel, Field

from src.agent.retrieval.embeddings import load_vector_store, source_dirs

logger = logging.getLogger(__name__)

DEFAULT_K = 4
MAX_K = 10


class RunbookSearchInput(BaseModel):
    """Input for searching the runbook knowledge base."""

    query: str = Field(
        description=(
            "A natural language search query describing the operational topic, "
            "service, or procedure to look up. Examples: 'restart DNS stack', "
            "'NFS mount troubleshooting', 'UPS battery low', 'quiet hours containers'."
        ),
    )
    num_results: int = Field(
        default=DEFAULT_K,
        ge=1,
        le=MAX_K,
        description=f"Number of relevant chunks to retrieve (1-{MAX_K}, default {DEFAULT_K}).",
    )


TOOL_PURPOSE = (
    "Search the operational runbook knowledge base for homelab procedures, "
    "troubleshooting steps, architecture details, and service documentation. "
    "Use this when the user asks about how to fix something, how a service works, "
    "what the architecture of a component is, or operational procedures."
)
TOOL_SCOPE = (
    "Returns relevant text chunks with source metadata. This searches static "
    "documentation — for live system state, use the Prometheus or Grafana tools instead."
)
REBUILD_HINT = "the 'Rebuilding the Chroma vector store' runbook says how to rebuild it"


def _document_title(path: Path) -> str:
    """The title the loader gives a document: its first H1, else its file name without the extension."""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return path.stem


def indexed_titles(dirs: list[Path]) -> list[str]:
    """The title of each markdown file the index is built from, in the loader's order. Unreadable files are skipped."""
    titles: list[str] = []
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            try:
                titles.append(_document_title(path))
            except (OSError, UnicodeDecodeError) as e:
                logger.warning("Cannot read %s for the runbook_search description: %s", path, e)
    return titles


def tool_description(dirs: list[Path]) -> str:
    """The tool's description, listing the documents in ``dirs``: the sources the index is built and kept from.

    Read from the files rather than the store, because /mcp registers its tools before the startup check builds an
    absent index, and the check loop rebuilds the index whenever these files change.
    """
    titles = indexed_titles(dirs)
    if titles:
        covered = f"The index holds {len(titles)} documents: " + "; ".join(titles) + "."
    else:
        covered = "No documents were found to index on this server, so searches will fail until some are added."
    return f"{TOOL_PURPOSE}\n\n{covered}\n\n{TOOL_SCOPE}"


def _search(query: str, k: int) -> tuple[Chroma, list[tuple[Document, float]]]:
    """Open the live index and search it, retrying once when a rebuild swapped the collection out mid-search."""
    try:
        store = load_vector_store()
        return store, store.similarity_search_with_relevance_scores(query, k=k)
    except NotFoundError:
        # A rebuild swapped in a new collection and deleted the one this search had opened. Reopening reads
        # the manifest again, which names the new one.
        logger.info("Runbook collection was swapped out mid-search; retrying once")
        store = load_vector_store()
        return store, store.similarity_search_with_relevance_scores(query, k=k)


@tool("runbook_search", args_schema=RunbookSearchInput)
def runbook_search(query: str, num_results: int = DEFAULT_K) -> str:
    """Search runbooks for relevant operational information. See tool_description()."""
    logger.info("Searching runbooks for: %s (k=%d)", query, num_results)

    try:
        store, results = _search(query, num_results)
    except NotFoundError as e:
        logger.warning("Runbook search found no index: %s", e)
        raise ToolException(
            "Runbook search failed: the runbook index is not built yet. The server builds it at startup and "
            f"whenever the runbooks change; {REBUILD_HINT}."
        ) from e
    except Exception as e:
        logger.exception("Runbook search failed")
        raise ToolException(
            f"Runbook search failed ({type(e).__name__}): {e}. "
            "Likely causes: a permission error on the persist directory, the embeddings API refusing the call, "
            f"or a chromadb version mismatch; {REBUILD_HINT}."
        ) from e

    if not results:
        try:
            empty = not store.get(limit=1)["ids"]
        except Exception as e:
            logger.exception("Counting the runbook index failed")
            raise ToolException(f"Runbook search failed ({type(e).__name__}): {e}.") from e
        if empty:
            raise ToolException(f"Runbook search failed: the runbook index is empty; {REBUILD_HINT}.")
        return (
            "No relevant runbook content found for this query. "
            "Try rephrasing or check if the topic is covered in the runbooks."
        )

    lines: list[str] = [f"Found {len(results)} relevant runbook chunk(s):\n"]

    for doc, score in results:
        source = doc.metadata.get("source", "unknown")
        title = doc.metadata.get("title", "")
        section = doc.metadata.get("section", "")

        header = f"[{source}]"
        if title:
            header += f" {title}"
        if section:
            header += f" > {section}"
        header += f" (relevance: {score:.2f})"

        lines.append(f"---\n{header}\n\n{doc.page_content}\n")

    return "\n".join(lines)


runbook_search.description = tool_description(source_dirs())
runbook_search.handle_tool_error = True
