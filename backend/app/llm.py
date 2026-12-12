"""LLM access (real + fake) and the structured generate prompt.

Both RealLLM and FakeLLM expose the same two async methods, so graph.py never knows which one it has:
    generate_sql(system, user) -> (SQLDraft, Usage)
    judge(system, user)        -> (Judgement, Usage)
"""
from __future__ import annotations

import itertools

from pydantic import BaseModel, Field

from .config import Settings, Usage
from .critic import Judgement


class SQLDraft(BaseModel):
    sql: str = Field(description="One SQLite SELECT statement, no markdown, no trailing semicolon")
    rationale: str = Field(description="One short sentence on how the query answers the question")


# ---------------------------------------------------------------- generate prompt (structured, not a blob)

GENERATE_SYSTEM = """You translate questions into SQL for a SQLite database.
Rules:
- Return exactly ONE read-only SELECT (CTEs allowed). SQLite dialect only.
- Use only tables and columns that exist in the schema.
- String comparisons are case-sensitive: use the exact values stored in the data.
- Dates are ISO TEXT 'YYYY-MM-DD'. Today is {today}.
- For ratios/percentages, avoid integer division (use 100.0 * a / b).
- For "top N"/"most"/"highest", use ORDER BY ... LIMIT N.
- Return only the columns the question asks for, with readable aliases."""


def _one_line(sql: str, n: int = 220) -> str:
    s = " ".join(sql.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def build_generate_prompt(question: str, schema: str, history: list[dict], today: str) -> tuple[str, str]:
    """Round 1: question + schema. Later rounds add sections built from the last critique's structured issues."""
    parts = [f"## Question\n{question}", f"## Schema\n{schema}"]

    if history:
        attempts = []
        for h in history:
            outcome = (f"error: {h['error']}" if h.get("error")
                       else f"ran, {h['row_count']} rows, score {h['score']:.0f}/10")
            attempts.append(f"- Round {h['round']}: `{_one_line(h['sql'])}` -> {outcome}")
        parts.append("## Previous attempts (do NOT repeat these)\n" + "\n".join(attempts))

        last = history[-1]
        must = [i for i in last["issues"] if i["severity"] in ("blocker", "major")]
        should = [i for i in last["issues"] if i["severity"] == "minor"]

        def fmt(i: dict, n: int) -> str:
            loc = f" @ {i['location']}" if i.get("location") else ""
            fix = f"\n   Fix: {i['suggested_fix']}" if i.get("suggested_fix") else ""
            return f"{n}. [{i['code']}{loc}] {i['message']}{fix}"

        if must:
            parts.append("## MUST FIX\n" + "\n".join(fmt(i, n) for n, i in enumerate(must, 1)))
        if should:
            parts.append("## SHOULD FIX\n" + "\n".join(fmt(i, n) for n, i in enumerate(should, 1)))
        if last.get("hints"):
            parts.append("## Facts from the database\n" + "\n".join(f"- {h}" for h in last["hints"]))
        if last.get("exec_ok"):
            parts.append("## Keep\nThe last query ran. Keep what is correct; change only what the issues require.")

    parts.append("Write the corrected SQL now." if history else "Write the SQL now.")
    return GENERATE_SYSTEM.format(today=today), "\n\n".join(parts)


# ---------------------------------------------------------------- real LLM

def _usage_from_message(msg, fallback_text: str = "") -> Usage:
    meta = getattr(msg, "usage_metadata", None) or {}
    if meta:
        return Usage(int(meta.get("input_tokens", 0)), int(meta.get("output_tokens", 0)))
    return Usage(len(fallback_text) // 4, len(str(getattr(msg, "content", ""))) // 4)  # rough estimate


class RealLLM:
    def __init__(self, s: Settings):
        self.s = s
        self.gen = self._make(s.llm_model)
        self.critic = self._make(s.judge_model or s.llm_model)

    def _make(self, model: str):
        s = self.s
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

    async def _structured(self, model, schema: type[BaseModel], system: str, user: str):
        kwargs = {"include_raw": True}
        if self.s.llm_provider == "openai":
            kwargs["method"] = "function_calling"
        runnable = model.with_structured_output(schema, **kwargs)
        out = await runnable.ainvoke([("system", system), ("human", user)])
        usage = _usage_from_message(out["raw"], system + user)
        return out["parsed"], out.get("parsing_error"), usage

    async def generate_sql(self, system: str, user: str) -> tuple[SQLDraft, Usage]:
        parsed, err, usage = await self._structured(self.gen, SQLDraft, system, user)
        if parsed is None:  # let the critic report it instead of crashing the run
            return SQLDraft(sql="", rationale=f"Model output could not be parsed: {err}"), usage
        return parsed, usage

    async def judge(self, system: str, user: str) -> tuple[Judgement, Usage]:
        parsed, err, usage = await self._structured(self.critic, Judgement, system, user)
        if parsed is None:
            raise ValueError(f"Judge output could not be parsed: {err}")
        return parsed, usage


# ---------------------------------------------------------------- fake LLM (tests, CI, offline demo)

class FakeLLM:
    """Scripted LLM. Returns the next SQL / judgement each call; repeats the last one when exhausted."""

    def __init__(self, sqls: list[str] | None = None, judgements: list[Judgement] | None = None,
                 gen_tokens: tuple[int, int] = (800, 80), judge_tokens: tuple[int, int] = (900, 60)):
        self.sqls = sqls or ["SELECT COUNT(*) AS customers FROM customers"]
        self.judgements = judgements or [Judgement(issues=[], summary="Looks correct.")]
        self.gen_tokens, self.judge_tokens = gen_tokens, judge_tokens
        self._sql_iter = itertools.chain(self.sqls, itertools.repeat(self.sqls[-1]))
        self._judge_iter = itertools.chain(self.judgements, itertools.repeat(self.judgements[-1]))
        self.prompts: list[str] = []  # every generate prompt, so tests can assert on feedback

    async def generate_sql(self, system: str, user: str) -> tuple[SQLDraft, Usage]:
        self.prompts.append(user)
        return SQLDraft(sql=next(self._sql_iter), rationale="scripted"), Usage(*self.gen_tokens)

    async def judge(self, system: str, user: str) -> tuple[Judgement, Usage]:
        return next(self._judge_iter), Usage(*self.judge_tokens)


def make_llm(s: Settings):
    return FakeLLM() if s.llm_provider == "fake" else RealLLM(s)