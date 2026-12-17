"""FastAPI application with REST API and real-time WebSocket squad room hub."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import socket
import sys
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import database, settlement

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
    require_approval: bool = False


class JoinRequestBody(BaseModel):
    device_id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=40)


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


class UpdateNotepadRequest(BaseModel):
    notepad: str = Field(default="", max_length=2000)
    updated_by: str = Field(default="", max_length=40)


class UpdateBudgetRequest(BaseModel):
    monthly_budget: float = Field(..., ge=0)


class CreatePersonalEntryRequest(BaseModel):
    friend_name: str = Field(..., min_length=1, max_length=60)
    direction: Literal["gave", "received"] = "gave"
    title: str = Field(default="Personal payment", max_length=120)
    amount: float = Field(..., gt=0)
    entry_date: str | None = None


class UpdateTransactionRequest(BaseModel):
    paid_by_member_id: int
    title: str = Field(..., min_length=1, max_length=120)
    amount: float = Field(..., gt=0)
    tx_date: str | None = None
    category: str = Field(default="General", max_length=40)
    notes: str = Field(default="", max_length=300)
    split_member_ids: list[int] | None = None


class RoomConnectionManager:
    """Tracks live WebSocket connections per room, player presence, and auth metadata."""

    def __init__(self) -> None:
        self._rooms: dict[str, dict[WebSocket, str]] = defaultdict(dict)
        self._meta: dict[str, dict[WebSocket, tuple[str, bool]]] = defaultdict(dict)

    def has_connections(self, room_code: str) -> bool:
        return bool(self._rooms.get(room_code.strip().upper()))

    def online_players(self, room_code: str) -> list[str]:
        code = room_code.strip().upper()
        names = [name for name in self._rooms.get(code, {}).values() if name]
        return sorted(set(names), key=str.lower)

    async def connect(
        self,
        room_code: str,
        websocket: WebSocket,
        player_name: str,
        device_id: str = "",
        is_owner: bool = False,
    ) -> None:
        code = room_code.strip().upper()
        await websocket.accept()
        self._rooms[code][websocket] = player_name.strip()
        self._meta[code][websocket] = (device_id.strip(), is_owner)

    def set_player(self, room_code: str, websocket: WebSocket, player_name: str) -> None:
        code = room_code.strip().upper()
        if websocket in self._rooms.get(code, {}):
            self._rooms[code][websocket] = player_name.strip()

    def disconnect(self, room_code: str, websocket: WebSocket) -> str:
        code = room_code.strip().upper()
        room_conns = self._rooms.get(code)
        meta_conns = self._meta.get(code)
        if meta_conns is not None:
            meta_conns.pop(websocket, None)
            if not meta_conns:
                self._meta.pop(code, None)
        if not room_conns:
            return ""
        player_name = room_conns.pop(websocket, "")
        if not room_conns:
            self._rooms.pop(code, None)
        return player_name

    async def disconnect_devices(self, room_code: str, device_ids: list[str] | set[str]) -> None:
        """Close active non-owner WebSocket connections whose device access was revoked."""
        targets = {d.strip() for d in device_ids if d and d.strip()}
        if not targets:
            return
        code = room_code.strip().upper()
        meta_conns = self._meta.get(code)
        if not meta_conns:
            return
        to_close = [
            ws
            for ws, (dev_id, is_owner) in list(meta_conns.items())
            if not is_owner and dev_id in targets
        ]
        for ws in to_close:
            self.disconnect(code, ws)
            try:
                await ws.close(code=4403, reason="Access revoked")
            except Exception:
                pass

    async def broadcast_room_update(
        self,
        room_code: str,
        event: str,
        payload: dict[str, Any] | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        code = room_code.strip().upper()
        room_conns = self._rooms.get(code)
        if not room_conns:
            return None

        if snapshot is None:
            try:
                snapshot = settlement.build_room_snapshot(
                    code, online_members=self.online_players(code)
                )
            except LookupError:
                return None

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

        return snapshot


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
    # Serverless-friendly lifespan: never block cold starts with DB DDL.
    yield


class _RequestScopeMiddleware:
    """Pure ASGI middleware to share one DB connection across queries in an API call."""

    def __init__(self, app_asgi: Any) -> None:
        self.app = app_asgi

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and str(scope.get("path", "")).startswith("/api/"):
            with database.request_connection_scope():
                await self.app(scope, receive, send)
            return
        await self.app(scope, receive, send)


app = FastAPI(title="Daily Expense Tracker (DET)", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(_RequestScopeMiddleware)


def _run_with_schema_retry(fn: Any) -> Any:
    """Execute a read/idempotent DB operation, initializing schema only if missing."""
    try:
        return fn()
    except Exception as exc:
        if database.is_missing_schema_error(exc):
            ensure_db_initialized()
            return fn()
        raise


def _db_target_label() -> str:
    mysql_cfg = database.get_mysql_config()
    if mysql_cfg is not None:
        return f"{mysql_cfg['host']}:{mysql_cfg['port']}/{mysql_cfg['database']} ssl={bool(mysql_cfg.get('ssl'))}"
    return f"sqlite:{database.get_db_path()}"


@app.exception_handler(Exception)
async def api_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Return structured JSON errors for /api/* instead of opaque plain-text 500s."""
    return JSONResponse(
        status_code=500,
        content={"detail": f"Server error ({_db_target_label()}): {exc}"},
    )


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
@app.get("/api/index")
async def index() -> FileResponse:
    """Serve the single-page tactical room interface."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> JSONResponse:
    """Basic health check with live database status."""
    try:
        ensure_db_initialized()
        return JSONResponse({"status": "ok", "database": database.get_db_status()})
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "detail": f"Database connection failed ({_db_target_label()}): {exc}",
            },
        )


def _parse_owner_tokens_header(request: Request) -> dict[str, str]:
    """Parse optional X-Owner-Tokens JSON map ({room_code: token}) from request headers."""
    raw = (request.headers.get("X-Owner-Tokens") or "").strip()
    tokens: dict[str, str] = {}
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if isinstance(k, str) and isinstance(v, str) and v.strip():
                        tokens[k.strip().upper()] = v.strip()
        except ValueError:
            pass
    return tokens


def _parse_joined_rooms_header(request: Request) -> set[str]:
    """Parse optional X-Joined-Rooms JSON list or comma-separated room codes."""
    raw = (request.headers.get("X-Joined-Rooms") or "").strip()
    codes: set[str] = set()
    if not raw:
        return codes
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, str) and item.strip():
                    codes.add(item.strip().upper()[:16])
            return codes
    except ValueError:
        pass
    for part in raw.split(","):
        cleaned = part.strip().upper()[:16]
        if cleaned:
            codes.add(cleaned)
    return codes


@app.get("/api/rooms")
def list_rooms_endpoint(request: Request) -> dict[str, Any]:
    """List rooms visible to the caller (owned, approved, or previously joined by code/link)."""
    device_id = (request.headers.get("X-Device-Id") or "").strip()[:64]
    single_owner_token = (request.headers.get("X-Owner-Token") or "").strip()
    owner_tokens = _parse_owner_tokens_header(request)
    joined_codes = _parse_joined_rooms_header(request)
    try:
        return {
            "rooms": _run_with_schema_retry(
                lambda: database.list_rooms(
                    device_id=device_id,
                    owner_tokens=owner_tokens,
                    single_owner_token=single_owner_token,
                    joined_codes=joined_codes,
                )
            )
        }
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Database connection failed ({_db_target_label()}): {exc}",
        ) from exc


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


def _check_room_access(
    code: str, request: Request
) -> tuple[dict[str, Any], bool, JSONResponse | None]:
    """Verify owner or 1st-time-approved device access if the room requires approval."""
    room, is_owner = database.get_room_with_owner_check(
        code, request.headers.get("X-Owner-Token")
    )
    if not room:
        raise LookupError(f"Room '{code}' not found.")
    if is_owner or not room.get("require_approval"):
        return room, is_owner, None
    device_id = (request.headers.get("X-Device-Id") or "").strip()
    status = database.get_device_access_status(code, device_id)
    if status == "approved":
        return room, False, None
    return room, False, JSONResponse(
        status_code=403,
        content={
            "detail": "Admin approval required to enter this flat.",
            "access_status": status,
            "room_code": room["code"],
            "room_name": room["name"],
        },
    )


def _public_join_request(req_row: dict[str, Any]) -> dict[str, Any]:
    """Strip sensitive device_id from join request objects before returning or broadcasting."""
    return {k: v for k, v in req_row.items() if k != "device_id"}


def _broadcast_view_of_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """Derive a safe broadcast snapshot (hiding owner-only join requests when locked)."""
    room = snap["room"]
    if not room.get("has_owner_lock") or not room.get("is_owner"):
        return snap
    public_snap = dict(snap)
    room_copy = dict(room)
    room_copy["is_owner"] = False
    public_snap["room"] = room_copy
    public_snap["join_requests"] = []
    return public_snap


@app.post("/api/rooms", status_code=201)
def create_room_endpoint(req: CreateRoomRequest) -> dict[str, Any]:
    """Create a new shared expense room with initial squad members."""
    ensure_db_initialized()
    try:
        room = database.create_room(
            name=req.name,
            currency=req.currency,
            initial_members=req.members,
            code=req.code,
            owner_name=req.owner_name,
            claim_owner=req.claim_owner,
            require_approval=req.require_approval,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    owner_token = room.pop("owner_token", "")
    snap = settlement.build_room_snapshot(
        room["code"],
        online_members=manager.online_players(room["code"]),
        is_owner=True,
        room=room,
        all_transactions=[],
    )
    if owner_token:
        snap["owner_token"] = owner_token
    return snap


@app.get("/api/rooms/{code}")
def get_room_endpoint(
    code: str,
    request: Request,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    month: str | None = Query(default=None),
    member_id: int | None = Query(default=None),
    category: str | None = Query(default=None),
) -> Any:
    """Return full room state, daily report, balances, and settlement suggestions."""
    def _load() -> Any:
        room, is_owner, denied = _check_room_access(code, request)
        if denied is not None:
            return denied
        return settlement.build_room_snapshot(
            code,
            online_members=manager.online_players(code),
            date_from=date_from,
            date_to=date_to,
            month=month,
            member_id=member_id,
            category=category,
            is_owner=is_owner,
            room=room,
        )

    try:
        return _run_with_schema_retry(_load)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/rooms/{code}/join-requests", status_code=201)
async def request_join_endpoint(code: str, req: JoinRequestBody) -> dict[str, Any]:
    """Submit a 1st-time join approval request for admin review."""
    try:
        join_req = await asyncio.to_thread(
            _run_with_schema_retry,
            lambda: database.request_room_access(code, req.device_id, req.name),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    safe_req = _public_join_request(join_req)
    if manager.has_connections(code):
        ws_snap = await asyncio.to_thread(
            settlement.build_room_snapshot,
            code,
            manager.online_players(code),
        )
        await manager.broadcast_room_update(
            code, "join_request_updated", {"request": safe_req}, snapshot=ws_snap
        )
    return {"request": safe_req, "access_status": join_req["status"]}


@app.post("/api/rooms/{code}/join-requests/{req_id}/approve")
async def approve_join_endpoint(
    code: str, req_id: int, request: Request
) -> dict[str, Any]:
    """Approve a roommate's 1st-time join request (admin only)."""
    def _work() -> tuple[dict[str, Any], dict[str, Any]]:
        _require_owner(code, request)
        updated = database.decide_room_access(code, req_id, approve=True)
        snap = settlement.build_room_snapshot(
            code, online_members=manager.online_players(code), is_owner=True
        )
        return updated, snap

    try:
        updated, snap = await asyncio.to_thread(_run_with_schema_retry, _work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    safe_req = _public_join_request(updated)
    if manager.has_connections(code):
        await manager.broadcast_room_update(
            code,
            "join_request_approved",
            {"request": safe_req},
            snapshot=_broadcast_view_of_snapshot(snap),
        )
    return {"request": safe_req, "snapshot": snap}


@app.post("/api/rooms/{code}/join-requests/{req_id}/reject")
async def reject_join_endpoint(
    code: str, req_id: int, request: Request
) -> dict[str, Any]:
    """Reject or revoke a roommate's join access (admin only)."""
    def _work() -> tuple[dict[str, Any], dict[str, Any]]:
        _require_owner(code, request)
        updated = database.decide_room_access(code, req_id, approve=False)
        snap = settlement.build_room_snapshot(
            code, online_members=manager.online_players(code), is_owner=True
        )
        return updated, snap

    try:
        updated, snap = await asyncio.to_thread(_run_with_schema_retry, _work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    revoked_device = str(updated.get("device_id") or "").strip()
    if revoked_device:
        await manager.disconnect_devices(code, [revoked_device])

    safe_req = _public_join_request(updated)
    if manager.has_connections(code):
        await manager.broadcast_room_update(
            code,
            "join_request_rejected",
            {"request": safe_req},
            snapshot=_broadcast_view_of_snapshot(snap),
        )
    return {"request": safe_req, "snapshot": snap}


@app.post("/api/rooms/{code}/verify-owner")
def verify_owner_endpoint(code: str, request: Request) -> dict[str, Any]:
    """Verify whether the provided X-Owner-Token belongs to the room creator."""
    try:
        is_owner = _run_with_schema_retry(
            lambda: database.is_room_owner(code, request.headers.get("X-Owner-Token"))
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"is_owner": is_owner}


@app.post("/api/rooms/{code}/members", status_code=201)
async def add_member_endpoint(
    code: str, req: AddMemberRequest, request: Request
) -> dict[str, Any]:
    """Add a new person to the room and notify all connected squad members."""
    lite = request.headers.get("X-Lite-Response") == "1" and not manager.has_connections(code)

    def _work() -> tuple[dict[str, Any], dict[str, Any] | None]:
        _require_owner(code, request)
        member = database.add_member(code, req.name, req.color)
        snap = (
            None
            if lite
            else settlement.build_room_snapshot(
                code, online_members=manager.online_players(code), is_owner=True
            )
        )
        return member, snap

    try:
        member, snap = await asyncio.to_thread(_run_with_schema_retry, _work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if snap is not None and manager.has_connections(code):
        await manager.broadcast_room_update(
            code,
            "member_added",
            {"member": member},
            snapshot=_broadcast_view_of_snapshot(snap),
        )
    if snap is None:
        return {"member": member}
    return {"member": member, "snapshot": snap}


@app.delete("/api/rooms/{code}/members/{member_id}")
async def remove_member_endpoint(
    code: str,
    member_id: int,
    request: Request,
    force: bool = Query(default=False),
) -> dict[str, Any]:
    """Remove a member from the room (admin only; force=True cascades entries)."""
    lite = request.headers.get("X-Lite-Response") == "1" and not manager.has_connections(code)

    def _work() -> tuple[dict[str, Any], dict[str, Any] | None]:
        _require_owner(code, request)
        removed = database.remove_member(code, member_id, force=force)
        snap = (
            None
            if lite
            else settlement.build_room_snapshot(
                code, online_members=manager.online_players(code), is_owner=True
            )
        )
        return removed, snap

    try:
        removed, snap = await asyncio.to_thread(_run_with_schema_retry, _work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    revoked_devices = removed.pop("_revoked_device_ids", [])
    if revoked_devices:
        await manager.disconnect_devices(code, revoked_devices)

    if snap is not None and manager.has_connections(code):
        await manager.broadcast_room_update(
            code,
            "member_removed",
            {"member": removed},
            snapshot=_broadcast_view_of_snapshot(snap),
        )
    if snap is None:
        return {"removed": removed}
    return {"removed": removed, "snapshot": snap}


@app.put("/api/rooms/{code}/notepad")
async def update_notepad_endpoint(
    code: str, req: UpdateNotepadRequest, request: Request
) -> Any:
    """Update the shared room notepad and broadcast changes to connected roommates."""
    lite = request.headers.get("X-Lite-Response") == "1" and not manager.has_connections(code)

    def _work() -> tuple[dict[str, Any] | None, dict[str, Any] | None, JSONResponse | None]:
        room, is_owner, denied = _check_room_access(code, request)
        if denied is not None:
            return None, None, denied
        updated = database.update_room_notepad(
            room_code=code,
            notepad=req.notepad,
            updated_by=req.updated_by,
        )
        room_updated = dict(room)
        room_updated["notepad"] = updated["notepad"]
        room_updated["notepad_updated_by"] = updated["notepad_updated_by"]
        room_updated["notepad_updated_at"] = updated["notepad_updated_at"]
        snap = (
            None
            if lite
            else settlement.build_room_snapshot(
                code,
                online_members=manager.online_players(code),
                is_owner=is_owner,
                room=room_updated,
            )
        )
        return updated, snap, None

    try:
        updated, snap, denied = await asyncio.to_thread(_run_with_schema_retry, _work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if denied is not None:
        return denied
    assert updated is not None

    if snap is not None and manager.has_connections(code):
        await manager.broadcast_room_update(
            code,
            "notepad_updated",
            {"notepad": updated},
            snapshot=_broadcast_view_of_snapshot(snap),
        )
    if snap is None:
        return {"notepad": updated}
    return {"notepad": updated, "snapshot": snap}


@app.put("/api/rooms/{code}/budget")
async def update_budget_endpoint(
    code: str, req: UpdateBudgetRequest, request: Request
) -> Any:
    """Update the room's monthly spending budget target and broadcast to roommates."""
    try:
        budget_cents = (
            0
            if req.monthly_budget == 0
            else int((Decimal(str(req.monthly_budget)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        )
    except (InvalidOperation, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid monthly budget amount.") from exc

    lite = request.headers.get("X-Lite-Response") == "1" and not manager.has_connections(code)

    def _work() -> tuple[dict[str, Any] | None, dict[str, Any] | None, JSONResponse | None]:
        room, is_owner, denied = _check_room_access(code, request)
        if denied is not None:
            return None, None, denied
        updated = database.update_room_budget(code, budget_cents)
        room_updated = dict(room)
        room_updated["monthly_budget_cents"] = updated["monthly_budget_cents"]
        snap = (
            None
            if lite
            else settlement.build_room_snapshot(
                code,
                online_members=manager.online_players(code),
                is_owner=is_owner,
                room=room_updated,
            )
        )
        return updated, snap, None

    try:
        updated, snap, denied = await asyncio.to_thread(_run_with_schema_retry, _work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if denied is not None:
        return denied
    assert updated is not None

    if snap is not None and manager.has_connections(code):
        await manager.broadcast_room_update(
            code,
            "budget_updated",
            {"budget": updated},
            snapshot=_broadcast_view_of_snapshot(snap),
        )
    if snap is None:
        return {"budget": updated}
    return {"budget": updated, "snapshot": snap}


@app.post("/api/rooms/{code}/transactions", status_code=201)
async def add_transaction_endpoint(
    code: str, req: CreateTransactionRequest, request: Request
) -> Any:
    """Add a daily expense or settlement and broadcast immediately to the room."""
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
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    lite = request.headers.get("X-Lite-Response") == "1" and not manager.has_connections(code)

    def _work() -> tuple[dict[str, Any] | None, dict[str, Any] | None, JSONResponse | None]:
        room, is_owner, denied = _check_room_access(code, request)
        if denied is not None:
            return None, None, denied
        if req.tx_type == "settlement" and not is_owner:
            raise HTTPException(
                status_code=403,
                detail="Only the flat owner who created this room can perform this action.",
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
            room_verified=True,
        )
        snap = (
            None
            if lite
            else settlement.build_room_snapshot(
                code,
                online_members=manager.online_players(code),
                is_owner=is_owner,
                room=room,
            )
        )
        return tx, snap, None

    try:
        tx, snap, denied = await asyncio.to_thread(_run_with_schema_retry, _work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if denied is not None:
        return denied
    assert tx is not None

    if snap is not None and manager.has_connections(code):
        await manager.broadcast_room_update(
            code,
            "tx_added",
            {"transaction": tx},
            snapshot=_broadcast_view_of_snapshot(snap),
        )
    if snap is None:
        return {"transaction": tx}
    return {"transaction": tx, "snapshot": snap}


@app.delete("/api/rooms/{code}/transactions/{tx_id}")
async def delete_transaction_endpoint(
    code: str, tx_id: int, request: Request
) -> dict[str, Any]:
    """Delete a transaction and broadcast the updated ledger to everyone in the room."""
    lite = request.headers.get("X-Lite-Response") == "1" and not manager.has_connections(code)

    def _work() -> tuple[dict[str, Any], dict[str, Any] | None]:
        _require_owner(code, request)
        deleted = database.delete_transaction(code, tx_id)
        snap = (
            None
            if lite
            else settlement.build_room_snapshot(
                code, online_members=manager.online_players(code), is_owner=True
            )
        )
        return deleted, snap

    try:
        deleted, snap = await asyncio.to_thread(_run_with_schema_retry, _work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if snap is not None and manager.has_connections(code):
        await manager.broadcast_room_update(
            code,
            "tx_deleted",
            {"transaction": deleted},
            snapshot=_broadcast_view_of_snapshot(snap),
        )
    if snap is None:
        return {"deleted": deleted}
    return {"deleted": deleted, "snapshot": snap}


def _resolve_personal_owner_key(code: str, request: Request, is_owner: bool) -> str:
    device_id = (request.headers.get("X-Device-Id") or "").strip()[:64]
    if device_id:
        return device_id
    if is_owner:
        return f"owner:{code.strip().upper()}"
    raise HTTPException(status_code=400, detail="X-Device-Id header is required for personal entries.")


@app.get("/api/rooms/{code}/personal-entries")
def list_personal_entries_endpoint(code: str, request: Request) -> Any:
    """Return the caller's out-of-room personal entries and per-friend balances."""
    def _load() -> Any:
        _, is_owner, denied = _check_room_access(code, request)
        if denied is not None:
            return denied
        owner_key = _resolve_personal_owner_key(code, request, is_owner)
        return database.list_personal_entries(code, owner_key)

    try:
        return _run_with_schema_retry(_load)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/rooms/{code}/personal-entries", status_code=201)
def create_personal_entry_endpoint(
    code: str, req: CreatePersonalEntryRequest, request: Request
) -> Any:
    """Record an out-of-room personal payment/loan with a friend."""
    entry_date = (req.entry_date or "").strip() or date.today().isoformat()
    try:
        amount_cents = to_cents(req.amount)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _work() -> Any:
        _, is_owner, denied = _check_room_access(code, request)
        if denied is not None:
            return denied
        owner_key = _resolve_personal_owner_key(code, request, is_owner)
        entry = database.create_personal_entry(
            room_code=code,
            owner_key=owner_key,
            friend_name=req.friend_name,
            direction=req.direction,
            title=req.title,
            amount_cents=amount_cents,
            entry_date=entry_date,
        )
        personal = database.list_personal_entries(code, owner_key)
        return {"entry": entry, "personal": personal}

    try:
        return _run_with_schema_retry(_work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/rooms/{code}/personal-entries/{entry_id}")
def delete_personal_entry_endpoint(code: str, entry_id: int, request: Request) -> Any:
    """Delete one of the caller's out-of-room personal entries."""
    def _work() -> Any:
        _, is_owner, denied = _check_room_access(code, request)
        if denied is not None:
            return denied
        owner_key = _resolve_personal_owner_key(code, request, is_owner)
        deleted = database.delete_personal_entry(code, owner_key, entry_id)
        personal = database.list_personal_entries(code, owner_key)
        return {"deleted": deleted, "personal": personal}

    try:
        return _run_with_schema_retry(_work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/rooms/{code}/transactions/{tx_id}")
async def update_transaction_endpoint(
    code: str, tx_id: int, req: UpdateTransactionRequest, request: Request
) -> Any:
    """Update an existing transaction and broadcast the updated ledger to the room."""
    tx_date = (req.tx_date or "").strip() or date.today().isoformat()
    try:
        amount_cents = to_cents(req.amount)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    lite = request.headers.get("X-Lite-Response") == "1" and not manager.has_connections(code)

    def _work() -> tuple[dict[str, Any] | None, dict[str, Any] | None, JSONResponse | None]:
        room, is_owner, denied = _check_room_access(code, request)
        if denied is not None:
            return None, None, denied
        existing = database.get_transaction(code, tx_id)
        if not existing:
            raise LookupError("Transaction not found in this room.")
        if existing.get("tx_type") == "settlement" and not is_owner:
            raise HTTPException(
                status_code=403,
                detail="Only the flat owner who created this room can edit settlements.",
            )
        updated = database.update_transaction(
            room_code=code,
            tx_id=tx_id,
            paid_by_member_id=req.paid_by_member_id,
            title=req.title,
            amount_cents=amount_cents,
            tx_date=tx_date,
            category=req.category,
            notes=req.notes,
            split_member_ids=req.split_member_ids,
        )
        snap = (
            None
            if lite
            else settlement.build_room_snapshot(
                code,
                online_members=manager.online_players(code),
                is_owner=is_owner,
                room=room,
            )
        )
        return updated, snap, None

    try:
        updated, snap, denied = await asyncio.to_thread(_run_with_schema_retry, _work)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if denied is not None:
        return denied
    assert updated is not None

    if snap is not None and manager.has_connections(code):
        await manager.broadcast_room_update(
            code,
            "tx_updated",
            {"transaction": updated},
            snapshot=_broadcast_view_of_snapshot(snap),
        )
    if snap is None:
        return {"transaction": updated}
    return {"transaction": updated, "snapshot": snap}


@app.get("/api/rooms/{code}/export.csv")
def export_csv_endpoint(
    code: str,
    request: Request,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    month: str | None = Query(default=None),
    member_id: int | None = Query(default=None),
    category: str | None = Query(default=None),
) -> Any:
    """Export the room's daily transaction report as CSV."""
    def _load() -> Any:
        room, is_owner, denied = _check_room_access(code, request)
        if denied is not None:
            return None, denied
        snap = settlement.build_room_snapshot(
            code,
            online_members=manager.online_players(code),
            date_from=date_from,
            date_to=date_to,
            month=month,
            member_id=member_id,
            category=category,
            is_owner=is_owner,
            room=room,
        )
        return snap, None

    try:
        snapshot, denied = _run_with_schema_retry(_load)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if denied is not None:
        return denied
    assert snapshot is not None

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
async def room_websocket(
    websocket: WebSocket,
    code: str,
    player: str = "",
    device_id: str = "",
    owner_token: str = "",
) -> None:
    """Real-time squad room socket: pushes live updates to every authorized roommate."""
    room_code = code.strip().upper()
    resolved_device = (device_id or websocket.headers.get("x-device-id") or "").strip()
    resolved_token = (owner_token or websocket.headers.get("x-owner-token") or "").strip()
    with database.request_connection_scope():
        room, is_owner = _run_with_schema_retry(
            lambda: database.get_room_with_owner_check(room_code, resolved_token)
        )
        if not room:
            await websocket.close(code=4004, reason="Room not found")
            return
        if room.get("require_approval") and not is_owner:
            status = database.get_device_access_status(room_code, resolved_device)
            if status != "approved":
                await websocket.close(code=4403, reason="Admin approval required")
                return

        await manager.connect(
            room_code,
            websocket,
            player,
            device_id=resolved_device,
            is_owner=is_owner,
        )
        snapshot = settlement.build_room_snapshot(
            room_code,
            online_members=manager.online_players(room_code),
            is_owner=is_owner,
            room=room,
        )

    try:
        await websocket.send_json(
            {"event": "connected", "payload": {"player": player}, "snapshot": snapshot}
        )
        await manager.broadcast_room_update(
            room_code,
            "presence_changed",
            {"player": player, "status": "joined"},
            snapshot=_broadcast_view_of_snapshot(snapshot),
        )

        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            if msg_type == "set_player":
                new_player = str(data.get("player", "")).strip()
                manager.set_player(room_code, websocket, new_player)
                with database.request_connection_scope():
                    await manager.broadcast_room_update(
                        room_code, "presence_changed", {"player": new_player, "status": "switched"}
                    )
            elif msg_type == "ping":
                await websocket.send_json({"event": "pong"})
    except WebSocketDisconnect:
        left_player = manager.disconnect(room_code, websocket)
        with database.request_connection_scope():
            await manager.broadcast_room_update(
                room_code, "presence_changed", {"player": left_player, "status": "left"}
            )


def _find_available_port(host: str, preferred_port: int, attempts: int = 20) -> int:
    """Return preferred_port if free on host, otherwise the next available port."""
    for offset in range(attempts):
        candidate = preferred_port + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, candidate))
                return candidate
            except OSError:
                continue
    return preferred_port


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("HOST", "127.0.0.1")
    requested_port = int(os.environ.get("PORT", 8000))
    chosen_port = _find_available_port(host, requested_port)
    if chosen_port != requested_port:
        print(f"Port {requested_port} is busy; starting on http://{host}:{chosen_port}")
    else:
        print(f"Starting Daily Expense Tracker (DET) on http://{host}:{chosen_port}")
    uvicorn.run("app.main:app", host=host, port=chosen_port)
