"""API pública de proveedores, prompts y chunking semántico del MVP."""

from synthdb.semantic.llm.chunking import (
    PromptBudgetExceeded,
    SchemaAnalysisResult,
    SchemaChunk,
    analyze_schema,
    build_schema_chunks,
    chunk_schema,
    estimate_prompt_tokens,
    merge_chunk_proposals,
)
from synthdb.semantic.llm.ollama import OllamaProvider
from synthdb.semantic.llm.openai_compat import OpenAICompatProvider
from synthdb.semantic.llm.prompts import PROMPT_VERSION, build_prompt
from synthdb.semantic.llm.provider import (
    LLMProvider,
    ProviderError,
    ProviderResponse,
    ProviderTimeout,
    ProviderUnavailable,
    SchemaViolation,
    analyze_with_retries,
)

__all__ = [
    "LLMProvider",
    "OllamaProvider",
    "OpenAICompatProvider",
    "PROMPT_VERSION",
    "PromptBudgetExceeded",
    "ProviderError",
    "ProviderResponse",
    "ProviderTimeout",
    "ProviderUnavailable",
    "SchemaAnalysisResult",
    "SchemaChunk",
    "SchemaViolation",
    "analyze_schema",
    "analyze_with_retries",
    "build_prompt",
    "build_schema_chunks",
    "chunk_schema",
    "estimate_prompt_tokens",
    "merge_chunk_proposals",
]
