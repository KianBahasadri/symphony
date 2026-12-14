"""Idle Backlog nudge timer + Gmail App Password (SMTP/IMAP) bridge for the coordinator."""

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as EMAIL_POLICY
from email.utils import parseaddr
import html
import imaplib
import json
import re
import smtplib
from stat import S_ISREG
import sys
import time
import traceback
from uuid import uuid4

from .execution import redact, register_secrets, write_private_text
from .runner import open_blockers
from .services import CLOSED_STATES, ISSUE_ID, has_label


GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_SMTP_PORT = 465
GMAIL_IMAP_HOST = "imap.gmail.com"
GMAIL_IMAP_PORT = 993
GMAIL_NET_TIMEOUT = 15
GMAIL_CONFIG_NAME = "symphony-gmail.json"
SYMPHONY_ORIGIN_HEADER = "X-Symphony-Gardener"
SYMPHONY_ORIGIN_VALUE = "outbound"
REPLY_IMAGE_COUNT = 4
REPLY_IMAGE_BYTES = 5 * 1024 * 1024
REPLY_IMAGES_BYTES = 10 * 1024 * 1024

GARDENER_QUOTA_RESERVE = 30
GARDENER_MAX_AUTOFIX_ESTIMATE = 3
AWAITING_REPLY_LABEL = "Awaiting Reply"
AWAITING_REPLY_COLOR = "#F2994A"
AWAITING_REPLY_DESCRIPTION = "Symphony emailed a question or plan and is waiting for your reply."

GARDENER_ENABLED_KEY = "gardener_enabled"
GARDENER_AUTOFIX_KEY = "gardener_auto_fix_bugs"
GARDENER_STALE_DAYS_KEY = "gardener_stale_days"
GARDENER_IDLE_MINUTES_KEY = "gardener_idle_minutes"
GARDENER_EMAIL_LIMIT_KEY = "gardener_daily_email_limit"
GARDENER_POLL_MINUTES_KEY = "gardener_poll_minutes"
GARDENER_MAX_PARALLEL_KEY = "gardener_max_parallel"
GARDENER_MAX_OPEN_THREADS_KEY = "gardener_max_open_threads"

DEFAULT_STALE_DAYS = 3
DEFAULT_IDLE_MINUTES = 20
DEFAULT_DAILY_EMAIL_LIMIT = 3
DEFAULT_POLL_MINUTES = 2
DEFAULT_MAX_PARALLEL = 1
DEFAULT_MAX_OPEN_THREADS = 1

SENSITIVE_RE = re.compile(
    r"\b(billing|payment|invoice|credit\s*card|stripe|oauth\s*secret|api\s*key|credential|"
    r"rbac|clusterrole|pod\s*security|firewall|drop\s+table|delete\s+database|production\s+secret)\b",
    re.I,
)
EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
TAG_RE = re.compile(r"<[^>]+>")
QUOTED_SPLIT_RE = re.compile(r"^\s*On .+wrote:\s*$", re.I)
IMAP_LIST_RE = re.compile(r'^\(([^)]*)\)\s+"[^"]*"\s+(.+)$')
MSG_ID_TOKEN_RE = re.compile(r"[^A-Za-z0-9.@_+-]")


def _parse_iso_timestamp(raw):
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _bounded_int(raw, default, minimum, maximum):
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _is_bug_issue(issue):
    labels = issue.get("labels") or []
    if isinstance(labels, dict):
        labels = labels.get("nodes") or []
    return any(
        isinstance(item, dict) and str(item.get("name") or "").strip().lower() == "bug"
        for item in labels
    )


def _is_sensitive_issue(issue):
    blob = f"{issue.get('title') or ''}\n{issue.get('description') or ''}"
    return bool(SENSITIVE_RE.search(blob))


def _can_autofix_issue(issue, *, allow_autofix):
    est = issue.get("estimate")
    return (
        allow_autofix
        and _is_bug_issue(issue)
        and (est is None or est <= GARDENER_MAX_AUTOFIX_ESTIMATE)
        and not _is_sensitive_issue(issue)
    )


def _candidate_rank(issue, *, allow_autofix):
    est = issue.get("estimate")
    size = est if isinstance(est, (int, float)) and not isinstance(est, bool) and est > 0 else 999
    priority = issue.get("priority") or 0
    return (
        0 if _can_autofix_issue(issue, allow_autofix=allow_autofix) else 1,
        size,
        priority if priority > 0 else 99,
        str(issue.get("identifier") or ""),
    )


def _is_paused_project(project):
    if not isinstance(project, dict):
        return False
    status = project.get("status")
    if not isinstance(status, dict):
        return False
    name = str(status.get("name") or "").strip().lower()
    kind = str(status.get("type") or "").strip().lower()
    return name == "paused" or kind == "paused"


def strip_quoted_reply(body):
    lines = []
    for raw_line in str(body or "").replace("\r\n", "\n").splitlines():
        if QUOTED_SPLIT_RE.match(raw_line) or raw_line.strip() == "--":
            break
        if raw_line.lstrip().startswith(">"):
            continue
        lines.append(raw_line)
    return "\n".join(lines).strip()


def _extract_email_body(msg):
    html_fallback = ""
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except (KeyError, LookupError, ValueError):
            payload = part.get_payload(decode=True)
            content = payload.decode("utf-8", errors="replace") if isinstance(payload, (bytes, bytearray)) else ""
        if not isinstance(content, str) or not content.strip():
            continue
        if ctype == "text/plain":
            return content
        if ctype == "text/html" and not html_fallback:
            html_fallback = html.unescape(TAG_RE.sub(" ", content)).strip()
    return html_fallback


def _sniff_image_type(raw):
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def _extract_email_images(msg):
    images = []
    total = 0
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if len(images) >= REPLY_IMAGE_COUNT:
            break
        if part.is_multipart():
            continue
        ctype = (part.get_content_type() or "").lower()
        disposition = (part.get_content_disposition() or "").lower()
        if not (ctype.startswith("image/") or disposition in {"attachment", "inline"}):
            continue
        raw = part.get_payload(decode=True)
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            continue
        raw = bytes(raw)
        detected = _sniff_image_type(raw)
        if not detected:
            continue
        if len(raw) > REPLY_IMAGE_BYTES or total + len(raw) > REPLY_IMAGES_BYTES:
            continue
        mime, ext = detected
        images.append((mime, ext, raw))
        total += len(raw)
    return images


def _sent_mailbox(imap):
    with suppress(OSError, imaplib.IMAP4.error):
        typ, lines = imap.list()
        if typ == "OK" and lines:
            for raw in lines:
                line = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
                match = IMAP_LIST_RE.match(line.strip())
                if match and r"\Sent" in match.group(1).split():
                    name = match.group(2).strip()
                    return name if name.startswith('"') else f'"{name}"'
    return '"[Gmail]/Sent Mail"'


def _imap_uid_search(imap, header_name, needle):
    token = MSG_ID_TOKEN_RE.sub("", str(needle or "").strip("<>"))
    if not token:
        return []
    typ, data = imap.uid("SEARCH", None, "HEADER", header_name, token)
    if typ != "OK" or not data or not data[0]:
        return []
    raw = data[0].decode("ascii", errors="ignore") if isinstance(data[0], (bytes, bytearray)) else str(data[0])
    return [int(item) for item in raw.split() if item.isdigit()]


class GmailClient:
    """Minimal stdlib Gmail SMTP/IMAP client authenticated with a Google App Password."""

    def __init__(self, config_path):
        self.config_path = config_path
        self._register_saved_secrets()

    def _read_raw(self):
        path = self.config_path
        if path.is_symlink():
            return None, True
        if not path.exists():
            return None, False
        try:
            if not S_ISREG(path.stat().st_mode):
                return None, True
            raw = path.read_bytes()[:65537]
            if len(raw) > 65536:
                return None, True
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None, True
        if not isinstance(data, dict):
            return None, True
        return data, False

    def _register_saved_secrets(self):
        data, malformed = self._read_raw()
        if malformed or not data:
            return
        register_secrets([data.get("app_password")])

    def status(self):
        data, malformed = self._read_raw()
        if malformed:
            return {"configured": False, "malformed": True, "email": ""}
        email = str((data or {}).get("email") or "").strip()
        pw = str((data or {}).get("app_password") or "").strip()
        return {
            "configured": bool(email and pw),
            "malformed": False,
            "email": email,
        }

    def configured(self):
        return self.status()["configured"]

    def _credentials(self):
        data, malformed = self._read_raw()
        if malformed or not data:
            raise RuntimeError("Gmail is not configured in Config.")
        email = str(data.get("email") or "").strip()
        pw = str(data.get("app_password") or "").strip()
        if not (email and pw):
            raise RuntimeError("Gmail is not configured in Config.")
        return {"email": email, "app_password": pw}

    def _verify_sync(self, email, app_password):
        try:
            with smtplib.SMTP_SSL(GMAIL_SMTP_HOST, GMAIL_SMTP_PORT, timeout=GMAIL_NET_TIMEOUT) as smtp:
                smtp.login(email, app_password)
        except (smtplib.SMTPException, OSError, TimeoutError) as error:
            raise RuntimeError(f"Gmail SMTP login failed: {redact(str(error))[:200]}") from None
        imap = None
        try:
            imap = imaplib.IMAP4_SSL(GMAIL_IMAP_HOST, GMAIL_IMAP_PORT, timeout=GMAIL_NET_TIMEOUT)
            imap.login(email, app_password)
            typ, _ = imap.select(_sent_mailbox(imap), readonly=True)
            if typ != "OK":
                raise RuntimeError("Could not open Gmail Sent Mail over IMAP.")
        except (imaplib.IMAP4.error, OSError, TimeoutError) as error:
            raise RuntimeError(f"Gmail IMAP login failed: {redact(str(error))[:200]}") from None
        finally:
            if imap is not None:
                with suppress(OSError, imaplib.IMAP4.error):
                    imap.logout()

    async def save_credentials(self, email, app_password):
        clean_email = str(email or "").strip()
        raw_pw = str(app_password or "")
        clean_pw = re.sub(r"\s+", "", raw_pw)
        if not EMAIL_RE.fullmatch(clean_email):
            raise ValueError("Enter a valid Gmail address.")
        if len(clean_pw) < 8:
            raise ValueError("Enter your 16-character Google App Password.")
        register_secrets([raw_pw.strip(), clean_pw])
        await asyncio.to_thread(self._verify_sync, clean_email, clean_pw)
        payload = {"email": clean_email, "app_password": clean_pw}
        write_private_text(self.config_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
        return self.status()

    def clear_credentials(self):
        if self.config_path.exists() or self.config_path.is_symlink():
            self.config_path.unlink()
        return self.status()

    def _send_sync(self, subject, body_text, *, thread_id="", in_reply_to="", references=""):
        creds = self._credentials()
        rfc_id = f"<symphony-{uuid4().hex}@symphony.local>"
        msg = EmailMessage()
        msg["From"] = creds["email"]
        msg["To"] = creds["email"]
        msg["Subject"] = subject
        msg["Message-ID"] = rfc_id
        msg[SYMPHONY_ORIGIN_HEADER] = SYMPHONY_ORIGIN_VALUE
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            ref_parts = [p for p in (thread_id, references, in_reply_to) if p]
            dedup_refs = list(dict.fromkeys(" ".join(ref_parts).split()))
            msg["References"] = " ".join(dedup_refs)
        msg.set_content(body_text)
        try:
            with smtplib.SMTP_SSL(GMAIL_SMTP_HOST, GMAIL_SMTP_PORT, timeout=GMAIL_NET_TIMEOUT) as smtp:
                smtp.login(creds["email"], creds["app_password"])
                smtp.send_message(msg)
        except (smtplib.SMTPException, OSError, TimeoutError) as error:
            raise RuntimeError(f"Gmail send failed: {redact(str(error))[:200]}") from None
        return {
            "id": rfc_id,
            "threadId": thread_id or rfc_id,
            "rfcMessageId": rfc_id,
            "to": creds["email"],
        }

    async def send(self, subject, body_text, *, thread_id="", in_reply_to="", references=""):
        return await asyncio.to_thread(
            self._send_sync, subject, body_text,
            thread_id=thread_id, in_reply_to=in_reply_to, references=references,
        )

    def _find_reply_sync(self, thread_id, *, after_message_id=""):
        creds = self._credentials()
        imap = None
        try:
            imap = imaplib.IMAP4_SSL(GMAIL_IMAP_HOST, GMAIL_IMAP_PORT, timeout=GMAIL_NET_TIMEOUT)
            imap.login(creds["email"], creds["app_password"])
            typ, _ = imap.select(_sent_mailbox(imap), readonly=True)
            if typ != "OK":
                raise RuntimeError("Could not open Gmail Sent Mail over IMAP.")
            uids = set()
            for header_name in ("Message-ID", "In-Reply-To", "References"):
                uids.update(_imap_uid_search(imap, header_name, thread_id))
            if after_message_id and after_message_id != thread_id:
                for header_name in ("Message-ID", "In-Reply-To", "References"):
                    uids.update(_imap_uid_search(imap, header_name, after_message_id))
            if not uids:
                return None

            parsed = []
            for uid in sorted(uids):
                ftyp, fdata = imap.uid("FETCH", str(uid), "(RFC822)")
                if ftyp != "OK" or not fdata:
                    continue
                raw_bytes = next(
                    (item[1] for item in fdata if isinstance(item, tuple) and isinstance(item[1], (bytes, bytearray))),
                    None,
                )
                if not raw_bytes:
                    continue
                msg = message_from_bytes(raw_bytes, policy=EMAIL_POLICY)
                msg_id = str(msg.get("Message-ID") or "").strip() or f"uid-{uid}"
                parsed.append((uid, msg_id, msg))
        except (imaplib.IMAP4.error, OSError, TimeoutError) as error:
            raise RuntimeError(f"Gmail reply check failed: {redact(str(error))[:200]}") from None
        finally:
            if imap is not None:
                with suppress(OSError, imaplib.IMAP4.error):
                    imap.logout()

        anchor_indices = [idx for idx, (_, mid, _) in enumerate(parsed) if after_message_id and mid == after_message_id]
        candidates = parsed[anchor_indices[-1] + 1:] if anchor_indices else parsed
        anchor_token = after_message_id.strip("<>") if after_message_id else ""

        for _uid, msg_id, msg in candidates:
            if str(msg.get(SYMPHONY_ORIGIN_HEADER) or "").strip() == SYMPHONY_ORIGIN_VALUE:
                continue
            if after_message_id and msg_id == after_message_id:
                continue
            if not anchor_indices and anchor_token:
                refs_blob = f"{msg.get('In-Reply-To') or ''} {msg.get('References') or ''}"
                if anchor_token not in refs_blob:
                    continue
            body = strip_quoted_reply(_extract_email_body(msg))
            images = _extract_email_images(msg)
            if not body and not images:
                continue
            return {
                "messageId": msg_id,
                "rfcMessageId": msg_id,
                "subject": str(msg.get("Subject") or ""),
                "from": parseaddr(str(msg.get("From") or ""))[1].strip().lower(),
                "body": body[:8000],
                "images": images,
            }
        return None

    async def find_reply(self, thread_id, *, after_message_id=""):
        return await asyncio.to_thread(self._find_reply_sync, thread_id, after_message_id=after_message_id)


def build_idle_nudge_prompt(issue, repo, *, age_days, stale_days, allow_autofix, gmail_ready):
    labels = [
        str(item.get("name") or "")
        for item in ((issue.get("labels") or {}).get("nodes") if isinstance(issue.get("labels"), dict)
                     else (issue.get("labels") or []))
        if isinstance(item, dict) and item.get("name")
    ]
    est = issue.get("estimate")
    can_autofix = _can_autofix_issue(issue, allow_autofix=allow_autofix)
    can_plan_email = gmail_ready and age_days >= stale_days
    project_name = str((issue.get("project") or {}).get("name") or "").strip() or repo.split("/")[-1]
    return f"""[Idle Backlog Check] Repository `{repo}` (Project: {project_name}) is idle. Inspect the relevant codebase files (read-only—do NOT edit files directly) and handle Backlog issue `{issue.get('identifier')}` using your normal Symphony tools:

- Project: {project_name} ({repo})
- Identifier: {issue.get('identifier')}
- Title: {redact(issue.get('title') or '')}
- Priority: {issue.get('priorityLabel') or issue.get('priority')}
- Estimate: {est if est is not None else 'unset'}
- Labels: {', '.join(labels) or 'none'}
- Age in Backlog: {age_days:.1f} days (stale threshold for drafting a plan on vague issues: {stale_days} days)
- URL: {issue.get('url') or ''}
- Description:
{redact((issue.get('description') or '').strip() or '(empty)')}

How to handle it:
1. Obvious, well-scoped bug ({'eligible for auto-dispatch' if can_autofix else 'NOT eligible for auto-dispatch on this issue'}): save a crisp `## Proposed Plan` with `symphony.set_plan` and move it to `Todo` with `symphony.set_issue_state` so Tier 1 fixes it. Never auto-dispatch billing, credentials, security, or ambiguous work.
2. Well-declared except for ONE single question ({'Gmail ready' if gmail_ready else 'Gmail not configured'}): call `symphony.send_email` with `repo="{repo}"`, `issue_id="{issue.get('identifier')}"`, subject starting with `[{project_name} · {issue.get('identifier')}]`. Write in plain everyday English (assume Kian does NOT know the code—no file paths, env vars, CLI flags, model IDs, or backticks). Format:
   - Top section: keep it short and scannable—what matters, one simple question with numbered options, a brief recommendation, and how to reply.
   - Below a `---` divider, a `Context` section with: Project ({project_name}), Issue ({issue.get('identifier')} — title), Link ({issue.get('url') or ''}), and a brief plain-English explanation of what the app/issue is trying to do and the background Kian needs to answer.
3. Underspecified / vague ({'eligible to email a plan' if can_plan_email else f'too young ({age_days:.1f}d < {stale_days}d) or Gmail not configured'}): inspect the repo, decide the right approach, and call `symphony.send_email` with `repo="{repo}"`, `issue_id="{issue.get('identifier')}"`, subject starting with `[{project_name} · {issue.get('identifier')}]`. Write in plain everyday English (no file paths or code jargon). Format:
   - Top section: keep it short and scannable—a few plain-English bullets describing what will change for Kian, ending with "Reply 'go' to start, or let me know what to change."
   - Below a `---` divider, a `Context` section with: Project ({project_name}), Issue ({issue.get('identifier')} — title), Link ({issue.get('url') or ''}), and a brief plain-English explanation of what the app/issue is about and why this plan makes sense.
4. Otherwise (blocked on humans/hardware/secrets, or vague and younger than {stale_days} days): leave it in Backlog and briefly note why in chat."""


class BacklogGardener:
    """Thin idle-Backlog nudge timer + Gmail send_email/reply bridge into each repo's coordinator chat."""

    def __init__(self, app):
        self.app = app
        self.runner = app.runner
        self.coordinator = app.coordinator
        self.linear = app.linear
        gmail_path = self.coordinator.home_dir / ".gemini" / "antigravity-cli" / GMAIL_CONFIG_NAME
        self.gmail = GmailClient(gmail_path)
        self.active = False
        self.active_issue = ""
        self._active_issues = set()
        self.last_run = 0.0
        self.last_error = ""
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()

    def _set_active_issue(self, issue_id, active):
        if active:
            self._active_issues.add(issue_id)
        else:
            self._active_issues.discard(issue_id)
        self.active = bool(self._active_issues)
        self.active_issue = ", ".join(sorted(self._active_issues))

    def settings(self):
        return {
            "enabled": self.runner.setting(GARDENER_ENABLED_KEY) == "1",
            "autoFixBugs": self.runner.setting(GARDENER_AUTOFIX_KEY, "1") != "0",
            "staleDays": _bounded_int(self.runner.setting(GARDENER_STALE_DAYS_KEY), DEFAULT_STALE_DAYS, 1, 30),
            "idleMinutes": _bounded_int(self.runner.setting(GARDENER_IDLE_MINUTES_KEY), DEFAULT_IDLE_MINUTES, 5, 240),
            "dailyEmailLimit": _bounded_int(
                self.runner.setting(GARDENER_EMAIL_LIMIT_KEY), DEFAULT_DAILY_EMAIL_LIMIT, 1, 50,
            ),
            "pollMinutes": _bounded_int(
                self.runner.setting(GARDENER_POLL_MINUTES_KEY), DEFAULT_POLL_MINUTES, 1, 60,
            ),
            "maxParallel": _bounded_int(
                self.runner.setting(GARDENER_MAX_PARALLEL_KEY), DEFAULT_MAX_PARALLEL, 1, 10,
            ),
            "maxOpenThreadsPerRepo": _bounded_int(
                self.runner.setting(GARDENER_MAX_OPEN_THREADS_KEY), DEFAULT_MAX_OPEN_THREADS, 1, 10,
            ),
        }

    def save_settings(self, body):
        updates = {}
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                raise ValueError("enabled must be a boolean.")
            updates[GARDENER_ENABLED_KEY] = "1" if body["enabled"] else "0"
        if "autoFixBugs" in body:
            if not isinstance(body["autoFixBugs"], bool):
                raise ValueError("autoFixBugs must be a boolean.")
            updates[GARDENER_AUTOFIX_KEY] = "1" if body["autoFixBugs"] else "0"
        for field, key, minimum, maximum in (
            ("staleDays", GARDENER_STALE_DAYS_KEY, 1, 30),
            ("idleMinutes", GARDENER_IDLE_MINUTES_KEY, 5, 240),
            ("dailyEmailLimit", GARDENER_EMAIL_LIMIT_KEY, 1, 50),
            ("pollMinutes", GARDENER_POLL_MINUTES_KEY, 1, 60),
            ("maxParallel", GARDENER_MAX_PARALLEL_KEY, 1, 10),
            ("maxOpenThreadsPerRepo", GARDENER_MAX_OPEN_THREADS_KEY, 1, 10),
        ):
            if field in body:
                val = body[field]
                if isinstance(val, bool) or not isinstance(val, int) or val < minimum or val > maximum:
                    raise ValueError(f"{field} must be an integer between {minimum} and {maximum}.")
                updates[key] = str(val)
        if not updates:
            raise ValueError("Provide at least one setting to update.")
        self.runner.save_settings(updates)
        self._wake.set()
        return self.state()

    def _holding_for_update(self):
        return bool(self.app.updates.pending and self.app.update_allowed())

    def state(self):
        cfg = self.settings()
        threads = self.runner.rows(
            "SELECT thread_id, repo, issue, subject, active, updated FROM email_threads ORDER BY updated DESC LIMIT 10"
        )
        nudges = self.runner.rows(
            "SELECT issue, repo, nudged_at FROM triage_nudges ORDER BY nudged_at DESC LIMIT 10"
        )
        awaiting = sum(1 for row in threads if row["active"])
        return {
            **cfg,
            "active": self.active,
            "activeIssue": self.active_issue,
            "holdingForUpdate": self._holding_for_update(),
            "lastRun": int(self.last_run) if self.last_run else None,
            "lastError": self.last_error,
            "awaitingReplyCount": awaiting,
            "recent": [
                {"issue": row["issue"], "repo": row["repo"], "updated": row["nudged_at"]}
                for row in nudges
            ],
        }

    def _emails_sent_today(self):
        since = time.time() - 86400
        return int(self.runner.rows(
            "SELECT COUNT(*) AS n FROM email_threads WHERE sent_at >= ?", (since,),
        )[0]["n"])

    def _repo_last_activity(self, repo):
        task_ts = self.runner.rows("SELECT MAX(updated) AS ts FROM tasks WHERE repo=?", (repo,))[0]["ts"] or 0.0
        turn_ts = self.runner.rows("SELECT MAX(ended) AS ts FROM coordinator_turns WHERE repo=?", (repo,))[0]["ts"] or 0.0
        return max(float(task_ts), float(turn_ts))

    def _repo_is_idle(self, repo, *, idle_seconds, max_open_threads=1, ignore_idle_window=False):
        if self.runner._repo_busy(repo):
            return False
        if self.runner.rows(
            "SELECT 1 FROM tasks WHERE repo=? AND phase IN ('queued', 'preview_queued') LIMIT 1", (repo,),
        ):
            return False
        if repo in self.app.busy_repos or self.app.repo_queues.get(repo):
            return False
        open_threads = int(self.runner.rows(
            "SELECT COUNT(*) AS n FROM email_threads WHERE repo=? AND active=1", (repo,),
        )[0]["n"])
        if open_threads >= max_open_threads:
            return False
        if not ignore_idle_window and idle_seconds > 0:
            last_activity = self._repo_last_activity(repo)
            if last_activity and (time.time() - last_activity) < idle_seconds:
                return False
        return True

    def _record_nudge(self, issue_id, repo, issue_updated, *, eligible_after=0.0):
        now = time.time()
        with self.runner.db:
            self.runner.db.execute(
                """INSERT INTO triage_nudges (issue, repo, issue_updated, eligible_after, nudged_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(issue) DO UPDATE SET
                       repo=excluded.repo, issue_updated=excluded.issue_updated,
                       eligible_after=excluded.eligible_after, nudged_at=excluded.nudged_at""",
                (issue_id, repo, str(issue_updated or ""), float(eligible_after), now),
            )

    def _repo_is_paused(self, repo):
        projects = [
            project for project in (self.app.issue_snapshot or [])
            if isinstance(project, dict) and str(project.get("repo") or "").strip() == repo
        ]
        return bool(projects) and all(_is_paused_project(project) for project in projects)

    def _find_candidates(self, *, limit=1, ignore_idle_window=False):
        cfg = self.settings()
        snapshot = self.app.issue_snapshot or []
        now = time.time()
        idle_seconds = cfg["idleMinutes"] * 60
        max_open_threads = cfg["maxOpenThreadsPerRepo"]
        allow_autofix = cfg["autoFixBugs"]
        gmail_budget = self.gmail.configured() and self._emails_sent_today() < cfg["dailyEmailLimit"]
        idle_by_repo = {}
        best_by_repo = {}
        active_thread_issues = {
            row["issue"]
            for row in self.runner.rows("SELECT DISTINCT issue FROM email_threads WHERE active=1 AND issue != ''")
        }
        for project in snapshot:
            if not isinstance(project, dict) or _is_paused_project(project):
                continue
            repo = str(project.get("repo") or "").strip()
            if not repo:
                continue
            is_idle = idle_by_repo.get(repo)
            if is_idle is None:
                is_idle = self._repo_is_idle(
                    repo, idle_seconds=idle_seconds, max_open_threads=max_open_threads,
                    ignore_idle_window=ignore_idle_window,
                )
                idle_by_repo[repo] = is_idle
            if not is_idle:
                continue
            for issue in project.get("issues") or []:
                state = issue.get("state") or {}
                if state.get("name") != "Backlog" or state.get("type") != "backlog":
                    continue
                if issue.get("blockedBy") or open_blockers(issue):
                    continue
                identifier = str(issue.get("identifier") or "").strip()
                if not identifier or identifier in active_thread_issues or has_label(issue, AWAITING_REPLY_LABEL):
                    continue
                if not gmail_budget and not _can_autofix_issue(issue, allow_autofix=allow_autofix):
                    continue
                prior_rows = self.runner.rows("SELECT * FROM triage_nudges WHERE issue=?", (identifier,))
                if prior_rows:
                    prior = prior_rows[0]
                    same_version = prior["issue_updated"] == str(issue.get("updatedAt") or "")
                    if same_version and (not prior["eligible_after"] or now < prior["eligible_after"]):
                        continue
                rank = _candidate_rank(issue, allow_autofix=allow_autofix)
                current = best_by_repo.get(repo)
                if current is None or rank < current[0]:
                    best_by_repo[repo] = (rank, repo, issue)
        ranked = sorted(best_by_repo.values(), key=lambda item: item[0])
        return [(repo, issue) for _rank, repo, issue in ranked[:limit]]

    async def _sync_awaiting_label(self, issue_id, present, *, live=None):
        if not issue_id:
            return False
        if not present and self.runner.rows(
            "SELECT 1 FROM email_threads WHERE issue=? AND active=1 LIMIT 1", (issue_id,),
        ):
            return False
        try:
            updated = await self.linear.set_label(
                issue_id,
                AWAITING_REPLY_LABEL,
                present,
                color=AWAITING_REPLY_COLOR,
                description=AWAITING_REPLY_DESCRIPTION,
                issue=live,
            )
            if isinstance(updated, dict) and updated.get("updatedAt"):
                with self.runner.db:
                    self.runner.db.execute(
                        "UPDATE triage_nudges SET issue_updated=? WHERE issue=?",
                        (str(updated["updatedAt"]), issue_id),
                    )
            return True
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            self.last_error = redact(str(error))[:400]
            return False

    async def send_email_tool(self, args):
        """Generic coordinator MCP tool: send or reply to a Gmail thread and track replies for this repo."""
        if not isinstance(args, dict):
            raise ValueError("Expected an object of send_email arguments.")
        repo = str(args.get("repo") or "").strip().lower()
        subject = str(args.get("subject") or "").strip()
        body = str(args.get("body") or "").strip()
        issue_id = str(args.get("issue_id") or "").strip().upper()
        thread_id = str(args.get("thread_id") or "").strip()
        expect_reply = bool(args.get("expect_reply", True))
        if not subject or not body:
            raise ValueError("send_email requires non-empty subject and body.")
        if issue_id and not ISSUE_ID.fullmatch(issue_id):
            raise ValueError("Use an uppercase Linear issue identifier for issue_id.")
        if not self.gmail.configured():
            raise ValueError("Gmail is not configured in Config → Gmail.")

        in_reply_to = ""
        existing = None
        if thread_id:
            rows = self.runner.rows("SELECT * FROM email_threads WHERE thread_id=?", (thread_id,))
            if rows:
                existing = rows[0]
                repo = repo or existing["repo"]
                issue_id = issue_id or existing["issue"]
                in_reply_to = existing["rfc_message_id"]
                if not subject.lower().startswith("re:"):
                    subject = f"Re: {subject}"

        # Enforce daily email limit on new threads (replies to an open conversation are always allowed).
        if not thread_id:
            limit = self.settings()["dailyEmailLimit"]
            if self._emails_sent_today() >= limit:
                raise ValueError(f"Daily email limit ({limit}) reached; try again later.")

        sent = await self.gmail.send(subject, body, thread_id=thread_id, in_reply_to=in_reply_to)
        now = time.time()
        with self.runner.db:
            self.runner.db.execute(
                """INSERT INTO email_threads (
                       thread_id, repo, issue, subject, last_message_id, rfc_message_id, active, sent_at, updated
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(thread_id) DO UPDATE SET
                       repo=excluded.repo, issue=excluded.issue, subject=excluded.subject,
                       last_message_id=excluded.last_message_id, rfc_message_id=excluded.rfc_message_id,
                       active=excluded.active, updated=excluded.updated""",
                (
                    sent["threadId"], repo, issue_id, subject[:300],
                    sent["id"], sent["rfcMessageId"], int(expect_reply), now, now,
                ),
            )
        if issue_id:
            await self._sync_awaiting_label(issue_id, expect_reply)
        suffix = " (watching for reply)" if expect_reply else ""
        return f"Sent email '{subject}' to {sent['to']} (thread {sent['threadId']}){suffix}."

    async def _nudge_one(self, repo, cached_issue, cfg):
        identifier = cached_issue["identifier"]
        self._set_active_issue(identifier, True)
        marked_busy = False
        recorded_nudge = False
        try:
            live = await self.linear.issue(identifier)
            if _is_paused_project(live.get("project")):
                return {"status": "skipped", "issue": identifier, "detail": "Project is paused."}
            live_state = live.get("state") or {}
            if live_state.get("name") != "Backlog" or live_state.get("type") != "backlog":
                return {"status": "skipped", "issue": identifier, "detail": "Issue left Backlog."}
            if open_blockers(live):
                return {"status": "skipped", "issue": identifier, "detail": "Issue has open blockers."}
            if has_label(live, AWAITING_REPLY_LABEL):
                return {"status": "skipped", "issue": identifier, "detail": "Issue is already awaiting reply."}
            created_ts = _parse_iso_timestamp(live.get("createdAt") or cached_issue.get("createdAt"))
            updated_ts = _parse_iso_timestamp(live.get("updatedAt") or cached_issue.get("updatedAt"))
            ref_ts = created_ts or updated_ts or time.time()
            age_days = max(0.0, (time.time() - ref_ts) / 86400.0)
            eligible_after = (ref_ts + cfg["staleDays"] * 86400.0) if age_days < cfg["staleDays"] else 0.0
            self._record_nudge(identifier, repo, live.get("updatedAt") or "", eligible_after=eligible_after)
            recorded_nudge = True

            gmail_ready = self.gmail.configured() and self._emails_sent_today() < cfg["dailyEmailLimit"]
            self.app.busy_repos.add(repo)
            marked_busy = True
            self.runner.chat(
                "system",
                f"Idle Backlog check: sent {identifier} ({live.get('title')}) to coordinator.",
                repo=repo,
            )
            prompt = build_idle_nudge_prompt(
                live, repo,
                age_days=age_days, stale_days=cfg["staleDays"],
                allow_autofix=cfg["autoFixBugs"], gmail_ready=gmail_ready,
            )
            await self.app.respond(repo, prompt, (identifier,))
            return {"status": "nudged", "issue": identifier, "repo": repo}
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            self.last_error = redact(str(error))[:400]
            if recorded_nudge:
                with self.runner.db:
                    self.runner.db.execute("DELETE FROM triage_nudges WHERE issue=?", (identifier,))
            if marked_busy:
                self.runner.chat("system", f"Idle Backlog check for {identifier} failed: {self.last_error}", repo=repo)
            return {"status": "error", "issue": identifier, "error": self.last_error}
        finally:
            if marked_busy:
                self.app.busy_repos.discard(repo)
                if self.app.repo_queues.get(repo) and not self.app._manual_pause():
                    self.runner.wake.set()
            self._set_active_issue(identifier, False)

    async def run_triage_once(self, *, manual=False):
        cfg = self.settings()
        if not manual and not cfg["enabled"]:
            return {"status": "disabled"}
        if self.runner.is_holding_dispatch() or self.app._manual_pause():
            return {"status": "paused"}
        if not manual and self._holding_for_update():
            return {"status": "update_pending"}
        coord_model = self.coordinator.current_model()
        allowed, quota_reason = self.coordinator.can_run_worker(coord_model, reserve=GARDENER_QUOTA_RESERVE)
        if not allowed:
            self.last_error = quota_reason
            return {"status": "quota_skipped", "reason": quota_reason}
        if self._lock.locked():
            return {"status": "busy"}

        async with self._lock:
            self.last_run = time.time()
            self.last_error = ""
            candidates = self._find_candidates(limit=cfg["maxParallel"], ignore_idle_window=manual)
            if not candidates:
                return {"status": "idle", "detail": "No eligible idle Backlog issues."}
            if len(candidates) == 1:
                repo, cached_issue = candidates[0]
                return await self._nudge_one(repo, cached_issue, cfg)
            results = await asyncio.gather(*(self._nudge_one(repo, issue, cfg) for repo, issue in candidates))
            nudged = [res for res in results if res.get("status") == "nudged"]
            if nudged:
                return {
                    "status": "nudged",
                    "issues": [res["issue"] for res in nudged],
                    "repos": [res["repo"] for res in nudged],
                    "results": results,
                }
            return results[0]

    async def poll_replies_once(self, *, manual=False):
        if not self.gmail.configured():
            return {"status": "unconfigured", "processed": 0}
        if not manual and (self.runner.is_holding_dispatch() or self.app._manual_pause()):
            return {"status": "paused", "processed": 0}
        if not manual and self._holding_for_update():
            return {"status": "update_pending", "processed": 0}
        pending = self.runner.rows("SELECT * FROM email_threads WHERE active=1 ORDER BY updated ASC")
        if not pending:
            return {"status": "idle", "processed": 0}
        if self._lock.locked():
            return {"status": "busy", "processed": 0}

        processed = 0
        async with self._lock:
            for row in pending:
                thread_id = row["thread_id"]
                repo = row["repo"]
                issue_id = row["issue"]
                if repo in self.app.busy_repos or self.app.repo_queues.get(repo):
                    continue
                if self._repo_is_paused(repo):
                    continue
                marked_busy = False
                live = None
                try:
                    if issue_id:
                        live = await self.linear.issue(issue_id)
                        if _is_paused_project(live.get("project")):
                            continue
                        live_state = live.get("state") or {}
                        if live_state.get("type") in CLOSED_STATES or live_state.get("name") in {"Todo", "In Progress"}:
                            with self.runner.db:
                                self.runner.db.execute(
                                    "UPDATE email_threads SET active=0, updated=? WHERE thread_id=?",
                                    (time.time(), thread_id),
                                )
                            await self._sync_awaiting_label(issue_id, False, live=live)
                            continue
                    reply = await self.gmail.find_reply(thread_id, after_message_id=row["last_message_id"])
                    if not reply:
                        if issue_id and live and not has_label(live, AWAITING_REPLY_LABEL):
                            await self._sync_awaiting_label(issue_id, True, live=live)
                        continue
                    coord_model = self.coordinator.current_model()
                    allowed, quota_reason = self.coordinator.can_run_worker(coord_model, reserve=0)
                    if not allowed:
                        self.last_error = quota_reason
                        break
                    with self.runner.db:
                        self.runner.db.execute(
                            "UPDATE email_threads SET last_message_id=?, rfc_message_id=?, active=0, updated=? WHERE thread_id=?",
                            (reply["messageId"], reply.get("rfcMessageId") or row["rfc_message_id"], time.time(), thread_id),
                        )
                    if issue_id:
                        await self._sync_awaiting_label(issue_id, False, live=live)
                    self._set_active_issue(issue_id or thread_id, True)
                    self.app.busy_repos.add(repo)
                    marked_busy = True
                    label = f"{issue_id} ({row['subject']})" if issue_id else row["subject"]
                    attachments = self.app.save_chat_images(reply.get("images") or [])
                    reply_body = str(reply.get("body") or "").strip()
                    chat_preview = reply_body[:500] if reply_body else f"(attached {len(attachments)} image{'s' if len(attachments) != 1 else ''})"
                    self.runner.chat("system", f"Email reply from Kian on {label}:\n> {chat_preview}", attachments, repo=repo)
                    prompt_body = redact(reply_body) if reply_body else "(no text — see attached image(s))"
                    prompt = (
                        f"[Gmail Reply Received] Kian replied to your email thread `{thread_id}`"
                        + (f" regarding Linear issue `{issue_id}`" if issue_id else "")
                        + f" (Subject: {row['subject']}):\n\n{prompt_body}\n\n"
                        "Handle Kian's reply naturally using your normal Symphony tools: "
                        "if he approved or answered your question, save the finalized technical plan with `symphony.set_plan`, "
                        "move the issue to `Todo` with `symphony.set_issue_state`, and send a brief plain-English confirmation "
                        f"with `symphony.send_email(repo={repo!r}, thread_id={thread_id!r}, expect_reply=False, ...)`. "
                        "If he asked questions, wants more information, or wants changes, reply naturally in plain English on the same thread with `expect_reply=True`—"
                        "go with the flow of the conversation, staying brief when a quick answer fits and giving concrete, useful details (tradeoffs, manual setup involved, caveats, pros/cons) whenever he asks for more info instead of just rewording earlier options. "
                        "If he declined, leave it in Backlog (or cancel if asked) and send a brief confirmation with `expect_reply=False`."
                    )
                    await self.app.respond(repo, prompt, (issue_id,) if issue_id else (), attachments=attachments)
                    processed += 1
                except (OSError, RuntimeError, TimeoutError, ValueError) as error:
                    self.last_error = redact(str(error))[:400]
                    if marked_busy:
                        self.runner.chat("system", f"Could not handle email reply on {thread_id}: {self.last_error}", repo=repo)
                finally:
                    if marked_busy:
                        self.app.busy_repos.discard(repo)
                        if self.app.repo_queues.get(repo) and not self.app._manual_pause():
                            self.runner.wake.set()
                    self._set_active_issue(issue_id or thread_id, False)
        return {"status": "ok", "processed": processed}

    async def notify_autonomous_completion(self, issue_id, *, repo="", tier_label="Tier 1", revision=""):
        """Mention the workspace owner in Linear (and reply on any Gmail thread) when a triaged issue ships."""
        nudge_rows = self.runner.rows(
            "SELECT repo, notified FROM triage_nudges WHERE issue=?", (issue_id,),
        )
        if not nudge_rows or nudge_rows[0]["notified"]:
            return False
        email_rows = self.runner.rows(
            "SELECT thread_id, subject, rfc_message_id FROM email_threads WHERE issue=? ORDER BY updated DESC LIMIT 1",
            (issue_id,),
        )
        with self.runner.db:
            self.runner.db.execute("UPDATE triage_nudges SET notified=1 WHERE issue=?", (issue_id,))
        target_repo = repo or nudge_rows[0]["repo"]
        live = None
        try:
            async with asyncio.timeout(25):
                live = await self.linear.issue(issue_id)
                owner_url = await self.linear.owner_profile_url()
                prefix = f"{owner_url} " if owner_url else ""
                via = "after your email approval" if email_rows else "autonomously via Idle Backlog Triage"
                lines = [
                    f"{prefix}Shipped this issue {via} ({tier_label}).",
                    "",
                    f"- Repository: `{target_repo}`",
                ]
                if revision:
                    lines.append(f"- Commit: `{revision[:12]}`")
                await self.linear.comment(live["id"], "\n".join(lines))
            if email_rows and self.gmail.configured():
                thread = email_rows[0]
                subject = thread["subject"] or f"{issue_id} shipped"
                if not subject.lower().startswith("re:"):
                    subject = f"Re: {subject}"
                title = (live or {}).get("title") or issue_id
                url = (live or {}).get("url") or ""
                rev_note = f" (commit {revision[:12]})" if revision else ""
                body = f"Done — shipped {issue_id} ({title}) to main via {tier_label}{rev_note}."
                if url:
                    body += f"\n\n{url}"
                sent = await self.gmail.send(
                    subject, body,
                    thread_id=thread["thread_id"],
                    in_reply_to=thread["rfc_message_id"],
                )
                with self.runner.db:
                    self.runner.db.execute(
                        "UPDATE email_threads SET last_message_id=?, rfc_message_id=?, updated=? WHERE thread_id=?",
                        (sent["id"], sent["rfcMessageId"], time.time(), thread["thread_id"]),
                    )
            if target_repo:
                extra = " + Gmail reply" if (email_rows and self.gmail.configured()) else ""
                self.runner.chat(
                    "system",
                    f"Posted Linear completion mention{extra} for {issue_id} ({tier_label}).",
                    repo=target_repo,
                )
            return True
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            self.last_error = redact(str(error))[:400]
            return False

    async def loop(self):
        while True:
            self._wake.clear()
            poll_seconds = self.settings()["pollMinutes"] * 60
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=poll_seconds)
            if self._wake.is_set():
                continue
            for step in (self.poll_replies_once, lambda: self.run_triage_once(manual=False)):
                try:
                    await step()
                except Exception as error:
                    self.last_error = redact(f"{type(error).__name__}: {error}")[:400]
                    traceback.print_exc(file=sys.stderr)
