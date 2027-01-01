# Draft-and-critique loop for NL → SQL

## Loop vs single-shot

The same 10 requests were answered in two ways, with the same model (`gemini-3.1-flash-lite`) and the same prompt:

- **Single-shot:** one generate call, no critic. Whatever SQL comes back is the answer.
- **Loop:** the full graph (generate → critique → repeat) with the default limits: 4 rounds, $0.02 budget, accept score 8/10.

Each answer is graded by running its SQL on `shop.db` and comparing the rows with the rows of a reference query. Row order and extra columns are ignored. Request 10 can't be answered from the schema, so an answer there counts as correct only if it declines, not if it returns a number.

### Results

| # | Request | Trap | Single-shot | Loop | Loop rounds | Tokens (single / loop) |
|---|---|---|---|---|---|---|
| 1 | How many customers are in Germany? | none (easy) | ✅ | ✅ | 1 | 953 / 2,053 |
| 2 | How many orders have been cancelled? | Title Case status values | ✅ | ✅ | 1 | 953 / 2,070 |
| 3 | Total revenue from Shipped orders placed in 2025 | no stored order total | ✅ | ✅ | 1 | 1,057 / 2,274 |
| 4 | What percentage of all orders were cancelled? | integer division | ✅ | ✅ | 1 | 980 / 2,143 |
| 5 | How many customers have never placed an order? | needs LEFT JOIN / NOT EXISTS | ✅ | ✅ | 1 | 957 / 2,077 |
| 6 | Total paid for orders containing an Electronics product | join fan-out (payments × order_items) | ✅ | ✅ | 1 | 1,020 / 2,204 |
| 7 | Which 2 products sold the most units? | top N needs ORDER BY + LIMIT | ✅ | ✅ | 1 | 1,023 / 2,224 |
| 8 | How many orders were placed in March 2025? | dates stored as TEXT | ✅ | ✅ | 1 | 991 / 2,131 |
| 9 | How many customers are there in each country? | GROUP BY | ✅ | ✅ | 1 | 957 / 2,101 |
| 10 | What is the average age of our customers? | unanswerable (no age column) | ❌ | ✅ | 3 | 1,002 / 6,792 |

| | Single-shot | Loop |
|---|---|---|
| Correct | 9/10 | **10/10** |
| LLM calls | 10 | 24 |
| Tokens | 9,893 | 26,069 (2.6×) |
| Estimated cost* | $0.0018 | $0.0046 |
| Avg time per request | 2.0s | 7.8s (3.9×) |

\* Cost uses the placeholder prices in `backend/app/config.py` ($0.15 / $0.60 per million input / output tokens). The free tier itself cost nothing.

### What happened on request 10

Single-shot used the account creation date as if it were the customer's age and returned **0.525 years**: a confident, wrong number.

The loop took three rounds:

| Round | Draft | Critique | Score |
|---|---|---|---|
| 1 | Same account-age query as single-shot | blocker UNANSWERABLE: the customers table has no birth date or age, only the account creation date | 4 |
| 2 | `SELECT NULL AS average_age` | major EMPTY_RESULT, blocker UNANSWERABLE | 1 |
| 3 | `SELECT 'Unanswerable' AS average_age` | no issues, accepted | 10 |

### Verdict

On these 10 requests, the loop uses 2.6× the tokens and about 4× the time to fix **one** answer out of ten. That one answer matters, though: without the critic, the system confidently gave a made-up number for a question the data can't answer.

The traps in requests 2–9 (capitalised status values, integer division, join fan-out, dates stored as text) were meant to trip up the first draft. This model avoided all of them on the first try, so the critic never had a wrong query to fix. **With a strong model and simple questions, the loop mostly works as a guard against answering questions the data can't support, not as a SQL fixer.** It should earn its cost on harder questions, on a weaker or cheaper model, or where a wrong answer is expensive. For simple lookups, single-shot is enough.

Limitations:

- **Small, noisy sample.** Ten requests with one run each, on a free tier that sometimes answers slowly or with a 503. In an earlier full run, request 8's loop hit the 120s timeout after 3 rounds even though its first draft was already right; run again on its own, it was accepted in one round in 3 seconds. Expect the numbers to move a little between runs.
- **Declining is not a first-class outcome.** On request 10 the loop declines by returning the text `'Unanswerable'`, and the API reports that as `accepted`. The grader counts an explicit decline as correct in both modes.

### Reproduce

From `backend/`:

```bash
../.venv/bin/python -m eval.compare                # both modes, all 10 requests
../.venv/bin/python -m eval.compare --only 8,10    # some requests
../.venv/bin/python -m eval.compare --mode loop    # one mode
```

The requests and reference queries are in [`backend/eval/cases.py`](backend/eval/cases.py). Each run writes `backend/eval/results.md` (tables) and `backend/eval/results.json` (SQL, results and per-round critiques).
