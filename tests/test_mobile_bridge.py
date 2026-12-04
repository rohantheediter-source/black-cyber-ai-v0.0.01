import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dashboard.server import DashboardServer


class _DummyWebSocket:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.bytes_sent: list[bytes] = []
        self.json_sent: list[dict] = []
        self.closed = False

    async def send_bytes(self, data: bytes) -> None:
        if self.fail:
            raise RuntimeError("socket closed")
        self.bytes_sent.append(data)

    async def send_json(self, data: dict) -> None:
        if self.fail:
            raise RuntimeError("socket closed")
        self.json_sent.append(data)

    async def close(self, code: int = 1000) -> None:
        self.closed = True


class MobileBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_speaker_client_broadcast_and_pruning(self):
        srv = DashboardServer()
        srv._loop = asyncio.get_running_loop()
        self.assertFalse(srv.has_speaker_clients())

        good_ws = _DummyWebSocket()
        dead_ws = _DummyWebSocket(fail=True)
        srv._speaker_clients.add(good_ws)
        srv._speaker_clients.add(dead_ws)
        self.assertTrue(srv.has_speaker_clients())

        pcm = b"\x01\x00\x02\x00"
        await srv.broadcast_speaker_pcm(pcm)
        self.assertEqual(good_ws.bytes_sent, [pcm])
        self.assertNotIn(dead_ws, srv._speaker_clients)

        await srv.broadcast_speaker_control({"type": "interrupt"})
        self.assertEqual(good_ws.json_sent, [{"type": "interrupt"}])

        await srv.stop()
        self.assertTrue(good_ws.closed)
        self.assertFalse(srv.has_speaker_clients())

    def test_cors_and_speaker_route_registered(self):
        srv = DashboardServer()
        paths = {getattr(r, "path", "") for r in srv.app.routes}
        self.assertIn("/ws/phone-speaker", paths)

        cors = [m for m in srv.app.user_middleware if "CORSMiddleware" in str(m.cls)]
        self.assertTrue(cors, "CORSMiddleware should be attached")
        origins = cors[0].kwargs.get("allow_origins", [])
        self.assertIn("https://localhost", origins)
        self.assertIn("capacitor://localhost", origins)
        self.assertIn("http://localhost", origins)


if __name__ == "__main__":
    unittest.main()
