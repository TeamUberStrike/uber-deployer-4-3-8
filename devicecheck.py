#!/usr/bin/env python3
"""Show captured device settings for a user and replay the exact /DeviceCheck.ashx request.

Examples:
  # latest captured login/init/blocked check, all settings only
  python tools/replay-devicecheck.py

  # find the capture linked to a user's latest login attempt by CMID
  python tools/replay-devicecheck.py --cmid 12345

  # replay that exact request against the live webservice
  python tools/replay-devicecheck.py --cmid 12345 --replay --url http://localhost:9000/DeviceCheck.ashx

  # list recent captures
  python tools/replay-devicecheck.py --list --last 20

  # save the full capture + login context as one JSON file
  python tools/replay-devicecheck.py --cmid 12345 --save-json user-12345.json

  # display or replay from the saved JSON file
  python tools/replay-devicecheck.py --from-json user-12345.json
  python tools/replay-devicecheck.py --from-json user-12345.json --replay

Every run is also appended to devicecheck.log in the directory where the tool
runs. Captures are read from C:\\CmuneLog by default (--log-dir), and each
--replay appends one JSON record to DeviceCheckCaptureReplay.jsonl in the
directory where the tool runs (--replay-capture overrides).
"""

import argparse
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.request

DEFAULT_LOG_DIR = r"C:\CmuneLog"  # captures are written by the webservice here; override with --log-dir
CAPTURE_FILE = "DeviceCheckCapture.jsonl"
REPLAY_CAPTURE_FILE = "DeviceCheckCaptureReplay.jsonl"
REPLAY_LOG_FILE = "devicecheck.log"
DEFAULT_URL = "http://localhost:9000/DeviceCheck.ashx"


def parse_args(argv):
    # Keep the old PowerShell-style option spellings working (e.g. -Cmid 123 -Replay).
    aliases = {
        "-cmid": "--cmid",
        "-tid": "--tid",
        "-last": "--last",
        "-maxscan": "--max-scan",
        "-logdir": "--log-dir",
        "-capturefile": "--capture-file",
        "-locklog": "--lock-log",
        "-fromjson": "--from-json",
        "-savejson": "--save-json",
        "-url": "--url",
        "-list": "--list",
        "-replay": "--replay",
        "-rawjson": "--raw-json",
    }
    normalized = []
    for arg in argv:
        low = arg.lower()
        normalized.append(aliases.get(low, arg))

    p = argparse.ArgumentParser(
        description="Show captured device settings and replay the exact /DeviceCheck.ashx request.",
        epilog="Options use --name syntax; PowerShell-style -Name spellings are also accepted.",
    )
    p.add_argument("--cmid", type=int, default=0, help="CMID whose latest login attempt should be replayed")
    p.add_argument("--tid", default="", help="Capture token id (16 hex chars) from DeviceLock.log tid=")
    p.add_argument("--last", type=int, default=None, help="Select the Nth latest capture (default 1); with --list show N (default 20)")
    p.add_argument("--max-scan", type=int, default=5000, help="Number of tail lines to scan in each log (default 5000)")
    p.add_argument("--log-dir", default=DEFAULT_LOG_DIR, help="Directory containing DeviceCheckCapture.jsonl and DeviceLock.log (default C:\\CmuneLog)")
    p.add_argument("--capture-file", default="", help="Path to DeviceCheckCapture.jsonl")
    p.add_argument("--lock-log", default="", help="Path to DeviceLock.log")
    p.add_argument("--from-json", default="", help="Load a capture (or saved capture document) from a JSON file")
    p.add_argument("--save-json", default="", help="Save the selected capture + login context to a JSON file")
    p.add_argument("--url", default=DEFAULT_URL, help="Replay target URL (default %s)" % DEFAULT_URL)
    p.add_argument("--list", action="store_true", help="List recent captures instead of showing one")
    p.add_argument("--replay", action="store_true", help="POST the exact captured snapshot and headers to --url")
    p.add_argument("--raw-json", action="store_true", help="Print the raw captured snapshot body instead of flattened settings")
    p.add_argument("--replay-log", default="", help="Log file for this tool's output (default %s in the directory where the tool runs)" % REPLAY_LOG_FILE)
    p.add_argument("--replay-capture", default="", help="JSONL file receiving one record per replay (default %s in the directory where the tool runs)" % REPLAY_CAPTURE_FILE)
    return p.parse_args(normalized)


def ps_str(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    return str(value)


def now_utc():
    n = datetime.datetime.now(datetime.timezone.utc)
    return n.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (n.microsecond // 1000)


class Tee(object):
    """Copies everything written to stdout into a log file as well."""

    def __init__(self, stream, log_file):
        self.stream = stream
        self.log_file = log_file

    def write(self, data):
        self.stream.write(data)
        self.log_file.write(data)

    def flush(self):
        self.stream.flush()
        self.log_file.flush()

    def isatty(self):
        return self.stream.isatty()

    def reconfigure(self, **kwargs):
        pass


def tail_lines(path, count):
    if count <= 0:
        return []
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        data = b""
        while pos > 0:
            step = min(65536, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data
            if data.count(b"\n") > count:
                break
    lines = data.decode("utf-8-sig", errors="replace").splitlines()
    if pos > 0 and lines:
        # First line may be a partial line from the middle of the file.
        lines = lines[1:]
    return lines[-count:]


def read_capture_objects(path, tail):
    if not os.path.isfile(path):
        raise RuntimeError("Capture file not found: %s" % path)
    items = []
    for line in tail_lines(path, tail):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("id") is not None and obj.get("verdict") is not None:
            items.append(obj)
    return items


def read_login_lines(path, cmid, tail):
    if not os.path.isfile(path):
        return []
    pattern = re.compile(r"\blogin cmid=" + str(cmid) + r"\b")
    return [line for line in tail_lines(path, tail) if pattern.search(line)]


def as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def read_saved_capture(path):
    if not os.path.isfile(path):
        raise RuntimeError("JSON file not found: %s" % path)
    with open(path, "r", encoding="utf-8-sig") as f:
        doc = json.load(f)
    if doc is None:
        raise RuntimeError("JSON file is empty: %s" % path)

    capture = doc
    login_lines = []
    saved_cmid = 0
    if isinstance(doc, dict) and doc.get("capture") is not None:
        capture = doc.get("capture")
        if doc.get("cmid") is not None:
            saved_cmid = int(doc.get("cmid"))
        if doc.get("loginLines") is not None:
            login_lines = as_list(doc.get("loginLines"))
    if (
        not isinstance(capture, dict)
        or capture.get("id") is None
        or capture.get("verdict") is None
        or capture.get("body") is None
    ):
        raise RuntimeError("JSON does not contain a device capture: %s" % path)
    return {"capture": capture, "loginLines": login_lines, "cmid": saved_cmid}


def save_capture_json(capture, login_lines, cmid, path):
    if os.path.isabs(path):
        full = path
    else:
        full = os.path.join(os.getcwd(), path)
    full = os.path.abspath(full)

    directory = os.path.dirname(full)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)

    now = datetime.datetime.now(datetime.timezone.utc)
    exported_at = now.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (now.microsecond // 1000)
    doc = {
        "v": 1,
        "exportedAt": exported_at,
        "cmid": cmid if cmid > 0 else None,
        "loginLines": as_list(login_lines),
        "capture": capture,
    }
    text = json.dumps(doc, indent=2, ensure_ascii=False)
    with open(full, "w", encoding="utf-8", newline="") as f:
        f.write(text + os.linesep)
    print("Saved JSON: %s" % full)


def flatten(value, prefix, out):
    if value is None:
        out.append("%s = null" % prefix)
        return
    if isinstance(value, dict):
        if not value:
            out.append("%s = {}" % prefix)
            return
        for name, child in value.items():
            key = "%s.%s" % (prefix, name) if prefix else str(name)
            flatten(child, key, out)
        return
    if isinstance(value, (list, tuple)):
        if not value:
            out.append("%s = []" % prefix)
            return
        if all(not isinstance(item, (dict, list, tuple)) for item in value):
            out.append("%s = [%s]" % (prefix, ", ".join(ps_str(item) for item in value)))
        else:
            for i, item in enumerate(value):
                flatten(item, "%s[%d]" % (prefix, i), out)
        return
    out.append("%s = %s" % (prefix, ps_str(value)))


def show_reasons(reasons):
    if reasons is None:
        return ""
    if isinstance(reasons, list):
        return " ".join(ps_str(r) for r in reasons)
    return ps_str(reasons)


def show_capture_summary(c):
    return "%s  id=%s  phase=%s  verdict=%s  block=%s  score=%s  ip=%s  reasons=[%s]" % (
        ps_str(c.get("at")),
        ps_str(c.get("id")),
        ps_str(c.get("phase")),
        ps_str(c.get("verdict")),
        ps_str(c.get("block")),
        ps_str(c.get("score")),
        ps_str(c.get("ip")),
        show_reasons(c.get("reasons")),
    )


def show_capture(c, raw_json):
    print("=== Capture ===")
    print("Time       : %s" % ps_str(c.get("at")))
    print("Token id   : %s  (links to tid= in DeviceLock.log)" % ps_str(c.get("id")))
    print("IP         : %s" % ps_str(c.get("ip")))
    print("Origin     : %s" % ps_str(c.get("origin")))
    print("Request    : %s" % ps_str(c.get("method")))
    print("Phase/kind : %s / %s" % (ps_str(c.get("phase")), ps_str(c.get("kind"))))
    print(
        "Captured   : verdict=%s kick=%s block=%s score=%s"
        % (
            ps_str(c.get("verdict")),
            ps_str(c.get("kick")),
            ps_str(c.get("block")),
            ps_str(c.get("score")),
        )
    )
    config = c.get("config")
    if config is not None:
        print(
            "Server cfg : mode=%s scoreBlock=%s"
            % (
                ps_str(config.get("mode")) if isinstance(config, dict) else "",
                ps_str(config.get("scoreBlock")) if isinstance(config, dict) else "",
            )
        )
    print("Reasons    : [%s]" % show_reasons(c.get("reasons")))
    print("Fingerprint: %s" % ps_str(c.get("fingerprint")))

    print("")
    print("=== HTTP headers ===")
    headers = c.get("headers")
    if isinstance(headers, dict):
        for name in sorted(headers.keys(), key=lambda s: str(s).lower()):
            print("  %s: %s" % (name, ps_str(headers[name])))

    print("")
    print("=== All user/device settings (snapshot) ===")
    body_text = ps_str(c.get("body"))
    if raw_json:
        print(body_text)
        return
    try:
        parsed = json.loads(body_text)
        flat = []
        flatten(parsed, "", flat)
        for line in flat:
            print("  %s" % line)
    except Exception:
        print("  (invalid snapshot JSON) %s" % body_text)
    print("")
    print("Note: raw portal token is omitted from captures (id is its hash); replay creates a fresh token.")


def invoke_capture_replay(c, target_url):
    body_text = ps_str(c.get("body"))
    data = body_text.encode("utf-8")
    content_type = "text/plain"
    headers = []
    captured = c.get("headers")
    if isinstance(captured, dict):
        headers = list(captured.items())

    req = urllib.request.Request(target_url, data=data, method="POST")
    for name, value in headers:
        if not name:
            continue
        value = ps_str(value)
        ln = str(name).lower()
        if ln == "content-type":
            content_type = value
            continue
        if ln in ("content-length", "host", "connection"):
            continue
        try:
            req.add_header(str(name), value)
        except Exception as e:
            print("Could not set header %s: %s" % (name, e), file=sys.stderr)

    # text/plain with arbitrary Sec-CH-UA / Sec-Fetch-* headers.
    req.add_header("Content-Type", content_type)

    try:
        resp = urllib.request.urlopen(req, timeout=15)
        status = resp.getcode()
        raw = resp.read()
        resp.close()
    except urllib.error.HTTPError as e:
        status = e.code
        raw = e.read()
        e.close()
    except urllib.error.URLError as e:
        print("Replay failed : %s" % e.reason)
        print(
            "Captured      : verdict=%s kick=%s block=%s score=%s"
            % (
                ps_str(c.get("verdict")),
                ps_str(c.get("kick")),
                ps_str(c.get("block")),
                ps_str(c.get("score")),
            )
        )
        print("Captured reasons: [%s]" % show_reasons(c.get("reasons")))
        return {
            "at": now_utc(),
            "url": target_url,
            "capturedId": c.get("id"),
            "capturedVerdict": c.get("verdict"),
            "capturedKick": c.get("kick"),
            "capturedBlock": c.get("block"),
            "capturedScore": c.get("score"),
            "replayError": str(e.reason),
            "capture": c,
        }

    text = raw.decode("utf-8", errors="replace")
    print("Replay HTTP %s: %s" % (status, text))
    try:
        j = json.loads(text)
    except Exception:
        j = None
    match_verdict = ""
    match_kick = ""
    if isinstance(j, dict) and j.get("verdict") is not None:
        token = "yes" if j.get("token") else "no"
        response_reasons = show_reasons(j.get("reasons"))
        print(
            "Replay result  : verdict=%s kick=%s token=%s%s"
            % (
                ps_str(j.get("verdict")),
                ps_str(j.get("kick")),
                token,
                " reasons=[%s]" % response_reasons if response_reasons else "",
            )
        )
        print(
            "Captured       : verdict=%s kick=%s block=%s score=%s"
            % (
                ps_str(c.get("verdict")),
                ps_str(c.get("kick")),
                ps_str(c.get("block")),
                ps_str(c.get("score")),
            )
        )
        print(
            "Captured id    : %s  phase=%s kind=%s ip=%s"
            % (
                ps_str(c.get("id")),
                ps_str(c.get("phase")),
                ps_str(c.get("kind")),
                ps_str(c.get("ip")),
            )
        )
        print("Captured reasons: [%s]" % show_reasons(c.get("reasons")))
        match_verdict = (
            "same"
            if str(j.get("verdict")).lower() == str(c.get("verdict") or "").lower()
            else "DIFFERS"
        )
        match_kick = (
            "same"
            if bool(j.get("kick")) == bool(c.get("kick"))
            else "DIFFERS"
        )
        print("Match          : verdict=%s kick=%s" % (match_verdict, match_kick))
    else:
        print("Replay response was not a device verdict JSON object.")

    return {
        "at": now_utc(),
        "url": target_url,
        "capturedId": c.get("id"),
        "capturedVerdict": c.get("verdict"),
        "capturedKick": c.get("kick"),
        "capturedBlock": c.get("block"),
        "capturedScore": c.get("score"),
        "replayStatus": status,
        "replayVerdict": j.get("verdict") if isinstance(j, dict) else None,
        "replayKick": j.get("kick") if isinstance(j, dict) else None,
        "replayToken": bool(j.get("token")) if isinstance(j, dict) else None,
        "matchVerdict": match_verdict,
        "matchKick": match_kick,
        "capture": c,
        "response": j if isinstance(j, dict) else None,
    }


def append_replay_capture(record, path_override):
    if record is None:
        return
    path = path_override or os.path.join(os.getcwd(), REPLAY_CAPTURE_FILE)
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="") as f:
        # 3 empty lines between entries, matching the server's capture file layout
        f.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n\n\n\n")
    print("Replay recorded : %s" % path)


def id_matches(a, b):
    return str(a).lower() == str(b).lower()


def run(args):
    capture_file = args.capture_file or os.path.join(args.log_dir, CAPTURE_FILE)
    lock_log = args.lock_log or os.path.join(args.log_dir, "DeviceLock.log")

    saved = read_saved_capture(args.from_json) if args.from_json else None
    if saved is not None:
        captures = [saved["capture"]]
    else:
        if not args.capture_file and not os.path.isfile(capture_file):
            directory = os.path.dirname(capture_file)
            if directory and not os.path.isdir(directory):
                os.makedirs(directory, exist_ok=True)
            with open(capture_file, "a", encoding="utf-8"):
                pass
            print("Created empty capture file: %s" % capture_file)
        captures = read_capture_objects(capture_file, args.max_scan)

    if args.list:
        n = args.last if args.last is not None else 20
        show = captures[-n:] if n > 0 else captures
        if not show:
            if args.from_json:
                print("No capture in %s" % args.from_json)
            else:
                print("No captures in %s" % capture_file)
            return 0
        for c in show:
            print(show_capture_summary(c))
        return 0

    selected = None
    login_lines = None
    cmid = args.cmid

    if saved is not None:
        selected = saved["capture"]
        login_lines = list(saved["loginLines"])
        if cmid <= 0 and saved["cmid"] > 0:
            cmid = saved["cmid"]
    elif args.tid:
        hits = [c for c in captures if id_matches(c.get("id"), args.tid)]
        if not hits:
            raise RuntimeError(
                "No capture with id=%s in %s (last %d lines)" % (args.tid, capture_file, args.max_scan)
            )
        selected = hits[-1]
    elif cmid > 0:
        login_lines = read_login_lines(lock_log, cmid, args.max_scan)
        if not login_lines:
            print("No 'login cmid=%d' lines in %s (last %d lines)." % (cmid, lock_log, args.max_scan))
            print("If the user never reached login, they may have failed before the login gate.")
            return 1
        last_login = login_lines[-1]
        m = re.search(r"tid=([0-9a-fA-F]{16})", last_login)
        if not m:
            print("Recent login lines for cmid %d :" % cmid)
            for line in login_lines[-5:]:
                print("  %s" % line)
            print("")
            print("The latest login has no tid= (no token was sent, e.g. DL_NO_TOKEN); no device snapshot is linked.")
            return 1
        wanted_tid = m.group(1)
        hits = [c for c in captures if id_matches(c.get("id"), wanted_tid)]
        if not hits:
            print("Latest login for cmid %d: %s" % (cmid, last_login))
            raise RuntimeError(
                "No capture with id=%s in %s (last %d lines). Re-login so a new capture is written, or increase --max-scan."
                % (wanted_tid, capture_file, args.max_scan)
            )
        selected = hits[-1]
    else:
        if not captures:
            raise RuntimeError("No captures in %s" % capture_file)
        last = args.last if args.last is not None else 1
        if last < 1:
            last = 1
        if last > len(captures):
            raise RuntimeError(
                "Only %d captures in %s (last %d lines)" % (len(captures), capture_file, args.max_scan)
            )
        selected = captures[len(captures) - last]

    if login_lines is not None and len(login_lines) > 0:
        print("=== Recent login gate decisions (cmid %d) ===" % cmid)
        for line in login_lines[-5:]:
            print("  %s" % line)
        print("")

    show_capture(selected, args.raw_json)

    if args.save_json:
        save_capture_json(selected, login_lines, cmid, args.save_json)

    if args.replay:
        print("")
        print("=== Replay POST %s ===" % args.url)
        record = invoke_capture_replay(selected, args.url)
        append_replay_capture(record, args.replay_capture)
    else:
        print("Hint: add --replay to POST this exact snapshot+headers to %s" % args.url)
    return 0


def main(argv=None):
    log_file = None
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(errors="replace")
        args = parse_args(sys.argv[1:] if argv is None else argv)
        log_path = args.replay_log or os.path.join(os.getcwd(), REPLAY_LOG_FILE)
        directory = os.path.dirname(log_path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
        log_file = open(log_path, "a", encoding="utf-8")
        log_file.write(
            "\n=== devicecheck %s %s ===\n"
            % (now_utc(), " ".join(sys.argv[1:] if argv is None else argv))
        )
        log_file.flush()
        sys.stdout = Tee(sys.stdout, log_file)
        return run(args)
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        print("ERROR: %s" % e)
        return 1
    finally:
        if log_file is not None:
            try:
                sys.stdout = sys.__stdout__
                log_file.flush()
                log_file.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
