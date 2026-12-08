import hashlib
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from verify_macos_gateway import maps_executable, verify


@unittest.skipUnless(sys.platform == "darwin", "requires Darwin process inspection")
class LiveGatewayTest(unittest.TestCase):
    def test_compares_real_listener_with_release_digest(self):
        content = {"status": "healthy"}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/health" else 404)
                self.end_headers()
                self.wfile.write(json.dumps(content).encode())

            def log_message(self, *_):
                pass

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port
                executable = Path(subprocess.check_output(
                    ["/bin/ps", "-p", str(os.getpid()), "-o", "comm="], text=True).strip())
                expected = hashlib.sha256(executable.read_bytes()).hexdigest()
                self.assertTrue(verify(port, "/health", expected)["matches_expected"])
                mismatch = verify(port, "/health", "0" * 64)
                self.assertFalse(mismatch["matches_expected"])
                self.assertEqual(mismatch["sha256"], expected)
                with self.assertRaisesRegex(ValueError, "HTTP 404"):
                    verify(port, "/unknown", expected)
                content["status"] = "degraded"
                with self.assertRaisesRegex(ValueError, "did not report healthy"):
                    verify(port, "/health", expected)
            finally:
                server.shutdown()
                thread.join()


class MappedFileTest(unittest.TestCase):
    def test_device_and_inode_must_belong_to_the_same_mapping(self):
        stat = os.stat(__file__)
        report = f"ftxt\nD{stat.st_dev:x}\ni0\nftxt\nD0\ni{stat.st_ino}\n"
        with patch("verify_macos_gateway.command", return_value=report):
            self.assertFalse(maps_executable("123", stat))


if __name__ == "__main__":
    unittest.main()
