import importlib
import importlib.abc
import importlib.machinery
import sys
import types
import unittest
import warnings


class _ZmqIoloopDeprecationFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """MetaPathFinder emitting DeprecationWarning on zmq.eventloop.ioloop import."""

    def __init__(self):
        self.installed = False

    def find_spec(self, fullname, path, target=None):
        if fullname == "zmq.eventloop.ioloop":
            return importlib.machinery.ModuleSpec(fullname, self)
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        warnings.warn(
            "zmq.eventloop.ioloop is deprecated in pyzmq 17. "
            "pyzmq now works with default tornado and asyncio eventloops.",
            DeprecationWarning,
            stacklevel=2,
        )
        finder = self

        def install():
            finder.installed = True

        module.install = install


def _make_stub_packages():
    """Return minimal sys.modules stubs for optional packages missing from test env."""
    stubs = {}

    try:
        import umsgpack  # noqa: F401
    except ImportError:
        umsgpack_mod = types.ModuleType("umsgpack")
        umsgpack_mod.Ext = lambda code, data: (code, data)
        umsgpack_mod.packb = lambda obj: b""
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

    return stubs


class TestZmqServerIoloopDeprecation(unittest.TestCase):
    def setUp(self):
        self._saved_meta_path = list(sys.meta_path)
        self._touched = {}
        self._sentinel = object()

        def set_mod(name, mod):
            if name not in self._touched:
                self._touched[name] = sys.modules.get(name, self._sentinel)
            sys.modules[name] = mod

        def del_mod(name):
            if name not in self._touched:
                self._touched[name] = sys.modules.get(name, self._sentinel)
            sys.modules.pop(name, None)

        for name, mod in _make_stub_packages().items():
            set_mod(name, mod)

        self._using_real_zmq = True
        try:
            import zmq  # noqa: F401
        except ImportError:
            self._using_real_zmq = False
            zmq_mod = types.ModuleType("zmq")
            zmq_mod.__version__ = "25.0.0"
            zmq_mod.Context = lambda: None
            zmq_mod.REQ = 3
            zmq_mod.REP = 4
            zmq_error = types.ModuleType("zmq.error")
            zmq_error.ZMQError = type("ZMQError", (Exception,), {})
            zmq_mod.error = zmq_error
            zmq_eventloop = types.ModuleType("zmq.eventloop")
            zmq_eventloop.__path__ = []
            zmq_zmqstream = types.ModuleType("zmq.eventloop.zmqstream")
            zmq_zmqstream.ZMQStream = type("ZMQStream", (), {})
            zmq_eventloop.zmqstream = zmq_zmqstream
            zmq_mod.eventloop = zmq_eventloop
            set_mod("zmq", zmq_mod)
            set_mod("zmq.error", zmq_error)
            set_mod("zmq.eventloop", zmq_eventloop)
            set_mod("zmq.eventloop.zmqstream", zmq_zmqstream)

        del_mod("zmq.eventloop.ioloop")
        del_mod("meshcat.servers.zmqserver")

        self._finder = None
        if not self._using_real_zmq:
            self._finder = _ZmqIoloopDeprecationFinder()
            sys.meta_path.insert(0, self._finder)

    def tearDown(self):
        sys.meta_path[:] = self._saved_meta_path
        sys.modules.pop("zmq.eventloop.ioloop", None)
        sys.modules.pop("meshcat.servers.zmqserver", None)
        for name, old in self._touched.items():
            if old is self._sentinel:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    def test_import_zmqserver_does_not_emit_ioloop_deprecation_warning(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            zmqserver = importlib.import_module("meshcat.servers.zmqserver")

        ioloop_warnings = [
            w for w in caught
            if issubclass(w.category, DeprecationWarning)
            and "zmq.eventloop.ioloop" in str(w.message)
        ]
        self.assertEqual(
            ioloop_warnings, [], f"Unexpected DeprecationWarning(s): {ioloop_warnings}"
        )
        try:
            pyzmq_major = int(zmqserver.zmq.__version__.split(".")[0])
        except ValueError:
            pyzmq_major = 0
        if pyzmq_major >= 25:
            self.assertNotIn("zmq.eventloop.ioloop", sys.modules)

    def test_zmq_install_ioloop_only_imports_for_pyzmq_below_17(self):
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always", DeprecationWarning)
            zmqserver = importlib.import_module("meshcat.servers.zmqserver")

        orig_version = zmqserver.zmq.__version__
        had_attr = hasattr(zmqserver.zmq.eventloop, "ioloop")
        orig_attr = getattr(zmqserver.zmq.eventloop, "ioloop", None)
        sys.modules.pop("zmq.eventloop.ioloop", None)
        if had_attr:
            delattr(zmqserver.zmq.eventloop, "ioloop")
        try:
            zmqserver.zmq.__version__ = "25.0.0"
            zmqserver._zmq_install_ioloop()
            self.assertNotIn("zmq.eventloop.ioloop", sys.modules)

            zmqserver.zmq.__version__ = "dev"
            zmqserver._zmq_install_ioloop()
            self.assertNotIn("zmq.eventloop.ioloop", sys.modules)

            finder = self._finder or _ZmqIoloopDeprecationFinder()
            if self._finder is None:
                sys.meta_path.insert(0, finder)
            zmqserver.zmq.__version__ = "16.0.0"
            with warnings.catch_warnings(record=True):
                warnings.simplefilter("always", DeprecationWarning)
                zmqserver._zmq_install_ioloop()
            self.assertTrue(finder.installed)
        finally:
            zmqserver.zmq.__version__ = orig_version
            if had_attr:
                zmqserver.zmq.eventloop.ioloop = orig_attr
            elif hasattr(zmqserver.zmq.eventloop, "ioloop"):
                delattr(zmqserver.zmq.eventloop, "ioloop")
