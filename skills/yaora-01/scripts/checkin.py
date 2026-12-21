"""WorkBuddy check-in. No network or credentials until --status or --submit."""
import http.client
import json
import msvcrt
import os
import ssl
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "1.1.5"
MAX_RESPONSE = 262144
AUTH_CODES = (401, 403, "401", "403")
ERROR_METADATA = {"msg", "message", "error", "request_id", "requestId", "trace_id", "traceId"}
STATUS = "checkin-activity-status"
CLAIM = "daily-checkin"
BJT = timezone(timedelta(hours=8))
LOGIN = "请刷新一次 WorkBuddy/CodeBuddy 登录态。"
ENDED = "活动已结束，是否停用每日签到任务？"


class LoginRequired(Exception):
    pass


class ServerDenied(Exception):
    def __init__(self, code, clear=False):
        self.code = int(code)
        self.clear = clear


def denial(stage, code):
    return f"服务端拒绝{stage}请求（{code}）。"


class InvalidResponse(Exception):
    pass


def now():
    return datetime.now(BJT)


def in_window(start):
    at = now()
    return at.date() == start and 5 <= at.hour * 60 + at.minute < 1435


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise InvalidResponse
    return fields


def credentials(local):
    path = local / "CodeBuddyExtension/Data/Public/auth/Tencent-Cloud.coding-copilot.info"
    try:
        info = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)
        if not isinstance(info, dict):
            raise LoginRequired
        # Keep the two layouts separate. Never join fields from different accounts.
        pairs = set()
        for auth, account in ((info, info), (info.get("auth"), info.get("account"))):
            has_token = isinstance(auth, dict) and "accessToken" in auth
            has_uid = isinstance(account, dict) and "uid" in account
            if not has_token and not has_uid:
                continue
            if not has_token or not has_uid:
                raise LoginRequired
            token, uid = auth["accessToken"], account["uid"]
            if type(uid) is int and uid > 0:
                uid = str(uid)
            if not all(type(v) is str and v and v.isascii() and v.isprintable()
                       and " " not in v for v in (token, uid)):
                raise LoginRequired
            pairs.add((token, uid))
        if len(pairs) == 1:
            return pairs.pop()
    except (OSError, ValueError, InvalidResponse):
        pass
    raise LoginRequired


class StrictHTTPResponse(http.client.HTTPResponse):
    """CPython 3.11 normally treats EOF after the zero chunk as a blank line."""
    trailers_complete = False

    def _read_and_discard_trailer(self):
        for _ in range(http.client._MAXHEADERS + 1):
            line = self.fp.readline(http.client._MAXLINE + 1)
            if line == b"\r\n":
                self.trailers_complete = True
                return
            if (len(line) > http.client._MAXLINE or not line.endswith(b"\r\n")
                    or line.find(b":") <= 0):
                break
        raise http.client.IncompleteRead(b"")


def read_body(response):
    # HTTPResponse.read(limit) may silently return a short, parseable JSON prefix.
    declared = response.getheader("Content-Length")
    transfer = response.getheader("Transfer-Encoding")
    if transfer is not None and (declared is not None or transfer.lower() != "chunked"):
        raise InvalidResponse
    if declared is not None:
        if not declared.isascii() or not declared.isdigit():
            raise InvalidResponse
        declared = int(declared)
        if declared > MAX_RESPONSE:
            raise InvalidResponse
    raw = response.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE or (declared is not None and len(raw) != declared):
        raise InvalidResponse
    # Fail closed if another Python version bypasses the trailer hook.
    if transfer is not None and getattr(response, "trailers_complete", False) is not True:
        raise InvalidResponse
    return raw


def auth_code(value):
    if type(value) in (int, str) and value in AUTH_CODES:
        return int(value)
    return None


def clear_denial(result, code):
    """Only a matching, explicit error envelope can relax tomorrow's guard."""
    if auth_code(result.get("code")) != code:
        return False
    payload = result.get("data")
    if payload is not None and type(payload) is not dict:
        return False
    # Allow diagnostic strings but no award fields, success flags or unknown structures.
    for obj in (result, payload or {}):
        for key, value in obj.items():
            if key == "data" and obj is result:
                continue
            if key == "code" and auth_code(value) == code:
                continue
            if key == "success" and value is False:
                continue
            if key in ERROR_METADATA and type(value) is str:
                continue
            return False
    return True


def parse_response(response):
    http_denial = auth_code(response.status)
    if not http_denial and response.status != 200:
        raise InvalidResponse
    try:
        raw = read_body(response)
        result = json.loads(raw, object_pairs_hook=unique_fields)
        if type(result) is not dict:
            raise InvalidResponse
    except Exception:
        # Headers already arrived: a failed body read is not a missing receipt.
        if http_denial:
            raise ServerDenied(http_denial) from None
        raise InvalidResponse from None
    code = result.get("code")
    data = result.get("data")
    nested = auth_code(data.get("code")) if type(data) is dict else None
    denied = http_denial or auth_code(code) or nested
    if denied:
        raise ServerDenied(denied, clear_denial(result, denied))
    if type(code) is not int or code != 0 or type(data) is not dict:
        raise InvalidResponse
    if "code" in data and (type(data["code"]) is not int or data["code"] != 0):
        raise InvalidResponse
    return data


def post(endpoint, auth, start=None):
    # Fixed origin, no redirects, retries, debug output, or TLS key log.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    # Socket operation timeout, not an end-to-end deadline.
    conn = http.client.HTTPSConnection("www.codebuddy.cn", timeout=12, context=context)
    conn.response_class = StrictHTTPResponse
    try:
        if endpoint == CLAIM:
            conn.connect()
            if not in_window(start):  # DNS or TLS may have taken us into another day.
                raise InvalidResponse
        conn.request("POST", "/v2/billing/meter/" + endpoint, b"{}", {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + auth[0],
            "X-User-Id": auth[1],
        })
        return parse_response(conn.getresponse())
    finally:
        conn.close()


def read_status(auth):
    data = post(STATUS, auth)
    if type(data.get("active")) is not bool:
        raise InvalidResponse
    if data["active"] and type(data.get("today_checked_in")) is not bool:
        raise InvalidResponse
    return data


def number(value):
    if type(value) is int and 0 <= value <= 999999999:
        return value
    if type(value) is str and value.isascii() and value.isdigit() and len(value) <= 9:
        return int(value)
    return None


def report(state, message, exit_code=0, data=None, delta=None):
    data = data or {}
    signed = data.get("today_checked_in") is True
    today = number(data.get("today_credit"))
    streak = number(data.get("streak_days"))
    return exit_code, {
        "state": state, "message": message,
        "today_credit": today if signed and today else None,
        "streak_days": None if signed and streak == 0 else streak,
        "total_credits": number(data.get("total_credits")),
        "verified_delta": delta,
    }


def uncertain(message):
    return report("unknown", message + " 结果未确认，仅可只读核对，勿重复提交。", 3)


class BadEvidence(Exception):
    pass


def field(data, key, minimum=0):
    """Only absence allows fallback. Explicit null, false and malformed values fail."""
    if key not in data:
        return None
    value = number(data[key])
    if value is None or value < minimum:
        raise BadEvidence
    return value


def today_reward(data):
    # Only an unsigned status may use zero to mean "no preview".
    return field(data, "today_credit", 1 if data["today_checked_in"] else 0) or None


def agree(*values):
    known = {v for v in values if v is not None}
    if len(known) > 1:
        raise BadEvidence
    return next(iter(known), None)


@contextmanager
def locked(path, create=False):
    """Keep one Windows byte locked until close, including while polling the server."""
    try:
        handle = path.open("x+b" if create else "r+b")
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    with handle:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        yield handle


def save(handle, record):
    # Truncation/interruption leaves an unreadable guard, never a free slot.
    payload = json.dumps(record, separators=(",", ":")).encode("ascii")
    handle.seek(0)
    handle.truncate(0)
    handle.write(payload)
    handle.flush()
    os.fsync(handle.fileno())


def load(handle):
    # Old zero-byte guards, partial writes and unknown formats cannot prove credit.
    try:
        handle.seek(0)
        raw = handle.read(513)
        if len(raw) > 512:
            return None
        record = json.loads(raw, object_pairs_hook=unique_fields)
        if type(record) is not dict:
            return None
        if record.get("phase") == "rejected":
            # 1.1.3 could mark an HTTP refusal without checking its body.
            if (set(record) != {"phase", "denial", "body_code", "base", "preview", "unsigned_streak"}
                    or type(record["denial"]) is not int or record["denial"] not in (401, 403)
                    or type(record["body_code"]) is not int or record["body_code"] != record["denial"]
                    or type(record["base"]) is not int or number(record["base"]) is None):
                return None
            for key in ("preview", "unsigned_streak"):
                value = record[key]
                if value is not None and (type(value) is not int or number(value) is None):
                    return None
            return record if record["preview"] != 0 else None
        # 1.1.0 mixed previews with later observations. Never upgrade a preview to proof.
        record.setdefault("signed_credit", None)
        if (set(record) != {"phase", "base", "preview", "credit", "signed_credit", "streak"}
                or record["phase"] not in ("pending", "verified", "blocked", "sending")
                or type(record["base"]) is not int or number(record["base"]) is None):
            return None
        for key in ("preview", "credit", "signed_credit", "streak"):
            value = record[key]
            if value is not None and (type(value) is not int or not number(value)):
                return None
        agree(record["preview"], record["credit"], record["signed_credit"])
        return record
    except (ValueError, InvalidResponse, BadEvidence):
        return None


def unverified(data, hint=""):
    if data["today_checked_in"]:
        return report("credits_unverified", hint + "状态显示已签，积分或连续天数待核实，勿重签。", 3, data)
    return uncertain(hint + "回读未显示已签。")


def block_rejection(handle, record):
    if record and record["phase"] == "rejected":
        save(handle, {"phase": "blocked", "base": record["base"], "preview": record["preview"],
                      "credit": None, "signed_credit": None, "streak": None})


def check_rejection(handle, record, data):
    """Only a direct claim refusal plus a clean same-day read can release the next day."""
    hint = denial("领取", record["denial"]) + LOGIN
    try:
        if data["today_checked_in"] or field(data, "total_credits") != record["base"]:
            raise BadEvidence
        record["preview"] = agree(record["preview"], today_reward(data))
        record["unsigned_streak"] = agree(record["unsigned_streak"], field(data, "streak_days"))
    except BadEvidence:
        block_rejection(handle, record)
        return unverified(data, hint + "回读证据不足或冲突。")
    save(handle, record)
    return report("claim_rejected", hint + "同日回读仍未签，累计积分未变，今日不再领取。", 2, data)


def reconcile(handle, record, data, fresh=False, hint=""):
    if not record or record["phase"] in ("sending", "blocked"):
        return unverified(data, hint + "缺少可靠记录或存在冲突。")
    if record["phase"] == "rejected":
        return check_rejection(handle, record, data)
    signed = data["today_checked_in"]
    try:
        total = field(data, "total_credits")
        today = today_reward(data)
        streak = field(data, "streak_days", 1 if signed else 0)
        constraint = agree(record["preview"], record["credit"], record["signed_credit"], today)
        if not signed:
            if record["phase"] == "verified":
                raise BadEvidence
            return unverified(data, hint)
        days = agree(record["streak"], streak)
        observed = agree(record["signed_credit"], today)
        expected = agree(record["credit"], observed)  # preview alone is never proof
        delta = None if total is None else total - record["base"]
        if delta is not None and (delta < 0 or (delta and constraint and delta != constraint)):
            raise BadEvidence
        if not delta or expected is None:
            if record["phase"] == "verified" and delta == 0:
                raise BadEvidence
            if record["phase"] == "pending" and (record["signed_credit"], record["streak"]) != (observed, days):
                record.update(signed_credit=observed, streak=days)
                save(handle, record)
            return unverified(data, hint)
    except BadEvidence:
        record["phase"] = "blocked"
        save(handle, record)
        return unverified(data, hint + "积分证据无效或矛盾。")

    if record["phase"] != "verified" or record["signed_credit"] != observed:
        record.update(phase="verified", signed_credit=observed, streak=days)
        save(handle, record)
    if observed is not None:
        data = dict(data, today_credit=observed)
    state = "new" if fresh else "confirmed_after_check"
    label = "新签成功" if fresh else "回读确认今日已签"
    return report(state, hint + label + "，签到积分增量已核实。", data=data, delta=expected)


def claim(handle, auth, start, base, preview, unsigned_streak):
    record = {"phase": "sending", "base": base, "preview": preview,
              "credit": None, "signed_credit": None, "streak": None}
    save(handle, record)
    if not in_window(start):
        return uncertain("已离开提交时段，未提交。")

    fresh = False
    hint = ""
    refused = None
    record["phase"] = "pending"
    try:
        receipt = post(CLAIM, auth, start)
        record["credit"] = field(receipt, "credit", 1)
        record["streak"] = field(receipt, "streak_days", 1)
        agree(record["preview"], record["credit"])
        fresh = True
    except ServerDenied as exc:
        record["phase"] = "blocked"
        hint = denial("领取", exc.code)
        if exc.clear:
            refused = exc.code
    except http.client.IncompleteRead:
        record["phase"] = "blocked"
    except OSError:
        pass  # No response yet, e.g. a timeout waiting for headers. Allow status proof.
    except Exception:
        record["phase"] = "blocked"
    save(handle, record)  # persist the receipt before any fallible readback
    try:
        after = read_status(auth)
    except ServerDenied as exc:
        return uncertain(hint + denial("回读", exc.code) + LOGIN)
    except Exception:
        return uncertain(hint + (LOGIN if hint else "") + "领取后回读失败。")
    if hint:
        hint += LOGIN
    if now().date() != start:
        return uncertain(hint + "提交期间跨日，不跨日比对积分。")
    if not after["active"]:
        return uncertain(hint + ENDED)
    if refused is not None:
        # The durable phase remains blocked until the immediate read passes every check.
        return check_rejection(handle, {"phase": "rejected", "denial": refused, "body_code": refused, "base": base,
                                        "preview": preview, "unsigned_streak": unsigned_streak}, after)
    return reconcile(handle, record, after, fresh, hint)


def check(local, submit):
    start = now().date()
    folder = local / "OrcaWorkBuddyCheckin"
    marker = folder / (start.isoformat() + ".attempt")
    previous = folder / ((start - timedelta(days=1)).isoformat() + ".attempt")
    try:
        auth = credentials(local)
    except LoginRequired:
        return report("login_required", "本地登录信息不可用，未发起请求。" + LOGIN, 2)

    try:
        with locked(marker) as handle:
            record = load(handle) if handle is not None else None
            stage = "回读" if handle is not None else "预查"
            try:
                before = read_status(auth)
            except ServerDenied as exc:
                block_rejection(handle, record)
                if handle is not None:
                    return uncertain(denial(stage, exc.code) + LOGIN)
                return report("login_required", denial(stage, exc.code) + LOGIN, 2)
            except Exception:
                if handle is not None:
                    block_rejection(handle, record)
                    return uncertain("签到状态回读失败。")
                return report("status_unavailable", "签到状态查询失败，本次未提交。", 3)
            if now().date() != start:
                block_rejection(handle, record)
                return uncertain("查询跨越北京时间零点，不跨日核验。")
            if not before["active"]:
                block_rejection(handle, record)
                return report("ended", ENDED, 4)
            if handle is not None:
                return reconcile(handle, record, before)
            with locked(previous) as prior:
                if prior is not None and (load(prior) or {}).get("phase") not in ("verified", "rejected"):
                    return unverified(before, "昨日有未决提交，今日仅查询，不跨日补验。")
            # A different process may have created the marker during the status call.
            # Never attach that stale snapshot to its attempt or report it as already paid.
            if marker.exists():
                return uncertain("查询期间出现新的提交记录，本次未提交。")
            if before["today_checked_in"]:
                try:
                    field(before, "today_credit", 1)
                    field(before, "streak_days", 1)
                    field(before, "total_credits")
                except BadEvidence:
                    return unverified(before, "已签数据无效。")
                return report("already", "今日已签，已跳过。", data=before)
            if not submit:
                return report("available", "今日尚未签到，仅查询。", data=before)
            if not in_window(start):
                return uncertain("靠近北京时间零点，仅查询，未提交。")
            try:
                base = field(before, "total_credits")
                preview = today_reward(before)
                unsigned_streak = field(before, "streak_days")
            except BadEvidence:
                return report("status_unavailable", "提交前数据无效，未提交。", 3)
            if base is None:
                return report("status_unavailable", "缺少累计积分基线，未提交。", 3)
            folder.mkdir(parents=True, exist_ok=True)
            with locked(marker, create=True) as new_handle:
                return claim(new_handle, auth, start, base, preview, unsigned_streak)
    except FileExistsError:
        return uncertain("已有执行记录，本次未提交。")
    except OSError:
        return uncertain("防重记录忙或不可读写。")


def main(args):
    if args == ["--version"]:
        print(VERSION)
        return 0
    if args not in (["--status"], ["--submit"]):
        print("Usage: checkin.py --version | --status | --submit")
        return 1
    try:
        local = Path(os.environ["LOCALAPPDATA"])
        if not local.is_absolute():
            raise ValueError
        code, result = check(local, args == ["--submit"])
    except Exception:
        code, result = uncertain("本地运行异常。")
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
