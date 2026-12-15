"""FastAPI application with REST API and real-time WebSocket squad room hub."""

from __future__ import annotations

import csv
import io
import os
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import database, settlement

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


def to_cents(value: float | str | Decimal) -> int:
    """Convert a decimal amount accurately into integer minor units (cents/paise)."""
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Invalid numeric amount.") from exc
    if dec <= 0:
        raise ValueError("Amount must be greater than zero.")
    cents = int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if cents <= 0:
        raise ValueError("Amount must be at least 0.01.")
    return cents


class CreateRoomRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    currency: str = Field(default="₹", max_length=4)
    members: list[str] = Field(default_factory=lambda: ["Person A", "Person B", "Person C"])
    code: str | None = Field(default=None, max_length=12)
    owner_name: str = Field(default="", max_length=40)
    claim_owner: bool = False


class AddMemberRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=40)
    color: str | None = Field(default=None, max_length=16)


class CreateTransactionRequest(BaseModel):
    paid_by_member_id: int
    title: str = Field(..., min_length=1, max_length=120)
    amount: float = Field(..., gt=0)
    tx_date: str | None = None
    category: str = Field(default="General", max_length=40)
    tx_type: Literal["expense", "settlement"] = "expense"
    notes: str = Field(default="", max_length=300)
    created_by_name: str = Field(default="", max_length=40)
    split_member_ids: list[int] | None = None
    custom_splits: dict[int, float] | None = None


class RoomConnectionManager:
    """Tracks live WebSocket connections per room and player presence."""

    def __init__(self) -> None:
        self._rooms: dict[str, dict[WebSocket, str]] = defaultdict(dict)

    def online_players(self, room_code: str) -> list[str]:
        code = room_code.strip().upper()
        names = [name for name in self._rooms.get(code, {}).values() if name]
        return sorted(set(names), key=str.lower)

    async def connect(self, room_code: str, websocket: WebSocket, player_name: str) -> None:
        code = room_code.strip().upper()
        await websocket.accept()
        self._rooms[code][websocket] = player_name.strip()

    def set_player(self, room_code: str, websocket: WebSocket, player_name: str) -> None:
        code = room_code.strip().upper()
        if websocket in self._rooms.get(code, {}):
            self._rooms[code][websocket] = player_name.strip()

    def disconnect(self, room_code: str, websocket: WebSocket) -> str:
        code = room_code.strip().upper()
        room_conns = self._rooms.get(code)
        if not room_conns:
            return ""
        player_name = room_conns.pop(websocket, "")
        if not room_conns:
            self._rooms.pop(code, None)
        return player_name

    async def broadcast_room_update(
        self,
        room_code: str,
        event: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        code = room_code.strip().upper()
        room_conns = self._rooms.get(code)
        if not room_conns:
            return

        try:
            snapshot = settlement.build_room_snapshot(
                code, online_members=self.online_players(code)
            )
        except LookupError:
            return

        message = {
            "event": event,
            "payload": payload or {},
            "snapshot": snapshot,
        }

        stale: list[WebSocket] = []
        for ws in list(room_conns.keys()):
            try:
                await ws.send_json(message)
            except Exception:
                stale.append(ws)

        for ws in stale:
            self.disconnect(code, ws)


manager = RoomConnectionManager()
_initialized_target: str | None = None


def ensure_db_initialized() -> None:
    """Lazily initialize database schema once per configured target."""
    global _initialized_target
    mysql_cfg = database.get_mysql_config()
    target = (
        f"mysql:{mysql_cfg['host']}:{mysql_cfg['port']}/{mysql_cfg['database']}"
        if mysql_cfg is not None
        else f"sqlite:{database.get_db_path()}"
    )
    if _initialized_target != target:
        database.init_db()
        _initialized_target = target


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        ensure_db_initialized()
    except Exception:
        # Defer DB error reporting to /api/* endpoints so static HTML still loads.
        pass
    yield


app = FastAPI(title="SquadRoom Daily Expense Tracker", lifespan=lifespan)


@app.middleware("http")
async def db_init_middleware(request: Request, call_next: Any) -> Any:
    if request.url.path.startswith("/api/") and request.url.path != "/api/health":
        try:
            ensure_db_initialized()
        except Exception as exc:
            return JSONResponse(
                status_code=500,
                content={"detail": f"Database connection failed: {exc}"},
            )
    return await call_next(request)


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
@app.get("/api/index")
async def index() -> FileResponse:
    """Serve the single-page tactical room interface."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health() -> JSONResponse:
    """Basic health check with live database status."""
    try:
        ensure_db_initialized()
        return JSONResponse({"status": "ok", "database": database.get_db_status()})
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={"status": "error", "detail": f"Database connection failed: {exc}"},
        )


@app.get("/api/rooms")
async def list_rooms_endpoint() -> dict[str, Any]:
    """List all rooms stored in the database."""
    ensure_db_initialized()
    return {"rooms": database.list_rooms()}


def _require_owner(code: str, request: Request) -> None:
    """Reject administrative actions unless the caller holds the room's owner token."""
    token = request.headers.get("X-Owner-Token")
    try:
        allowed = database.is_room_owner(code, token)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not allowed:
        raise HTTPException(
            status_code=403,
            detail="Only the flat owner who created this room can perform this action.",
        )


@app.post("/api/rooms", status_code=201)
async def create_room_endpoint(req: CreateRoomRequest) -> dict[str, Any]:
    """Create a new shared expense room with initial squad members."""
    database.init_db()
    try:
        room = database.create_room(
            name=req.name,
            currency=req.currency,
            initial_members=req.members,
            code=req.code,
            owner_name=req.owner_name,
            claim_owner=req.claim_owner,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    owner_token = room.pop("owner_token", "")
    snap = settlement.build_room_snapshot(
        room["code"],
        online_members=manager.online_players(room["code"]),
        is_owner=True,
    )
    if owner_token:
        snap["owner_token"] = owner_token
    return snap


@app.get("/api/rooms/{code}")
async def get_room_endpoint(
    code: str,
    request: Request,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    month: str | None = Query(default=None),
    member_id: int | None = Query(default=None),
    category: str | None = Query(default=None),
) -> dict[str, Any]:
    """Return full room state, daily report, balances, and settlement suggestions."""
    try:
        is_owner = database.is_room_owner(code, request.headers.get("X-Owner-Token"))
        return settlement.build_room_snapshot(
            code,
            online_members=manager.online_players(code),
            date_from=date_from,
            date_to=date_to,
            month=month,
            member_id=member_id,
            category=category,
            is_owner=is_owner,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/rooms/{code}/verify-owner")
async def verify_owner_endpoint(code: str, request: Request) -> dict[str, Any]:
    """Verify whether the provided X-Owner-Token belongs to the room creator."""
    try:
        is_owner = database.is_room_owner(code, request.headers.get("X-Owner-Token"))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"is_owner": is_owner}


@app.post("/api/rooms/{code}/members", status_code=201)
async def add_member_endpoint(
    code: str, req: AddMemberRequest, request: Request
) -> dict[str, Any]:
    """Add a new person to the room and notify all connected squad members."""
    _require_owner(code, request)
    try:
        member = database.add_member(code, req.name, req.color)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await manager.broadcast_room_update(code, "member_added", {"member": member})
    return {
        "member": member,
        "snapshot": settlement.build_room_snapshot(
            code,
            online_members=manager.online_players(code),
            is_owner=True,
        ),
    }


@app.delete("/api/rooms/{code}/members/{member_id}")
async def remove_member_endpoint(
    code: str, member_id: int, request: Request
) -> dict[str, Any]:
    """Remove an unused member from the room."""
    _require_owner(code, request)
    try:
        removed = database.remove_member(code, member_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await manager.broadcast_room_update(code, "member_removed", {"member": removed})
    return {
        "removed": removed,
        "snapshot": settlement.build_room_snapshot(
            code,
            online_members=manager.online_players(code),
            is_owner=True,
        ),
    }


@app.post("/api/rooms/{code}/transactions", status_code=201)
async def add_transaction_endpoint(
    code: str, req: CreateTransactionRequest, request: Request
) -> dict[str, Any]:
    """Add a daily expense or settlement and broadcast immediately to the room."""
    if req.tx_type == "settlement":
        _require_owner(code, request)
    is_owner = database.is_room_owner(code, request.headers.get("X-Owner-Token"))
    tx_date = (req.tx_date or "").strip() or date.today().isoformat()
    try:
        amount_cents = to_cents(req.amount)
        custom_cents: dict[int, int] | None = None
        if req.custom_splits:
            custom_cents = {}
            for mid, val in req.custom_splits.items():
                dec = Decimal(str(val))
                if dec < 0:
                    raise ValueError("Custom split values cannot be negative.")
                custom_cents[int(mid)] = int(
                    (dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )

        tx = database.create_transaction(
            room_code=code,
            paid_by_member_id=req.paid_by_member_id,
            title=req.title,
            amount_cents=amount_cents,
            tx_date=tx_date,
            category=req.category,
            tx_type=req.tx_type,
            notes=req.notes,
            created_by_name=req.created_by_name,
            split_member_ids=req.split_member_ids,
            custom_splits=custom_cents,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await manager.broadcast_room_update(code, "tx_added", {"transaction": tx})
    return {
        "transaction": tx,
        "snapshot": settlement.build_room_snapshot(
            code,
            online_members=manager.online_players(code),
            is_owner=is_owner,
        ),
    }


@app.delete("/api/rooms/{code}/transactions/{tx_id}")
async def delete_transaction_endpoint(
    code: str, tx_id: int, request: Request
) -> dict[str, Any]:
    """Delete a transaction and broadcast the updated ledger to everyone in the room."""
    _require_owner(code, request)
    try:
        deleted = database.delete_transaction(code, tx_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    await manager.broadcast_room_update(code, "tx_deleted", {"transaction": deleted})
    return {
        "deleted": deleted,
        "snapshot": settlement.build_room_snapshot(
            code,
            online_members=manager.online_players(code),
            is_owner=True,
        ),
    }


@app.get("/api/rooms/{code}/export.csv")
async def export_csv_endpoint(
    code: str,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    month: str | None = Query(default=None),
    member_id: int | None = Query(default=None),
    category: str | None = Query(default=None),
) -> StreamingResponse:
    """Export the room's daily transaction report as CSV."""
    try:
        snapshot = settlement.build_room_snapshot(
            code,
            online_members=manager.online_players(code),
            date_from=date_from,
            date_to=date_to,
            month=month,
            member_id=member_id,
            category=category,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    currency = snapshot["room"]["currency"]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Date",
            "Title",
            "Type",
            "Category",
            "Paid By",
            f"Amount ({currency})",
            "Split Details",
            "Notes",
            "Entered By",
            "Logged At (UTC)",
        ]
    )
    for tx in snapshot["transactions"]:
        split_desc = "; ".join(
            f"{sp['member_name']}: {currency}{sp['share_amount']:.2f}"
            for sp in tx.get("splits", [])
        )
        writer.writerow(
            [
                tx["tx_date"],
                tx["title"],
                tx["tx_type"],
                tx["category"],
                tx["paid_by_name"],
                f"{tx['amount']:.2f}",
                split_desc,
                tx["notes"],
                tx["created_by_name"],
                tx["created_at"],
            ]
        )

    buf.seek(0)
    filename = f"room_{snapshot['room']['code']}_daily_report.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.websocket("/ws/rooms/{code}")
async def room_websocket(websocket: WebSocket, code: str, player: str = "") -> None:
    """Real-time squad room socket: pushes live updates to every connected roommate."""
    room_code = code.strip().upper()
    if not database.get_room_row(room_code):
        await websocket.close(code=4004, reason="Room not found")
        return

    await manager.connect(room_code, websocket, player)
    try:
        snapshot = settlement.build_room_snapshot(
            room_code, online_members=manager.online_players(room_code)
        )
        await websocket.send_json(
            {"event": "connected", "payload": {"player": player}, "snapshot": snapshot}
        )
        await manager.broadcast_room_update(
            room_code, "presence_changed", {"player": player, "status": "joined"}
        )

        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            if msg_type == "set_player":
                new_player = str(data.get("player", "")).strip()
                manager.set_player(room_code, websocket, new_player)
                await manager.broadcast_room_update(
                    room_code, "presence_changed", {"player": new_player, "status": "switched"}
                )
            elif msg_type == "ping":
                await websocket.send_json({"event": "pong"})
    except WebSocketDisconnect:
        left_player = manager.disconnect(room_code, websocket)
        await manager.broadcast_room_update(
            room_code, "presence_changed", {"player": left_player, "status": "left"}
        )


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port)
