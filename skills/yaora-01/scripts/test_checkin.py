"""Run with python -I -S -B -X utf8 test_checkin.py. All I/O is synthetic."""
import importlib.util
import io
import json
import os
import socket
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("checkin", Path(__file__).with_name("checkin.py"))
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)
S, C = app.STATUS, app.CLAIM
FAKE = {"accessToken": "mock-bearer-only", "uid": "mock-user-only"}
NESTED = {"auth": {"accessToken": FAKE["accessToken"]}, "account": {"uid": FAKE["uid"]}}
DAY = datetime(2026, 12, 17, 12, 0, tzinfo=app.BJT)
NEXT = DAY + timedelta(days=1)
REAL_HTTPS = app.http.client.HTTPSConnection
INCOMPLETE_ENDINGS = (b"0\r\n", b"0\r\nX-Test: value\r\n", b"0\r\nX-Test: val", b"", b"0\r\n\n")


def status(signed=False, total=30, **fields):
    return dict({"active": True, "today_checked_in": signed, "today_credit": 5,
                 "streak_days": 3, "total_credits": total}, **fields)


def response(data, code=0, http=200):
    result = Mock(status=http)
    result.getheader.return_value = None
    result.read.return_value = json.dumps({"code": code, "data": data,
                                          "msg": "private-message"}).encode()
    return result


def refusal(http):
    return response({}, code=http, http=http)


def chunked_bytes(data, ending=b"0\r\n\r\n", *, http=200, code=0):
    raw = json.dumps({"code": code, "data": data}).encode()
    headers = f"HTTP/1.1 {http} Test\r\nTransfer-Encoding: chunked\r\n\r\n".encode()
    chunks = b"".join(f"{len(part):x}\r\n".encode() + part + b"\r\n"
                      for part in (raw[:8], raw[8:]))
    return headers + chunks + ending


def wire_response(data, extra=0, *, http=200, code=0, truncated_chunk=False):
    """Exercise the stdlib HTTP parser against bytes only, without opening a socket."""
    raw = json.dumps({"code": code, "data": data}).encode()
    headers = f"HTTP/1.1 {http} Test\r\n"
    if truncated_chunk:
        headers += "Transfer-Encoding: chunked\r\n\r\n"
        # Entire JSON received, but the required final zero-length chunk is absent.
        raw = f"{len(raw):x}\r\n".encode() + raw + b"\r\n"
    else:
        headers += f"Content-Length: {len(raw) + extra}\r\n\r\n"
    stream = Mock()
    stream.makefile.return_value = io.BytesIO(headers.encode() + raw)
    reply = app.StrictHTTPResponse(stream)
    reply.begin()
    return reply


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.local = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": tmp.name}))
        self.clock = self.enterContext(patch.object(app, "now", return_value=DAY))
        self.marker = self.local / "OrcaWorkBuddyCheckin" / "2026-12-17.attempt"
        self.read = self.enterContext(patch.object(Path, "read_text", return_value=json.dumps(FAKE)))
        self.network = self.enterContext(patch.object(socket, "create_connection", side_effect=AssertionError))
        self.enterContext(patch.object(app.ssl, "SSLContext"))
        self.https = self.enterContext(patch.object(app.http.client, "HTTPSConnection"))
        self.conn = self.https.return_value

    def invoke(self, sequence, expected, state, code=0, mode="--submit"):
        self.https.reset_mock()
        self.conn.getresponse.side_effect = sequence
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = app.main([mode])
        self.assertEqual(result, code)
        self.assertEqual(err.getvalue(), "")
        for secret in (*FAKE.values(), "private-message", str(self.local)):
            self.assertNotIn(secret, out.getvalue())
        body = json.loads(out.getvalue())
        self.assertEqual(body["state"], state)
        self.network.assert_not_called()
        self.assertEqual(self.https.call_count, len(expected))
        self.assertEqual(self.conn.close.call_count, len(expected))
        self.assertEqual(self.conn.request.call_count, len(expected))
        for call, req, name in zip(self.https.call_args_list, self.conn.request.call_args_list, expected):
            self.assertEqual(call.args, ("www.codebuddy.cn",))
            self.assertEqual(call.kwargs["timeout"], 12)
            self.assertEqual(req.args, ("POST", "/v2/billing/meter/" + name, b"{}", {
                "Authorization": "Bearer " + FAKE["accessToken"], "X-User-Id": FAKE["uid"],
                "Content-Type": "application/json"}))
        return body

    def attempt(self, receipt, after, state, code=3):
        return self.invoke([response(status()), receipt, after], [S, C, S], state, code)

    def wire_check(self, replies, expected):
        """Use production post(), HTTPSConnection.getresponse() and its actual parser."""
        streams = iter(replies)
        sent = []

        def connect(conn):
            conn.sock = Mock()
            conn.sock.makefile.return_value = io.BytesIO(next(streams))
            sent.append(conn.sock)

        with patch.object(app.http.client, "HTTPSConnection", REAL_HTTPS), \
                patch.object(REAL_HTTPS, "connect", connect):
            result = app.check(self.local, True)
        self.network.assert_not_called()
        self.assertEqual(len(sent), len(expected))
        for sock, endpoint in zip(sent, expected):
            self.assertEqual(sock.sendall.call_args_list[0].args[0].split(b"\r\n", 1)[0],
                             f"POST /v2/billing/meter/{endpoint} HTTP/1.1".encode())
            sock.makefile.assert_called_once()
        return result

    def test_https_complete_chunked_claim_and_trailers(self):
        for i, ending in enumerate((b"0\r\n\r\n", b"0\r\nX-A: a\r\nX-B: b\r\n\r\n")):
            self.clock.return_value = DAY + timedelta(days=i*2)
            with self.subTest(ending=ending):
                code, body = self.wire_check([chunked_bytes(status(), ending),
                                              chunked_bytes({"credit": 5}, ending),
                                              chunked_bytes(status(True, 35), ending)], [S, C, S])
                self.assertEqual((code, body["state"], body["verified_delta"]), (0, "new", 5))

    def test_https_complete_chunked_refusal(self):
        code, body = self.wire_check([chunked_bytes(status()),
                                      chunked_bytes({}, b"0\r\nX-A: a\r\n\r\n", http=403, code=403),
                                      chunked_bytes(status())], [S, C, S])
        self.assertEqual((code, body["state"]), (2, "claim_rejected"))
        self.assert_denial(body, "领取", 403)
        self.clock.return_value = NEXT
        self.attempt(response({"credit": 5}), response(status(True, 35)), "new", 0)

    def check_incomplete_endings(self, http):
        signed = http == 200
        after = status(signed, 35 if signed else 30)
        state = "credits_unverified" if signed else "unknown"
        for i, ending in enumerate(INCOMPLETE_ENDINGS):
            self.clock.return_value = DAY + timedelta(days=i*2)
            with self.subTest(ending=ending):
                receipt = chunked_bytes({"credit": 5} if signed else {}, ending,
                                        http=http, code=0 if signed else 403)
                code, body = self.wire_check([chunked_bytes(status()), receipt, chunked_bytes(after)],
                                             [S, C, S])
                self.assertEqual((code, body["state"], body["verified_delta"]), (3, state, None))
                if not signed:
                    self.assert_denial(body, "领取", 403)
                path = self.marker.with_name(self.clock.return_value.date().isoformat() + ".attempt")
                self.assertEqual(json.loads(path.read_bytes())["phase"], "blocked")
                later = self.invoke([response(after)], [S], state, 3)
                self.assertIsNone(later["verified_delta"])
                self.assert_next_day_blocked()

    def test_https_incomplete_chunked_award_blocks_matching_delta(self):
        self.check_incomplete_endings(200)

    def test_https_incomplete_chunked_refusal_blocks_next_day(self):
        self.check_incomplete_endings(403)

    def test_https_incomplete_chunked_preflight(self):
        for ending in INCOMPLETE_ENDINGS:
            with self.subTest(ending=ending):
                code, body = self.wire_check([chunked_bytes(status(), ending)], [S])
                self.assertEqual((code, body["state"]), (3, "status_unavailable"))
                code, body = self.wire_check([chunked_bytes({}, ending, http=403, code=403)], [S])
                self.assertEqual((code, body["state"]), (2, "login_required"))
                self.assert_denial(body, "预查", 403)
                self.assertFalse(self.marker.exists())

    def test_https_incomplete_chunked_readback_allows_later_check(self):
        for i, ending in enumerate(INCOMPLETE_ENDINGS):
            self.clock.return_value = DAY + timedelta(days=i*2)
            with self.subTest(ending=ending):
                code, body = self.wire_check([chunked_bytes(status()), chunked_bytes({"credit": 5}),
                                              chunked_bytes(status(True, 35), ending)], [S, C, S])
                self.assertEqual((code, body["state"], body["verified_delta"]), (3, "unknown", None))
                path = self.marker.with_name(self.clock.return_value.date().isoformat() + ".attempt")
                self.assertEqual(json.loads(path.read_bytes())["phase"], "pending")
                code, body = self.wire_check([chunked_bytes(status(True, 35))], [S])
                self.assertEqual((code, body["state"], body["verified_delta"]),
                                 (0, "confirmed_after_check", 5))
        self.clock.return_value = DAY + timedelta(days=12)
        code, body = self.wire_check([chunked_bytes(status()), chunked_bytes({"credit": 5}),
                                      chunked_bytes(status(True, 35), b"0\r\n")], [S, C, S])
        self.assertEqual((code, body["state"], body["verified_delta"]), (3, "unknown", None))
        self.assert_next_day_blocked()

    def test_https_chunked_limits_and_revocation(self):
        oversized = status(pad="a" * app.MAX_RESPONSE)
        code, body = self.wire_check([chunked_bytes(oversized)], [S])
        self.assertEqual((code, body["state"]), (3, "status_unavailable"))
        too_many_trailers = b"0\r\n" + (b"X-T: 1\r\n" * (app.http.client._MAXHEADERS + 1)) + b"\r\n"
        long_trailer = b"0\r\nX-T: " + (b"a" * app.http.client._MAXLINE) + b"\r\n\r\n"
        for i, ending in enumerate((too_many_trailers, long_trailer, b"0\r\nInvalidTrailer\r\n\r\n")):
            self.clock.return_value = DAY + timedelta(days=i*2)
            code, body = self.wire_check([chunked_bytes(status()),
                                          chunked_bytes({"credit": 5}, ending),
                                          chunked_bytes(status(True, 35))], [S, C, S])
            self.assertEqual((code, body["state"], body["verified_delta"]),
                             (3, "credits_unverified", None))
            self.assert_next_day_blocked()
        self.clock.return_value = DAY + timedelta(days=10)
        code, _ = self.wire_check([chunked_bytes(status()),
                                   chunked_bytes({}, http=403, code=403),
                                   chunked_bytes(status())], [S, C, S])
        self.assertEqual(code, 2)
        code, _ = self.wire_check([chunked_bytes(status(), b"0\r\n")], [S])
        self.assertEqual(code, 3)
        self.assert_next_day_blocked()

    def test_new_and_minimal_guard(self):
        body = self.attempt(response({"credit": 5}), response(status(True, 35)), "new", 0)
        self.assertEqual([body[k] for k in ("verified_delta", "today_credit", "streak_days", "total_credits")],
                         [5, 5, 3, 35])
        files = [p for p in self.local.rglob("*") if p.is_file()]
        self.assertEqual(files, [self.marker])
        self.assertEqual(json.loads(self.marker.read_bytes()), {
            "base": 30, "phase": "verified", "preview": 5, "credit": 5, "signed_credit": 5, "streak": 3})

    def test_signed_and_ended(self):
        self.invoke([response(status(True))], [S], "already")
        self.invoke([response({"active": False})], [S], "ended", 4)
        self.assertFalse(list(self.local.iterdir()))

    def test_status_only_and_safe_usage(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(app.main([]), 1)
            self.assertEqual(app.main(["--version"]), 0)
            self.assertEqual(app.main(["--submit", "--submit"]), 1)
        self.read.assert_not_called()
        self.https.assert_not_called()
        body = self.invoke([response(status())], [S], "available", mode="--status")
        self.assertIsNone(body["today_credit"])
        self.assertFalse(list(self.local.iterdir()))

    def test_nested_login_status(self):
        self.read.return_value = json.dumps(NESTED)
        self.invoke([response(status(True))], [S], "already", mode="--status")
        self.assertFalse(self.marker.exists())

    def test_matching_formats_and_legacy_numeric_uid(self):
        self.read.return_value = json.dumps({**FAKE, **NESTED})
        self.invoke([response(status())], [S], "available", mode="--status")
        self.read.return_value = json.dumps({**FAKE, "uid": 42})
        self.assertEqual(app.credentials(self.local), (FAKE["accessToken"], "42"))

    def test_reject_mixed_or_conflicting_login_without_requests(self):
        for entry in ({"auth": NESTED["auth"], "uid": FAKE["uid"]},
                      {"accessToken": FAKE["accessToken"], "account": NESTED["account"]},
                      {**NESTED, **FAKE, "uid": "different"},
                      {**NESTED, **FAKE, "accessToken": "different"},
                      {**NESTED, "auth": {"accessToken": "invalid\nheader"}},
                      {**NESTED, "account": {"uid": ""}},
                      {**NESTED, "account": None}):
            self.read.return_value = json.dumps(entry)
            self.invoke([], [], "login_required", 2)
        self.read.return_value = '{"auth":{"accessToken":"a","accessToken":"b"},"account":{"uid":"c"}}'
        self.invoke([], [], "login_required", 2)
        self.assertFalse(self.marker.exists())

    def test_login_failure_origin(self):
        self.read.return_value = "{}"
        local = self.invoke([], [], "login_required", 2, mode="--status")
        self.read.return_value = json.dumps(NESTED)
        remote = self.invoke([refusal(401)], [S], "login_required", 2, mode="--status")
        self.assertIn("本地", local["message"])
        self.assertIn("服务端", remote["message"])

    def test_local_invalid(self):
        for raw in ("{}", "{", '{"uid":1,"accessToken":"a\\nb"}', 'null'):
            self.read.return_value = raw
            self.invoke([], [], "login_required", 2)
        self.read.side_effect = FileNotFoundError("private-message")
        self.invoke([], [], "login_required", 2)

    def test_expired(self):
        for http in (401, 403):
            for denial in (refusal(http), response({}, code=http), response({"code": str(http)})):
                result = self.invoke([denial], [S], "login_required", 2)
                self.assert_denial(result, "预查", http)
        self.assertFalse(self.marker.exists())

    def assert_denial(self, body, stage, code):
        message = body["message"]
        for text in ("服务端拒绝", stage, str(code), "刷新", "登录态"):
            self.assertIn(text, message)
        if stage != "预查":
            self.assertNotIn("未提交", message)
        self.assertIsNone(body["verified_delta"])

    def assert_next_day_blocked(self):
        self.clock.return_value += timedelta(days=1)
        self.invoke([response(status())], [S], "unknown", 3)
        name = self.clock.return_value.date().isoformat() + ".attempt"
        self.assertFalse(self.marker.with_name(name).exists())

    def assert_claim_blocked(self, receipt, *, signed=False, denial_code=None):
        after = status(signed, 35 if signed else 30)
        state = "credits_unverified" if signed else "unknown"
        body = self.attempt(receipt, response(after), state)
        if denial_code is not None:
            self.assert_denial(body, "领取", denial_code)
        self.assertIsNone(body["verified_delta"])
        marker = self.marker.with_name(self.clock.return_value.date().isoformat() + ".attempt")
        self.assertEqual(json.loads(marker.read_bytes())["phase"], "blocked")
        self.invoke([response(status())], [S], "unknown", 3)
        later = self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)
        self.assertIsNone(later["verified_delta"])
        self.assert_next_day_blocked()

    def test_http_denial_success_body_cannot_release_guard(self):
        self.assert_claim_blocked(response({"credit": 5}, code=0, http=403), denial_code=403)

    def test_denial_requires_consistent_body(self):
        cases = [
            response({}, http=403),  # Helper's default code=0 conflicts with HTTP status.
            response({}, code=401, http=403),
            response({"code": "401"}, code=403, http=403),
            response({"code": 0}, code=403, http=403),
            response({"credit": 5}, code=403, http=403),
            response({"today_checked_in": False}, code=403, http=403),
            response({"success": True}, code=403, http=403),
            response({"other": {"credit": 5}}, code=403, http=403),
            response({"code": 403}, code=0, http=403),
            response({"code": 403}, code=0, http=200),
        ]
        for i, receipt in enumerate(cases):
            self.clock.return_value = DAY + timedelta(days=2*i)
            with self.subTest(case=i):
                self.assert_claim_blocked(receipt, denial_code=403)

    def test_denial_malformed_or_duplicate_body(self):
        for i, raw in enumerate((b"", b"{}", b"[]", b'{"code":403', b'{"code":403,"code":403}',
                                 b'{"code":403,"data":{"msg":"a","msg":"b"}}',
                                 b'{"code":403,"data":[]}', b'{"code":403,"credit":5}',
                                 b'{"code":403,"success":true}', b'{"code":403.0}')):
            self.clock.return_value = DAY + timedelta(days=2*i)
            with self.subTest(case=i):
                receipt = refusal(403)
                receipt.read.return_value = raw
                self.assert_claim_blocked(receipt, denial_code=403)

    def test_http_denial_body_limit(self):
        receipt = refusal(401)
        receipt.getheader.side_effect = [str(app.MAX_RESPONSE + 1), None]
        self.assert_claim_blocked(receipt, denial_code=401)
        receipt.read.assert_not_called()
        self.clock.return_value = DAY + timedelta(days=2)
        receipt = refusal(401)
        receipt.read.return_value = receipt.read.return_value.ljust(app.MAX_RESPONSE + 1)
        self.assert_claim_blocked(receipt, denial_code=401)
        receipt.read.assert_called_once_with(app.MAX_RESPONSE + 1)

    def test_http_denial_short_or_truncated(self):
        for i, opts in enumerate(({"extra": 5}, {"truncated_chunk": True})):
            self.clock.return_value = DAY + timedelta(days=2*i)
            with self.subTest(case=i), wire_response({}, http=403, code=403, **opts) as receipt:
                self.assert_claim_blocked(receipt, denial_code=403)

    def test_http_denial_read_failure_keeps_login_hint(self):
        for i, error in enumerate((TimeoutError(), OSError(), app.http.client.IncompleteRead(b"fragment"))):
            self.clock.return_value = DAY + timedelta(days=2*i)
            receipt = refusal(401)
            receipt.read.side_effect = error
            self.assert_claim_blocked(receipt, denial_code=401)

    def test_http_denial_conflict_never_verifies_matching_delta(self):
        self.assert_claim_blocked(response({"credit": 5}, code=0, http=403),
                                  signed=True, denial_code=403)

    def test_bad_http_denial_keeps_stage_hints(self):
        pre = refusal(401)
        pre.read.side_effect = TimeoutError()
        body = self.invoke([pre], [S], "login_required", 2)
        self.assert_denial(body, "预查", 401)
        readback = refusal(403)
        readback.read.return_value = b"{"
        body = self.attempt(response({"credit": 5}), readback, "unknown")
        self.assert_denial(body, "回读", 403)
        self.invoke([response(status(True, 35))], [S], "confirmed_after_check")

    def test_claim_read_timeout_after_headers_blocks_confirmation(self):
        receipt = response({"credit": 5})
        receipt.read.side_effect = TimeoutError()
        self.assert_claim_blocked(receipt, signed=True)

    def test_legacy_unchecked_refusal_cannot_release_next_day(self):
        self.marker.parent.mkdir()
        old = {"phase": "rejected", "denial": 403, "base": 30, "preview": 5, "unsigned_streak": 3}
        for guard in (old, dict(old, body_code=401)):
            self.clock.return_value = DAY
            self.marker.write_bytes(json.dumps(guard).encode())
            self.invoke([response(status())], [S], "unknown", 3)
            self.assert_next_day_blocked()

    def test_incomplete_claim_is_not_a_missing_receipt(self):
        self.assert_claim_blocked(app.http.client.IncompleteRead(b"private-message", 8), signed=True)

    def test_truncated_chunked_claim_blocks_matching_delta(self):
        with wire_response({"credit": 5}, truncated_chunk=True) as short:
            self.assert_claim_blocked(short, signed=True)

    def test_chunked_readback_still_allows_later_verification(self):
        with wire_response(status(True, 35), truncated_chunk=True) as short:
            self.attempt(response({"credit": 5}), short, "unknown")
        self.assertEqual(json.loads(self.marker.read_bytes())["phase"], "pending")
        self.invoke([response(status(True, 35))], [S], "confirmed_after_check")

    def test_expired_during_claim(self):
        body = self.attempt(refusal(403), refusal(401), "unknown")
        self.assert_denial(body, "领取", 403)
        self.assert_denial(body, "回读", 401)
        self.invoke([response(status())], [S], "unknown", 3)
        self.assert_next_day_blocked()

    def test_direct_refusal_only_releases_next_day(self):
        for i, code in enumerate((401, 403)):
            with self.subTest(code=code):
                self.clock.return_value = DAY + timedelta(days=3*i)
                body = self.attempt(refusal(code), response(status(today_credit="0")),
                                    "claim_rejected", 2)
                self.assert_denial(body, "领取", code)
                marker = self.marker.with_name(self.clock.return_value.date().isoformat() + ".attempt")
                self.assertEqual(json.loads(marker.read_bytes()), {
                    "phase": "rejected", "denial": code, "body_code": code, "base": 30,
                    "preview": 5, "unsigned_streak": 3})
                for mode in ("--status", "--submit"):
                    self.invoke([response(status())], [S], "claim_rejected", 2, mode)
                self.clock.return_value += timedelta(days=1)
                self.invoke([response(status())], [S], "available", mode="--status")
                self.attempt(response({"credit": 5}), response(status(True, 35)), "new", 0)

    def test_application_denial_and_zero_balance(self):
        for i, receipt in enumerate((response({}, code="401"), response({"code": 403}, code="403"))):
            self.clock.return_value = DAY + timedelta(days=i*3)
            unsigned = status(total="0", today_credit=0, streak_days=0)
            body = self.invoke([response(unsigned), receipt, response(unsigned)],
                               [S, C, S], "claim_rejected", 2)
            self.assert_denial(body, "领取", (401, 403)[i])
            self.clock.return_value += timedelta(days=1)
            self.attempt(response({"credit": 5}), response(status(True, 35)), "new", 0)

    def test_readback_denial_is_not_claim_refusal(self):
        for i, denial in enumerate((refusal(401), response({"code": "403"}))):
            self.clock.return_value = DAY + timedelta(days=2*i)
            body = self.attempt(response({"credit": 5}), denial, "unknown")
            self.assert_denial(body, "回读", (401, 403)[i])
            self.assertNotIn("拒绝领取", body["message"])
            body = self.invoke([refusal(403)], [S], "unknown", 3, "--status")
            self.assert_denial(body, "回读", 403)
            body = self.invoke([TimeoutError()], [S], "unknown", 3)
            self.assertNotIn("未提交", body["message"])
            self.invoke([response(status())], [S], "unknown", 3)
            self.assert_next_day_blocked()

    def test_refusal_needs_clean_immediate_readback(self):
        missing = status()
        del missing["total_credits"]
        for i, readback in enumerate((TimeoutError(), response({"active": False}), response(missing),
                                      response(status(total=None)), response(status(total=31)),
                                      response(status(total=29)), response(status(today_credit=6)),
                                      response(status(today_credit=False)), response(status(streak_days=4)),
                                      response(status(streak_days=None)), response(status(signed=0)))):
            self.clock.return_value = DAY + timedelta(days=2*i)
            with self.subTest(case=i):
                body = self.attempt(refusal(401), readback, "unknown")
                self.assert_denial(body, "领取", 401)
                self.invoke([response(status())], [S], "unknown", 3)
                self.assert_next_day_blocked()

    def test_refusal_followed_by_signed_status_stays_blocked(self):
        body = self.attempt(refusal(403), response(status(True, 35)), "credits_unverified")
        self.assert_denial(body, "领取", 403)
        self.invoke([response(status())], [S], "unknown", 3)
        self.assert_next_day_blocked()

    def test_refusal_crosses_midnight(self):
        self.clock.side_effect = [DAY]*5 + [NEXT]
        body = self.attempt(refusal(403), response(status()), "unknown")
        self.assert_denial(body, "领取", 403)
        self.clock.side_effect = None
        self.assert_next_day_blocked()

    def test_unclear_claim_does_not_release_guard(self):
        for i, receipt in enumerate((TimeoutError(), response({}, http=500), response({}, code=401.0),
                                     response({"today_credit": 5}, code="403"),
                                     response({"streak_days": 4, "code": 401}),
                                     response({"credit": 5}, code=401), response({"credit": 5, "code": 403}))):
            self.clock.return_value = DAY + timedelta(days=i*2)
            self.attempt(receipt, response(status()), "unknown")
            self.assert_next_day_blocked()

    def test_old_blocked_or_malformed_rejected_never_released(self):
        self.marker.parent.mkdir()
        old = {"phase": "blocked", "base": 30, "preview": 5,
               "credit": None, "signed_credit": None, "streak": None}
        for record in (old, dict(old, phase="rejected"),
                       {"phase": "rejected", "base": 30, "denial": 500, "preview": 5, "unsigned_streak": 3}):
            self.clock.return_value = DAY
            self.marker.write_bytes(json.dumps(record).encode())
            self.invoke([response(status())], [S], "unknown", 3)
            self.assertEqual(json.loads(self.marker.read_bytes()), record)
            self.assert_next_day_blocked()

    def test_later_conflict_or_failure_revokes_refusal(self):
        for i, readback in enumerate((response(status(total=35)), refusal(403), TimeoutError())):
            self.clock.return_value = DAY + timedelta(days=i*2)
            self.attempt(refusal(401), response(status()), "claim_rejected", 2)
            body = self.invoke([readback], [S], "unknown", 3)
            self.assertNotIn("未提交", body["message"])
            self.invoke([response(status())], [S], "unknown", 3)
            self.assert_next_day_blocked()

    def test_preflight_fails_closed(self):
        broken = Mock(status=200)
        broken.getheader.return_value = None
        broken.read.return_value = b"private-message"
        for reply in [TimeoutError("private-message"), broken, response(status(), code=1),
                      response(status(), http=307), response(status(), http=500),
                      response({"active": True}), response(status("false")),
                      response(status(active=1)), response(status(), code=False)]:
            self.invoke([reply], [S], "status_unavailable", 3)
        self.assertFalse(list(self.local.iterdir()))

    def test_short_preflight_with_whole_json(self):
        with wire_response(status(), extra=1) as short:
            self.invoke([short], [S], "status_unavailable", 3)
        self.assertFalse(self.marker.exists())

    def test_short_readback_only_queries_again(self):
        with wire_response(status(True, 35), extra=30) as short:
            self.attempt(response({"credit": 5}), short, "unknown")
        self.assertEqual(json.loads(self.marker.read_bytes())["phase"], "pending")
        with wire_response(status(True, 35)) as complete:
            self.invoke([complete], [S], "confirmed_after_check")

    def test_short_receipt_is_not_evidence(self):
        with wire_response({"credit": 5}, extra=1) as short:
            self.assert_claim_blocked(short, signed=True)

    def test_bounded_response_size(self):
        for length in (str(app.MAX_RESPONSE + 1), "-1", "12, 12"):
            reply = response(status())
            reply.getheader.side_effect = [length, None]
            self.invoke([reply], [S], "status_unavailable", 3)
            reply.read.assert_not_called()
        reply = response(status())
        reply.read.return_value = reply.read.return_value.ljust(app.MAX_RESPONSE + 1)
        self.invoke([reply], [S], "status_unavailable", 3)
        reply.read.assert_called_once_with(app.MAX_RESPONSE + 1)

    def test_timeout_readback_positive(self):
        self.attempt(TimeoutError("private-message"), response(status(True, 35)), "confirmed_after_check", 0)

    def test_timeout_unsettled_and_rerun(self):
        self.attempt(TimeoutError("private-message"), response(status()), "unknown")
        self.invoke([response(status())], [S], "unknown", 3)
        self.invoke([response(status(True, 35))], [S], "confirmed_after_check")
        self.clock.return_value = NEXT
        self.attempt(response({"credit": 5}), response(status(True, 35)), "new", 0)

    def test_readback_timeout(self):
        self.attempt(response({"credit": 5}), TimeoutError(), "unknown")

    def test_claim_redirection_no_follow(self):
        self.attempt(response({}, http=307), response(status()), "unknown")

    def test_signed_without_matching_delta(self):
        for total in (30, 31, None, 45):
            with self.subTest(total=total):
                self.clock.return_value = DAY + timedelta(days=2 * [30, 31, None, 45].index(total))
                body = self.attempt(response({"credit": 5}), response(status(True, total)), "credits_unverified")
                self.assertIsNone(body["verified_delta"])

    def test_untrusted_fields(self):
        body = self.invoke([response(status(True, "private-message", today_credit=FAKE["uid"],
                                           streak_days=FAKE["accessToken"]))], [S], "credits_unverified", 3)
        for key in ("today_credit", "total_credits", "streak_days"):
            self.assertIsNone(body[key])

    def test_already_zero_evidence_is_unconfirmed(self):
        for key in ("today_credit", "streak_days"):
            for zero in (0, "0"):
                with self.subTest(key=key, zero=zero):
                    body = self.invoke([response(status(True, 35, **{key: zero}))],
                                       [S], "credits_unverified", 3)
                    self.assertIsNone(body[key])
                    self.assertIsNone(body["verified_delta"])
        self.assertFalse(self.marker.exists())

    def test_new_zero_evidence_is_unconfirmed(self):
        for i, key in enumerate(("today_credit", "streak_days")):
            self.clock.return_value = DAY + timedelta(days=i * 2)
            with self.subTest(key=key):
                body = self.attempt(response({"credit": 5}), response(status(True, 35, **{key: "0"})),
                                    "credits_unverified")
                self.assertIsNone(body[key])
                self.assertIsNone(body["verified_delta"])
                self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)

    def test_unsigned_streak_zero_is_valid(self):
        body = self.invoke([response(status(streak_days=0))], [S], "available", mode="--status")
        self.assertEqual(body["streak_days"], 0)

    def test_unsigned_zero_preview_allows_claim(self):
        for i, zero in enumerate((0, "0")):
            self.clock.return_value = DAY + timedelta(days=2*i)
            unsigned = status(today_credit=zero)
            body = self.invoke([response(unsigned), response({"credit": 5}), response(status(True, 35))],
                               [S, C, S], "new")
            self.assertEqual(body["verified_delta"], 5)
            path = self.marker.with_name(self.clock.return_value.date().isoformat() + ".attempt")
            self.assertIsNone(json.loads(path.read_bytes())["preview"])

    def test_unsigned_zero_readback_allows_delayed_verification(self):
        for i, zero in enumerate((0, "0")):
            self.clock.return_value = DAY + timedelta(days=2*i)
            self.attempt(response({"credit": 5}), response(status(today_credit=zero)), "unknown")
            self.invoke([response(status(today_credit=zero))], [S], "unknown", 3)
            body = self.invoke([response(status(True, 35))], [S], "confirmed_after_check")
            self.assertEqual(body["verified_delta"], 5)

    def test_unsigned_zero_does_not_erase_an_earlier_constraint(self):
        self.attempt(TimeoutError(), response(status(today_credit=0)), "unknown")
        self.assertEqual(json.loads(self.marker.read_bytes())["preview"], 5)
        self.invoke([response(status(True, 36, today_credit=6))], [S], "credits_unverified", 3)
        self.assert_next_day_blocked()

    def test_zero_preview_not_evidence(self):
        unsigned = status(today_credit="0")
        self.invoke([response(unsigned), response({}), response(unsigned)], [S, C, S], "unknown", 3)
        signed = status(True, 35)
        del signed["today_credit"]
        body = self.invoke([response(signed)], [S], "credits_unverified", 3)
        self.assertIsNone(body["verified_delta"])
        self.invoke([response(status(True, 35))], [S], "confirmed_after_check")

    def test_unsigned_invalid_preview_not_zero(self):
        for invalid in (False, None, -1, "", "0.0", "bad"):
            self.invoke([response(status(today_credit=invalid))], [S], "status_unavailable", 3)
        self.assertFalse(self.marker.exists())
        self.attempt(response({"credit": 5}), response(status(today_credit=False)), "unknown")
        self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)
        self.assert_next_day_blocked()

    def test_claim_locked_during_parallel_attempt(self):
        self.marker.parent.mkdir()
        with app.locked(self.marker, create=True):
            self.invoke([], [], "unknown", 3)

    def test_racing_create(self):
        self.marker.parent.mkdir()
        def race():
            self.marker.touch()
            return response(status())
        self.conn.getresponse.side_effect = race
        with redirect_stdout(io.StringIO()):
            self.assertEqual(app.main(["--submit"]), 3)
        self.assertEqual(self.conn.request.call_count, 1)
        self.assertEqual(self.marker.read_bytes(), b"")

    def test_guard_created_while_reading_signed_status(self):
        self.marker.parent.mkdir()
        def race():
            self.marker.touch()
            return response(status(True, 35))
        self.conn.getresponse.side_effect = race
        with redirect_stdout(io.StringIO()):
            self.assertEqual(app.main(["--status"]), 3)
        self.assertEqual(self.conn.request.call_count, 1)

    def test_exclusive_create_fails_closed(self):
        self.marker.parent.mkdir()
        self.marker.touch()
        with self.assertRaises(FileExistsError):
            with app.locked(self.marker, create=True):
                self.fail("duplicate submission slot")

    def test_unwritable_marker(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError()):
            self.invoke([response(status())], [S], "unknown", 3)

    def test_delayed_credit(self):
        self.attempt(response({"credit": 5}), response(status(True, 30)), "credits_unverified")
        self.assertEqual(json.loads(self.marker.read_bytes())["phase"], "pending")
        self.invoke([response(status(True, 30))], [S], "credits_unverified", 3)
        body = self.invoke([response(status(True, 35))], [S], "confirmed_after_check", mode="--status")
        self.assertEqual(body["verified_delta"], 5)
        self.assertEqual(json.loads(self.marker.read_bytes())["phase"], "verified")

    def test_late_balance_uses_saved_signed_reward_not_preview(self):
        before = status()
        del before["today_credit"]
        self.invoke([response(before), response({}), response(status(True, 30))],
                    [S, C, S], "credits_unverified", 3)
        guard = json.loads(self.marker.read_bytes())
        self.assertIsNone(guard["preview"])
        self.assertIsNone(guard["credit"])
        self.assertEqual(guard["signed_credit"], 5)
        later = {"active": True, "today_checked_in": True, "total_credits": 35}
        body = self.invoke([response(later)], [S], "confirmed_after_check", mode="--status")
        self.assertEqual((body["today_credit"], body["verified_delta"]), (5, 5))
        self.invoke([response(later)], [S], "confirmed_after_check")

    def test_saved_signed_reward_rejects_conflicting_balance(self):
        self.attempt(response({}), response(status(True, 30)), "credits_unverified")
        later = status(True, 36)
        del later["today_credit"]
        self.invoke([response(later)], [S], "credits_unverified", 3)
        self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)

    def test_legacy_preview_alone_is_not_proof(self):
        self.marker.parent.mkdir()
        old = {"phase": "pending", "base": 30, "preview": 5, "credit": None, "streak": 3}
        self.marker.write_bytes(json.dumps(old).encode())
        later = status(True, 35)
        del later["today_credit"]
        self.invoke([response(later)], [S], "credits_unverified", 3)
        self.invoke([response(status(True, 35))], [S], "confirmed_after_check")
        self.assertEqual(json.loads(self.marker.read_bytes())["signed_credit"], 5)

    def test_legacy_receipt_remains_proof(self):
        self.marker.parent.mkdir()
        old = {"phase": "pending", "base": 30, "preview": 5, "credit": 5, "streak": 3}
        self.marker.write_bytes(json.dumps(old).encode())
        later = status(True, 35)
        del later["today_credit"]
        self.invoke([response(later)], [S], "confirmed_after_check")

    def test_recover_receipt_after_timeout(self):
        self.attempt(response({"credit": "5"}), TimeoutError(), "unknown")
        later = status(True, "35")
        del later["today_credit"]
        self.invoke([response(later)], [S], "confirmed_after_check")

    def test_absent_receipt_credit_is_not_invalid(self):
        self.attempt(response({}), response(status(True, 35)), "new", 0)

    def test_missing_both_rewards(self):
        signed = status(True, 35)
        del signed["today_credit"]
        self.attempt(response({}), response(signed), "credits_unverified")
        self.invoke([response(signed)], [S], "credits_unverified", 3)
        self.invoke([response(status(True, 35))], [S], "confirmed_after_check")

    def test_bad_receipt_never_falls_back(self):
        for i, credit in enumerate([None, False, 0, 5.0, -1, "5.0", "五", {}, 6, 10**10]):
            self.clock.return_value = DAY + timedelta(days=i * 2)
            with self.subTest(credit=credit):
                self.attempt(response({"credit": credit}), response(status(True, 35)), "credits_unverified")
                self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)

    def test_bad_status_never_falls_back(self):
        for i, fields in enumerate([{"today_credit": None}, {"today_credit": False},
                                    {"today_credit": 6}, {"today_credit": 0},
                                    {"today_credit": "NaN"}, {"streak_days": "?"}, {"total_credits": None}]):
            self.clock.return_value = DAY + timedelta(days=i * 2)
            with self.subTest(fields=fields):
                signed = status(True, 35)
                signed.update(fields)
                self.attempt(response({"credit": 5}), response(signed), "credits_unverified")
                self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)

    def test_rejected_receipt_never_confirms(self):
        self.attempt(response({"credit": 5}, code=1), response(status(True, 35)), "credits_unverified")

    def test_contradictory_receipt_persisted(self):
        self.attempt(response({"credit": 6}), TimeoutError(), "unknown")
        self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)

    def test_missing_baseline(self):
        before = status()
        del before["total_credits"]
        self.invoke([response(before)], [S], "status_unavailable", 3)
        self.invoke([response(status(total=False))], [S], "status_unavailable", 3)
        self.assertFalse(self.marker.exists())

    def test_late_reward_disagrees_with_previous_read(self):
        before = status()
        del before["today_credit"]
        self.invoke([response(before), TimeoutError(), response(status(True))],
                    [S, C, S], "credits_unverified", 3)
        self.invoke([response(status(True, 37, today_credit=7))], [S], "credits_unverified", 3)
        self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)

    def test_invalid_receipt_streak(self):
        self.attempt(response({"credit": 5, "streak_days": 2}), response(status(True, 35)),
                     "credits_unverified")
        self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)

    def test_duplicate_reward_keys(self):
        receipt = response({})
        receipt.read.return_value = b'{"code":0,"data":{"credit":9,"credit":5}}'
        self.attempt(receipt, response(status(True, 35)), "credits_unverified")

    def test_preflight_rollover(self):
        self.clock.side_effect = [DAY, NEXT]
        self.invoke([response(status())], [S], "unknown", 3)
        self.assertFalse(self.marker.exists())

    def test_old_and_broken_guards(self):
        self.marker.parent.mkdir()
        for raw in (b"", b"{", b"{}", b"[]", b"null", b"A" * 513):
            self.marker.write_bytes(raw)
            self.invoke([response(status())], [S], "unknown", 3)
            self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)
            self.assertEqual(self.marker.read_bytes(), raw)

    def test_cross_midnight(self):
        self.clock.side_effect = [DAY] * 5 + [NEXT]
        self.attempt(response({"credit": 5}), response(status(True, 35)), "unknown")
        self.clock.side_effect = None
        self.clock.return_value = NEXT
        self.invoke([response(status())], [S], "unknown", 3)
        self.invoke([response(status(True, 35))], [S], "credits_unverified", 3)
        self.assertEqual(json.loads(self.marker.read_bytes())["phase"], "pending")

    def test_crash_or_legacy_guard_blocks_next_day(self):
        self.marker.parent.mkdir()
        self.marker.touch()
        self.clock.return_value = NEXT
        self.invoke([response(status())], [S], "unknown", 3)

    def test_submission_timeout_blocks_next_day(self):
        self.attempt(TimeoutError(), TimeoutError(), "unknown")
        self.clock.return_value = NEXT
        self.invoke([response(status())], [S], "unknown", 3)

    def test_near_midnight(self):
        for hour, minute in ((23, 55), (23, 59), (0, 0), (0, 4)):
            self.clock.return_value = DAY.replace(hour=hour, minute=minute)
            self.invoke([response(status())], [S], "unknown", 3)
        self.assertFalse(self.marker.exists())

    def test_pause_between_window_check_and_send(self):
        def pause(method, path, *args):
            if path.endswith(C):
                self.clock.return_value = NEXT
        self.conn.request.side_effect = pause
        self.attempt(response({"credit": 5}), response(status(True, 35)), "unknown")
        self.invoke([response(status())], [S], "unknown", 3)

    def test_cross_day_during_tls(self):
        self.conn.connect.side_effect = lambda: setattr(self.clock, "return_value", NEXT)
        self.conn.getresponse.side_effect = [response(status()), response(status())]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(app.main(["--submit"]), 3)
        self.assertEqual([r.args[1].split("/")[-1] for r in self.conn.request.call_args_list], [S, S])
        self.invoke([response(status())], [S], "unknown", 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
