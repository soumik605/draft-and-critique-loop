"""The critic: decides whether a drafted query is right, and what to fix if not.

One critique (see graph.py) runs, in order:
    guard + run  ->  checks.execution_issue / checks.result_checks  ->  judge.llm_judge
    ->  scoring.score_and_accept  ->  hints.enrich_hints
`accept` is decided in code, never by the LLM alone: a query that fails to run can never be accepted.
"""
