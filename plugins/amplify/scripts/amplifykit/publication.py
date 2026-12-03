from __future__ import annotations

import json
import re
import secrets
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import settings, transport
from .errors import Fault, OutcomeUnknown
from .platforms import build_body, takes_threads
from .settings import (
    APP_TOKEN_VARIABLE,
    CONFIG_PATH,
    GATEWAY_TOKEN_VARIABLE,
    GATEWAY_URL_VARIABLE,
    URL_VARIABLE,
    channel_variable,
    https_origin_problem,
)

MEDIA_KINDS = {
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".webp": "image",
    ".gif": "gif",
    ".mp4": "video",
    ".m4v": "video",
    ".mov": "video",
    ".webm": "video",
}
MEDIA_MAXIMUM_BYTES = 512 * 1024 * 1024
MEDIA_MAXIMUM_COUNT = 64
CHUNK_BYTES = 1024 * 1024


MEDIA_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

UNREPORTED_CHANGES = {"blocked", "textual_fallback", "unwrapped"}
UPLOAD_REASONS = {
    "gateway_not_configured": "media_not_configured",
    "gateway_item_rejected": "file_rejected",
    "gateway_unattempted": "file_not_used",
}
OPERATIONS = {"preview": "analyze", "publish": "publish"}
TARGET_STATES = {"preview": "ready", "publish": "published"}
PUBLISH_WAIT_SECONDS = 300
PUBLISH_SECONDS = 600
POLL_SECONDS = 10
POLL_FAILURES = 6
RUN_KEY = re.compile(r"[0-9a-f]{32}")
NOT_READY = {"RUN_BUSY", "RUN_NOT_FOUND"}


def read_post(folder):
    path = Path(folder) / "index.md"
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Fault(
            "post_unreadable",
            f"cannot read {path}: {error}; --post names a folder holding a UTF-8 index.md",
        )


def read_media(paths):
    if len(paths) > MEDIA_MAXIMUM_COUNT:
        raise Fault(
            "media_too_many",
            f"{len(paths)} files, over the {MEDIA_MAXIMUM_COUNT} per post; attach fewer,"
            " nothing was sent",
        )
    media = []
    total = 0
    for index, path in enumerate(paths, 1):
        kind = MEDIA_KINDS.get(Path(path).suffix.lower())
        if kind is None:
            raise Fault(
                "media_unsupported",
                f"neither an image nor a video: {path}; attach only the types in error.supported",
                supported=sorted(MEDIA_KINDS),
            )
        try:
            if not Path(path).is_file():
                raise FileNotFoundError("not a file")
            size = Path(path).stat().st_size
        except OSError as error:
            raise Fault("media_unreadable", f"cannot read {path}: {error}; check the path")
        if not size:
            raise Fault("media_unreadable", f"{path} is empty; check the path")
        total += size
        if size > MEDIA_MAXIMUM_BYTES or total > MEDIA_MAXIMUM_BYTES:
            raise Fault(
                "media_too_large",
                f"{path} brings the media to {total} bytes, over the"
                f" {MEDIA_MAXIMUM_BYTES} per post; attach a smaller or shorter file, nothing was sent",
            )
        part = f"media-{index}"
        media.append({"id": part, "part": part, "kind": kind, "path": path, "size": size})
    names = Counter(Path(item["path"]).name for item in media)
    for item in media:
        name = Path(item["path"]).name
        if names[name] == 1 and MEDIA_ID.fullmatch(name):
            item["id"] = name
    return media


def check_media_limits(media, policy):
    per_file, per_request = policy.get("media_file_bytes"), policy.get("media_request_bytes")
    advice = "attach a smaller or shorter file, or whoever gave the operator access raises the limit; nothing was sent"
    for item in media:
        if per_file is not None and item["size"] > per_file:
            raise Fault(
                "media_too_large",
                f"{item['path']} is {item['size']} bytes, over the account's {per_file} per file; {advice}",
                maximum_bytes=per_file,
            )
    total = sum(item["size"] for item in media)
    if per_request is not None and total > per_request:
        raise Fault(
            "media_too_large",
            f"the files come to {total} bytes, over the account's {per_request} per post; {advice}",
            maximum_bytes=per_request,
        )


def media_gateway(lookup):
    origin, bearer = lookup(GATEWAY_URL_VARIABLE), lookup(GATEWAY_TOKEN_VARIABLE)
    if not (origin and bearer):
        return None
    problem = https_origin_problem(origin)
    if problem:
        raise Fault(
            "gateway_url_invalid",
            f"{GATEWAY_URL_VARIABLE} {problem}; the amplify:setup skill corrects it, nothing was sent",
        )
    return {"origin": origin, "bearer": bearer}


class Stream:
    def __init__(self, pieces):
        self.pieces = pieces

    def __len__(self):
        return sum(piece["size"] if isinstance(piece, dict) else len(piece) for piece in self.pieces)

    def __iter__(self):
        for piece in self.pieces:
            if isinstance(piece, bytes):
                yield piece
                continue
            remaining = piece["size"]
            try:
                with open(piece["path"], "rb") as stream:
                    while remaining:
                        chunk = stream.read(min(CHUNK_BYTES, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk
                    if remaining or stream.read(1):
                        raise OSError("the file changed size while it was sent")
            except OSError as error:
                raise Fault(
                    "media_unreadable",
                    f"cannot send {piece['path']}: {error}; the upload stopped unfinished, so"
                    " nothing was published, and sending it again once the file stops changing"
                    " posts it once",
                )


def encode(body, media, gateway):
    if not media:
        return transport.json_payload(body)
    manifest = {
        **body,
        "sources": [{"mediaId": item["id"], "partId": item["part"]} for item in media],
    }
    if gateway:
        manifest["mediaIngress"] = gateway
    parts = [
        (
            {"Content-Disposition": 'form-data; name="manifest"', "Content-Type": "application/json"},
            json.dumps(manifest, ensure_ascii=False).encode("utf-8"),
        )
    ]
    parts += [
        (
            {
                "Content-Disposition": 'form-data; name="media"',
                "Content-Type": "application/octet-stream",
                "Content-ID": f"<{item['part']}>",
            },
            item,
        )
        for item in media
    ]
    boundary = f"amplify-{secrets.token_hex(16)}"
    pieces = []
    for headers, data in parts:
        lines = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        pieces += [f"--{boundary}\r\n{lines}\r\n".encode("ascii"), data, b"\r\n"]
    pieces.append(f"--{boundary}--\r\n".encode("ascii"))
    return Stream(pieces), f"multipart/form-data; boundary={boundary}"


def shown_details(item):
    details = item.get("details", {})
    reason = details.get("reason")
    if isinstance(reason, str) and reason.startswith("gateway_"):
        return {"reason": UPLOAD_REASONS.get(reason, transport.UNAVAILABLE)}
    return details


def coded(items, files):
    found = []
    for item in items:
        entry = {"code": item.get("code")}
        subject = item.get("subject") or {}
        if subject.get("kind") == "media":
            entry["file"] = files.get(subject.get("id"))
        entry["details"] = shown_details(item)
        found.append(entry)
    return found


def summarise(command, result, media):
    files = {item["id"]: item["path"] for item in media}
    destinations = []
    for outcome in result.get("outcomes", []):
        entry = {"platform": outcome.get("strategy"), "state": outcome.get("state")}
        changes = outcome.get("changes", [])
        kept = [change for change in changes if change.get("class") not in UNREPORTED_CHANGES]
        media_changes = [change for change in kept if change.get("subject", {}).get("kind") == "media"]
        other_changes = [change for change in kept if change.get("subject", {}).get("kind") != "media"]

        problems = [
            *outcome.get("errors", []),
            *(change for change in changes if change.get("class") == "blocked"),
        ]
        errors = [
            {**entry, "retry": problem.get("retry")}
            for problem, entry in zip(problems, coded(problems, files))
        ]
        if errors:
            entry["errors"] = errors

        if command == "preview":


            projection = outcome.get("projection", {})
            if outcome.get("measurements") is not None:
                entry["measurements"] = outcome["measurements"]
            if projection.get("parts"):
                entry["parts"] = [
                    {
                        "projection": part.get("body"),
                        "files": [files.get(media_id) for media_id in part.get("media", [])],
                    }
                    for part in projection["parts"]
                ]
            elif "body" in projection:
                entry["projection"] = projection["body"]
            if outcome.get("pendingChecks"):
                entry["pending_checks"] = coded(outcome["pendingChecks"], files)
        else:
            if "url" in outcome:
                entry["url"] = outcome["url"]
            if outcome.get("parts"):
                entry["parts"] = [
                    {"index": part.get("index"), "state": part.get("state"), "url": part.get("url")}
                    for part in outcome["parts"]
                ]

        if other_changes:
            entry["changes"] = [
                {
                    "subject": {key: value for key, value in (change.get("subject") or {}).items() if key != "range"},
                    "class": change.get("class"),
                    "details": shown_details(change),
                }
                for change in other_changes
            ]
        if media_changes:
            entry["media"] = [
                {
                    "file": files.get(change["subject"].get("id")),
                    "class": change.get("class"),
                    "details": shown_details(change),
                }
                for change in media_changes
            ]
        if outcome.get("warnings"):
            entry["warnings"] = coded(outcome["warnings"], files)
        destinations.append(entry)
    return destinations


def outcome_ok(command, destinations, missing):
    target = TARGET_STATES[command]
    return (
        bool(destinations)
        and not missing
        and all(entry["state"] == target for entry in destinations)
    )


def text_was_cut(entry):
    return any(change["details"].get("reason") == "text_truncated" for change in entry.get("changes", []))


def run_status(answer, path):
    try:
        return answer["run"]["status"]
    except (KeyError, TypeError):
        raise transport.unexpected_shape(path)


def passing(fault):
    return (
        "trouble" in fault.details
        or fault.code in (transport.UNAVAILABLE, "response_invalid")
        or fault.details.get("problem", {}).get("code") in NOT_READY
    )


def next_check(answer):
    try:
        checks = [
            datetime.fromisoformat(outcome["progress"]["nextCheckAt"].replace("Z", "+00:00")).timestamp()
            for outcome in answer["result"]["outcomes"]
            if outcome["state"] == "pending"
        ]
        return min(checks) - time.time()
    except (AttributeError, KeyError, TypeError, ValueError):
        return 0


def follow(send, key, body, answer, deadline):
    path = transport.RUNS_PATH + key
    failures = 0
    while True:
        refusal = None
        try:
            latest = send("GET", path)
            status, answer = run_status(latest, path), latest
            if status == "active":
                wait = max(0, min(PUBLISH_WAIT_SECONDS, int(deadline - time.monotonic())))
                latest = send(
                    "POST", f"{path}/resume", transport.json_payload(body), {"Prefer": f"wait={wait}"}
                )
                status, answer = run_status(latest, path), latest
            failures = 0
        except Fault as fault:
            refusal, status = fault, None
            failures += 1
        if status == "closed" or failures == POLL_FAILURES or (refusal and not passing(refusal)):
            return answer, refusal
        pause = max(POLL_SECONDS, next_check(answer))
        if time.monotonic() + pause > deadline:
            return answer, refusal
        time.sleep(pause)


def publish(send, body, payload, key):
    deadline = time.monotonic() + PUBLISH_SECONDS
    answer, unknown = None, None
    if key is None:
        key = secrets.token_hex(16)
        headers = {"Idempotency-Key": key, "Prefer": f"wait={PUBLISH_WAIT_SECONDS}"}
        try:
            latest = send("POST", transport.PUBLISH_PATH, payload, headers)
            if run_status(latest, transport.PUBLISH_PATH) == "closed":
                return latest, key, {}
            answer = latest
        except OutcomeUnknown as fault:
            unknown = fault
    answer, refusal = follow(send, key, body, answer, deadline)
    if answer is None or answer.get("result") is None:
        fault = unknown or refusal or Fault(
            "result_missing", "the result is not known" + transport.PUBLISH_ADVICE
        )
        fault.details["run"] = key
        raise fault
    if answer["run"]["status"] == "closed":
        return answer, key, {}
    stopped = {"error": refusal.as_object()} if refusal and not passing(refusal) else {}
    return answer, key, {"run": key, **stopped}


def run(
    command, folder, targets, media_paths, environ, cwd, placement="post", telegram_format="regular",
    thread=False, run_key=None,
):
    targets = list(dict.fromkeys(targets))
    markdown = read_post(folder)
    media = read_media(media_paths)
    path, _, lookup, cafile = settings.load(environ, cwd)
    if path is None and lookup(URL_VARIABLE) is None:
        raise Fault(
            "setup_required",
            f"no {CONFIG_PATH.as_posix()} at or above {cwd} and no {URL_VARIABLE} set: publishing"
            " is not set up for this project; the amplify:setup skill sets it up, nothing was sent",
        )
    connection = transport.opener(cafile)
    url, token = transport.service(lookup, APP_TOKEN_VARIABLE)

    strategies = transport.capabilities(url, token, connection)
    unknown = [strategy for strategy in targets if strategy not in strategies]
    if unknown:
        raise Fault(
            "platform_unknown",
            f"not a platform the service offers: {', '.join(unknown)}; use one of"
            " error.available, nothing was sent",
            available=sorted(strategies),
        )
    channels = {strategy: lookup(channel_variable(strategy)) for strategy in targets}
    missing = {
        strategy: [channel_variable(strategy)] for strategy, channel in channels.items() if not channel
    }
    if command == "publish" and missing:
        raise Fault(
            "channel_missing",
            "a platform has no channel on the service, nothing was sent; the amplify:setup skill"
            " connects the platforms in error.missing",
            missing=missing,
        )

    if media:
        answer = transport.call(
            url, token, "GET", "/v1/token", opener=connection, timeout=transport.CHECK_TIMEOUT_SECONDS,
        )
        try:
            policy = answer["token"]["policy"]
        except (KeyError, TypeError):
            raise transport.unexpected_shape("/v1/token")
        check_media_limits(media, policy)

    operation = OPERATIONS[command]
    path = f"/v1/{operation}"
    threadable = {s for s in targets if placement == "post" and takes_threads(strategies[s])}
    threaded = {
        s for s in threadable if thread and not (s == "telegram" and telegram_format != "regular")
    }
    body = build_body(operation, markdown, targets, channels, media, placement, telegram_format, threaded)
    gateway = media_gateway(lookup) if media else None
    payload = encode(body, media, gateway)

    def send(method, path, payload=None, headers=None):
        timeout = transport.CHECK_TIMEOUT_SECONDS if method == "GET" else transport.TIMEOUT_SECONDS
        return transport.call(
            url, token, method, path, payload, opener=connection, timeout=timeout, headers=headers,
        )

    unfinished = {}
    if command == "publish":
        answer, run_key, unfinished = publish(send, body, payload, run_key)
    else:
        answer = send("POST", path, payload)
    try:
        destinations = summarise(command, answer.get("result", {}), media)
        for entry in destinations:
            if entry["platform"] in missing:
                entry["missing"] = missing[entry["platform"]]
            if command == "preview" and entry["platform"] in threadable - threaded and text_was_cut(entry):
                entry["thread_available"] = True
        ok = outcome_ok(command, destinations, missing)
    except (AttributeError, KeyError, TypeError):
        fault = transport.unexpected_shape(path)
        if run_key:
            fault.details["run"] = run_key
        raise fault
    return {"ok": ok and not unfinished, "destinations": destinations, **unfinished}
