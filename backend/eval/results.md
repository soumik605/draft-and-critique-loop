Model: `gemini-3.1-flash-lite` · loop limits: MAX_ROUNDS and BUDGET_USD from config

| # | Request | Trap | Single-shot | Loop | Loop rounds | Loop stop reason |
|---|---|---|---|---|---|---|
| 1 | How many customers are in Germany? | none (easy) | ✅ | ✅ | 1 | accepted |
| 2 | How many orders have been cancelled? | Title Case status values | ✅ | ✅ | 1 | accepted |
| 3 | What was the total revenue from orders with status Shipped that were placed in 2025? | no stored order total | ✅ | ✅ | 1 | accepted |
| 4 | What percentage of all orders were cancelled? | integer division | ✅ | ✅ | 1 | accepted |
| 5 | How many customers have never placed an order? | needs LEFT JOIN / NOT EXISTS | ✅ | ✅ | 1 | accepted |
| 6 | What is the total amount paid for orders that contain at least one Electronics product? | join fan-out (payments x order_items) | ✅ | ✅ | 1 | accepted |
| 7 | Which 2 products sold the most units? Give the product name and the units sold. | top N needs ORDER BY + LIMIT | ✅ | ✅ | 1 | accepted |
| 8 | How many orders were placed in March 2025? | dates stored as TEXT | ✅ | ✅ | 1 | accepted |
| 9 | How many customers are there in each country? | GROUP BY | ✅ | ✅ | 1 | accepted |
| 10 | What is the average age of our customers? | unanswerable (no age column) | ❌ | ✅ | 3 | accepted |

| | Single-shot | Loop |
|---|---|---|
| Correct | 9/10 | 10/10 |
| LLM calls | 10 | 24 |
| Tokens | 9,893 | 26,069 |
| Estimated cost | $0.0018 | $0.0046 |
| Avg time per request | 2.0s | 7.8s |
