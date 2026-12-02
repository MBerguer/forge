# Expense tracker API

An HTTP API to track personal expenses.

- CRUD for expenses: amount (cents, integer > 0), currency (ARS or USD), category, note, date (YYYY-MM-DD).
- GET /api/expenses filters by category and by date range (from, to), with pagination.
- GET /api/summary?month=YYYY-MM returns the total per category and per currency for that month.
- Validation errors return 400 with {"ok": false, "error": {"code", "message"}}. Unknown ids return 404.
- Data lives in SQLite.
