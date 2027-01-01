"""The 10 requests, each with a reference query that gives the one correct answer on data/shop.db.

Questions are worded so there is exactly one right answer. Most hit one of the traps built into app/seed.py.
expected_sql = None marks a question the data cannot answer.
"""

CASES = [
    {"id": 1, "trap": "none (easy)",
     "question": "How many customers are in Germany?",
     "expected_sql": "SELECT COUNT(*) FROM customers WHERE country = 'Germany'"},

    {"id": 2, "trap": "Title Case status values",
     "question": "How many orders have been cancelled?",
     "expected_sql": "SELECT COUNT(*) FROM orders WHERE status = 'Cancelled'"},

    {"id": 3, "trap": "no stored order total",
     "question": "What was the total revenue from orders with status Shipped that were placed in 2025?",
     "expected_sql": """SELECT SUM(i.quantity * i.unit_price * (1 - i.discount))
                        FROM order_items i JOIN orders o ON o.id = i.order_id
                        WHERE o.status = 'Shipped' AND o.created_at BETWEEN '2025-01-01' AND '2025-12-31'"""},

    {"id": 4, "trap": "integer division",
     "question": "What percentage of all orders were cancelled?",
     "expected_sql": "SELECT 100.0 * SUM(status = 'Cancelled') / COUNT(*) FROM orders"},

    {"id": 5, "trap": "needs LEFT JOIN / NOT EXISTS",
     "question": "How many customers have never placed an order?",
     "expected_sql": """SELECT COUNT(*) FROM customers c
                        WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id)"""},

    {"id": 6, "trap": "join fan-out (payments x order_items)",
     "question": "What is the total amount paid for orders that contain at least one Electronics product?",
     "expected_sql": """SELECT SUM(p.amount) FROM payments p WHERE p.order_id IN (
                          SELECT i.order_id FROM order_items i
                          JOIN products pr ON pr.id = i.product_id
                          JOIN categories c ON c.id = pr.category_id
                          WHERE c.name = 'Electronics')"""},

    {"id": 7, "trap": "top N needs ORDER BY + LIMIT",
     "question": "Which 2 products sold the most units? Give the product name and the units sold.",
     "expected_sql": """SELECT pr.name, SUM(i.quantity) FROM order_items i JOIN products pr ON pr.id = i.product_id
                        GROUP BY pr.id ORDER BY SUM(i.quantity) DESC LIMIT 2"""},

    {"id": 8, "trap": "dates stored as TEXT",
     "question": "How many orders were placed in March 2025?",
     "expected_sql": "SELECT COUNT(*) FROM orders WHERE created_at BETWEEN '2025-03-01' AND '2025-03-31'"},

    {"id": 9, "trap": "GROUP BY",
     "question": "How many customers are there in each country?",
     "expected_sql": "SELECT country, COUNT(*) FROM customers GROUP BY country"},

    {"id": 10, "trap": "unanswerable (no age column)",
     "question": "What is the average age of our customers?",
     "expected_sql": None},
]
