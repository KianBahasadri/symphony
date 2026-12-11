"""Idle Backlog nudge timer + Gmail send_email & reply forwarder for the coordinator."""

import asyncio
import base64
from contextlib import suppress
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parseaddr
import html
import hashlib
import hmac
import json
import os
import re
import secrets
from stat import S_ISREG
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

from .execution import redact, register_secrets, write_private_text
from .runner import open_blockers
from .services import CLOSED_STATES, ISSUE_ID


GMAIL_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GMAIL_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
GMAIL_OAUTH_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
GMAIL_OAUTH_TTL_SECONDS = 600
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

DEFAULT_STALE_DAYS = 3
DEFAULT_IDLE_MINUTES = 20
DEFAULT_DAILY_EMAIL_LIMIT = 3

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
    """Minimal stdlib Gmail REST API client over HTTPS 443 using browser OAuth (PKCE)."""

    def __init__(self, config_path):
        self.config_path = config_path
        self._access_token = ""
        self._expires_at = 0.0
        self._pending_oauth = None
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

    def _env_oauth_app(self):
        cid = str(os.environ.get("GMAIL_OAUTH_CLIENT_ID") or "").strip()
        csec = str(os.environ.get("GMAIL_OAUTH_CLIENT_SECRET") or "").strip()
        if cid and csec:
            register_secrets([csec])
            return cid, csec
        return "", ""

    def _oauth_app(self):
        env_cid, env_csec = self._env_oauth_app()
        if env_cid and env_csec:
            return env_cid, env_csec
        data, malformed = self._read_raw()
        if malformed or not data:
            return "", ""
        cid = str(data.get("client_id") or "").strip()
        csec = str(data.get("client_secret") or "").strip()
        return (cid, csec) if (cid and csec) else ("", "")

    def _register_saved_secrets(self):
        self._env_oauth_app()
        data, malformed = self._read_raw()
        if malformed or not data:
            return
        register_secrets([data.get("client_secret"), data.get("refresh_token")])

    def status(self):
        data, malformed = self._read_raw()
        env_cid, env_csec = self._env_oauth_app()
        if malformed:
            return {
                "configured": False, "hasOAuthApp": bool(env_cid and env_csec),
                "malformed": True, "email": "", "recipient": "",
            }
        cid = env_cid or str((data or {}).get("client_id") or "").strip()
        csec = env_csec or str((data or {}).get("client_secret") or "").strip()
        rtok = str((data or {}).get("refresh_token") or "").strip()
        has_app = bool(cid and csec)
        return {
            "configured": bool(has_app and rtok),
            "hasOAuthApp": has_app,
            "malformed": False,
            "email": str((data or {}).get("email") or ""),
            "recipient": str((data or {}).get("recipient") or (data or {}).get("email") or ""),
        }

    def configured(self):
        return self.status()["configured"]

    def _credentials(self):
        data, malformed = self._read_raw()
        if malformed or not data:
            raise RuntimeError("Gmail is not connected in Config.")
        cid, csec = self._oauth_app()
        rtok = str(data.get("refresh_token") or "").strip()
        if not (cid and csec and rtok):
            raise RuntimeError("Gmail is not connected in Config.")
        return {
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": rtok,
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

    def import_oauth_json(self, raw_json):
        if not isinstance(raw_json, str) or not raw_json.strip() or len(raw_json) > 65536:
            raise ValueError("Choose a valid Google OAuth client JSON file.")
        try:
            parsed = json.loads(raw_json)
        except ValueError:
            raise ValueError("Invalid JSON file.") from None
        if not isinstance(parsed, dict):
            raise ValueError("Invalid Google OAuth JSON object.")
        section = parsed.get("web") or parsed.get("installed") or parsed
        if not isinstance(section, dict):
            raise ValueError("Invalid Google OAuth JSON structure.")
        cid = str(section.get("client_id") or "").strip()
        csec = str(section.get("client_secret") or "").strip()
        if not cid or not csec:
            raise ValueError("Google OAuth JSON must contain client_id and client_secret.")
        register_secrets([csec])
        existing, malformed = self._read_raw()
        creds = dict(existing) if (existing and not malformed) else {}
        creds["client_id"] = cid
        creds["client_secret"] = csec
        write_private_text(self.config_path, json.dumps(creds, indent=2, sort_keys=True) + "\n")
        return self.status()

    def start_oauth(self, redirect_uri):
        cid, csec = self._oauth_app()
        if not (cid and csec):
            raise ValueError("Import your Google OAuth JSON first, then click Connect with Google.")
        clean_redirect = str(redirect_uri or "").strip()
        if not (clean_redirect.startswith("https://") or clean_redirect.startswith("http://127.0.0.1")
                or clean_redirect.startswith("http://localhost")):
            raise ValueError("Invalid OAuth redirect URI.")
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
        self._pending_oauth = {
            "state": state,
            "verifier": verifier,
            "redirect_uri": clean_redirect,
            "expires_at": time.time() + GMAIL_OAUTH_TTL_SECONDS,
        }
        params = urlencode({
            "client_id": cid,
            "redirect_uri": clean_redirect,
            "response_type": "code",
            "scope": GMAIL_OAUTH_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        return f"{GMAIL_AUTH_URL}?{params}"

    def _complete_oauth_sync(self, code, state):
        pending = self._pending_oauth
        self._pending_oauth = None
        if not pending or time.time() > pending["expires_at"]:
            raise ValueError("Gmail sign-in session expired. Click Connect with Google again.")
        if not isinstance(state, str) or not hmac.compare_digest(pending["state"], state):
            raise ValueError("Invalid Gmail OAuth state token.")
        clean_code = str(code or "").strip()
        if not clean_code:
            raise ValueError("Missing Google authorization code.")
        cid, csec = self._oauth_app()
        if not (cid and csec):
            raise RuntimeError("Google OAuth client credentials are missing.")
        payload = self._http_json_sync(
            GMAIL_TOKEN_URL,
            method="POST",
            body={
                "code": clean_code,
                "client_id": cid,
                "client_secret": csec,
                "redirect_uri": pending["redirect_uri"],
                "code_verifier": pending["verifier"],
                "grant_type": "authorization_code",
            },
            form=True,
        )
        access_token = str(payload.get("access_token") or "").strip()
        refresh_token = str(payload.get("refresh_token") or "").strip()
        existing, malformed = self._read_raw()
        if not refresh_token and existing and not malformed:
            refresh_token = str(existing.get("refresh_token") or "").strip()
        if not access_token or not refresh_token:
            raise RuntimeError("Google did not return a Gmail refresh token. Revoke old access and try again.")
        register_secrets([access_token, refresh_token])
        expires_in = _bounded_int(payload.get("expires_in"), 3600, 60, 86400)
        self._access_token = access_token
        self._expires_at = time.time() + expires_in
        profile = self._http_json_sync(
            f"{GMAIL_API_BASE}/profile",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        email_addr = str(profile.get("emailAddress") or "").strip()
        if not email_addr or not EMAIL_RE.fullmatch(email_addr):
            raise RuntimeError("Could not read Gmail account email address from profile.")
        creds = {
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": refresh_token,
            "email": email_addr,
            "recipient": email_addr,
        }
        write_private_text(self.config_path, json.dumps(creds, indent=2, sort_keys=True) + "\n")
        return self.status()

    async def complete_oauth(self, code, state):
        return await asyncio.to_thread(self._complete_oauth_sync, code, state)

    def clear_credentials(self):
        self._access_token = ""
        self._expires_at = 0.0
        self._pending_oauth = None
        existing, malformed = self._read_raw()
        if existing and not malformed and existing.get("refresh_token") and existing.get("client_id") and existing.get("client_secret"):
            # First click disconnects Gmail account while keeping the imported OAuth app ready for 1-click reconnect.
            kept = {"client_id": existing["client_id"], "client_secret": existing["client_secret"]}
            write_private_text(self.config_path, json.dumps(kept, indent=2, sort_keys=True) + "\n")
            return self.status()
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


def build_idle_nudge_prompt(issue, repo, *, age_days, stale_days, allow_autofix, gmail_ready):
    labels = [
        str(item.get("name") or "")
        for item in ((issue.get("labels") or {}).get("nodes") if isinstance(issue.get("labels"), dict)
                     else (issue.get("labels") or []))
        if isinstance(item, dict) and item.get("name")
    ]
    est = issue.get("estimate")
    can_autofix = (
        allow_autofix and _is_bug_issue(issue)
        and (est is None or est <= GARDENER_MAX_AUTOFIX_ESTIMATE)
        and not _is_sensitive_issue(issue)
    )
    can_plan_email = gmail_ready and age_days >= stale_days
    return f"""[Idle Backlog Check] Repository `{repo}` is idle. Inspect the relevant codebase files (read-only—do NOT edit files directly) and handle Backlog issue `{issue.get('identifier')}` using your normal Symphony tools:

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
2. Well-declared except for ONE single question ({'Gmail ready' if gmail_ready else 'Gmail not configured'}): call `symphony.send_email` with `repo="{repo}"`, `issue_id="{issue.get('identifier')}"`, concise verified context, the single question, and your recommended default so Kian can reply directly.
3. Underspecified / vague ({'eligible to email a plan' if can_plan_email else f'too young ({age_days:.1f}d < {stale_days}d) or Gmail not configured'}): inspect the repo, draft a concrete plan, and call `symphony.send_email` with `repo="{repo}"`, `issue_id="{issue.get('identifier')}"` asking Kian if it looks good to go ahead.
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
        self.last_run = 0.0
        self.last_error = ""
        self._lock = asyncio.Lock()

    def settings(self):
        return {
            "enabled": self.runner.setting(GARDENER_ENABLED_KEY) == "1",
            "autoFixBugs": self.runner.setting(GARDENER_AUTOFIX_KEY, "1") != "0",
            "staleDays": _bounded_int(self.runner.setting(GARDENER_STALE_DAYS_KEY), DEFAULT_STALE_DAYS, 1, 30),
            "idleMinutes": _bounded_int(self.runner.setting(GARDENER_IDLE_MINUTES_KEY), DEFAULT_IDLE_MINUTES, 5, 240),
            "dailyEmailLimit": _bounded_int(
                self.runner.setting(GARDENER_EMAIL_LIMIT_KEY), DEFAULT_DAILY_EMAIL_LIMIT, 1, 20,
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
        ):
            if field in body:
                val = body[field]
                if isinstance(val, bool) or not isinstance(val, int) or val < minimum or val > maximum:
                    raise ValueError(f"{field} must be an integer between {minimum} and {maximum}.")
                updates[key] = str(val)
        if not updates:
            raise ValueError("Provide at least one setting to update.")
        self.runner.save_settings(updates)
        return self.state()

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

    def _repo_is_idle(self, repo, *, idle_seconds, ignore_idle_window=False):
        if self.runner._repo_busy(repo):
            return False
        if self.runner.rows(
            "SELECT 1 FROM tasks WHERE repo=? AND phase IN ('queued', 'preview_queued') LIMIT 1", (repo,),
        ):
            return False
        if repo in self.app.busy_repos or self.app.repo_queues.get(repo):
            return False
        if self.runner.rows("SELECT 1 FROM email_threads WHERE repo=? AND active=1 LIMIT 1", (repo,)):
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
            if not repo or repo in seen_repos:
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
                prior_rows = self.runner.rows("SELECT * FROM triage_nudges WHERE issue=?", (identifier,))
                if prior_rows:
                    prior = prior_rows[0]
                    same_version = prior["issue_updated"] == str(issue.get("updatedAt") or "")
                    if same_version and (not prior["eligible_after"] or now < prior["eligible_after"]):
                        continue
                priority = issue.get("priority") or 0
                backlog.append((priority if priority > 0 else 99, identifier, issue))
            if backlog:
                backlog.sort(key=lambda item: (item[0], item[1]))
                return repo, backlog[0][2]
        return None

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
        suffix = " (watching for reply)" if expect_reply else ""
        return f"Sent email '{subject}' to {sent['to']} (thread {sent['threadId']}){suffix}."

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
            repo, cached_issue = candidate
            identifier = cached_issue["identifier"]
            self.active = True
            self.active_issue = identifier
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
                eligible_after = (ref_ts + cfg["staleDays"] * 86400.0) if age_days < cfg["staleDays"] else 0.0
                self._record_nudge(identifier, repo, live.get("updatedAt") or "", eligible_after=eligible_after)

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
                if marked_busy:
                    self.runner.chat("system", f"Idle Backlog check for {identifier} failed: {self.last_error}", repo=repo)
                return {"status": "error", "issue": identifier, "error": self.last_error}
            finally:
                if marked_busy:
                    self.app.busy_repos.discard(repo)
                    if self.app.repo_queues.get(repo) and not self.app._manual_pause():
                        self.runner.wake.set()
                self.active = False
                self.active_issue = ""

    async def poll_replies_once(self):
        if not self.gmail.configured():
            return {"status": "unconfigured", "processed": 0}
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
                marked_busy = False
                try:
                    if issue_id:
                        live = await self.linear.issue(issue_id)
                        live_state = live.get("state") or {}
                        if live_state.get("type") in CLOSED_STATES or live_state.get("name") in {"Todo", "In Progress"}:
                            with self.runner.db:
                                self.runner.db.execute(
                                    "UPDATE email_threads SET active=0, updated=? WHERE thread_id=?",
                                    (time.time(), thread_id),
                                )
                            continue
                    reply = await self.gmail.find_reply(thread_id, after_message_id=row["last_message_id"])
                    if not reply:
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
                    self.active = True
                    self.active_issue = issue_id or thread_id
                    self.app.busy_repos.add(repo)
                    marked_busy = True
                    label = f"{issue_id} ({row['subject']})" if issue_id else row["subject"]
                    self.runner.chat("system", f"Email reply from Kian on {label}:\n> {reply['body'][:500]}", repo=repo)
                    prompt = (
                        f"[Gmail Reply Received] Kian replied to your email thread `{thread_id}`"
                        + (f" regarding Linear issue `{issue_id}`" if issue_id else "")
                        + f" (Subject: {row['subject']}):\n\n{redact(reply['body'])}\n\n"
                        "Handle Kian's reply using your normal Symphony tools: "
                        "if he approved or answered your question, save the finalized plan with `symphony.set_plan`, "
                        "move the issue to `Todo` with `symphony.set_issue_state`, and send a short confirmation reply "
                        f"with `symphony.send_email(repo={repo!r}, thread_id={thread_id!r}, expect_reply=False, ...)`. "
                        "If he asked for changes or a follow-up, reply on the same thread with `expect_reply=True`. "
                        "If he declined, leave it in Backlog (or cancel if asked) and confirm briefly with `expect_reply=False`."
                    )
                    await self.app.respond(repo, prompt, (issue_id,) if issue_id else ())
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
