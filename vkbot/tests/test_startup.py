"""Fail-closed bridge startup diagnostics must never disclose private data."""
import importlib
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "rootfs/app"))
vkbot = importlib.import_module("vkbot")


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"BRIDGE_USER_ID": "123", "BRIDGE_GROUP_ID": "456"})
        self.env.start()
        for name, value in (("VK_TOKEN", "PRIVATE-vk-token"), ("API_TOKEN", "PRIVATE-api-token"),
                            ("BRIDGE_ENABLED", True), ("BRIDGE", None)):
            patcher = patch.object(vkbot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.env.stop)

    def refused(self, expected, store_error=None):
        with patch.object(vkbot, "log") as log, \
                patch.object(vkbot, "VkApi") as api, \
                patch.object(vkbot, "QueueDB") as queue, \
                patch.object(vkbot, "ThreadingHTTPServer") as server, \
                patch.object(vkbot, "BridgeStore", side_effect=store_error) as store:
            self.assertEqual(vkbot.main(), 1)
            log.assert_called_once_with("fatal", expected)
            api.return_value.call.assert_not_called()
            queue.assert_not_called()
            server.assert_not_called()
            self.assertIsNone(vkbot.BRIDGE)
            if store_error is None:
                store.assert_not_called()

    def test_missing_api_token(self):
        for token in ("", "  \t"):
            with self.subTest(token=token), patch.object(vkbot, "API_TOKEN", token):
                self.refused("Private bridge API_TOKEN is required; startup refused")

    def test_invalid_identity_names_only(self):
        for field in ("BRIDGE_USER_ID", "BRIDGE_GROUP_ID"):
            for value in (None, "", "0", "-1", "PRIVATE-invalid-id", "1.5"):
                with self.subTest(field=field, value=value), patch.dict(os.environ):
                    if value is None:
                        os.environ.pop(field, None)
                    else:
                        os.environ[field] = value
                    self.refused(f"Private bridge {field} must be a positive integer; startup refused")

    def test_storage_error_class_without_message_or_path(self):
        for error in (PermissionError("PRIVATE /secret/path"), RuntimeError("PRIVATE-api-token")):
            with self.subTest(error=type(error).__name__):
                self.refused("Private bridge storage initialization failed "
                             f"({type(error).__name__}); startup refused", error)

    def test_storage_sqlite_numeric_code_only(self):
        error = sqlite3.OperationalError("PRIVATE SQL /secret/path")
        error.sqlite_errorcode = 14
        error.sqlite_errorname = "PRIVATE-name"
        self.refused("Private bridge storage initialization failed "
                     "(OperationalError; sqlite_errorcode=14); startup refused", error)

    def test_custom_exception_class_and_invalid_code_are_not_logged(self):
        error = type("PRIVATE_class", (sqlite3.OperationalError,), {})("PRIVATE")
        error.sqlite_errorcode = "PRIVATE-code"
        self.refused("Private bridge storage initialization failed "
                     "(OperationalError); startup refused", error)

    def test_service_failure_closes_store_and_remains_private(self):
        with patch.object(vkbot, "BridgeStore") as store, \
                patch.object(vkbot, "Bridge", side_effect=RuntimeError("PRIVATE")), \
                patch.object(vkbot, "log") as log, patch.object(vkbot, "QueueDB") as queue:
            store.return_value.close.side_effect = OSError("PRIVATE close path")
            self.assertEqual(vkbot.main(), 1)
            store.return_value.close.assert_called_once_with()
            log.assert_called_once_with("fatal", "Private bridge service initialization failed "
                                        "(RuntimeError); startup refused")
            queue.assert_not_called()
            self.assertIsNone(vkbot.BRIDGE)

    def test_corrupt_store_is_not_deleted_or_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "bridge.db"
            content = b"PRIVATE not a SQLite database"
            path.write_bytes(content)
            with patch.object(vkbot, "DATA_DIR", tmp), patch.object(vkbot, "log") as log, \
                    patch.object(vkbot, "QueueDB") as queue:
                self.assertEqual(vkbot.main(), 1)
                log.assert_called_once_with("fatal", "Private bridge storage initialization failed "
                                            "(DatabaseError; sqlite_errorcode=26); startup refused")
                queue.assert_not_called()
            self.assertEqual(path.read_bytes(), content)


if __name__ == "__main__":
    unittest.main()
