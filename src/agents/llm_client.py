from langchain_openai import ChatOpenAI
from src.config import (
    OPENROUTER_API_KEY, OPENROUTER_BASE_URL,
    LLM_MODELS as MODELS, DEFAULT_LLM_MODEL,
)


def get_llm(
    node: str,
    temperature: float = 0.1,
    max_tokens: int = 1024
):
    """
    Get a configured LLM for a given agent node.
    Uses OpenRouter with DeepSeek V4 Flash.

    Args:
        node: one of decomposer, critic, reformulator, synthesizer, verifier
        temperature: sampling temperature
        max_tokens: max output tokens
    """
    if not OPENROUTER_API_KEY:
        raise ValueError("OPENROUTER_API_KEY not found in .env")

    model = MODELS.get(node, DEFAULT_LLM_MODEL)

    return ChatOpenAI(
        api_key=OPENROUTER_API_KEY,
        base_url=OPENROUTER_BASE_URL,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens
    )