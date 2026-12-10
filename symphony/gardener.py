"""Idle Backlog Gardener: visible coordinator triage in chat + Gmail reply loop."""

import asyncio
import base64
from contextlib import suppress
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parseaddr
import html
import json
import re
from stat import S_ISREG
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

from .execution import redact, register_secrets, write_private_text
from .runner import open_blockers
from .services import CLOSED_STATES, ISSUE_ID, has_preview_label, with_plan


GMAIL_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
GMAIL_HTTP_TIMEOUT = 15
GMAIL_CONFIG_NAME = "symphony-gmail.json"
SYMPHONY_ORIGIN_HEADER = "X-Symphony-Gardener"
SYMPHONY_ORIGIN_VALUE = "outbound"

GARDENER_POLL_SECONDS = 120
GARDENER_QUOTA_RESERVE = 30
GARDENER_MAX_AUTOFIX_ESTIMATE = 2

GARDENER_ENABLED_KEY = "gardener_enabled"
GARDENER_AUTOFIX_KEY = "gardener_auto_fix_bugs"
GARDENER_STALE_DAYS_KEY = "gardener_stale_days"
GARDENER_IDLE_MINUTES_KEY = "gardener_idle_minutes"
GARDENER_EMAIL_LIMIT_KEY = "gardener_daily_email_limit"
GARDENER_AUTOFIX_LIMIT_KEY = "gardener_daily_autofix_limit"

DEFAULT_STALE_DAYS = 3
DEFAULT_IDLE_MINUTES = 20
DEFAULT_DAILY_EMAIL_LIMIT = 3
DEFAULT_DAILY_AUTOFIX_LIMIT = 2

SENSITIVE_RE = re.compile(
    r"\b(billing|payment|invoice|credit\s*card|stripe|oauth\s*secret|api\s*key|credential|"
    r"rbac|clusterrole|pod\s*security|firewall|drop\s+table|delete\s+database|production\s+secret)\b",
    re.I,
)
EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
TAG_RE = re.compile(r"<[^>]+>")
QUOTED_SPLIT_RE = re.compile(r"^\s*On .+wrote:\s*$", re.I)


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


def strip_quoted_reply(body):
    lines = []
    for raw_line in str(body or "").replace("\r\n", "\n").splitlines():
        if QUOTED_SPLIT_RE.match(raw_line) or raw_line.strip() == "--":
            break
        if raw_line.lstrip().startswith(">"):
            continue
        lines.append(raw_line)
    return "\n".join(lines).strip()


def _decode_gmail_body(payload):
    if not isinstance(payload, dict):
        return ""
    mime = str(payload.get("mimeType") or "").lower()
    body_data = (payload.get("body") or {}).get("data")
    if mime == "text/plain" and isinstance(body_data, str) and body_data:
        padded = body_data + "=" * (-len(body_data) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
    parts = payload.get("parts") or []
    for part in parts:
        if isinstance(part, dict) and str(part.get("mimeType") or "").lower() == "text/plain":
            found = _decode_gmail_body(part)
            if found:
                return found
    for part in parts:
        found = _decode_gmail_body(part)
        if found:
            return found
    if mime == "text/html" and isinstance(body_data, str) and body_data:
        padded = body_data + "=" * (-len(body_data) % 4)
        raw_html = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
        return html.unescape(TAG_RE.sub(" ", raw_html)).strip()
    return ""


def _header_map(payload):
    headers = {}
    for entry in (payload or {}).get("headers") or []:
        if isinstance(entry, dict) and entry.get("name"):
            headers[str(entry["name"]).lower()] = str(entry.get("value") or "")
    return headers


class GmailClient:
    """Minimal stdlib Gmail REST API client over HTTPS 443 using a private OAuth refresh token."""

    def __init__(self, config_path):
        self.config_path = config_path
        self._access_token = ""
        self._expires_at = 0.0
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
        register_secrets([data.get("client_secret"), data.get("refresh_token")])

    def status(self):
        data, malformed = self._read_raw()
        if malformed:
            return {"configured": False, "malformed": True, "email": "", "recipient": ""}
        if not data:
            return {"configured": False, "malformed": False, "email": "", "recipient": ""}
        configured = all(
            isinstance(data.get(key), str) and bool(data[key].strip())
            for key in ("client_id", "client_secret", "refresh_token")
        )
        return {
            "configured": configured,
            "malformed": False,
            "email": str(data.get("email") or ""),
            "recipient": str(data.get("recipient") or data.get("email") or ""),
        }

    def configured(self):
        return self.status()["configured"]

    def _credentials(self):
        data, malformed = self._read_raw()
        if malformed or not data:
            raise RuntimeError("Gmail is not configured in Config.")
        client_id = str(data.get("client_id") or "").strip()
        client_secret = str(data.get("client_secret") or "").strip()
        refresh_token = str(data.get("refresh_token") or "").strip()
        if not (client_id and client_secret and refresh_token):
            raise RuntimeError("Gmail OAuth credentials are incomplete.")
        return {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "email": str(data.get("email") or "").strip(),
            "recipient": str(data.get("recipient") or "").strip(),
        }

    def _http_json_sync(self, url, *, method="GET", body=None, headers=None, form=False):
        req_headers = dict(headers or {})
        payload = None
        if body is not None:
            if form:
                payload = urlencode(body).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
            else:
                payload = json.dumps(body).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json")
        request = Request(url, data=payload, headers=req_headers, method=method)
        try:
            with urlopen(request, timeout=GMAIL_HTTP_TIMEOUT) as response:
                raw = response.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
        except HTTPError as error:
            detail = ""
            with suppress(OSError):
                detail = error.read(1024).decode("utf-8", errors="replace")
            raise RuntimeError(f"Gmail API HTTP {error.code}: {redact(detail)[:200]}") from None
        except (URLError, OSError, TimeoutError) as error:
            raise RuntimeError(f"Gmail API request failed: {redact(str(error))[:200]}") from None
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            raise RuntimeError("Gmail API returned invalid JSON.") from None
        if not isinstance(parsed, dict):
            raise RuntimeError("Gmail API returned an unexpected payload.")
        return parsed

    def _get_access_token_sync(self, creds):
        now = time.time()
        if self._access_token and now < self._expires_at - 60:
            return self._access_token
        payload = self._http_json_sync(
            GMAIL_TOKEN_URL,
            method="POST",
            body={
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                "refresh_token": creds["refresh_token"],
                "grant_type": "refresh_token",
            },
            form=True,
        )
        token = str(payload.get("access_token") or "").strip()
        if not token:
            raise RuntimeError("Google OAuth did not return an access token.")
        expires_in = _bounded_int(payload.get("expires_in"), 3600, 60, 86400)
        register_secrets([token])
        self._access_token = token
        self._expires_at = now + expires_in
        return token

    async def save_credentials(self, client_id, client_secret, refresh_token, recipient=""):
        cid = str(client_id or "").strip()
        csec = str(client_secret or "").strip()
        rtok = str(refresh_token or "").strip()
        rec = str(recipient or "").strip()
        if not cid or not csec or not rtok:
            raise ValueError("Enter Client ID, Client Secret, and Refresh Token.")
        if rec and not EMAIL_RE.fullmatch(rec):
            raise ValueError("Enter a valid recipient email address.")
        register_secrets([csec, rtok])
        creds = {"client_id": cid, "client_secret": csec, "refresh_token": rtok, "email": "", "recipient": rec}
        self._access_token = ""
        self._expires_at = 0.0
        email_addr = await asyncio.to_thread(self._verify_profile_sync, creds)
        creds["email"] = email_addr
        creds["recipient"] = rec or email_addr
        write_private_text(self.config_path, json.dumps(creds, indent=2, sort_keys=True) + "\n")
        return self.status()

    def _verify_profile_sync(self, creds):
        token = self._get_access_token_sync(creds)
        profile = self._http_json_sync(
            f"{GMAIL_API_BASE}/profile",
            headers={"Authorization": f"Bearer {token}"},
        )
        email_addr = str(profile.get("emailAddress") or "").strip()
        if not email_addr or not EMAIL_RE.fullmatch(email_addr):
            raise RuntimeError("Could not read Gmail account email address from profile.")
        return email_addr

    def clear_credentials(self):
        self._access_token = ""
        self._expires_at = 0.0
        if self.config_path.exists() or self.config_path.is_symlink():
            self.config_path.unlink()
        return self.status()

    def _send_sync(self, subject, body_text, *, thread_id="", in_reply_to="", references=""):
        creds = self._credentials()
        token = self._get_access_token_sync(creds)
        to_addr = creds["recipient"] or creds["email"]
        if not to_addr:
            to_addr = self._verify_profile_sync(creds)
        rfc_id = f"<symphony-{uuid4().hex}@symphony.local>"
        msg = EmailMessage()
        msg["To"] = to_addr
        if creds["email"]:
            msg["From"] = creds["email"]
        msg["Subject"] = subject
        msg["Message-ID"] = rfc_id
        msg[SYMPHONY_ORIGIN_HEADER] = SYMPHONY_ORIGIN_VALUE
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = references or in_reply_to
        msg.set_content(body_text)
        encoded = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        payload = {"raw": encoded}
        if thread_id:
            payload["threadId"] = thread_id
        sent = self._http_json_sync(
            f"{GMAIL_API_BASE}/messages/send",
            method="POST",
            body=payload,
            headers={"Authorization": f"Bearer {token}"},
        )
        return {
            "id": str(sent.get("id") or ""),
            "threadId": str(sent.get("threadId") or thread_id),
            "rfcMessageId": rfc_id,
            "to": to_addr,
        }

    async def send(self, subject, body_text, *, thread_id="", in_reply_to="", references=""):
        return await asyncio.to_thread(
            self._send_sync, subject, body_text,
            thread_id=thread_id, in_reply_to=in_reply_to, references=references,
        )

    def _find_reply_sync(self, thread_id, *, after_message_id=""):
        creds = self._credentials()
        token = self._get_access_token_sync(creds)
        thread = self._http_json_sync(
            f"{GMAIL_API_BASE}/threads/{thread_id}?format=full",
            headers={"Authorization": f"Bearer {token}"},
        )
        messages = thread.get("messages") or []
        seen_anchor = not bool(after_message_id)
        owner_email = creds["email"].lower()
        recipient_email = (creds["recipient"] or creds["email"]).lower()
        same_mailbox = not recipient_email or recipient_email == owner_email

        for message in messages:
            if not isinstance(message, dict):
                continue
            msg_id = str(message.get("id") or "")
            if not seen_anchor:
                if msg_id == after_message_id:
                    seen_anchor = True
                continue
            labels = set(message.get("labelIds") or [])
            if "DRAFT" in labels or "TRASH" in labels or "SPAM" in labels:
                continue
            payload = message.get("payload") or {}
            headers = _header_map(payload)
            if headers.get(SYMPHONY_ORIGIN_HEADER.lower()) == SYMPHONY_ORIGIN_VALUE:
                continue
            from_addr = parseaddr(headers.get("from", ""))[1].strip().lower()
            if same_mailbox:
                if "SENT" not in labels:
                    continue
            else:
                if "SENT" not in labels and not ("INBOX" in labels and from_addr == recipient_email):
                    continue
            body = strip_quoted_reply(_decode_gmail_body(payload))
            if not body:
                continue
            return {
                "messageId": msg_id,
                "rfcMessageId": headers.get("message-id", ""),
                "subject": headers.get("subject", ""),
                "from": from_addr,
                "body": body[:8000],
            }
        return None

    async def find_reply(self, thread_id, *, after_message_id=""):
        return await asyncio.to_thread(self._find_reply_sync, thread_id, after_message_id=after_message_id)


def build_triage_prompt(issue, repo, *, age_days, stale_days, allow_autofix, gmail_ready):
    labels = [
        str(item.get("name") or "")
        for item in ((issue.get("labels") or {}).get("nodes") if isinstance(issue.get("labels"), dict)
                     else (issue.get("labels") or []))
        if isinstance(item, dict) and item.get("name")
    ]
    is_bug = _is_bug_issue(issue)
    est = issue.get("estimate")
    can_autofix = (
        allow_autofix and is_bug and (est is None or est <= GARDENER_MAX_AUTOFIX_ESTIMATE)
        and not _is_sensitive_issue(issue)
    )
    can_propose_plan = gmail_ready and age_days >= stale_days
    return f"""[Idle Backlog Triage] This repository (`{repo}`) is idle. Inspect the codebase (read-only—do NOT edit files directly) to evaluate Backlog issue `{issue.get('identifier')}` and decide what to do.

Issue:
- Identifier: {issue.get('identifier')}
- Title: {redact(issue.get('title') or '')}
- Priority: {issue.get('priorityLabel') or issue.get('priority')}
- Estimate: {est if est is not None else 'unset'}
- Labels: {', '.join(labels) or 'none'}
- Age in Backlog: {age_days:.1f} days (stale threshold for drafting a plan on vague issues: {stale_days} days)
- URL: {issue.get('url') or ''}
- Description:
{redact((issue.get('description') or '').strip() or '(empty)')}

Think through the relevant files clearly, then call `symphony.gardener_decide` once for `{issue.get('identifier')}` with ONE of these decisions:
1. `auto_fix` — {'ALLOWED' if can_autofix else 'NOT ALLOWED for this issue'}.
   Only for an obvious, well-scoped bug with zero ambiguity and no billing/credentials/security/data-loss risk. Provide a crisp `plan` (saved as ## Proposed Plan and queued to Todo for Tier 1).
2. `ask_question` — {'ALLOWED' if gmail_ready else 'NOT ALLOWED (Gmail not configured)'}.
   For a well-declared issue blocked on ONE single decision. Provide verified `context`, one crisp `question`, a `recommended_answer`, and a draft `plan` assuming that default. Symphony will email Kian.
3. `propose_plan` — {'ALLOWED' if can_propose_plan else f'NOT ALLOWED yet (age {age_days:.1f}d < {stale_days}d or Gmail not configured)'}.
   For an underspecified issue that has sat in Backlog for at least {stale_days} days. Provide `context` and a concrete `plan` so Symphony can email it to Kian for a simple go-ahead reply.
4. `skip` — ALWAYS ALLOWED.
   If blocked on hardware/external human steps/secrets, or vague and younger than {stale_days} days.

After calling `symphony.gardener_decide`, give a short, plain-English summary in chat of what you found and the action taken (do not dump raw JSON)."""


def build_reply_prompt(issue, record, reply_body):
    return f"""[Gmail Reply Received] Kian replied by email to the Backlog triage thread for `{issue.get('identifier')}` ({redact(issue.get('title') or '')}).

Original issue description:
{redact((issue.get('description') or '').strip() or '(empty)')}

What Symphony emailed Kian ({record.get('kind')}):
- Summary: {redact(record.get('summary') or '')}
- Question (if any): {redact(record.get('question') or '')}
- Draft plan:
{redact(record.get('draft_plan') or '(none)')}

Kian's email reply:
{redact(reply_body)}

Inspect the repository if needed (read-only), then call `symphony.gardener_reply` for `{issue.get('identifier')}` with:
- `action: "approve"` if Kian answered the question or approved moving forward — include the finalized `plan` incorporating his answer/tweaks so Symphony saves ## Proposed Plan and moves the issue to Todo for Tier 1.
- `action: "revise"` if Kian asked for changes or a follow-up — include the updated `plan` and a concise `reply_message` to email back on the thread.
- `action: "decline"` if Kian asked to skip/drop/cancel — set `cancel_issue: true` ONLY if he explicitly asked to cancel the Linear issue.

After calling `symphony.gardener_reply`, summarize briefly in chat what you did."""


class BacklogGardener:
    """Monitors idle Symphony projects, runs visible coordinator triage in chat, and handles Gmail replies."""

    def __init__(self, app):
        self.app = app
        self.runner = app.runner
        self.coordinator = app.coordinator
        self.linear = app.linear
        gmail_path = self.coordinator.home_dir / ".gemini" / "antigravity-cli" / GMAIL_CONFIG_NAME
        self.gmail = GmailClient(gmail_path)
        self.active = False
        self.active_issue = ""
        self.last_run = 0.0
        self.last_error = ""
        self._lock = asyncio.Lock()
        self._pending_triage = {}
        self._pending_reply = {}

    def settings(self):
        return {
            "enabled": self.runner.setting(GARDENER_ENABLED_KEY) == "1",
            "autoFixBugs": self.runner.setting(GARDENER_AUTOFIX_KEY, "1") != "0",
            "staleDays": _bounded_int(self.runner.setting(GARDENER_STALE_DAYS_KEY), DEFAULT_STALE_DAYS, 1, 30),
            "idleMinutes": _bounded_int(self.runner.setting(GARDENER_IDLE_MINUTES_KEY), DEFAULT_IDLE_MINUTES, 5, 240),
            "dailyEmailLimit": _bounded_int(
                self.runner.setting(GARDENER_EMAIL_LIMIT_KEY), DEFAULT_DAILY_EMAIL_LIMIT, 1, 20,
            ),
            "dailyAutofixLimit": _bounded_int(
                self.runner.setting(GARDENER_AUTOFIX_LIMIT_KEY), DEFAULT_DAILY_AUTOFIX_LIMIT, 0, 10,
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
            ("dailyEmailLimit", GARDENER_EMAIL_LIMIT_KEY, 1, 20),
            ("dailyAutofixLimit", GARDENER_AUTOFIX_LIMIT_KEY, 0, 10),
        ):
            if field in body:
                val = body[field]
                if isinstance(val, bool) or not isinstance(val, int) or val < minimum or val > maximum:
                    raise ValueError(f"{field} must be an integer between {minimum} and {maximum}.")
                updates[key] = str(val)
        if not updates:
            raise ValueError("Provide at least one gardener setting to update.")
        self.runner.save_settings(updates)
        return self.state()

    def state(self):
        cfg = self.settings()
        recent = self.runner.rows(
            """SELECT issue, repo, state, kind, summary, question, updated
               FROM backlog_triage ORDER BY updated DESC LIMIT 12"""
        )
        awaiting = sum(1 for row in recent if row["state"] == "awaiting_reply")
        return {
            **cfg,
            "active": self.active,
            "activeIssue": self.active_issue,
            "lastRun": int(self.last_run) if self.last_run else None,
            "lastError": self.last_error,
            "awaitingReplyCount": awaiting,
            "recent": recent,
        }

    def _today_counts(self):
        since = time.time() - 86400
        emails = self.runner.rows(
            "SELECT COUNT(*) AS n FROM backlog_triage WHERE emailed_at >= ?", (since,),
        )[0]["n"]
        autofixes = self.runner.rows(
            "SELECT COUNT(*) AS n FROM backlog_triage WHERE state='dispatched' AND kind='auto_fix' AND updated >= ?",
            (since,),
        )[0]["n"]
        return int(emails), int(autofixes)

    def _repo_last_activity(self, repo):
        task_ts = self.runner.rows(
            "SELECT MAX(updated) AS ts FROM tasks WHERE repo=?", (repo,),
        )[0]["ts"] or 0.0
        turn_ts = self.runner.rows(
            "SELECT MAX(ended) AS ts FROM coordinator_turns WHERE repo=?", (repo,),
        )[0]["ts"] or 0.0
        return max(float(task_ts), float(turn_ts))

    def _repo_is_idle(self, repo, *, idle_seconds, ignore_idle_window=False):
        if self.runner._repo_busy(repo):
            return False
        if self.runner.rows(
            "SELECT 1 FROM tasks WHERE repo=? AND phase IN ('queued', 'preview_queued') LIMIT 1", (repo,),
        ):
            return False
        if repo in self.app.busy_repos or self.app.repo_queues.get(repo):
            return False
        if self.runner.rows(
            "SELECT 1 FROM backlog_triage WHERE repo=? AND state='awaiting_reply' LIMIT 1", (repo,),
        ):
            return False
        if not ignore_idle_window and idle_seconds > 0:
            last_activity = self._repo_last_activity(repo)
            if last_activity and (time.time() - last_activity) < idle_seconds:
                return False
        return True

    def _save_triage(
        self, issue_id, project_id, repo, issue_updated, state, *,
        kind="", summary="", question="", draft_plan="", preview=False,
        thread_id="", last_message_id="", rfc_message_id="", subject="",
        eligible_after=0.0, emailed_at=0.0,
    ):
        now = time.time()
        with self.runner.db:
            self.runner.db.execute(
                """INSERT INTO backlog_triage (
                       issue, project, repo, issue_updated, state, kind, summary, question,
                       draft_plan, preview, thread_id, last_message_id, rfc_message_id,
                       subject, eligible_after, emailed_at, updated
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(issue) DO UPDATE SET
                       project=excluded.project, repo=excluded.repo,
                       issue_updated=excluded.issue_updated, state=excluded.state,
                       kind=excluded.kind, summary=excluded.summary, question=excluded.question,
                       draft_plan=excluded.draft_plan, preview=excluded.preview,
                       thread_id=excluded.thread_id, last_message_id=excluded.last_message_id,
                       rfc_message_id=excluded.rfc_message_id, subject=excluded.subject,
                       eligible_after=excluded.eligible_after, emailed_at=excluded.emailed_at,
                       updated=excluded.updated""",
                (
                    issue_id, project_id, repo, str(issue_updated or ""), state, kind,
                    summary[:1000], question[:1000], draft_plan[:16000], int(bool(preview)),
                    thread_id, last_message_id, rfc_message_id, subject[:300],
                    float(eligible_after), float(emailed_at), now,
                ),
            )

    def _find_candidate(self, *, ignore_idle_window=False):
        cfg = self.settings()
        snapshot = self.app.issue_snapshot or []
        now = time.time()
        idle_seconds = cfg["idleMinutes"] * 60
        seen_repos = set()
        for project in snapshot:
            if not isinstance(project, dict) or project.get("paused"):
                continue
            repo = str(project.get("repo") or "").strip()
            project_id = str(project.get("id") or "").strip()
            if not repo or not project_id or repo in seen_repos:
                continue
            seen_repos.add(repo)
            if not self._repo_is_idle(repo, idle_seconds=idle_seconds, ignore_idle_window=ignore_idle_window):
                continue
            backlog = []
            for issue in project.get("issues") or []:
                state = issue.get("state") or {}
                if state.get("name") != "Backlog" or state.get("type") != "backlog":
                    continue
                if issue.get("blockers") or open_blockers(issue):
                    continue
                identifier = str(issue.get("identifier") or "").strip()
                if not identifier:
                    continue
                prior_rows = self.runner.rows("SELECT * FROM backlog_triage WHERE issue=?", (identifier,))
                if prior_rows:
                    prior = prior_rows[0]
                    same_version = prior["issue_updated"] == str(issue.get("updatedAt") or "")
                    if prior["state"] in {"awaiting_reply", "dispatched", "declined"} and same_version:
                        continue
                    if prior["state"] == "skipped" and same_version:
                        if not prior["eligible_after"] or now < prior["eligible_after"]:
                            continue
                priority = issue.get("priority") or 0
                sort_prio = priority if priority > 0 else 99
                backlog.append((sort_prio, identifier, issue))
            if backlog:
                backlog.sort(key=lambda item: (item[0], item[1]))
                return project_id, repo, backlog[0][2]
        return None

    async def _dispatch_to_todo(self, live_issue, plan, *, preview=False):
        identifier = live_issue["identifier"]
        new_description = with_plan(live_issue.get("description") or "", plan)
        await self.linear.update(live_issue["id"], description=new_description)
        effective_preview = bool(preview) or has_preview_label(live_issue)
        await self.linear.set_state(identifier, "Todo", "unstarted", preview=effective_preview if preview else None)
        self.runner.request_issue_refresh()
        self.runner.wake.set()

    async def handle_decide_tool(self, args):
        if not isinstance(args, dict):
            raise ValueError("Expected an object of gardener_decide arguments.")
        issue_id = str(args.get("issue_id") or "").strip().upper()
        if not ISSUE_ID.fullmatch(issue_id):
            raise ValueError("Use an uppercase Linear issue identifier.")
        ctx = self._pending_triage.get(issue_id)
        if ctx is None:
            raise ValueError(f"No active idle triage session for {issue_id}.")
        decision = str(args.get("decision") or "").strip().lower()
        if decision not in {"auto_fix", "ask_question", "propose_plan", "skip"}:
            raise ValueError("decision must be auto_fix, ask_question, propose_plan, or skip.")
        summary = str(args.get("summary") or "").strip()
        if not summary:
            raise ValueError("Provide a short summary.")
        reason = str(args.get("reason") or summary).strip()
        context = str(args.get("context") or summary).strip()
        question = str(args.get("question") or "").strip()
        recommended = str(args.get("recommended_answer") or "").strip()
        plan = str(args.get("plan") or "").strip()
        preview = bool(args.get("preview"))

        live = ctx["live"]
        project_id = ctx["project_id"]
        repo = ctx["repo"]
        age_days = ctx["age_days"]
        ref_ts = ctx["ref_ts"]
        cfg = ctx["cfg"]
        issue_updated = str(live.get("updatedAt") or "")
        est = live.get("estimate")
        bug_eligible = (
            ctx["allow_autofix"] and _is_bug_issue(live)
            and (est is None or est <= GARDENER_MAX_AUTOFIX_ESTIMATE)
            and not _is_sensitive_issue(live)
        )

        # Enforce hard server-side guardrails regardless of coordinator choice.
        if decision == "auto_fix":
            if not bug_eligible:
                raise ValueError(
                    f"auto_fix is not allowed for {issue_id} (requires Bug label, estimate <= {GARDENER_MAX_AUTOFIX_ESTIMATE}, "
                    "non-sensitive scope, autoFixBugs enabled, and daily cap remaining). Use ask_question, propose_plan, or skip."
                )
            if not plan:
                raise ValueError("auto_fix requires a concrete plan for ## Proposed Plan.")
            await self._dispatch_to_todo(live, plan, preview=preview)
            self._save_triage(
                issue_id, project_id, repo, issue_updated, "dispatched",
                kind="auto_fix", summary=summary, draft_plan=plan, preview=preview,
            )
            ctx["handled"] = True
            ctx["result"] = {"status": "dispatched", "issue": issue_id, "kind": "auto_fix"}
            return f"Saved Proposed Plan and moved {issue_id} to Todo for Tier 1."

        if decision == "ask_question":
            if not ctx["allow_email"]:
                raise ValueError("Gmail is not configured or the daily email limit was reached. Call skip instead.")
            if not question:
                raise ValueError("ask_question requires a concrete single question.")
            subject = f"[Symphony · {issue_id}] Quick question: {live.get('title') or issue_id}"
            lines = [
                f"Symphony's coordinator inspected {issue_id} ({live.get('title')}) in {repo} while the project was idle.",
                "",
            ]
            if live.get("url"):
                lines += [f"Linear: {live['url']}", ""]
            if context:
                lines += ["Context:", context, ""]
            lines += ["Question:", question, ""]
            if recommended:
                lines += [f"Recommended default: {recommended}", ""]
            lines.append("Reply to this email with your answer (or just 'yes' / 'looks good') and Symphony will queue it in Todo.")
            sent = await self.gmail.send(subject, "\n".join(lines))
            self._save_triage(
                issue_id, project_id, repo, issue_updated, "awaiting_reply",
                kind="question", summary=context, question=question, draft_plan=plan, preview=preview,
                thread_id=sent["threadId"], last_message_id=sent["id"],
                rfc_message_id=sent["rfcMessageId"], subject=subject, emailed_at=time.time(),
            )
            ctx["handled"] = True
            ctx["result"] = {"status": "emailed", "issue": issue_id, "kind": "question", "threadId": sent["threadId"]}
            return f"Emailed question about {issue_id} (thread {sent['threadId']})."

        if decision == "propose_plan":
            if not ctx["allow_email"]:
                raise ValueError("Gmail is not configured or the daily email limit was reached. Call skip instead.")
            if age_days < cfg["staleDays"]:
                raise ValueError(
                    f"propose_plan waits until {issue_id} has been in Backlog for {cfg['staleDays']} days "
                    f"(currently {age_days:.1f} days). Call skip so Symphony rechecks automatically once stale."
                )
            if not plan:
                raise ValueError("propose_plan requires a concrete Markdown plan.")
            subject = f"[Symphony · {issue_id}] Proposed plan: {live.get('title') or issue_id}"
            lines = [
                f"{issue_id} ({live.get('title')}) in {repo} has been in Backlog for {int(age_days)} days. Symphony's coordinator drafted a plan:",
                "",
            ]
            if live.get("url"):
                lines += [f"Linear: {live['url']}", ""]
            if context:
                lines += [context, ""]
            lines += ["Proposed plan:", plan, "",
                      "Reply 'yeah, go ahead' to save this plan and move it to Todo, or reply with changes."]
            sent = await self.gmail.send(subject, "\n".join(lines))
            self._save_triage(
                issue_id, project_id, repo, issue_updated, "awaiting_reply",
                kind="plan", summary=context, draft_plan=plan, preview=preview,
                thread_id=sent["threadId"], last_message_id=sent["id"],
                rfc_message_id=sent["rfcMessageId"], subject=subject, emailed_at=time.time(),
            )
            ctx["handled"] = True
            ctx["result"] = {"status": "emailed", "issue": issue_id, "kind": "plan", "threadId": sent["threadId"]}
            return f"Emailed proposed plan for {issue_id} (thread {sent['threadId']})."

        eligible_after = (ref_ts + cfg["staleDays"] * 86400.0) if age_days < cfg["staleDays"] else 0.0
        self._save_triage(
            issue_id, project_id, repo, issue_updated, "skipped",
            kind="skip", summary=reason, eligible_after=eligible_after,
        )
        ctx["handled"] = True
        ctx["result"] = {"status": "skipped", "issue": issue_id, "reason": reason}
        return f"Recorded {issue_id} as skipped."

    async def handle_reply_tool(self, args):
        if not isinstance(args, dict):
            raise ValueError("Expected an object of gardener_reply arguments.")
        issue_id = str(args.get("issue_id") or "").strip().upper()
        if not ISSUE_ID.fullmatch(issue_id):
            raise ValueError("Use an uppercase Linear issue identifier.")
        ctx = self._pending_reply.get(issue_id)
        if ctx is None:
            raise ValueError(f"No active email reply session for {issue_id}.")
        action = str(args.get("action") or "").strip().lower()
        if action not in {"approve", "revise", "decline"}:
            raise ValueError("action must be approve, revise, or decline.")

        row = ctx["row"]
        live = ctx["live"]
        reply = ctx["reply"]
        repo = row["repo"]
        plan = str(args.get("plan") or row["draft_plan"] or "").strip()
        preview = bool(args.get("preview")) if "preview" in args else bool(row["preview"])
        reply_message = str(args.get("reply_message") or "").strip()
        subject = row["subject"] or f"Re: [Symphony · {issue_id}] {live.get('title') or issue_id}"
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        in_reply_to = reply.get("rfcMessageId") or row["rfc_message_id"]

        if action == "approve":
            if not plan:
                raise ValueError("approve requires a finalized plan for ## Proposed Plan.")
            await self._dispatch_to_todo(live, plan, preview=preview)
            confirm = reply_message or f"On it — saved the plan for {issue_id} and moved it to Todo for Tier 1."
            sent = await self.gmail.send(subject, confirm, thread_id=row["thread_id"], in_reply_to=in_reply_to)
            self._save_triage(
                issue_id, row["project"], repo, live.get("updatedAt") or row["issue_updated"], "dispatched",
                kind=row["kind"], summary=f"Approved via email reply: {reply['body'][:200]}",
                draft_plan=plan, preview=preview, thread_id=row["thread_id"],
                last_message_id=sent["id"], rfc_message_id=sent["rfcMessageId"],
                subject=row["subject"], emailed_at=row["emailed_at"],
            )
            ctx["handled"] = True
            return f"Saved Proposed Plan, moved {issue_id} to Todo for Tier 1, and confirmed via Gmail."

        if action == "decline":
            cancel = bool(args.get("cancel_issue"))
            if cancel:
                await self.linear.set_state(issue_id, "Canceled", "canceled")
                self.runner.request_issue_refresh()
            confirm = reply_message or (
                f"Got it — canceled {issue_id}." if cancel else f"Got it — skipping {issue_id}."
            )
            sent = await self.gmail.send(subject, confirm, thread_id=row["thread_id"], in_reply_to=in_reply_to)
            self._save_triage(
                issue_id, row["project"], repo, live.get("updatedAt") or row["issue_updated"], "declined",
                kind=row["kind"], summary=f"Declined via email reply: {reply['body'][:200]}",
                thread_id=row["thread_id"], last_message_id=sent["id"],
                rfc_message_id=sent["rfcMessageId"], subject=row["subject"], emailed_at=row["emailed_at"],
            )
            ctx["handled"] = True
            return f"Marked {issue_id} declined ({'canceled in Linear' if cancel else 'left in Backlog'}) and replied via Gmail."

        follow_up = reply_message or f"Updated plan for {issue_id}:\n\n{plan}\n\nReply 'go ahead' if this looks right."
        sent = await self.gmail.send(subject, follow_up, thread_id=row["thread_id"], in_reply_to=in_reply_to)
        self._save_triage(
            issue_id, row["project"], repo, live.get("updatedAt") or row["issue_updated"], "awaiting_reply",
            kind=row["kind"], summary=row["summary"], question=row["question"],
            draft_plan=plan, preview=preview, thread_id=row["thread_id"],
            last_message_id=sent["id"], rfc_message_id=sent["rfcMessageId"],
            subject=row["subject"], emailed_at=time.time(),
        )
        ctx["handled"] = True
        return f"Sent updated plan on the Gmail thread for {issue_id}."

    async def run_triage_once(self, *, manual=False):
        cfg = self.settings()
        if not manual and not cfg["enabled"]:
            return {"status": "disabled"}
        if self.runner.is_holding_dispatch() or self.app._manual_pause():
            return {"status": "paused"}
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
            candidate = self._find_candidate(ignore_idle_window=manual)
            if candidate is None:
                return {"status": "idle", "detail": "No eligible idle Backlog issues."}
            project_id, repo, cached_issue = candidate
            identifier = cached_issue["identifier"]
            self.active = True
            self.active_issue = identifier
            ctx = None
            marked_busy = False
            try:
                live = await self.linear.issue(identifier)
                live_state = live.get("state") or {}
                if live_state.get("name") != "Backlog" or live_state.get("type") != "backlog":
                    return {"status": "skipped", "issue": identifier, "detail": "Issue left Backlog."}
                if open_blockers(live):
                    return {"status": "skipped", "issue": identifier, "detail": "Issue has open blockers."}
                created_ts = _parse_iso_timestamp(live.get("createdAt") or cached_issue.get("createdAt"))
                updated_ts = _parse_iso_timestamp(live.get("updatedAt") or cached_issue.get("updatedAt"))
                ref_ts = created_ts or updated_ts or time.time()
                age_days = max(0.0, (time.time() - ref_ts) / 86400.0)
                gmail_ready = self.gmail.configured()
                emails_today, autofixes_today = self._today_counts()
                allow_autofix = cfg["autoFixBugs"] and autofixes_today < cfg["dailyAutofixLimit"]
                allow_email = gmail_ready and emails_today < cfg["dailyEmailLimit"]
                ctx = {
                    "project_id": project_id, "repo": repo, "live": live,
                    "age_days": age_days, "ref_ts": ref_ts, "cfg": cfg,
                    "allow_autofix": allow_autofix, "allow_email": allow_email,
                    "handled": False, "result": None,
                }
                self._pending_triage[identifier] = ctx
                self.app.busy_repos.add(repo)
                marked_busy = True
                self.runner.chat(
                    "system",
                    f"Idle Backlog check: notifying coordinator to triage {identifier} ({live.get('title')}).",
                    repo=repo,
                )
                prompt = build_triage_prompt(
                    live, repo,
                    age_days=age_days, stale_days=cfg["staleDays"],
                    allow_autofix=allow_autofix, gmail_ready=allow_email,
                )
                await self.app.respond(repo, prompt, (identifier,))
                if ctx["handled"] and ctx["result"]:
                    return ctx["result"]
                eligible_after = (ref_ts + cfg["staleDays"] * 86400.0) if age_days < cfg["staleDays"] else 0.0
                self._save_triage(
                    identifier, project_id, repo, live.get("updatedAt") or "", "skipped",
                    kind="skip", summary="Coordinator completed triage without dispatching.", eligible_after=eligible_after,
                )
                return {"status": "skipped", "issue": identifier, "reason": "No triage action taken."}
            except (OSError, RuntimeError, TimeoutError, ValueError) as error:
                self.last_error = redact(str(error))[:400]
                if marked_busy:
                    self.runner.chat("system", f"Idle Backlog triage for {identifier} failed: {self.last_error}", repo=repo)
                return {"status": "error", "issue": identifier, "error": self.last_error}
            finally:
                self._pending_triage.pop(identifier, None)
                if marked_busy:
                    self.app.busy_repos.discard(repo)
                    if self.app.repo_queues.get(repo) and not self.app._manual_pause():
                        self.runner.wake.set()
                self.active = False
                self.active_issue = ""

    async def poll_replies_once(self):
        if not self.gmail.configured():
            return {"status": "unconfigured", "processed": 0}
        pending = self.runner.rows(
            "SELECT * FROM backlog_triage WHERE state='awaiting_reply' AND thread_id != '' ORDER BY updated ASC"
        )
        if not pending:
            return {"status": "idle", "processed": 0}
        if self._lock.locked():
            return {"status": "busy", "processed": 0}

        processed = 0
        async with self._lock:
            for row in pending:
                identifier = row["issue"]
                repo = row["repo"]
                if repo in self.app.busy_repos or self.app.repo_queues.get(repo):
                    continue
                marked_busy = False
                try:
                    live = await self.linear.issue(identifier)
                    live_state = live.get("state") or {}
                    if live_state.get("name") != "Backlog" or live_state.get("type") != "backlog":
                        final_state = "declined" if live_state.get("type") in CLOSED_STATES else "dispatched"
                        self._save_triage(
                            identifier, row["project"], repo, live.get("updatedAt") or row["issue_updated"],
                            final_state, kind=row["kind"], summary=f"Moved to {live_state.get('name') or final_state} in Linear.",
                            thread_id=row["thread_id"], last_message_id=row["last_message_id"],
                            rfc_message_id=row["rfc_message_id"], subject=row["subject"], emailed_at=row["emailed_at"],
                        )
                        continue
                    reply = await self.gmail.find_reply(row["thread_id"], after_message_id=row["last_message_id"])
                    if not reply:
                        continue
                    coord_model = self.coordinator.current_model()
                    allowed, quota_reason = self.coordinator.can_run_worker(coord_model, reserve=0)
                    if not allowed:
                        self.last_error = quota_reason
                        break
                    ctx = {"row": row, "live": live, "reply": reply, "handled": False}
                    self._pending_reply[identifier] = ctx
                    self.active = True
                    self.active_issue = identifier
                    self.app.busy_repos.add(repo)
                    marked_busy = True
                    self.runner.chat(
                        "system",
                        f"Email reply received for {identifier} ({live.get('title')}):\n> {reply['body'][:500]}",
                        repo=repo,
                    )
                    prompt = build_reply_prompt(live, row, reply["body"])
                    await self.app.respond(repo, prompt, (identifier,))
                    if ctx["handled"]:
                        processed += 1
                except (OSError, RuntimeError, TimeoutError, ValueError) as error:
                    self.last_error = redact(str(error))[:400]
                    if marked_busy:
                        self.runner.chat("system", f"Could not process email reply for {identifier}: {self.last_error}", repo=repo)
                finally:
                    self._pending_reply.pop(identifier, None)
                    if marked_busy:
                        self.app.busy_repos.discard(repo)
                        if self.app.repo_queues.get(repo) and not self.app._manual_pause():
                            self.runner.wake.set()
                    self.active = False
                    self.active_issue = ""
        return {"status": "ok", "processed": processed}

    async def loop(self):
        while True:
            await asyncio.sleep(GARDENER_POLL_SECONDS)
            with suppress(OSError, RuntimeError, TimeoutError, ValueError):
                await self.poll_replies_once()
            with suppress(OSError, RuntimeError, TimeoutError, ValueError):
                await self.run_triage_once(manual=False)
