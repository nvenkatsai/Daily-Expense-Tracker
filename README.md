-- Active: 1797223154734@@127.0.0.1@3306@squad_room
# Daily Expense Tracker (DET)

A real-time daily expense sharing app built with **FastAPI + WebSockets** and **MySQL / SQLite** persistence.

## Project Structure

```text
Daily Tracker/
├── api/
│   └── index.py           # Vercel serverless ASGI entrypoint
├── app/
│   ├── __init__.py
│   ├── database.py        # Dual MySQL (PyMySQL) & SQLite persistence layer
│   ├── main.py            # FastAPI routes, WebSocket room hub, static serving
│   └── settlement.py      # Balance calculation, settlements, daily report grouping
├── static/
│   ├── index.html         # SquadRoom Lobby & Room Arena UI
│   ├── styles.css         # Tactical dark theme styling
│   └── app.js             # Live WebSocket sync + auto-polling fallback
├── tests/
│   ├── __init__.py
│   └── test_app.py        # API, split math, DB, WebSocket, and serverless tests
├── .env.example           # Sample MySQL / environment configuration
├── .gitignore
├── README.md
├── requirements.txt
└── vercel.json            # Vercel rewrites & function bundle config
```

## Features

- **Custom Room Lobby**: Create a shared expense room (`Room ID` like `BG7X4K`) or join any saved room (`?room=CODE`).
- **Multi-Person Squad Roster**: Start with `Person A`, `Person B`, `Person C` or add roommates anytime, with live online presence indicators.
- **Instant Live Room Sync**: Automatic live polling on Vercel serverless (plus real-time WebSockets when running locally).
- **Flexible Splitting**: Split equally across all or selected roommates (exact cent/paisa rounding), or enter custom exact amounts per person.
- **Daily Transaction Report**: Day-by-day grouped ledger showing daily totals, per-person daily spend, filters by date/person/category, and one-click CSV export.
- **Minimum-Transfer Settlement**: Automatically computes who owes whom and lets you record settlements with one click.

## Database Setup (MySQL or SQLite)

### Option A: Connect to MySQL
1. Ensure a MySQL/TiDB server is running (local on port `3306` or remote cloud DB).
2. Copy `.env.example` to `.env` and set your credentials (`MYSQL_HOST` / `MYSQL_PORT` / `MYSQL_USER` / `MYSQL_PASSWORD` / `MYSQL_DATABASE`, or `DATABASE_URL` / `MYSQL_URL`).
3. On startup, the app automatically creates the database (if missing) and all tables (`rooms`, `members`, `transactions`, `transaction_splits`).

### Option B: Default Local SQLite
If no MySQL variables are set, the app stores all data automatically in `data/squad_room.db` (or `/tmp/squad_room.db` on read-only serverless hosts).

## Run Locally

```powershell
python app/main.py
```

Or run Uvicorn directly (use `--port 8001` if port `8000` is already in use on your machine):

```powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001
```

Then open the printed URL (e.g. `http://127.0.0.1:8000` or `http://127.0.0.1:8001`). Set `HOST=0.0.0.0` (or `--host 0.0.0.0`) if sharing with roommates on the same Wi-Fi via `http://<your-ip>:<port>`, and always open `http://localhost:<port>` in your browser rather than `0.0.0.0`.

## Run Tests

```powershell
python -m unittest discover -s tests -v
```
