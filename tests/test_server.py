import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(__file__))
SERVER = os.path.join(ROOT, "anker_virtual_meter", "server.py")


def load_module(options):
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(options, f)
    old = os.environ.get("OPTIONS_PATH")
    old_token = os.environ.get("HA_TOKEN")
    os.environ["OPTIONS_PATH"] = path
    os.environ["HA_TOKEN"] = "test-token"
    try:
        spec = importlib.util.spec_from_file_location("avm_server", SERVER)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        os.unlink(path)
        if old is None:
            os.environ.pop("OPTIONS_PATH", None)
        else:
            os.environ["OPTIONS_PATH"] = old
        if old_token is None:
            os.environ.pop("HA_TOKEN", None)
        else:
            os.environ["HA_TOKEN"] = old_token


class AggregatorTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module({
            "include_entities": ["sensor.total", "sensor.local", "sensor.bad"],
            "subtract_entities": ["sensor.duplicate"],
            "poll_interval": 1,
            "stale_after": 60,
            "api_failure_hold": 5,
            "min_power": 0,
            "max_power": 800,
            "listen_port": 18080,
            "device_name": "Test Meter",
            "device_mac": "02:AA:BB:CC:DD:EE",
            "device_ip": "192.0.2.10",
            "wifi_ssid": "Test Network",
        })

    def test_sum_subtract_and_clamp(self):
        states = {
            "sensor.total": self.mod.EntityReading(700, True, 0, "ok"),
            "sensor.local": self.mod.EntityReading(250, True, 0, "ok"),
            "sensor.bad": self.mod.EntityReading(0, False, 0, "unavailable"),
            "sensor.duplicate": self.mod.EntityReading(100, True, 0, "ok"),
        }
        total, _ = self.mod.calculate_power(states)
        self.assertEqual(total, 800)

    def test_invalid_and_stale_are_zero(self):
        now = time.time()
        payloads = {
            "sensor.total": {"state": "unknown", "last_updated": "2026-01-01T00:00:00+00:00"},
            "sensor.local": {"state": "42", "last_updated": "2020-01-01T00:00:00+00:00"},
            "sensor.bad": {"state": "nan", "last_updated": "2026-01-01T00:00:00+00:00"},
            "sensor.duplicate": {"state": "unavailable", "last_updated": "2026-01-01T00:00:00+00:00"},
        }
        with patch.object(self.mod.time, "time", return_value=now):
            readings = {k: self.mod.parse_state(k, v, now) for k, v in payloads.items()}
        total, detail = self.mod.calculate_power(readings)
        self.assertEqual(total, 0)
        self.assertTrue(all(not x["valid"] for x in detail.values()))

    def test_payload_total_matches_phase_sum(self):
        body = self.mod.em_status(321.5)
        self.assertEqual(body["total_act_power"], 321.5)
        self.assertEqual(body["a_act_power"] + body["b_act_power"] + body["c_act_power"], 321.5)

    def test_identity_matches_anker_supported_standard_pro3em(self):
        info = self.mod.device_info()
        self.assertEqual(info["model"], "SPEM-003CEBEU")
        self.assertEqual(info["type"], "SPEM-003CEBEU")
        self.assertEqual(info["name"], "Test Meter")
        self.assertEqual(info["id"], "shellypro3em-02aabbccddee")
        self.assertEqual(info["mac"], "02AABBCCDDEE")

    def test_management_rpc_surface_is_complete_and_consistent(self):
        status = self.mod.rpc_result("Shelly.GetStatus", {}, 321.5)
        config = self.mod.rpc_result("Shelly.GetConfig", {}, 321.5)
        self.assertEqual(status["em:0"]["total_act_power"], 321.5)
        self.assertEqual(status["wifi"]["status"], "got ip")
        self.assertFalse(status["cloud"]["connected"])
        self.assertEqual(config["sys"]["device"]["profile"], "triphase")
        self.assertEqual(config["wifi"]["sta"]["ip"], "192.0.2.10")
        self.assertFalse(config["cloud"]["enable"])
        self.assertIsNone(config["cloud"]["server"])

    def test_expected_rpc_methods_all_dispatch(self):
        for method in self.mod.RPC_METHODS:
            with self.subTest(method=method):
                result = self.mod.rpc_result(method, {"id": 0}, 123.0)
                self.assertIsInstance(result, dict)

    def test_unknown_rpc_method_is_rejected(self):
        with self.assertRaises(KeyError):
            self.mod.rpc_result("Nope.Bad", {}, 0.0)


if __name__ == "__main__":
    unittest.main()
