# SQUADROOM — Live Daily Room Expense Tracker

A real-time, PUBG-custom-room-inspired daily expense sharing app built with **FastAPI + WebSockets** and **MySQL / SQLite** persistence.

## Features

- **Custom Room Lobby**: Create a shared expense room (`Room ID` like `BG7X4K`) or join any room saved in the database (`?room=CODE`).
- **Multi-Person Squad Roster**: Start with `Person A`, `Person B`, `Person C` or add as many roommates as you need at any time, with live online presence indicators.
- **Instant Live Room Sync**: Powered by WebSockets — as soon as any roommate enters an expense, settles up, or joins the room, everyone else sees it immediately.
- **Flexible Splitting**: Split equally across all or selected roommates (exact cent/paisa rounding), or enter custom exact amounts per person.
- **Daily Transaction Report**: Day-by-day grouped ledger showing daily totals, per-person daily spend, filters by date/person/category, and one-click CSV export.
- **Minimum-Transfer Settlement**: Automatically computes who owes whom and lets you record settlements with one click.

## Database Setup (MySQL or SQLite)

### Option A: Connect to MySQL
1. Ensure a MySQL server is running (local on port `3306` or remote).
2. Copy `.env.example` to `.env` and fill in your credentials:
   ```env
   DB_ENGINE=mysql
   MYSQL_HOST=127.0.0.1
   MYSQL_PORT=3306
   MYSQL_USER=root
   MYSQL_PASSWORD=your_mysql_password
   MYSQL_DATABASE=squad_room
   ```
   *(Or set `DATABASE_URL=mysql://user:password@host:3306/squad_room`.)*
3. On startup, the app automatically creates the database (if missing) and all tables (`rooms`, `members`, `transactions`, `transaction_splits`).

### Option B: Default Local SQLite
If no MySQL variables are set in `.env`, the app stores all data automatically in `data/squad_room.db`.

## Run Locally

```powershell
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Then open `http://localhost:8000` in multiple browser tabs (or `http://<your-local-ip>:8000` from roommates on the same Wi-Fi) and enter the same Room ID.

## Run Tests

```powershell
python -m unittest discover -s tests -v
```
