"""Deterministic whitelisted Feiyu desktop video delivery via WecomBridge.exe (WinSta0\\Default)."""
import argparse
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import time
import uuid

ROOT = Path(__file__).resolve().parent
DEFAULT_GROUP = "AI视频验收群"
EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi"}
QUEUE = "desktop-delivery-queue"
EVENT = r"Local\XiaoaiWecomDesktopDelivery"
REQUEST = re.compile(r"([a-f0-9]{32})\.request\.json\Z")
CODES = {
    "workstation_locked",
    "wxwork_not_running",
    "wxwork_not_logged_in",
    "wxwork_focus_failed",
    "active_chat_mismatch",
    "group_not_found",
    "wxwork_state_unknown",
    "chat_title_unavailable",
    "desktop_unavailable",
    "user_active",
    "capture_failed",
    "probe_ok",
    "sent_verified",
    "send_not_verified",
}
GLOBAL_BLOCKER_CODES = {
    "workstation_locked",
    "wxwork_not_running",
    "wxwork_not_logged_in",
    "user_active",
}


class Issue(ValueError):
    pass


def group_name(value):
    if not isinstance(value, str):
        raise Issue("invalid_group")
    value = value.strip()
    if value.startswith("【") and value.endswith("】"):
        value = value[1:-1].strip()
    if not value or any(ord(c) < 32 for c in value) or len(value) > 100:
        raise Issue("invalid_group")
    return value


def settings(root):
    p = root / "t3-bridge-config.json"
    try:
        cfg = json.loads(p.read_text(encoding="utf-8-sig")) if p.exists() else {}
        groups = cfg.get("desktop_video_whitelist", [DEFAULT_GROUP])
        timeout = cfg.get("desktop_video_timeout_seconds", 30)
        send_enabled = cfg.get("desktop_video_send_enabled", True)
        if not isinstance(groups, list) or not isinstance(send_enabled, bool):
            raise ValueError()
        return {group_name(g) for g in groups}, seconds(timeout), send_enabled
    except (ValueError, OSError, AttributeError, TypeError) as exc:
        raise Issue("invalid_config") from exc


def seconds(value):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not 1 <= value <= 120:
        raise Issue("invalid_timeout")
    return value


def trace_fields(values):
    trace = {}
    for field in ("case_id", "thread_id"):
        value = values.get(field, "")
        if not isinstance(value, str) or (value and not re.fullmatch(r"[A-Za-z0-9:_-]{1,160}", value)):
            raise Issue("invalid_trace_id")
        if value:
            trace[field] = value
    return trace


def inspect_path(p, directory=False):
    for part in [*reversed(p.parents), p]:
        s = part.lstat()
        if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Issue("reparse_path")
    if directory:
        if not stat.S_ISDIR(s.st_mode):
            raise Issue("invalid_directory")
    elif not stat.S_ISREG(s.st_mode) or not s.st_size:
        raise Issue("invalid_file")
    return s


def video(path):
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts or p.drive.startswith("\\\\") or ":" in str(p)[len(p.drive):]:
        raise Issue("invalid_file_path")
    if p.suffix.lower() not in EXTENSIONS:
        raise Issue("invalid_extension")
    try:
        s = inspect_path(p)
        return {
            "file": str(p.resolve(strict=True)),
            "size": s.st_size,
            "mtime_ns": s.st_mtime_ns,
            "file_id": str(s.st_ino),
            "volume": str(s.st_dev),
        }
    except OSError as exc:
        raise Issue("invalid_file") from exc


def validate(root, target, path):
    groups, _, _ = settings(root)
    group = group_name(target)
    if group not in groups:
        raise Issue("group_not_whitelisted")
    return group, video(path) if path else None


def atomic(path, body):
    tmp = path.with_name(uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("x", encoding="utf-8") as f:
            json.dump(body, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def signal():
    if os.name != "nt":
        return
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenEventW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    k.OpenEventW.restype = wintypes.HANDLE
    k.SetEvent.argtypes = k.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k.OpenEventW(2, False, EVENT)
    if h:
        try:
            k.SetEvent(h)
        finally:
            k.CloseHandle(h)


def queue(root):
    q = root / QUEUE
    q.mkdir(exist_ok=True)
    inspect_path(q, directory=True)
    return q


def run_helper(root, *, action="probe", group="", file_path="", caption="", force_ocr=False):
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    cmd = [
        str(exe),
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-STA",
        "-ExecutionPolicy",
        "RemoteSigned",
        "-File",
        str(root / "desktop_wxwork_uia.ps1"),
        "-Action",
        action,
    ]
    if group:
        cmd.extend(["-GroupName", group])
    if file_path:
        cmd.extend(["-FilePath", file_path])
    if caption:
        cmd.extend(["-Caption", caption])
    if force_ocr:
        cmd.append("-ForceOcr")
    timeout_s = 25 if action == "send" else 12
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout_s,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    try:
        info = json.loads(proc.stdout)
        if proc.returncode or info.get("code") not in CODES:
            raise ValueError()
        return info
    except (ValueError, AttributeError) as exc:
        raise Issue("probe_failed") from exc


def probe(root, *, group="", force_ocr=False):
    return run_helper(root, action="probe", group=group, force_ocr=force_ocr)


def send_via_helper(root, *, group, file_path, caption="", force_ocr=False):
    return run_helper(root, action="send", group=group, file_path=file_path, caption=caption, force_ocr=force_ocr)


def execute(root, path):
    q = queue(root)
    path = Path(path)
    match = REQUEST.fullmatch(path.name)
    if not match or path.parent != q:
        raise Issue("invalid_request")
    rid = match[1]
    claimed = q / (rid + ".working.json")
    out = q / (rid + ".result.json")
    if out.exists() or claimed.exists():
        raise Issue("already_claimed")
    inspect_path(path)
    path.rename(claimed)
    start = time.monotonic()
    result = {
        "id": rid,
        "ok": False,
        "sent": False,
        "fallback_recommended": False,
        "worker_pid": os.getpid(),
        "parent_pid": os.getppid(),
    }
    try:
        if claimed.stat().st_size > 16384:
            raise Issue("invalid_request")
        body = json.loads(claimed.read_text(encoding="utf-8"))
        if not isinstance(body, dict) or body.get("id") != rid or body.get("mode") not in {"probe", "verify", "send"}:
            raise Issue("invalid_request")
        result.update(trace_fields(body))
        expiry = body.get("expires")
        if not isinstance(expiry, (int, float)) or not (0 < expiry - time.time() <= 121):
            raise Issue("request_expired")
        supplied = body.get("video")
        if body["mode"] == "send" and not supplied:
            raise Issue("file_required")
        _, _, send_enabled = settings(root)
        group, current = validate(root, body["group"], supplied["file"] if supplied else None)
        if current != supplied:
            raise Issue("file_changed")
        result["group"] = group
        result["mode"] = body["mode"]

        force_ocr = bool(body.get("force_ocr", False))
        if body["mode"] in {"probe", "verify"}:
            details = probe(root, group=group, force_ocr=force_ocr)
            result["desktop"] = details
            result["code"] = details["code"]
            if body["mode"] == "probe":
                result["ok"] = details["code"] == "probe_ok"
            elif details["code"] == "probe_ok":
                header = details.get("visual_reference_group")
                if not header:
                    result["code"] = "chat_title_unavailable"
                elif group_name(header) != group:
                    result["code"] = "active_chat_mismatch"
                else:
                    result.update(
                        ok=True,
                        code="active_title_verified",
                        verification=details.get("verification_method") or "header_verified",
                    )
        else:
            if not send_enabled:
                details = probe(root, group=group, force_ocr=force_ocr)
                result["desktop"] = details
                result["code"] = "send_not_enabled"
                result["fallback_recommended"] = True
            else:
                caption = str(body.get("caption") or "").strip()[:200]
                details = send_via_helper(root, group=group, file_path=current["file"], caption=caption, force_ocr=force_ocr)
                result["desktop"] = details
                code = details.get("code") or "send_not_verified"
                result["code"] = code
                if code == "sent_verified" and details.get("sent") is True:
                    result.update(
                        ok=True,
                        sent=True,
                        verification=details.get("verification_method") or "header_verified",
                    )
                else:
                    result["fallback_recommended"] = code not in GLOBAL_BLOCKER_CODES
    except Issue as exc:
        result["code"] = str(exc)
    except subprocess.TimeoutExpired:
        result["code"] = "probe_timeout"
        result["fallback_recommended"] = True
    except (KeyError, TypeError, OSError, ValueError):
        result["code"] = "invalid_request"
    result["elapsed_ms"] = round((time.monotonic() - start) * 1000)
    with (root / "desktop-delivery-history.jsonl").open("a", encoding="utf-8") as audit:
        audit.write(
            json.dumps(
                {
                    k: result[k]
                    for k in ("id", "mode", "group", "code", "sent", "elapsed_ms", "case_id", "thread_id")
                    if k in result
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    atomic(out, result)
    claimed.unlink()
    return result


def submit(root, args):
    group, snapshot = validate(root, args.group, args.file)
    mode = "probe" if args.action == "probe" else "verify" if args.verify_only else "send"
    if mode == "send" and not snapshot:
        raise Issue("file_required")
    _, default_timeout, send_enabled = settings(root)
    timeout = seconds(args.timeout if args.timeout is not None else default_timeout)
    if args.dry_run:
        return {
            "ok": True,
            "mode": "dry_run",
            "group": group,
            "file_validated": bool(snapshot),
            "send_enabled": send_enabled,
            "sent": False,
            "desktop_checked": False,
        }
    rid = uuid.uuid4().hex
    q = queue(root)
    request = q / (rid + ".request.json")
    out = q / (rid + ".result.json")
    payload = {
        **trace_fields(vars(args)),
        "id": rid,
        "mode": mode,
        "group": group,
        "video": snapshot,
        "caption": str(getattr(args, "caption", "") or "").strip()[:200],
        "force_ocr": bool(getattr(args, "force_ocr", False)),
        "expires": time.time() + timeout,
    }
    atomic(request, payload)
    signal()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if out.exists():
            return json.loads(out.read_text(encoding="utf-8"))
        time.sleep(0.1)
    request.unlink(missing_ok=True)
    return {
        "id": rid,
        "ok": False,
        "sent": False,
        "fallback_recommended": True,
        "code": "tray_timeout",
    }


def options(p):
    p.add_argument("--file")
    p.add_argument("--group", default=DEFAULT_GROUP)
    p.add_argument("--caption", default="")
    p.add_argument("--timeout", type=float)
    p.add_argument("--verify-only", action="store_true")
    p.add_argument("--force-ocr", action="store_true")


def run(root, args):
    try:
        if args.action == "execute":
            result = execute(root, args.request)
        elif args.action == "status":
            hb = json.loads((root / "tray_ui_state.json").read_text(encoding="utf-8-sig"))
            _, _, send_enabled = settings(root)
            result = {
                "ok": True,
                "pid": hb.get("pid"),
                "heartbeat": hb.get("updated_at"),
                "state": hb.get("state"),
                "sender_available": bool(send_enabled and hb.get("state") == "running"),
            }
        else:
            result = submit(root, args)
    except (Issue, OSError, ValueError) as exc:
        result = {"ok": False, "sent": False, "code": str(exc) if isinstance(exc, Issue) else "local_io_error"}
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["ok"] else 1


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("enqueue", "send", "execute", "status", "probe"))
    options(p)
    p.add_argument("--request", type=Path)
    p.add_argument("--case-id", default="")
    p.add_argument("--thread-id", default="")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if args.action == "execute" and not args.request:
        p.error("execute requires --request")
    return run(ROOT, args)


if __name__ == "__main__":
    raise SystemExit(main())
