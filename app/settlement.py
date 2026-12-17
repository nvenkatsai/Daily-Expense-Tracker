"""Balance calculation, debt simplification, and daily report aggregation."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from app import database


def compute_member_balances(
    members: list[dict[str, Any]],
    transactions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute paid, fair share, and net balance for every squad member."""
    stats: dict[int, dict[str, int]] = {
        int(m["id"]): {
            "expense_paid_cents": 0,
            "expense_share_cents": 0,
            "total_paid_cents": 0,
            "total_share_cents": 0,
        }
        for m in members
    }

    for tx in transactions:
        payer_id = int(tx["paid_by_member_id"])
        amt = int(tx["amount_cents"])
        is_expense = tx.get("tx_type", "expense") == "expense"

        if payer_id in stats:
            stats[payer_id]["total_paid_cents"] += amt
            if is_expense:
                stats[payer_id]["expense_paid_cents"] += amt

        for sp in tx.get("splits", []):
            mid = int(sp["member_id"])
            share = int(sp["share_cents"])
            if mid in stats:
                stats[mid]["total_share_cents"] += share
                if is_expense:
                    stats[mid]["expense_share_cents"] += share

    balances: list[dict[str, Any]] = []
    for m in members:
        mid = int(m["id"])
        st = stats[mid]
        net_cents = st["total_paid_cents"] - st["total_share_cents"]
        balances.append(
            {
                "member_id": mid,
                "name": m["name"],
                "color": m["color"],
                "expense_paid_cents": st["expense_paid_cents"],
                "expense_paid": round(st["expense_paid_cents"] / 100, 2),
                "expense_share_cents": st["expense_share_cents"],
                "expense_share": round(st["expense_share_cents"] / 100, 2),
                "net_cents": net_cents,
                "net_amount": round(net_cents / 100, 2),
            }
        )
    return balances


def compute_settlement_plan(balances: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return minimal transfers so everyone squares up to zero."""
    creditors = [
        {
            "member_id": b["member_id"],
            "name": b["name"],
            "color": b["color"],
            "remaining": b["net_cents"],
        }
        for b in balances
        if b["net_cents"] > 0
    ]
    debtors = [
        {
            "member_id": b["member_id"],
            "name": b["name"],
            "color": b["color"],
            "remaining": -b["net_cents"],
        }
        for b in balances
        if b["net_cents"] < 0
    ]

    creditors.sort(key=lambda x: (-x["remaining"], x["member_id"]))
    debtors.sort(key=lambda x: (-x["remaining"], x["member_id"]))

    transfers: list[dict[str, Any]] = []
    c_idx = 0
    d_idx = 0

    while c_idx < len(creditors) and d_idx < len(debtors):
        cred = creditors[c_idx]
        debt = debtors[d_idx]
        transfer_cents = min(cred["remaining"], debt["remaining"])
        if transfer_cents > 0:
            transfers.append(
                {
                    "from_member_id": debt["member_id"],
                    "from_name": debt["name"],
                    "from_color": debt["color"],
                    "to_member_id": cred["member_id"],
                    "to_name": cred["name"],
                    "to_color": cred["color"],
                    "amount_cents": transfer_cents,
                    "amount": round(transfer_cents / 100, 2),
                }
            )
            cred["remaining"] -= transfer_cents
            debt["remaining"] -= transfer_cents

        if cred["remaining"] == 0:
            c_idx += 1
        if debt["remaining"] == 0:
            d_idx += 1

    return transfers


def build_daily_report(
    members: list[dict[str, Any]],
    transactions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Group transactions by date with daily totals and per-member daily spend."""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for tx in transactions:
        grouped[tx["tx_date"]].append(tx)

    member_lookup = {int(m["id"]): m for m in members}
    daily_groups: list[dict[str, Any]] = []

    for tx_date in sorted(grouped.keys(), reverse=True):
        day_txs = grouped[tx_date]
        expense_total_cents = sum(
            int(t["amount_cents"]) for t in day_txs if t.get("tx_type", "expense") == "expense"
        )
        settlement_total_cents = sum(
            int(t["amount_cents"]) for t in day_txs if t.get("tx_type") == "settlement"
        )

        by_payer: dict[int, int] = defaultdict(int)
        for t in day_txs:
            if t.get("tx_type", "expense") == "expense":
                by_payer[int(t["paid_by_member_id"])] += int(t["amount_cents"])

        member_breakdown = [
            {
                "member_id": mid,
                "name": member_lookup[mid]["name"],
                "color": member_lookup[mid]["color"],
                "paid_cents": cents,
                "paid_amount": round(cents / 100, 2),
            }
            for mid, cents in sorted(by_payer.items(), key=lambda item: -item[1])
            if mid in member_lookup
        ]

        daily_groups.append(
            {
                "date": tx_date,
                "expense_total_cents": expense_total_cents,
                "expense_total": round(expense_total_cents / 100, 2),
                "settlement_total_cents": settlement_total_cents,
                "settlement_total": round(settlement_total_cents / 100, 2),
                "tx_count": len(day_txs),
                "member_breakdown": member_breakdown,
                "transactions": day_txs,
            }
        )

    return daily_groups


def _filter_transactions(
    transactions: list[dict[str, Any]],
    date_from: str | None = None,
    date_to: str | None = None,
    month: str | None = None,
    member_id: int | None = None,
    category: str | None = None,
) -> list[dict[str, Any]]:
    """Filter an already-fetched room transaction list in memory."""
    month_prefix: str | None = None
    if month and re.fullmatch(r"\d{4}-\d{2}", month.strip()):
        month_prefix = f"{month.strip()}-"
    cat_lower = category.lower() if (category and category.lower() != "all") else None

    result: list[dict[str, Any]] = []
    for tx in transactions:
        tx_date = tx["tx_date"]
        if month_prefix and not tx_date.startswith(month_prefix):
            continue
        if date_from and tx_date < date_from:
            continue
        if date_to and tx_date > date_to:
            continue
        if cat_lower and str(tx.get("category", "")).lower() != cat_lower:
            continue
        if member_id is not None:
            if int(tx["paid_by_member_id"]) != member_id and not any(
                int(sp["member_id"]) == member_id for sp in tx.get("splits", [])
            ):
                continue
        result.append(tx)
    return result


def build_room_snapshot(
    room_code: str,
    online_members: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    month: str | None = None,
    member_id: int | None = None,
    category: str | None = None,
    is_owner: bool | None = None,
    room: dict[str, Any] | None = None,
    all_transactions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble full room state (balances use all transactions; report respects filters)."""
    code = room_code.strip().upper()
    if room is None:
        room = database.get_room_row(code)
    if not room:
        raise LookupError(f"Room '{code}' not found.")

    room_out = dict(room)
    room_out["is_owner"] = (
        bool(is_owner) if is_owner is not None else (not room.get("has_owner_lock", False))
    )

    members = database.list_members(code)
    if all_transactions is None:
        all_transactions = database.list_transactions(code)
    has_filters = any(
        v is not None and v != "" for v in (date_from, date_to, month, member_id, category)
    )
    filtered_transactions = (
        _filter_transactions(
            all_transactions,
            date_from=date_from,
            date_to=date_to,
            month=month,
            member_id=member_id,
            category=category,
        )
        if has_filters
        else all_transactions
    )

    balances = compute_member_balances(members, all_transactions)
    settlements = compute_settlement_plan(balances)
    daily_report = build_daily_report(members, filtered_transactions)

    total_expense_cents = sum(
        int(t["amount_cents"]) for t in all_transactions if t.get("tx_type", "expense") == "expense"
    )
    filtered_expense_cents = sum(
        int(t["amount_cents"])
        for t in filtered_transactions
        if t.get("tx_type", "expense") == "expense"
    )

    cat_totals: dict[str, int] = defaultdict(int)
    cat_counts: dict[str, int] = defaultdict(int)
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    current_month_spend_cents = 0
    for t in all_transactions:
        if t.get("tx_type", "expense") != "expense":
            continue
        amt = int(t["amount_cents"])
        cat_name = str(t.get("category") or "General").strip() or "General"
        cat_totals[cat_name] += amt
        cat_counts[cat_name] += 1
        if str(t.get("tx_date", "")).startswith(f"{current_month}-"):
            current_month_spend_cents += amt

    category_breakdown = [
        {
            "category": cat,
            "amount_cents": cents,
            "amount": round(cents / 100, 2),
            "tx_count": cat_counts[cat],
            "percent": round((cents / total_expense_cents) * 100, 1) if total_expense_cents > 0 else 0.0,
        }
        for cat, cents in sorted(cat_totals.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    ]

    return {
        "room": room_out,
        "members": members,
        "ws_supported": not bool(
            database.os.environ.get("VERCEL")
            or database.os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
        ),
        "online_members": sorted(set(online_members or []), key=str.lower),
        "summary": {
            "total_expense_cents": total_expense_cents,
            "total_expense": round(total_expense_cents / 100, 2),
            "filtered_expense_cents": filtered_expense_cents,
            "filtered_expense": round(filtered_expense_cents / 100, 2),
            "current_month": current_month,
            "current_month_spend_cents": current_month_spend_cents,
            "current_month_spend": round(current_month_spend_cents / 100, 2),
            "transaction_count": len(all_transactions),
            "filtered_count": len(filtered_transactions),
            "member_count": len(members),
        },
        "balances": balances,
        "settlements": settlements,
        "category_breakdown": category_breakdown,
        "daily_report": daily_report,
        "transactions": filtered_transactions,
        "join_requests": (
            database.list_room_access_requests(code)
            if (room_out["is_owner"] and room_out.get("require_approval"))
            else []
        ),
    }
