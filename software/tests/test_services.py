import importlib.util
import json
import logging
import os
import unittest
from pathlib import Path
from unittest import mock
import fixtures  # noqa: F401  (puts software/ on sys.path)

SERVICES_DIR = fixtures.SOFTWARE_DIR.parent / "services"


def _load_notebook_module(notebook_name: str, filename: str) -> dict:
    """Executes the %%writefile `<filename>` cell of a notebook in an isolated namespace."""
    nb = json.loads((SERVICES_DIR / notebook_name).read_text(encoding="utf-8"))
    source = None
    for cell in nb["cells"]:
        if cell.get("cell_type") != "code":
            continue
        text = "".join(cell.get("source", []))
        if text.startswith(f"%%writefile {filename}"):
            source = text.split("\n", 1)[1]
            break
    assert source is not None, f"%%writefile {filename} cell not found in {notebook_name}"
    namespace = {"__name__": f"notebook_{Path(filename).stem}"}
    with mock.patch("os.getcwd", return_value=str(SERVICES_DIR)), \
            mock.patch("logging.config.fileConfig"):
        exec(compile(source, str(SERVICES_DIR / filename), "exec"), namespace)
    return namespace


class ProtocolTest(unittest.TestCase):

    def test_protocol_imports_without_stm_api_key_and_supports_utf8(self):
        spec = importlib.util.spec_from_file_location("protocol_no_key", fixtures.SOFTWARE_DIR / "communication" / "protocol.py")
        module = importlib.util.module_from_spec(spec)
        env = {k: v for k, v in os.environ.items() if k != "STM_API_KEY"}
        with mock.patch.dict(os.environ, env, clear=True):
            spec.loader.exec_module(module)
            self.assertEqual(module.ROUTING_KEY_STM_NOTIFICATION, "stm.notification.service")
            with self.assertRaises(KeyError):
                _ = module.STM_API_HEADER
            payload = {"city": "Montréal", "stop": "Côte-des-Neiges"}
            self.assertEqual(module.decode_json(module.encode_json(payload)), payload)


class TelemetryValidationServiceTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.ns = _load_notebook_module("Telemetry-Validation-Service.ipynb", "telemetry_validation_service.py")

    def _make_service(self, route_doc):
        cls = self.ns["TelemetryValidationService"]
        service = object.__new__(cls)
        service._logger = logging.getLogger("TelemetryValidationServiceTest")
        service._logger.setLevel(logging.CRITICAL)
        service._route_stops_cache = {}
        service.channel = None
        service.mongodb_client = mock.Mock()
        service.mongodb_client.database = {"bus_stops": mock.Mock()}
        service.mongodb_client.database["bus_stops"].find_one.return_value = route_doc
        service.send_message = mock.Mock()
        return service

    def test_setup_does_not_declare_outbound_local_queues(self):
        service = self._make_service(None)
        service.declare_local_queue = mock.Mock()
        with mock.patch("communication.rpc_server.RPCServer.setup") as super_setup:
            service.setup()
        super_setup.assert_called_once()
        service.declare_local_queue.assert_not_called()

    def test_process_telemetry_acks_caches_routes_and_handles_terminal_and_oob_stops(self):
        route_doc = {
            "route_id": 24,
            "routes": [
                {"stop_sequence": 2, "stop_name": "End", "latitude": 45.502, "longitude": -73.570},
                {"stop_sequence": 1, "stop_name": "Start", "latitude": 45.500, "longitude": -73.570},
            ],
        }
        service = self._make_service(route_doc)
        payload = json.dumps({
            "data": [
                # Terminal stop, slightly off (0.7 km -> triggers next-stop check at last index without IndexError)
                {"vehicle.trip.route_id": "24", "vehicle.current_stop_sequence": 2,
                 "vehicle.position.latitude": 45.508, "vehicle.position.longitude": -73.570},
                # Out-of-range stop_sequence -> NOT_FOUND without IndexError
                {"vehicle.trip.route_id": "24", "vehicle.current_stop_sequence": 99,
                 "vehicle.position.latitude": 45.500, "vehicle.position.longitude": -73.570},
                # On-stop vehicle -> OK
                {"vehicle.trip.route_id": "24", "vehicle.current_stop_sequence": 1,
                 "vehicle.position.latitude": 45.500, "vehicle.position.longitude": -73.570},
            ]
        }).encode("utf-8")
        ch = mock.Mock()
        mthd = mock.Mock(delivery_tag=42)

        service.process_telemetry(ch, mthd, None, payload)

        ch.basic_ack.assert_called_once_with(delivery_tag=42)
        # Cached: MongoDB queried only once for all 3 vehicles on route 24
        service.mongodb_client.database["bus_stops"].find_one.assert_called_once_with({"route_id": 24})
        self.assertEqual(service.send_message.call_count, 2)
        view_msg = service.send_message.call_args_list[0].args[1]
        anomaly_msg = service.send_message.call_args_list[1].args[1]
        statuses = [row["vehicle.position.coordinates.status"] for row in view_msg["data"]]
        self.assertEqual(statuses, ["ANOMALY", "NOT_FOUND", "OK"])
        self.assertEqual(len(anomaly_msg["data"]), 1)
        self.assertEqual(len(view_msg["data"]), 3)


class NotificationServiceTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.ns = _load_notebook_module("Notification-Service.ipynb", "notification_service.py")

    def test_gtfs_enums_match_spec_and_handle_missing(self):
        occ = self.ns["OccupancyStatus"]
        stop = self.ns["VehicleStopStatus"]
        self.assertEqual(occ.parse(0), "EMPTY")
        self.assertEqual(occ.parse(1), "MANY_SEATS_AVAILABLE")
        self.assertEqual(occ.parse(5), "FULL")
        self.assertEqual(occ.parse(8), "NOT_BOARDABLE")
        self.assertEqual(occ.parse(None), "NO_DATA_AVAILABLE")
        self.assertEqual(stop.parse(0), "INCOMING_AT")
        self.assertEqual(stop.parse(1), "STOPPED_AT")
        self.assertEqual(stop.parse(2), "IN_TRANSIT_TO")
        self.assertEqual(stop.parse(None), "UNKNOWN")

    def test_send_alert_acks_escapes_html_and_tolerates_missing_fields(self):
        cls = self.ns["NotificationService"]
        service = object.__new__(cls)
        service._logger = logging.getLogger("NotificationServiceTest")
        service._logger.setLevel(logging.CRITICAL)
        service.channel = None
        service.host = "smtp.example.test"
        service.sender = "sender@example.test"
        service.password = "pw"
        service.receiver = "rcpt@example.test"
        sent = []
        service._connect_and_send = sent.append

        payload = json.dumps({
            "data": [{
                "vehicle.trip.route_id": "24",
                "vehicle.current_bus_stop": "<script>alert(1)</script>",
                "vehicle.current_status": 0,
                "vehicle.occupancy_status": 1,
            }]
        }).encode("utf-8")
        ch = mock.Mock()
        mthd = mock.Mock(delivery_tag=7)

        service.send_alert(ch, mthd, None, payload)

        ch.basic_ack.assert_called_once_with(delivery_tag=7)
        self.assertEqual(len(sent), 1)
        body = sent[0].get_payload(0).get_payload(decode=True).decode("utf-8")
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertIn("INCOMING_AT", body)
        self.assertIn("MANY_SEATS_AVAILABLE", body)


if __name__ == "__main__":
    unittest.main()
