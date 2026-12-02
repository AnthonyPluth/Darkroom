import io
import unittest
from email.message import Message
from unittest import mock

from darkroom import monitoring
from darkroom.server import handler
from darkroom.server.common import Response
from tests.shared import settings_from


class Broken(io.BytesIO):
    def __init__(self, error):
        super().__init__()
        self.error = error

    def write(self, data):
        raise self.error

    def flush(self):
        raise self.error


def serving(error):
    made = object.__new__(handler.Handler)
    made.settings = settings_from()
    made.engine = None
    made.command, made.path = "GET", "/healthz"
    made.headers = Message()
    made.rfile = io.BytesIO()
    made.wfile = Broken(error)
    made.client_address = ("127.0.0.1", 1)
    made.request_version, made.requestline, made.close_connection = "HTTP/1.1", "GET /healthz HTTP/1.1", False
    return made


class DisconnectTests(unittest.TestCase):
    def test_a_client_that_left_before_the_reply_is_one_short_line_and_no_traceback(self):
        for error in (BrokenPipeError(), ConnectionResetError()):
            with self.subTest(error=type(error).__name__):
                made = serving(error)
                with mock.patch.object(handler, "safe_dispatch", return_value=Response(200, b"hello", "text/plain")), \
                        mock.patch.object(monitoring, "log") as logged, mock.patch.object(monitoring, "report") as reported:
                    made.handle_any()
                reported.assert_not_called()
                logged.assert_called_once_with("client disconnected", method="GET", kind=type(error).__name__)
                self.assertTrue(made.close_connection)

    def test_the_rejection_reply_survives_a_client_that_left_too(self):
        made = serving(BrokenPipeError())
        with mock.patch.object(monitoring, "log") as logged, mock.patch.object(monitoring, "report") as reported:
            made.reject(400)
        reported.assert_not_called()
        logged.assert_any_call("client disconnected", method="GET", kind="BrokenPipeError")

    def test_the_servers_report_a_disconnect_as_a_line_and_anything_else_as_before(self):
        for server in (object.__new__(handler.Server), object.__new__(handler.WorkerSocketServer)):
            with self.subTest(server=type(server).__name__):
                try:
                    raise ConnectionResetError()
                except ConnectionResetError:
                    with mock.patch.object(monitoring, "log") as logged, mock.patch.object(monitoring, "report") as reported:
                        server.handle_error(None, None)
                reported.assert_not_called()
                logged.assert_called_once_with("client disconnected", kind="ConnectionResetError")
                try:
                    raise RuntimeError("other")
                except RuntimeError:
                    with mock.patch.object(monitoring, "log") as logged, mock.patch.object(monitoring, "report") as reported:
                        server.handle_error(None, None)
                reported.assert_called_once()
                logged.assert_not_called()


if __name__ == "__main__":
    unittest.main()
