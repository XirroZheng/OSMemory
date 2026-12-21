"""Exercise service initialization without system daemons or network access."""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from . import services


class ServiceTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.spawn = Mock()
        self.spawn.return_value.poll.return_value = None
        socket = self.enterContext(patch.object(services.socket, "socket"))
        self.conn = socket.return_value.__enter__.return_value
        self.enterContext(patch.object(services.time, "sleep"))

    def test_versions(self):
        with patch.object(services.sp, "check_output", return_value="release\nhelp\n") as run:
            for name, flag in zip(services.SERVICES, ("--version", "-h", "-v"), strict=True):
                self.assertEqual(services.version(name, "bin"), "release")
                self.assertEqual(run.call_args.args, (("bin", flag),))
                self.assertEqual(run.call_args.kwargs["stderr"], services.sp.STDOUT)

    def _check_cache(self, name, command, reply):
        self.conn.makefile.return_value = BytesIO(reply * 100_000)
        self.conn.connect.side_effect = [FileNotFoundError, ConnectionRefusedError, None]
        keys = iter(range(100_000))
        value = b"x" * 256 + b"\r\n"
        size = len(command % 0) + len(value)

        def check_batch(data):
            for offset in range(0, len(data), size):
                self.assertEqual(data[offset : offset + size], command % next(keys) + value)

        self.conn.sendall = check_batch
        process, sock = services.start(name, "bin", self.root, self.spawn)
        self.assertIs(process, self.spawn.return_value)
        self.assertIsNone(next(keys, None))
        self.conn.connect.assert_called_with(str(sock))
        args = self.spawn.call_args.args[1:]
        return sock, dict(zip(args[::2], args[1::2], strict=True))

    def test_redis(self):
        sock, flags = self._check_cache("redis", b"SET %05d ", b"+OK\r\n")
        self.assertEqual(flags["--unixsocket"], sock)
        self.assertEqual(flags["--port"], "0")
        self.assertEqual(flags["--save"], "")
        self.assertEqual(flags["--appendonly"], "no")

    def test_memcached(self):
        with patch.object(services.os, "geteuid", return_value=0):
            sock, flags = self._check_cache("memcached", b"set %05d 0 0 256\r\n", b"STORED\r\n")
        self.assertEqual(flags["-s"], sock)
        self.assertEqual(flags["-t"], "1")
        self.assertEqual(flags["-u"], "root")

    def test_nginx_static_object(self):
        body = b"x" * 256
        self.conn.makefile.return_value = BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 256\r\n\r\n" + body)
        _, sock = services.start("nginx", "bin", self.root, self.spawn)
        config = self.root / "nginx.conf"
        self.spawn.assert_called_once_with("bin", "-p", self.root, "-c", config)
        self.assertEqual((self.root / "html/object").read_bytes(), body)
        text = config.read_text()
        self.assertIn(f"listen unix:{sock.name};", text)
        self.assertIn("daemon off;", text)
        self.assertIn("master_process off;", text)
        self.assertIn("gzip off;", text)
        self.assertIn("keepalive_requests 100000000;", text)
        self.assertIn(b"GET /object HTTP/1.1\r\n", self.conn.sendall.call_args.args[0])

    def test_bad_responses(self):
        self.conn.makefile.return_value = BytesIO(b"NOT_STORED\r\n")
        with patch.object(services.os, "geteuid", return_value=1000), self.assertRaisesRegex(
            RuntimeError, "preload"
        ):
            services.start("memcached", "bin", self.root, self.spawn)
        self.assertNotIn("-u", self.spawn.call_args.args)
        self.conn.makefile.return_value = BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 256\r\n\r\n" + b"y" * 256)
        with self.assertRaisesRegex(RuntimeError, "object"):
            services.start("nginx", "bin", self.root, self.spawn)

    def test_startup_failures(self):
        self.conn.connect.side_effect = FileNotFoundError
        with self.assertRaises(TimeoutError):
            services.start("redis", "bin", self.root, self.spawn)
        self.spawn.return_value.poll.return_value = 2
        with self.assertRaisesRegex(RuntimeError, "code 2"):
            services.start("redis", "bin", self.root, self.spawn)
        self.conn.sendall.assert_not_called()
