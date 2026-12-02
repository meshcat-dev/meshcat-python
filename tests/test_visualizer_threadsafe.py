import importlib
import io
import sys
import threading
import time
import types
import unittest
import warnings

import numpy as np
from PIL import Image


def _make_png_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (1, 1)).save(buf, format="PNG")
    return buf.getvalue()


_PNG_BYTES = _make_png_bytes()


class _FakeZMQError(Exception):
    pass


class _FakeReqSocket:
    """Simulated ZMQ REQ socket enforcing strict send -> recv state transitions."""

    def __init__(self):
        self._expect_recv = False
        self._last_cmd = None
        self._state_lock = threading.Lock()

    def connect(self, url):
        pass

    def send(self, data):
        with self._state_lock:
            if self._expect_recv:
                raise _FakeZMQError("Operation cannot be accomplished in current state")
            self._expect_recv = True
            self._last_cmd = data
        time.sleep(0.002)

    def send_multipart(self, parts):
        with self._state_lock:
            if self._expect_recv:
                raise _FakeZMQError("Operation cannot be accomplished in current state")
            self._expect_recv = True
            self._last_cmd = parts[0] if parts else b""
        time.sleep(0.002)

    def recv(self):
        with self._state_lock:
            if not self._expect_recv:
                raise _FakeZMQError("Operation cannot be accomplished in current state")
            self._expect_recv = False
            if self._last_cmd == b"url":
                return b"http://127.0.0.1:7000/static/"
            if self._last_cmd == b"get_scene":
                return b"<html></html>"
            if self._last_cmd == b"capture_image":
                return _PNG_BYTES
            return b"ok"


def _make_missing_stubs():
    stubs = {}

    try:
        import umsgpack  # noqa: F401
    except ImportError:
        umsgpack_mod = types.ModuleType("umsgpack")
        umsgpack_mod.Ext = lambda code, data: (code, data)
        umsgpack_mod.packb = lambda obj: b"packed"
        stubs["umsgpack"] = umsgpack_mod

    try:
        import IPython.display  # noqa: F401
    except ImportError:
        ipython_mod = types.ModuleType("IPython")
        ipython_display = types.ModuleType("IPython.display")
        ipython_display.HTML = lambda s: s
        ipython_mod.display = ipython_display
        stubs["IPython"] = ipython_mod
        stubs["IPython.display"] = ipython_display

    try:
        import tornado.web  # noqa: F401
        import tornado.ioloop  # noqa: F401
        import tornado.websocket  # noqa: F401
        import tornado.gen  # noqa: F401
    except ImportError:
        tornado_mod = types.ModuleType("tornado")
        tornado_web = types.ModuleType("tornado.web")
        tornado_web.StaticFileHandler = type("StaticFileHandler", (), {})
        tornado_web.Application = type("Application", (), {})
        tornado_ioloop = types.ModuleType("tornado.ioloop")
        tornado_ioloop.IOLoop = type(
            "IOLoop", (), {"current": staticmethod(lambda: None)}
        )
        tornado_ws = types.ModuleType("tornado.websocket")
        tornado_ws.WebSocketHandler = type("WebSocketHandler", (), {})
        tornado_gen = types.ModuleType("tornado.gen")
        tornado_mod.web = tornado_web
        tornado_mod.ioloop = tornado_ioloop
        tornado_mod.websocket = tornado_ws
        tornado_mod.gen = tornado_gen
        stubs["tornado"] = tornado_mod
        stubs["tornado.web"] = tornado_web
        stubs["tornado.ioloop"] = tornado_ioloop
        stubs["tornado.websocket"] = tornado_ws
        stubs["tornado.gen"] = tornado_gen

    try:
        import zmq  # noqa: F401
    except ImportError:
        zmq_mod = types.ModuleType("zmq")
        zmq_mod.__version__ = "25.0.0"
        zmq_mod.REQ = 3
        zmq_mod.REP = 4
        zmq_mod.Context = lambda: types.SimpleNamespace(
            socket=lambda sock_type: _FakeReqSocket()
        )
        zmq_error = types.ModuleType("zmq.error")
        zmq_error.ZMQError = _FakeZMQError
        zmq_mod.error = zmq_error
        zmq_eventloop = types.ModuleType("zmq.eventloop")
        zmq_eventloop.__path__ = []
        zmq_ioloop = types.ModuleType("zmq.eventloop.ioloop")
        zmq_ioloop.install = lambda: None
        zmq_zmqstream = types.ModuleType("zmq.eventloop.zmqstream")
        zmq_zmqstream.ZMQStream = type("ZMQStream", (), {})
        zmq_eventloop.ioloop = zmq_ioloop
        zmq_eventloop.zmqstream = zmq_zmqstream
        zmq_mod.eventloop = zmq_eventloop
        stubs["zmq"] = zmq_mod
        stubs["zmq.error"] = zmq_error
        stubs["zmq.eventloop"] = zmq_eventloop
        stubs["zmq.eventloop.ioloop"] = zmq_ioloop
        stubs["zmq.eventloop.zmqstream"] = zmq_zmqstream

    return stubs


class TestVisualizerThreadSafety(unittest.TestCase):
    def setUp(self):
        self._touched = {}
        self._sentinel = object()

        def set_mod(name, mod):
            if name not in self._touched:
                self._touched[name] = sys.modules.get(name, self._sentinel)
            sys.modules[name] = mod

        stubs = _make_missing_stubs()
        self._injected_stubs = bool(stubs)
        for name, mod in stubs.items():
            set_mod(name, mod)

        if self._injected_stubs:
            for mod_name in ("meshcat", "meshcat.visualizer"):
                if mod_name in sys.modules:
                    self._touched.setdefault(mod_name, sys.modules[mod_name])
                    del sys.modules[mod_name]

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            self.visualizer_mod = importlib.import_module("meshcat.visualizer")
            self.zmq_mod = importlib.import_module("zmq")

        self._using_real_zmq = (
            getattr(self.zmq_mod.error, "ZMQError", None) is not _FakeZMQError
        )

    def tearDown(self):
        if self._injected_stubs:
            for mod_name in ("meshcat", "meshcat.visualizer"):
                sys.modules.pop(mod_name, None)
        for name, old in self._touched.items():
            if old is self._sentinel:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    @staticmethod
    def _reply_for_frames(frames):
        if frames == [b"url"]:
            return b"http://127.0.0.1:7000/static/"
        if frames == [b"get_scene"]:
            return b"<html></html>"
        if frames[0] == b"capture_image":
            return _PNG_BYTES
        return b"ok"

    def _start_rep_server(self, stop_event):
        if not self._using_real_zmq:
            return "tcp://127.0.0.1:6000", None, None, None

        ctx = self.zmq_mod.Context()
        rep_socket = ctx.socket(self.zmq_mod.REP)
        port = rep_socket.bind_to_random_port("tcp://127.0.0.1")
        zmq_url = f"tcp://127.0.0.1:{port}"

        def serve():
            while not stop_event.is_set():
                if rep_socket.poll(20):
                    frames = rep_socket.recv_multipart()
                    rep_socket.send(self._reply_for_frames(frames))

        server_thread = threading.Thread(target=serve, daemon=True)
        server_thread.start()
        return zmq_url, ctx, rep_socket, server_thread

    @staticmethod
    def _cleanup_resources(vis, stop_event, server_thread, rep_socket, ctx):
        stop_event.set()
        if vis is not None and hasattr(vis.window.zmq_socket, "close"):
            vis.window.zmq_socket.close(linger=0)
        if server_thread is not None:
            server_thread.join(timeout=2)
        if rep_socket is not None:
            rep_socket.close(linger=0)
        if ctx is not None:
            ctx.term()

    def _run_concurrent_ops(self, make_ops, iterations):
        stop_event = threading.Event()
        zmq_url, ctx, rep_socket, server_thread = self._start_rep_server(stop_event)

        vis = None
        try:
            vis = self.visualizer_mod.Visualizer(zmq_url=zmq_url)
            ops = make_ops(vis)
            errors = []
            errors_lock = threading.Lock()
            barrier = threading.Barrier(len(ops))

            def worker(op):
                try:
                    barrier.wait(timeout=5)
                    for _ in range(iterations):
                        op()
                except Exception as exc:
                    with errors_lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker, args=(op,)) for op in ops]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)

            self.assertEqual(errors, [], f"Concurrent ZMQ errors: {errors}")
        finally:
            self._cleanup_resources(vis, stop_event, server_thread, rep_socket, ctx)

    def test_concurrent_set_transform_across_threads(self):
        mat = np.eye(4)

        def make_ops(vis):
            return [
                (lambda sub=vis[f"obj_{i}"]: sub.set_transform(mat))
                for i in range(4)
            ]

        self._run_concurrent_ops(make_ops, iterations=30)

    def test_concurrent_mixed_window_operations(self):
        mat = np.eye(4)

        def make_ops(vis):
            return [
                lambda: vis["a"].set_transform(mat),
                lambda: vis.wait(),
                lambda: vis.static_html(),
                lambda: vis.get_image(1, 1),
            ]

        self._run_concurrent_ops(make_ops, iterations=15)
