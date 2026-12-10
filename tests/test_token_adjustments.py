"""The monitor forwards balance deltas without reading and overwriting a balance."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.logs import router
from app.services.monitor_service import MonitorService, TokenAdminError


class TokenAdjustmentTest(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.monitor = MonitorService(
            nodes=(), monitor_database=root / "index.db",
            service_database=root / "unused.db", service_url="http://127.0.0.1:43338",
            service_admin_secret="synthetic-admin", ledger_backend="go",
        )
        app = FastAPI()
        app.include_router(router)
        app.state.monitor = self.monitor
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_adjustments_are_forwarded_as_one_patch_without_an_absolute_balance(self):
        for field in ("add_remaining", "subtract_remaining"):
            with self.subTest(field=field), patch.object(
                self.monitor, "_token_admin_request", return_value={"remaining": 125, "used": 7}
            ) as upstream:
                response = self.client.patch("/api/logs/tokens/synthetic-id", json={field: 25})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["data"], {"remaining": 125, "used": 7})
                upstream.assert_called_once_with("PATCH", "/admin/tokens/synthetic-id", {field: 25})

    def test_zero_remaining_is_forwarded_through_balance_endpoint(self):
        with patch.object(
            self.monitor,
            "_token_admin_request",
            return_value={"remaining": 0, "leased_available": 0, "total_remaining": 0, "used": 7},
        ) as upstream:
            response = self.client.patch(
                "/api/logs/tokens/synthetic-id", json={"zero_remaining": True}
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["data"]["total_remaining"], 0)
            upstream.assert_called_once_with(
                "PATCH", "/admin/tokens/synthetic-id", {"zero_remaining": True}
            )

        self.monitor.balance_service_url = "http://127.0.0.1:43339"
        with patch("urllib.request.urlopen") as upstream:
            upstream.return_value.__enter__.return_value.read.return_value = (
                b'{"code":200,"data":{"remaining":0,"leased_available":0,"total_remaining":0}}'
            )
            self.monitor.update_token_record("synthetic-id", {"zero_remaining": True})
            request = upstream.call_args.args[0]
            self.assertEqual(request.full_url, "http://127.0.0.1:43339/admin/tokens/synthetic-id")
            self.assertEqual(upstream.call_args.kwargs["timeout"], 35)

    def test_invalid_adjustments_never_reach_the_ledger(self):
        invalid = [
            {"add_remaining": 1, "subtract_remaining": 1},
            {"add_remaining": 1, "remaining": 100},
            {"subtract_remaining": 1, "used": 0},
            {"add_remaining": 1, "enabled": True},
            {"add_remaining": 1, "expires_at": None},
            {"add_remaining": 1, "typo": 2},
            {"zero_remaining": False},
            {"zero_remaining": 1},
            {"zero_remaining": "true"},
            {"zero_remaining": None},
            {"zero_remaining": True, "enabled": False},
            {"zero_remaining": True, "add_remaining": 1},
        ]
        for field in ("add_remaining", "subtract_remaining"):
            invalid.extend({field: amount} for amount in [0, -1, 1.5, 1.0, True, "5", None, 1_000_000_001])
        with patch.object(self.monitor, "_token_admin_request") as upstream:
            for payload in invalid:
                with self.subTest(payload=payload):
                    self.assertEqual(self.client.patch("/api/logs/tokens/id", json=payload).status_code, 422)
            upstream.assert_not_called()

    def test_insufficient_balance_is_not_retried_or_converted_to_an_absolute_edit(self):
        with patch.object(self.monitor, "_token_admin_request",
                          side_effect=TokenAdminError(409, "insufficient remaining balance")) as upstream:
            response = self.client.patch("/api/logs/tokens/id", json={"subtract_remaining": 100})
            self.assertEqual(response.status_code, 409)
            upstream.assert_called_once_with("PATCH", "/admin/tokens/id", {"subtract_remaining": 100})

    def test_existing_absolute_edit_and_expiry_clear_remain_supported(self):
        payload = {"remaining": 200, "used": 7, "enabled": False, "expires_at": None}
        with patch.object(self.monitor, "_token_admin_request", return_value=payload) as upstream:
            response = self.client.patch("/api/logs/tokens/id", json=payload)
            self.assertEqual(response.status_code, 200)
            upstream.assert_called_once_with("PATCH", "/admin/tokens/id", payload)

    def test_only_deltas_use_the_configured_loopback_control_endpoint(self):
        self.monitor.balance_service_url = "http://127.0.0.1:43339"
        with patch("urllib.request.urlopen") as upstream:
            upstream.return_value.__enter__.return_value.read.return_value = (
                b'{"code":200,"data":{"remaining":125,"used":7}}'
            )
            self.monitor.update_token_record("synthetic-id", {"add_remaining": 25})
            request = upstream.call_args.args[0]
            self.assertEqual(request.full_url, "http://127.0.0.1:43339/admin/tokens/synthetic-id")
            self.assertEqual(request.get_method(), "PATCH")
            self.assertEqual(request.get_header("X-admin-secret"), "synthetic-admin")
            self.assertEqual(upstream.call_args.kwargs["timeout"], 35)
            self.monitor.update_token_record("synthetic-id", {"enabled": False})
            self.assertEqual(upstream.call_args.args[0].full_url,
                             "http://127.0.0.1:43338/admin/tokens/synthetic-id")
            self.monitor.list_token_records()
            self.assertEqual(upstream.call_args.args[0].full_url,
                             "http://127.0.0.1:43338/admin/tokens")

    def test_balance_control_origin_cannot_receive_admin_credentials_off_host(self):
        for endpoint in ["https://example.com", "http://127.0.0.1:43339/path",
                         "http://name:secret@127.0.0.1:43339", "http://127.0.0.1:43339?x=1"]:
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                MonitorService(nodes=(), monitor_database=Path("unused"),
                               service_database=Path("unused"), service_url="http://127.0.0.1:43338",
                               balance_service_url=endpoint)
