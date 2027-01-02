"""Stall controls are private typed decisions, never permission grants."""
import concurrent.futures
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_bridge as fixtures
from bridge import BridgeError, BridgeStore, RETENTION, TTL


class StallTests(unittest.TestCase):
    setUp = fixtures.BridgeTests.setUp
    tearDown = fixtures.BridgeTests.tearDown
    call = fixtures.BridgeTests.call

    def stall(self, request_id="stalled", text="PRIVATE stalled task"):
        return self.call("stalls", client_id="client", instance_id="epoch", request_id=request_id, text=text)

    def decisions(self):
        return self.bridge.route("GET", "/bridge/stall-decisions",
                                 {"client_id": ["client"], "instance_id": ["epoch"]}, None)["decisions"]

    def event(self, key, decision="wait", **changes):
        event = fixtures.BridgeTests.event(self, key)
        event["object"]["payload"] = {"stall": key, "decision": decision}
        event["object"].update(changes)
        return event

    def test_contract_idempotency_and_distinct_permission_namespace(self):
        item = self.stall()
        self.assertEqual(set(item), {"ok", "id", "status", "expires_at"})
        self.assertEqual(item["expires_at"], self.now + 3600)
        self.assertEqual(item, self.stall())
        permission = fixtures.BridgeTests.request(self, "stalled", "permission")
        self.assertNotEqual(permission["id"], item["id"])
        self.assertEqual(self.decisions(), [{"id": item["id"], "request_id": "stalled",
                                            "status": "pending", "expires_at": self.now + TTL}])
        with self.assertRaises(BridgeError) as error:
            self.stall(text="changed")
        self.assertEqual(error.exception.status, 409)

    def test_callback_identity_schema_and_cross_type_isolation(self):
        item = self.stall()
        permission = fixtures.BridgeTests.request(self)
        for change in ({"user_id": 124}, {"peer_id": 124}, {"user_id": True},
                       {"peer_id": "123"}, {"payload": {"stall": item["id"], "decision": "once"}},
                       {"payload": {"stall": item["id"], "decision": "wait", "extra": 1}}):
            self.assertFalse(self.bridge.handle_event(self.event(item["id"], **change)))
        wrong_group = self.event(item["id"])
        wrong_group["group_id"] = 457
        self.assertFalse(self.bridge.handle_event(wrong_group))
        self.assertFalse(self.bridge.handle_event(self.event(permission["id"])))
        self.assertFalse(self.bridge.handle_event(fixtures.BridgeTests.event(self, item["id"])))
        for route, key in (("stall-cancel", permission["id"]), ("cancel", item["id"])):
            with self.assertRaises(BridgeError):
                self.call(route, client_id="client", instance_id="epoch", id=key)
        self.assertTrue(self.bridge.handle_event(self.event(item["id"], "stop")))
        self.assertFalse(self.bridge.handle_event(self.event(item["id"])))
        self.assertEqual(self.decisions()[0]["status"], "stop")
        self.assertEqual(fixtures.BridgeTests.decisions(self)[0]["status"], "pending")

    def test_atomic_one_time_wait_or_stop(self):
        item = self.stall()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(lambda i: self.bridge.handle_event(
                self.event(item["id"], "wait" if i % 2 else "stop")), range(20)))
        self.assertEqual(sum(outcomes), 1)
        self.assertIn(self.decisions()[0]["status"], ("wait", "stop"))

    def test_expiry_cancels_pending_wait_stop_without_automatic_stop(self):
        for decision in (None, "wait", "stop"):
            item = self.stall(str(decision))
            if decision:
                self.assertTrue(self.bridge.handle_event(self.event(item["id"], decision)))
        self.now += TTL
        self.assertEqual({r["status"] for r in self.decisions()}, {"expired"})
        self.assertFalse(self.bridge.handle_event(self.event(item["id"], "stop")))
        self.assertFalse(self.bridge.deliver_once())
        self.api.call.assert_not_called()

    def test_cancel_and_epoch_invalidate_recorded_decisions(self):
        for decision in (None, "wait", "stop"):
            item = self.stall(str(decision))
            if decision:
                self.bridge.handle_event(self.event(item["id"], decision))
            for _ in range(2):
                self.call("stall-cancel", client_id="client", instance_id="epoch", id=item["id"])
        self.assertEqual({r["status"] for r in self.decisions()}, {"cancelled"})
        for decision in ("wait", "stop", "pending"):
            item = self.stall(decision + "new")
            if decision != "pending":
                self.bridge.handle_event(self.event(item["id"], decision))
        self.call("register", client_id="client", instance_id="new")
        with self.assertRaises(BridgeError) as error:
            self.decisions()
        self.assertEqual(error.exception.status, 409)
        self.assertFalse(self.bridge.deliver_once())
        self.assertFalse(self.bridge.handle_event(self.event(item["id"])))
        self.assertEqual({r[0] for r in self.store._conn.execute("SELECT status FROM stalls")}, {"cancelled"})

    def test_keyboard_retry_and_no_global_cooldown(self):
        item = self.stall()
        self.api.call.side_effect = RuntimeError("PRIVATE failure")
        self.bridge.deliver_once()
        first = self.api.call.call_args.kwargs
        buttons = json.loads(first["keyboard"])["buttons"][0]
        self.assertEqual([b["action"]["label"] for b in buttons], ["Продолжить ждать", "Остановить задачу"])
        self.assertEqual([json.loads(b["action"]["payload"]) for b in buttons],
                         [{"stall": item["id"], "decision": d} for d in ("wait", "stop")])
        self.now += 20
        self.api.call.side_effect = None
        self.bridge.deliver_once()
        self.assertEqual(first["random_id"], self.api.call.call_args.kwargs["random_id"])
        self.stall("second")
        self.assertTrue(self.bridge.deliver_once())
        self.assertEqual(self.api.call.call_count, 3)

    def test_retry_capacity_retention_and_restart(self):
        item = self.stall()
        self.store.close()
        self.store = BridgeStore(self.tmp.name + "/private.db", clock=lambda: self.now)
        self.bridge.store = self.store
        self.assertEqual(item, self.stall())
        with patch("bridge.MAX_ROWS", 1):
            with self.assertRaises(BridgeError) as error:
                self.stall("overflow")
            self.assertEqual(error.exception.status, 503)
        self.api.call.side_effect = RuntimeError("PRIVATE failure")
        for _ in range(8):
            self.bridge.deliver_once()
            self.now += 400
        self.assertEqual(self.api.call.call_count, 5)
        self.assertEqual(self.store._conn.execute("SELECT text FROM outbox").fetchone()[0], "")
        self.now += RETENTION + TTL
        self.store.cleanup()
        for table in ("stalls", "outbox", "clients"):
            self.assertEqual(self.store._conn.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)

    def test_pre_dispatch_guard_and_stop(self):
        self.stall()
        self.bridge.stop.set()
        self.assertFalse(self.bridge.deliver_once())
        self.api.call.assert_not_called()
        self.bridge.stop.clear()
        def dispatch(method, _guard, **params):
            self.now += TTL
            self.assertFalse(_guard())
        self.api.call.side_effect = dispatch
        self.assertTrue(self.bridge.deliver_once())
        self.assertEqual(self.decisions()[0]["status"], "expired")

    def test_existing_database_migration_preserves_permission_and_report(self):
        permission = fixtures.BridgeTests.request(self)
        self.call("report", client_id="client", instance_id="epoch", report_id="report", text="PRIVATE report")
        self.store.close()
        # Model the exact pre-stall schema without touching any production database.
        conn = sqlite3.connect(self.tmp.name + "/private.db")
        if "stall_key" in {r[1] for r in conn.execute("PRAGMA table_info(outbox)")}:
            conn.execute("ALTER TABLE outbox DROP COLUMN stall_key")
        conn.execute("DROP TABLE IF EXISTS stalls")
        conn.commit()
        conn.close()
        self.store = BridgeStore(self.tmp.name + "/private.db", clock=lambda: self.now)
        self.bridge.store = self.store
        self.assertEqual(fixtures.BridgeTests.request(self), permission)
        self.stall()
        for _ in range(3):
            self.assertTrue(self.bridge.deliver_once())
        self.assertFalse(self.bridge.deliver_once())
