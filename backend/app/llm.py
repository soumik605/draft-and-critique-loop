"""Model access. RealLLM and FakeLLM have the same two methods, so the loop never knows which it has:
    generate_sql(system, user) -> (SQLDraft, Usage)
    judge(system, user)        -> (Judgement, Usage)
"""
from __future__ import annotations

from pydantic import BaseModel, Field

from .config import Settings
from .cost import Usage
from .critic.issues import Judgement


class SQLDraft(BaseModel):
    sql: str = Field(description="One read-only SELECT statement, no markdown, no trailing semicolon")
    rationale: str = Field(description="One short sentence on how the query answers the question")


def make_llm(s: Settings):
    return FakeLLM() if s.llm_provider == "fake" else RealLLM(s)


class RealLLM:
    def __init__(self, s: Settings):
        self.s = s
        self.writer = _chat_model(s, s.llm_model)
        self.reviewer = _chat_model(s, s.judge_model or s.llm_model)

    async def generate_sql(self, system: str, user: str) -> tuple[SQLDraft, Usage]:
        parsed, error, usage = await self._ask(self.writer, SQLDraft, system, user)
        if parsed is None:  # let the critic report it instead of crashing the run
            return SQLDraft(sql="", rationale=f"Model output could not be parsed: {error}"), usage
        return parsed, usage

    async def judge(self, system: str, user: str) -> tuple[Judgement, Usage]:
        parsed, error, usage = await self._ask(self.reviewer, Judgement, system, user)
        if parsed is None:
            raise ValueError(f"Judge output could not be parsed: {error}")
        return parsed, usage

    async def _ask(self, model, schema: type[BaseModel], system: str, user: str):
        """Structured output: (parsed object or None, parsing error, token usage)."""
        options = {"include_raw": True}
        if self.s.llm_provider == "openai":
            options["method"] = "function_calling"
        out = await model.with_structured_output(schema, **options).ainvoke([("system", system), ("human", user)])
        return out["parsed"], out.get("parsing_error"), _usage(out["raw"], system + user)


def _chat_model(s: Settings, model: str):
    common = {"model": model, "max_tokens": s.max_output_tokens, "timeout": s.llm_timeout_s, "max_retries": 2}
    if s.temperature is not None:
        common["temperature"] = s.temperature
    if s.llm_provider == "google":
        from langchain_google_genai import ChatGoogleGenerativeAI
        return ChatGoogleGenerativeAI(api_key=s.google_api_key, **common)
    if s.llm_provider == "openai":
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(api_key=s.openai_api_key, **common)
    if s.llm_provider == "anthropic":
        from langchain_anthropic import ChatAnthropic
        return ChatAnthropic(api_key=s.anthropic_api_key, **common)
    raise ValueError(f"Unknown LLM_PROVIDER {s.llm_provider!r}")


def _usage(message, prompt_text: str) -> Usage:
    meta = getattr(message, "usage_metadata", None) or {}
    if meta:
        return Usage(int(meta.get("input_tokens", 0)), int(meta.get("output_tokens", 0)))
    # the provider reported nothing: estimate at ~4 characters per token
    return Usage(len(prompt_text) // 4, len(str(getattr(message, "content", ""))) // 4)


class FakeLLM:
    """LLM_PROVIDER=fake: always drafts the same query and approves it, so the app runs without an API key."""

    async def generate_sql(self, system: str, user: str) -> tuple[SQLDraft, Usage]:
        return SQLDraft(sql="SELECT COUNT(*) AS customers FROM customers", rationale="scripted"), Usage(800, 80)

    async def judge(self, system: str, user: str) -> tuple[Judgement, Usage]:
        return Judgement(issues=[], summary="Looks correct."), Usage(900, 60)
