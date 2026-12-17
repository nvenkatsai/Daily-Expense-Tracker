"""End-to-end tests for SquadRoom daily expense tracker and live WebSocket sync."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import database
from app.main import app


class SquadRoomAppTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._prev_db = os.environ.get("SQUAD_DB_PATH")
        os.environ["SQUAD_DB_PATH"] = str(Path(self._tmpdir.name) / "test_room.db")
        database.init_db()
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        if self._prev_db is None:
            os.environ.pop("SQUAD_DB_PATH", None)
        else:
            os.environ["SQUAD_DB_PATH"] = self._prev_db
        self._tmpdir.cleanup()

    def test_room_daily_expenses_splits_settlement_and_csv(self) -> None:
        # 1. Create a room with Person A, Person B, Person C
        res = self.client.post(
            "/api/rooms",
            json={
                "name": "Flat 402 Squad",
                "currency": "₹",
                "members": ["Person A", "Person B", "Person C"],
                "code": "FLAT42",
            },
        )
        self.assertEqual(res.status_code, 201)
        snap = res.json()
        self.assertEqual(snap["room"]["code"], "FLAT42")
        self.assertEqual([m["name"] for m in snap["members"]], ["Person A", "Person B", "Person C"])

        members = {m["name"]: m["id"] for m in snap["members"]}

        # 2. Person A spends ₹100.00 split equally among 3 people (tests exact cent rounding)
        tx1 = self.client.post(
            "/api/rooms/FLAT42/transactions",
            json={
                "paid_by_member_id": members["Person A"],
                "title": "Milk & Groceries",
                "amount": 100.00,
                "tx_date": "2026-12-12",
                "category": "Groceries",
                "created_by_name": "Person A",
            },
        )
        self.assertEqual(tx1.status_code, 201)
        tx1_data = tx1.json()["transaction"]
        self.assertEqual(sum(s["share_cents"] for s in tx1_data["splits"]), 10000)

        # 3. Person B spends ₹60.00 on 2026-12-11 split only between Person B and Person C
        tx2 = self.client.post(
            "/api/rooms/FLAT42/transactions",
            json={
                "paid_by_member_id": members["Person B"],
                "title": "Water Cans",
                "amount": 60.00,
                "tx_date": "2026-12-11",
                "category": "Utilities",
                "split_member_ids": [members["Person B"], members["Person C"]],
                "created_by_name": "Person B",
            },
        )
        self.assertEqual(tx2.status_code, 201)

        # 4. Add a 4th person dynamically
        add_m = self.client.post("/api/rooms/FLAT42/members", json={"name": "Person D"})
        self.assertEqual(add_m.status_code, 201)

        # 5. Check full snapshot balances & daily report grouping
        room_res = self.client.get("/api/rooms/FLAT42")
        self.assertEqual(room_res.status_code, 200)
        room_snap = room_res.json()
        self.assertEqual(room_snap["summary"]["total_expense"], 160.0)
        self.assertEqual(len(room_snap["daily_report"]), 2)
        self.assertEqual(room_snap["daily_report"][0]["date"], "2026-12-12")
        self.assertEqual(room_snap["daily_report"][1]["date"], "2026-12-11")

        # Verify balances sum to zero
        bal_by_name = {b["name"]: b["net_cents"] for b in room_snap["balances"]}
        self.assertEqual(sum(bal_by_name.values()), 0)
        # Person A paid 10000, share 3334 -> +6666
        self.assertEqual(bal_by_name["Person A"], 6666)
        # Person B paid 6000, share 3333 + 3000 = 6333 -> -333
        self.assertEqual(bal_by_name["Person B"], -333)
        # Person C paid 0, share 3333 + 3000 = 6333 -> -6333
        self.assertEqual(bal_by_name["Person C"], -6333)

        # 6. Execute suggested settlement transfers and verify balances reach 0
        for transfer in room_snap["settlements"]:
            s_res = self.client.post(
                "/api/rooms/FLAT42/transactions",
                json={
                    "paid_by_member_id": transfer["from_member_id"],
                    "title": "Settle up",
                    "amount": transfer["amount"],
                    "tx_date": "2026-12-12",
                    "category": "Settlement",
                    "tx_type": "settlement",
                    "split_member_ids": [transfer["to_member_id"]],
                },
            )
            self.assertEqual(s_res.status_code, 201)

        settled_snap = self.client.get("/api/rooms/FLAT42").json()
        self.assertEqual(settled_snap["settlements"], [])
        for b in settled_snap["balances"]:
            self.assertEqual(b["net_cents"], 0)

        # 7. Export CSV report
        csv_res = self.client.get("/api/rooms/FLAT42/export.csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("Milk & Groceries", csv_res.text)
        self.assertIn("Water Cans", csv_res.text)

    def test_custom_split_validation_and_member_protection(self) -> None:
        self.client.post(
            "/api/rooms",
            json={"name": "Test Room", "members": ["Person A", "Person B"], "code": "VAL123"},
        )
        members = {m["name"]: m["id"] for m in self.client.get("/api/rooms/VAL123").json()["members"]}

        # Mismatched custom split must return 400
        bad = self.client.post(
            "/api/rooms/VAL123/transactions",
            json={
                "paid_by_member_id": members["Person A"],
                "title": "Bad Split",
                "amount": 50.0,
                "custom_splits": {str(members["Person A"]): 20.0, str(members["Person B"]): 20.0},
            },
        )
        self.assertEqual(bad.status_code, 400)

        # Valid custom split works
        good = self.client.post(
            "/api/rooms/VAL123/transactions",
            json={
                "paid_by_member_id": members["Person A"],
                "title": "Custom Split Dinner",
                "amount": 50.0,
                "custom_splits": {str(members["Person A"]): 15.0, str(members["Person B"]): 35.0},
            },
        )
        self.assertEqual(good.status_code, 201)

        # Member with transactions cannot be removed
        del_res = self.client.delete(f"/api/rooms/VAL123/members/{members['Person A']}")
        self.assertEqual(del_res.status_code, 400)

    def test_realtime_websocket_broadcast_between_roommates(self) -> None:
        self.client.post(
            "/api/rooms",
            json={"name": "Live PUBG Room", "members": ["Person A", "Person B", "Person C"], "code": "LIVE99"},
        )
        snap = self.client.get("/api/rooms/LIVE99").json()
        members = {m["name"]: m["id"] for m in snap["members"]}

        with self.client.websocket_connect("/ws/rooms/LIVE99?player=Person%20A") as ws_a:
            msg_a = ws_a.receive_json()
            self.assertEqual(msg_a["event"], "connected")
            # Consume initial presence broadcast for Person A
            pres_a = ws_a.receive_json()
            self.assertEqual(pres_a["event"], "presence_changed")

            with self.client.websocket_connect("/ws/rooms/LIVE99?player=Person%20B") as ws_b:
                msg_b = ws_b.receive_json()
                self.assertEqual(msg_b["event"], "connected")
                # Both sockets receive Person B's presence update
                pres_b_on_b = ws_b.receive_json()
                pres_b_on_a = ws_a.receive_json()
                self.assertEqual(pres_b_on_b["event"], "presence_changed")
                self.assertEqual(pres_b_on_a["event"], "presence_changed")
                self.assertIn("Person A", pres_b_on_b["snapshot"]["online_members"])
                self.assertIn("Person B", pres_b_on_b["snapshot"]["online_members"])

                # Person A logs an expense -> Person B receives live broadcast immediately
                post_res = self.client.post(
                    "/api/rooms/LIVE99/transactions",
                    json={
                        "paid_by_member_id": members["Person A"],
                        "title": "Evening Snacks",
                        "amount": 300.0,
                        "tx_date": "2026-12-12",
                        "created_by_name": "Person A",
                    },
                )
                self.assertEqual(post_res.status_code, 201)

                event_for_b = ws_b.receive_json()
                self.assertEqual(event_for_b["event"], "tx_added")
                self.assertEqual(event_for_b["payload"]["transaction"]["title"], "Evening Snacks")
                self.assertEqual(event_for_b["snapshot"]["summary"]["total_expense"], 300.0)

    def test_database_persistence_and_room_listing(self) -> None:
        create_res = self.client.post(
            "/api/rooms",
            json={"name": "Flat 206", "members": ["Person A", "Person B"], "code": "DB206"},
        )
        self.assertEqual(create_res.status_code, 201)
        members = {m["name"]: m["id"] for m in create_res.json()["members"]}

        self.client.post(
            "/api/rooms/DB206/transactions",
            json={
                "paid_by_member_id": members["Person A"],
                "title": "Electricity",
                "amount": 500.0,
                "tx_date": "2026-12-12",
            },
        )
        self.client.close()

        # Simulate a fresh server instance reading from the same SQLite database
        with TestClient(app) as fresh_client:
            # Strangers who never joined the room do not see it in saved flats
            anon_rooms = fresh_client.get("/api/rooms")
            self.assertEqual(anon_rooms.status_code, 200)
            self.assertEqual(anon_rooms.json()["rooms"], [])

            # People who previously joined with the room code/link see the persisted data
            rooms_res = fresh_client.get(
                "/api/rooms", headers={"X-Joined-Rooms": '["DB206"]'}
            )
            self.assertEqual(rooms_res.status_code, 200)
            rooms = rooms_res.json()["rooms"]
            self.assertTrue(any(r["code"] == "DB206" and r["total_expense"] == 500.0 for r in rooms))

            health_res = fresh_client.get("/api/health")
            self.assertEqual(health_res.status_code, 200)
            self.assertEqual(health_res.json()["database"]["engine"], "sqlite")
            self.assertGreaterEqual(health_res.json()["database"]["transactions"], 1)

    def test_mysql_config_and_placeholder_translation(self) -> None:
        self.assertEqual(
            database._to_mysql_placeholders("SELECT * FROM rooms WHERE code = ? AND name != '?'"),
            "SELECT * FROM rooms WHERE code = %s AND name != '?'",
        )

        prev_db = os.environ.pop("SQUAD_DB_PATH", None)
        prev_url = os.environ.get("DATABASE_URL")
        try:
            os.environ["DATABASE_URL"] = "mysql://squaduser:s3cr3t@db.example.com:3307/room_db"
            cfg = database.get_mysql_config()
            self.assertIsNotNone(cfg)
            assert cfg is not None
            self.assertEqual(cfg["host"], "db.example.com")
            self.assertEqual(cfg["port"], 3307)
            self.assertEqual(cfg["user"], "squaduser")
            self.assertEqual(cfg["password"], "s3cr3t")
            self.assertEqual(cfg["database"], "room_db")

            os.environ.pop("DATABASE_URL", None)
            os.environ["MYSQL_URL"] = "mysql://root:pass123@mysql.railway.internal:3306/railway"
            rcfg = database.get_mysql_config()
            self.assertIsNotNone(rcfg)
            assert rcfg is not None
            self.assertEqual(rcfg["host"], "mysql.railway.internal")
            self.assertEqual(rcfg["database"], "railway")

            os.environ.pop("MYSQL_URL", None)
            os.environ["Host"] = "gateway01.ap-southeast-1.prod.aws.tidbcloud.com"
            os.environ["Port"] = "4000"
            os.environ["SQL_User"] = "2abc.root"
            os.environ["Password"] = "tidbpass"
            tcfg = database.get_mysql_config()
            self.assertIsNotNone(tcfg)
            assert tcfg is not None
            self.assertEqual(tcfg["host"], "gateway01.ap-southeast-1.prod.aws.tidbcloud.com")
            self.assertEqual(tcfg["port"], 4000)
            self.assertEqual(tcfg["user"], "2abc.root")
            self.assertEqual(tcfg["password"], "tidbpass")
            self.assertTrue(tcfg["ssl"])
            tkwargs = database._mysql_connect_kwargs(tcfg)
            self.assertEqual(tkwargs["connect_timeout"], 5)
            self.assertEqual(tkwargs["read_timeout"], 10)
            self.assertTrue(
                tkwargs.get("ssl_verify_cert") or "ssl" in tkwargs
            )
        finally:
            for k in ("MYSQL_URL", "Host", "Port", "SQL_User", "Password"):
                os.environ.pop(k, None)
            if prev_url is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = prev_url
            if prev_db is not None:
                os.environ["SQUAD_DB_PATH"] = prev_db

    def test_vercel_entrypoint_and_serverless_tmp_path(self) -> None:
        # pyrefly: ignore[missing-import]
        from api.index import app as vercel_app

        prev_db = os.environ.pop("SQUAD_DB_PATH", None)
        prev_vercel = os.environ.get("VERCEL")
        try:
            os.environ["VERCEL"] = "1"
            self.assertEqual(database.get_db_path(), Path("/tmp/squad_room.db"))
        finally:
            if prev_vercel is None:
                os.environ.pop("VERCEL", None)
            else:
                os.environ["VERCEL"] = prev_vercel
            if prev_db is not None:
                os.environ["SQUAD_DB_PATH"] = prev_db

        with TestClient(vercel_app) as vc:
            home = vc.get("/")
            self.assertEqual(home.status_code, 200)
            self.assertIn("Daily Expense Tracker (DET)", home.text)
            idx_alias = vc.get("/api/index")
            self.assertEqual(idx_alias.status_code, 200)
            css = vc.get("/static/styles.css")
            self.assertEqual(css.status_code, 200)

            # Simulate Vercel cold start with VERCEL=1: ws_supported is False and GET /api/rooms auto-initializes if empty
            import app.main as app_main
            prev_v2 = os.environ.get("VERCEL")
            prev_init = app_main._initialized_target
            with tempfile.TemporaryDirectory() as cold_dir:
                prev_sq = os.environ.get("SQUAD_DB_PATH")
                try:
                    os.environ["VERCEL"] = "1"
                    os.environ["SQUAD_DB_PATH"] = str(Path(cold_dir) / "cold.db")
                    app_main._initialized_target = None
                    rooms_cold = vc.get("/api/rooms")
                    self.assertEqual(rooms_cold.status_code, 200)
                    self.assertEqual(rooms_cold.json()["rooms"], [])
                    created = vc.post(
                        "/api/rooms",
                        json={"name": "Vercel Flat", "members": ["A", "B"], "code": "VCL1"},
                    )
                    self.assertEqual(created.status_code, 201)
                    self.assertFalse(created.json()["ws_supported"])
                finally:
                    app_main._initialized_target = prev_init
                    if prev_sq is None:
                        os.environ.pop("SQUAD_DB_PATH", None)
                    else:
                        os.environ["SQUAD_DB_PATH"] = prev_sq
                    if prev_v2 is None:
                        os.environ.pop("VERCEL", None)
                    else:
                        os.environ["VERCEL"] = prev_v2

    def test_owner_access_control_and_month_filter(self) -> None:
        create_res = self.client.post(
            "/api/rooms",
            json={
                "name": "Flat 402",
                "members": ["Owner A", "Member B"],
                "code": "OWN402",
                "owner_name": "Owner A",
                "claim_owner": True,
            },
        )
        self.assertEqual(create_res.status_code, 201)
        data = create_res.json()
        owner_token = data.get("owner_token", "")
        self.assertTrue(owner_token)
        self.assertTrue(data["room"]["is_owner"])
        members = {m["name"]: m["id"] for m in data["members"]}

        # Public GET without token must not leak owner_token and shows is_owner=False
        public_snap = self.client.get("/api/rooms/OWN402").json()
        self.assertFalse(public_snap["room"]["is_owner"])
        self.assertNotIn("owner_token", public_snap["room"])

        # Owner GET with token shows is_owner=True
        owner_snap = self.client.get(
            "/api/rooms/OWN402", headers={"X-Owner-Token": owner_token}
        ).json()
        self.assertTrue(owner_snap["room"]["is_owner"])

        # Verify owner endpoint
        self.assertFalse(
            self.client.post(
                "/api/rooms/OWN402/verify-owner",
                headers={"X-Owner-Token": "wrong-token"},
            ).json()["is_owner"]
        )
        self.assertTrue(
            self.client.post(
                "/api/rooms/OWN402/verify-owner",
                headers={"X-Owner-Token": owner_token},
            ).json()["is_owner"]
        )

        # Non-owner cannot add members (403)
        add_denied = self.client.post("/api/rooms/OWN402/members", json={"name": "Member C"})
        self.assertEqual(add_denied.status_code, 403)

        # Owner can add and remove members
        add_ok = self.client.post(
            "/api/rooms/OWN402/members",
            json={"name": "Member C"},
            headers={"X-Owner-Token": owner_token},
        )
        self.assertEqual(add_ok.status_code, 201)
        c_id = add_ok.json()["member"]["id"]

        del_mem_denied = self.client.delete(f"/api/rooms/OWN402/members/{c_id}")
        self.assertEqual(del_mem_denied.status_code, 403)
        del_mem_ok = self.client.delete(
            f"/api/rooms/OWN402/members/{c_id}",
            headers={"X-Owner-Token": owner_token},
        )
        self.assertEqual(del_mem_ok.status_code, 200)

        # Regular expenses across two months
        tx_nov = self.client.post(
            "/api/rooms/OWN402/transactions",
            json={
                "paid_by_member_id": members["Owner A"],
                "title": "Groceries",
                "amount": 120.0,
                "tx_date": "2026-11-15",
                "category": "Groceries",
            },
        )
        self.assertEqual(tx_nov.status_code, 201)
        tx_nov_id = tx_nov.json()["transaction"]["id"]

        tx_dec = self.client.post(
            "/api/rooms/OWN402/transactions",
            json={
                "paid_by_member_id": members["Member B"],
                "title": "Water",
                "amount": 80.0,
                "tx_date": "2026-12-05",
                "category": "Food",
            },
        )
        self.assertEqual(tx_dec.status_code, 201)

        # Non-owner cannot settle up or delete transactions
        settle_denied = self.client.post(
            "/api/rooms/OWN402/transactions",
            json={
                "paid_by_member_id": members["Member B"],
                "title": "Settlement",
                "amount": 20.0,
                "tx_date": "2026-12-06",
                "tx_type": "settlement",
                "split_member_ids": [members["Owner A"]],
            },
        )
        self.assertEqual(settle_denied.status_code, 403)

        del_tx_denied = self.client.delete(f"/api/rooms/OWN402/transactions/{tx_nov_id}")
        self.assertEqual(del_tx_denied.status_code, 403)

        # Month filter returns month's spend while keeping all-time total_expense
        dec_snap = self.client.get("/api/rooms/OWN402?month=2026-12").json()
        self.assertEqual(dec_snap["summary"]["total_expense"], 200.0)
        self.assertEqual(dec_snap["summary"]["filtered_expense"], 80.0)
        self.assertEqual(dec_snap["summary"]["filtered_count"], 1)
        self.assertEqual(dec_snap["daily_report"][0]["date"], "2026-12-05")

        # Date range, category, and member filters work together while preserving all-time total
        cat_snap = self.client.get(
            f"/api/rooms/OWN402?date_from=2026-11-01&date_to=2026-11-30&category=groceries&member_id={members['Owner A']}"
        ).json()
        self.assertEqual(cat_snap["summary"]["total_expense"], 200.0)
        self.assertEqual(cat_snap["summary"]["filtered_expense"], 120.0)
        self.assertEqual(cat_snap["summary"]["filtered_count"], 1)
        self.assertEqual(cat_snap["transactions"][0]["title"], "Groceries")

        # Owner can delete transactions
        del_tx_ok = self.client.delete(
            f"/api/rooms/OWN402/transactions/{tx_nov_id}",
            headers={"X-Owner-Token": owner_token},
        )
        self.assertEqual(del_tx_ok.status_code, 200)

    def test_first_time_join_approval_and_force_remove_member(self) -> None:
        create_res = self.client.post(
            "/api/rooms",
            json={
                "name": "Flat 101",
                "members": ["Admin"],
                "code": "APP101",
                "owner_name": "Admin",
                "claim_owner": True,
                "require_approval": True,
            },
        )
        self.assertEqual(create_res.status_code, 201)
        owner_token = create_res.json()["owner_token"]

        # Unapproved roommate gets 403 not_requested
        denied = self.client.get("/api/rooms/APP101", headers={"X-Device-Id": "dev-rahul"})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["access_status"], "not_requested")

        # Roommate submits 1st-time join request
        req_res = self.client.post(
            "/api/rooms/APP101/join-requests",
            json={"device_id": "dev-rahul", "name": "Rahul"},
        )
        self.assertEqual(req_res.status_code, 201)
        req_id = req_res.json()["request"]["id"]
        self.assertEqual(req_res.json()["access_status"], "pending")

        # Still 403 pending until admin approves
        pending = self.client.get("/api/rooms/APP101", headers={"X-Device-Id": "dev-rahul"})
        self.assertEqual(pending.status_code, 403)
        self.assertEqual(pending.json()["access_status"], "pending")

        # Non-owner cannot approve
        bad_approve = self.client.post(f"/api/rooms/APP101/join-requests/{req_id}/approve")
        self.assertEqual(bad_approve.status_code, 403)

        # Admin sees request in snapshot and approves it
        admin_snap = self.client.get(
            "/api/rooms/APP101", headers={"X-Owner-Token": owner_token}
        ).json()
        self.assertEqual(len(admin_snap["join_requests"]), 1)
        self.assertEqual(admin_snap["join_requests"][0]["requester_name"], "Rahul")

        approve_res = self.client.post(
            f"/api/rooms/APP101/join-requests/{req_id}/approve",
            headers={"X-Owner-Token": owner_token},
        )
        self.assertEqual(approve_res.status_code, 200)
        rahul_member = next(
            m for m in approve_res.json()["snapshot"]["members"] if m["name"] == "Rahul"
        )

        # Approved device can now log in every time and add expenses
        allowed = self.client.get("/api/rooms/APP101", headers={"X-Device-Id": "dev-rahul"})
        self.assertEqual(allowed.status_code, 200)

        tx_res = self.client.post(
            "/api/rooms/APP101/transactions",
            headers={"X-Device-Id": "dev-rahul"},
            json={
                "paid_by_member_id": rahul_member["id"],
                "title": "Water",
                "amount": 40.0,
                "tx_date": "2026-12-15",
            },
        )
        self.assertEqual(tx_res.status_code, 201)

        # Removing Rahul without force fails (400), with force=true succeeds (200) and revokes access
        no_force = self.client.delete(
            f"/api/rooms/APP101/members/{rahul_member['id']}",
            headers={"X-Owner-Token": owner_token},
        )
        self.assertEqual(no_force.status_code, 400)

        forced = self.client.delete(
            f"/api/rooms/APP101/members/{rahul_member['id']}?force=true",
            headers={"X-Owner-Token": owner_token},
        )
        self.assertEqual(forced.status_code, 200)
        after_remove = self.client.get(
            "/api/rooms/APP101", headers={"X-Device-Id": "dev-rahul"}
        )
        self.assertEqual(after_remove.status_code, 403)

    def test_unauthenticated_access_protection(self) -> None:
        # require_approval=True must always generate an owner_token even if claim_owner=False
        create_res = self.client.post(
            "/api/rooms",
            json={
                "name": "Private Vault",
                "members": ["Admin"],
                "code": "SEC901",
                "require_approval": True,
                "claim_owner": False,
            },
        )
        self.assertEqual(create_res.status_code, 201)
        owner_token = create_res.json().get("owner_token", "")
        self.assertTrue(owner_token)

        # Public room listing must hide protected rooms from unauthenticated / unapproved callers
        self.assertEqual(self.client.get("/api/rooms").json()["rooms"], [])
        self.assertEqual(
            self.client.get("/api/rooms", headers={"X-Device-Id": "dev-stranger"}).json()["rooms"],
            [],
        )
        self.assertEqual(
            self.client.get(
                "/api/rooms", headers={"X-Joined-Rooms": '["SEC901"]'}
            ).json()["rooms"],
            [],
        )
        # Owner can see their protected room via X-Owner-Token or X-Owner-Tokens
        owner_rooms = self.client.get(
            "/api/rooms", headers={"X-Owner-Token": owner_token}
        ).json()["rooms"]
        self.assertEqual([r["code"] for r in owner_rooms], ["SEC901"])
        owner_map_rooms = self.client.get(
            "/api/rooms", headers={"X-Owner-Tokens": f'{{"SEC901": "{owner_token}"}}'}
        ).json()["rooms"]
        self.assertEqual([r["code"] for r in owner_map_rooms], ["SEC901"])

        # CSV export must reject unauthenticated / unapproved callers (403)
        self.assertEqual(self.client.get("/api/rooms/SEC901/export.csv").status_code, 403)
        self.assertEqual(
            self.client.get(
                "/api/rooms/SEC901/export.csv", headers={"X-Device-Id": "dev-stranger"}
            ).status_code,
            403,
        )

        # WebSocket must reject unauthenticated / unapproved callers
        with self.assertRaises(Exception):
            with self.client.websocket_connect("/ws/rooms/SEC901?player=Stranger"):
                pass
        with self.assertRaises(Exception):
            with self.client.websocket_connect(
                "/ws/rooms/SEC901?player=Stranger&device_id=dev-stranger"
            ):
                pass

        # Request access -> device_id must NOT be leaked in response or owner snapshot
        req_res = self.client.post(
            "/api/rooms/SEC901/join-requests",
            json={"device_id": "dev-member", "name": "Member X"},
        )
        self.assertEqual(req_res.status_code, 201)
        self.assertNotIn("device_id", req_res.json()["request"])
        req_id = req_res.json()["request"]["id"]

        owner_snap = self.client.get(
            "/api/rooms/SEC901", headers={"X-Owner-Token": owner_token}
        ).json()
        self.assertEqual(len(owner_snap["join_requests"]), 1)
        self.assertNotIn("device_id", owner_snap["join_requests"][0])

        # Approve Member X
        approve_res = self.client.post(
            f"/api/rooms/SEC901/join-requests/{req_id}/approve",
            headers={"X-Owner-Token": owner_token},
        )
        self.assertEqual(approve_res.status_code, 200)
        self.assertNotIn("device_id", approve_res.json()["request"])

        # Approved device can now list the room, export CSV, and connect via WebSocket
        approved_rooms = self.client.get(
            "/api/rooms", headers={"X-Device-Id": "dev-member"}
        ).json()["rooms"]
        self.assertEqual([r["code"] for r in approved_rooms], ["SEC901"])
        self.assertEqual(
            self.client.get(
                "/api/rooms/SEC901/export.csv", headers={"X-Device-Id": "dev-member"}
            ).status_code,
            200,
        )

        with self.client.websocket_connect(
            "/ws/rooms/SEC901?player=Member%20X&device_id=dev-member"
        ) as ws_member:
            connected_msg = ws_member.receive_json()
            self.assertEqual(connected_msg["event"], "connected")
            self.assertFalse(connected_msg["snapshot"]["room"]["is_owner"])

            # Revoking access immediately closes the active WebSocket and blocks future requests
            reject_res = self.client.post(
                f"/api/rooms/SEC901/join-requests/{req_id}/reject",
                headers={"X-Owner-Token": owner_token},
            )
            self.assertEqual(reject_res.status_code, 200)
            self.assertNotIn("device_id", reject_res.json()["request"])

        self.assertEqual(
            self.client.get("/api/rooms/SEC901", headers={"X-Device-Id": "dev-member"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                "/api/rooms/SEC901/export.csv", headers={"X-Device-Id": "dev-member"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/rooms", headers={"X-Device-Id": "dev-member"}).json()["rooms"],
            [],
        )

    def test_room_notepad_persistence_auth_and_websocket_sync(self) -> None:
        create_res = self.client.post(
            "/api/rooms",
            json={
                "name": "Flat 303",
                "members": ["Owner A", "Mate B"],
                "code": "NOTE33",
                "require_approval": True,
            },
        )
        self.assertEqual(create_res.status_code, 201)
        owner_token = create_res.json()["owner_token"]
        self.assertEqual(create_res.json()["room"]["notepad"], "")

        # Unauthenticated / unapproved devices cannot modify room notepad
        denied = self.client.put(
            "/api/rooms/NOTE33/notepad",
            headers={"X-Device-Id": "dev-stranger"},
            json={"notepad": "Hacked note", "updated_by": "Stranger"},
        )
        self.assertEqual(denied.status_code, 403)

        # Approve Mate B
        req_res = self.client.post(
            "/api/rooms/NOTE33/join-requests",
            json={"device_id": "dev-mate", "name": "Mate B"},
        )
        req_id = req_res.json()["request"]["id"]
        self.client.post(
            f"/api/rooms/NOTE33/join-requests/{req_id}/approve",
            headers={"X-Owner-Token": owner_token},
        )

        # Owner connects via WS; approved Mate B updates notepad -> WS receives live notepad_updated
        with self.client.websocket_connect(
            f"/ws/rooms/NOTE33?player=Owner%20A&owner_token={owner_token}"
        ) as ws_owner:
            ws_owner.receive_json()  # connected
            ws_owner.receive_json()  # presence_changed

            put_res = self.client.put(
                "/api/rooms/NOTE33/notepad",
                headers={"X-Device-Id": "dev-mate"},
                json={
                    "notepad": "Need 2 water cans and dish soap",
                    "updated_by": "Mate B",
                },
            )
            self.assertEqual(put_res.status_code, 200)
            note_data = put_res.json()["notepad"]
            self.assertEqual(note_data["notepad"], "Need 2 water cans and dish soap")
            self.assertEqual(note_data["notepad_updated_by"], "Mate B")

            ws_msg = ws_owner.receive_json()
            self.assertEqual(ws_msg["event"], "notepad_updated")
            self.assertEqual(
                ws_msg["snapshot"]["room"]["notepad"],
                "Need 2 water cans and dish soap",
            )

        # Persisted in GET /api/rooms/{code}
        snap = self.client.get(
            "/api/rooms/NOTE33", headers={"X-Device-Id": "dev-mate"}
        ).json()
        self.assertEqual(snap["room"]["notepad"], "Need 2 water cans and dish soap")
        self.assertEqual(snap["room"]["notepad_updated_by"], "Mate B")

    def test_member_removal_requires_zero_balance_and_preserves_history(self) -> None:
        create_res = self.client.post(
            "/api/rooms",
            json={
                "name": "Flat 505",
                "members": ["Alice", "Bob", "Carol"],
                "code": "ZERO55",
                "claim_owner": True,
            },
        )
        self.assertEqual(create_res.status_code, 201)
        owner_token = create_res.json()["owner_token"]
        members = {m["name"]: m["id"] for m in create_res.json()["members"]}

        # Alice pays 300 split equally among Alice, Bob, Carol (each share 100)
        tx_res = self.client.post(
            "/api/rooms/ZERO55/transactions",
            json={
                "paid_by_member_id": members["Alice"],
                "title": "Rent",
                "amount": 300.0,
                "tx_date": "2026-12-16",
            },
        )
        self.assertEqual(tx_res.status_code, 201)

        # Bob has net -100 -> cannot remove without force
        unsettled_del = self.client.delete(
            f"/api/rooms/ZERO55/members/{members['Bob']}",
            headers={"X-Owner-Token": owner_token},
        )
        self.assertEqual(unsettled_del.status_code, 400)

        # Bob settles 100 to Alice -> Bob's net goes to 0
        settle_res = self.client.post(
            "/api/rooms/ZERO55/transactions",
            headers={"X-Owner-Token": owner_token},
            json={
                "paid_by_member_id": members["Bob"],
                "title": "Settle up",
                "amount": 100.0,
                "tx_date": "2026-12-16",
                "tx_type": "settlement",
                "split_member_ids": [members["Alice"]],
            },
        )
        self.assertEqual(settle_res.status_code, 201)

        # Now Bob's balance is 0 -> removing Bob succeeds without force and preserves Alice/Carol balances & ledger
        settled_del = self.client.delete(
            f"/api/rooms/ZERO55/members/{members['Bob']}",
            headers={"X-Owner-Token": owner_token},
        )
        self.assertEqual(settled_del.status_code, 200)

        snap = self.client.get(
            "/api/rooms/ZERO55", headers={"X-Owner-Token": owner_token}
        ).json()
        self.assertEqual([m["name"] for m in snap["members"]], ["Alice", "Carol"])
        self.assertEqual(snap["summary"]["total_expense"], 300.0)
        bal = {b["name"]: b["net_cents"] for b in snap["balances"]}
        self.assertEqual(bal["Alice"], 10000)
        self.assertEqual(bal["Carol"], -10000)

        # Re-adding Bob reactivates cleanly
        readd = self.client.post(
            "/api/rooms/ZERO55/members",
            headers={"X-Owner-Token": owner_token},
            json={"name": "Bob"},
        )
        self.assertEqual(readd.status_code, 201)

    def test_edit_transaction_after_broadcast_and_equal_split_ui(self) -> None:
        # Verify equal split selector & edit modal are served (without custom split or recurring UI)
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("splitOptionsBox", home.text)
        self.assertIn("splitMemberChips", home.text)
        self.assertIn("editTxModal", home.text)
        self.assertNotIn("splitModeCustomBtn", home.text)
        self.assertNotIn("recurringBillForm", home.text)

        create_res = self.client.post(
            "/api/rooms",
            json={
                "name": "Flat 707",
                "members": ["Alice", "Bob", "Carol"],
                "code": "EDIT77",
                "require_approval": True,
            },
        )
        self.assertEqual(create_res.status_code, 201)
        owner_token = create_res.json()["owner_token"]
        members = {m["name"]: m["id"] for m in create_res.json()["members"]}

        # Approve Bob
        req_id = self.client.post(
            "/api/rooms/EDIT77/join-requests",
            json={"device_id": "dev-bob", "name": "Bob"},
        ).json()["request"]["id"]
        self.client.post(
            f"/api/rooms/EDIT77/join-requests/{req_id}/approve",
            headers={"X-Owner-Token": owner_token},
        )

        # Bob broadcasts an expense split across all 3
        tx_res = self.client.post(
            "/api/rooms/EDIT77/transactions",
            headers={"X-Device-Id": "dev-bob"},
            json={
                "paid_by_member_id": members["Bob"],
                "title": "Groceries",
                "amount": 300.0,
                "tx_date": "2026-12-16",
                "category": "Groceries",
            },
        )
        self.assertEqual(tx_res.status_code, 201)
        tx_id = tx_res.json()["transaction"]["id"]

        # Unapproved stranger cannot edit
        self.assertEqual(
            self.client.put(
                f"/api/rooms/EDIT77/transactions/{tx_id}",
                headers={"X-Device-Id": "dev-stranger"},
                json={
                    "paid_by_member_id": members["Alice"],
                    "title": "Hacked",
                    "amount": 10.0,
                },
            ).status_code,
            403,
        )

        # Owner connects via WS; Bob edits the broadcasted expense to ₹200 split between Alice & Bob only
        with self.client.websocket_connect(
            f"/ws/rooms/EDIT77?player=Alice&owner_token={owner_token}"
        ) as ws:
            ws.receive_json()  # connected
            ws.receive_json()  # presence_changed

            edit_res = self.client.put(
                f"/api/rooms/EDIT77/transactions/{tx_id}",
                headers={"X-Device-Id": "dev-bob"},
                json={
                    "paid_by_member_id": members["Alice"],
                    "title": "Milk & Bread",
                    "amount": 200.0,
                    "tx_date": "2026-12-15",
                    "category": "Food",
                    "split_member_ids": [members["Alice"], members["Bob"]],
                },
            )
            self.assertEqual(edit_res.status_code, 200)
            updated_tx = edit_res.json()["transaction"]
            self.assertEqual(updated_tx["title"], "Milk & Bread")
            self.assertEqual(updated_tx["amount"], 200.0)
            self.assertEqual(updated_tx["paid_by_name"], "Alice")

            snap = edit_res.json()["snapshot"]
            self.assertEqual(snap["summary"]["total_expense"], 200.0)
            bal = {b["name"]: b["net_cents"] for b in snap["balances"]}
            self.assertEqual(bal["Alice"], 10000)
            self.assertEqual(bal["Bob"], -10000)
            self.assertEqual(bal["Carol"], 0)

            ws_msg = ws.receive_json()
            self.assertEqual(ws_msg["event"], "tx_updated")
            self.assertEqual(ws_msg["payload"]["transaction"]["title"], "Milk & Bread")

        # Settlement created by owner cannot be edited by non-owner
        settle_res = self.client.post(
            "/api/rooms/EDIT77/transactions",
            headers={"X-Owner-Token": owner_token},
            json={
                "paid_by_member_id": members["Bob"],
                "title": "Settle up",
                "amount": 100.0,
                "tx_date": "2026-12-16",
                "tx_type": "settlement",
                "split_member_ids": [members["Alice"]],
            },
        )
        self.assertEqual(settle_res.status_code, 201)
        settle_id = settle_res.json()["transaction"]["id"]

        self.assertEqual(
            self.client.put(
                f"/api/rooms/EDIT77/transactions/{settle_id}",
                headers={"X-Device-Id": "dev-bob"},
                json={
                    "paid_by_member_id": members["Bob"],
                    "title": "Settle up",
                    "amount": 50.0,
                },
            ).status_code,
            403,
        )

    def test_category_breakdown_and_monthly_budget_tracker(self) -> None:
        from datetime import datetime, timezone

        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("roomCategoriesPane", home.text)
        self.assertIn("roomBudgetPane", home.text)
        self.assertIn("categoryBreakdownList", home.text)
        self.assertIn("budgetForm", home.text)

        create_res = self.client.post(
            "/api/rooms",
            json={
                "name": "Flat 808",
                "members": ["Alice", "Bob"],
                "code": "BUD808",
                "require_approval": True,
            },
        )
        self.assertEqual(create_res.status_code, 201)
        owner_token = create_res.json()["owner_token"]
        members = {m["name"]: m["id"] for m in create_res.json()["members"]}

        # Unapproved caller cannot update budget
        self.assertEqual(
            self.client.put(
                "/api/rooms/BUD808/budget",
                headers={"X-Device-Id": "dev-stranger"},
                json={"monthly_budget": 10000.0},
            ).status_code,
            403,
        )

        cur_month = datetime.now(timezone.utc).strftime("%Y-%m")
        self.client.post(
            "/api/rooms/BUD808/transactions",
            headers={"X-Owner-Token": owner_token},
            json={
                "paid_by_member_id": members["Alice"],
                "title": "Monthly Rent",
                "amount": 8000.0,
                "tx_date": f"{cur_month}-05",
                "category": "Rent",
            },
        )
        self.client.post(
            "/api/rooms/BUD808/transactions",
            headers={"X-Owner-Token": owner_token},
            json={
                "paid_by_member_id": members["Bob"],
                "title": "Vegetables",
                "amount": 2000.0,
                "tx_date": f"{cur_month}-06",
                "category": "Groceries",
            },
        )

        with self.client.websocket_connect(
            f"/ws/rooms/BUD808?player=Alice&owner_token={owner_token}"
        ) as ws:
            ws.receive_json()  # connected
            ws.receive_json()  # presence_changed

            put_res = self.client.put(
                "/api/rooms/BUD808/budget",
                headers={"X-Owner-Token": owner_token},
                json={"monthly_budget": 15000.0},
            )
            self.assertEqual(put_res.status_code, 200)
            snap = put_res.json()["snapshot"]
            self.assertEqual(snap["room"]["monthly_budget_cents"], 1500000)
            self.assertEqual(snap["summary"]["current_month_spend"], 10000.0)
            self.assertEqual(
                [(c["category"], c["amount"], c["percent"]) for c in snap["category_breakdown"]],
                [("Rent", 8000.0, 80.0), ("Groceries", 2000.0, 20.0)],
            )

            ws_msg = ws.receive_json()
            self.assertEqual(ws_msg["event"], "budget_updated")
            self.assertEqual(ws_msg["payload"]["budget"]["monthly_budget"], 15000.0)

        # Clear budget back to 0
        clear_res = self.client.put(
            "/api/rooms/BUD808/budget",
            headers={"X-Owner-Token": owner_token},
            json={"monthly_budget": 0},
        )
        self.assertEqual(clear_res.status_code, 200)
        self.assertEqual(clear_res.json()["snapshot"]["room"]["monthly_budget_cents"], 0)

    def test_personal_out_of_room_entries_and_settle_verification_ui(self) -> None:
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("settleConfirmModal", home.text)
        self.assertIn("settleConfirmInput", home.text)
        self.assertIn("roomPersonalPane", home.text)
        self.assertIn("personalEntryForm", home.text)
        self.assertIn("recentEntriesCard", home.text)
        self.assertIn("recentEntriesList", home.text)
        self.assertIn("viewAllReportBtn", home.text)

        create_res = self.client.post(
            "/api/rooms",
            json={
                "name": "Flat 909",
                "members": ["Alice", "Bob"],
                "code": "PER909",
                "require_approval": True,
            },
        )
        self.assertEqual(create_res.status_code, 201)
        owner_token = create_res.json()["owner_token"]
        members = {m["name"]: m["id"] for m in create_res.json()["members"]}

        # Approve Bob's device
        req_id = self.client.post(
            "/api/rooms/PER909/join-requests",
            json={"device_id": "dev-bob", "name": "Bob"},
        ).json()["request"]["id"]
        self.client.post(
            f"/api/rooms/PER909/join-requests/{req_id}/approve",
            headers={"X-Owner-Token": owner_token},
        )

        # Add one flat expense so we can verify personal entries never alter room totals/balances
        room_tx = self.client.post(
            "/api/rooms/PER909/transactions",
            headers={"X-Owner-Token": owner_token, "X-Device-Id": "dev-alice"},
            json={
                "paid_by_member_id": members["Alice"],
                "title": "Electricity",
                "amount": 400.0,
                "tx_date": "2026-12-17",
            },
        )
        self.assertEqual(room_tx.status_code, 201)

        # Unapproved stranger cannot read or create personal entries
        self.assertEqual(
            self.client.get(
                "/api/rooms/PER909/personal-entries",
                headers={"X-Device-Id": "dev-stranger"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/rooms/PER909/personal-entries",
                headers={"X-Device-Id": "dev-stranger"},
                json={
                    "friend_name": "Rohan",
                    "direction": "gave",
                    "title": "Tea",
                    "amount": 50.0,
                },
            ).status_code,
            403,
        )

        # Alice logs out-of-room personal entries for outside friend Rohan
        gave_res = self.client.post(
            "/api/rooms/PER909/personal-entries",
            headers={"X-Owner-Token": owner_token, "X-Device-Id": "dev-alice"},
            json={
                "friend_name": "Rohan",
                "direction": "gave",
                "title": "Movie ticket",
                "amount": 500.0,
                "entry_date": "2026-12-17",
            },
        )
        self.assertEqual(gave_res.status_code, 201)
        gave_id = gave_res.json()["entry"]["id"]

        recv_res = self.client.post(
            "/api/rooms/PER909/personal-entries",
            headers={"X-Owner-Token": owner_token, "X-Device-Id": "dev-alice"},
            json={
                "friend_name": "Rohan",
                "direction": "received",
                "title": "Part repayment",
                "amount": 150.0,
                "entry_date": "2026-12-17",
            },
        )
        self.assertEqual(recv_res.status_code, 201)

        personal_summary = recv_res.json()["personal"]["summary"]
        self.assertEqual(personal_summary["count"], 2)
        self.assertEqual(personal_summary["receivable"], 350.0)
        self.assertEqual(personal_summary["payable"], 0.0)
        self.assertEqual(personal_summary["net"], 350.0)
        self.assertEqual(len(recv_res.json()["personal"]["friend_balances"]), 1)
        self.assertEqual(
            recv_res.json()["personal"]["friend_balances"][0]["friend_name"], "Rohan"
        )
        self.assertEqual(
            recv_res.json()["personal"]["friend_balances"][0]["net_amount"], 350.0
        )

        # Shared room totals and settlements must stay completely untouched
        snap = self.client.get(
            "/api/rooms/PER909",
            headers={"X-Owner-Token": owner_token, "X-Device-Id": "dev-alice"},
        ).json()
        self.assertEqual(snap["summary"]["total_expense"], 400.0)
        self.assertEqual(snap["summary"]["transaction_count"], 1)
        self.assertEqual(len(snap["settlements"]), 1)
        self.assertEqual(snap["settlements"][0]["amount"], 200.0)

        # Entries are private per device (Bob sees none of Alice's personal entries & cannot delete hers)
        bob_list = self.client.get(
            "/api/rooms/PER909/personal-entries",
            headers={"X-Device-Id": "dev-bob"},
        )
        self.assertEqual(bob_list.status_code, 200)
        self.assertEqual(bob_list.json()["entries"], [])

        bob_del = self.client.delete(
            f"/api/rooms/PER909/personal-entries/{gave_id}",
            headers={"X-Device-Id": "dev-bob"},
        )
        self.assertEqual(bob_del.status_code, 404)

        # Alice can delete her own personal entry
        alice_del = self.client.delete(
            f"/api/rooms/PER909/personal-entries/{gave_id}",
            headers={"X-Owner-Token": owner_token, "X-Device-Id": "dev-alice"},
        )
        self.assertEqual(alice_del.status_code, 200)
        self.assertEqual(alice_del.json()["personal"]["summary"]["payable"], 150.0)
        self.assertEqual(alice_del.json()["personal"]["summary"]["net"], -150.0)


if __name__ == "__main__":
    unittest.main()
