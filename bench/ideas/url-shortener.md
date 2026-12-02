# URL shortener API

An HTTP API that shortens links.

- POST /api/links with {"url": "..."} returns {"code": "...", "short_url": "..."}. Invalid URLs return 400.
- GET /{code} redirects with 302 to the original URL and counts the click. Unknown codes return 404.
- GET /api/links/{code}/stats returns {"url", "clicks", "created_at"}.
- GET /api/links lists links, newest first, with ?limit and ?offset.
- Data lives in SQLite.
