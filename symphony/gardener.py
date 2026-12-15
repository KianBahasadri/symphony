"""Idle Backlog nudge timer + klever.lol Mail (in-cluster Stalwart JMAP) bridge for the coordinator."""

import asyncio
import base64
from contextlib import suppress
from datetime import datetime, timezone
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
from stat import S_ISREG
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import traceback
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from uuid import uuid4

import mistune

from .execution import redact, register_secrets, write_private_text
from .preview import VIDEO_LIMIT, VIDEO_NAME
from .runner import open_blockers
from .services import CLOSED_STATES, ISSUE_ID, command, has_label, has_preview_label


MAIL_JMAP_BASE_URL = "http://stalwart.mail.svc.cluster.local:8080"
MAIL_AUTHSERV_ID = "mail.klever.lol"
MAIL_NET_TIMEOUT = 15
MAIL_CONFIG_NAME = "symphony-mail.json"
JMAP_USING_MAIL = ("urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail")
JMAP_USING_SEND = (
    "urn:ietf:params:jmap:core",
    "urn:ietf:params:jmap:mail",
    "urn:ietf:params:jmap:submission",
)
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
RESEARCH_RE = re.compile(
    r"\b(research|investigate|investigation|compare|comparison|evaluate|evaluation|"
    r"choose\s+a|feasibility|spike|architecture\s+decision|study|audit|recommend(?:ation)?|survey)\b",
    re.I,
)
RESEARCH_INDEX_DOCS = {"README.md", "docs/README.md", "AGENTS.md", "CLAUDE.md"}
RESEARCH_EMAIL_MAX_CHARS = 24_000
EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
TAG_RE = re.compile(r"<[^>]+>")
QUOTED_SPLIT_RE = re.compile(r"^\s*On .+wrote:\s*$", re.I)
DKIM_PASS_RE = re.compile(r"\bdkim=pass\b", re.I)
DKIM_DOMAIN_RE = re.compile(r"\bheader\.d=([a-z0-9.-]+)", re.I)

_EMAIL_MD = mistune.create_markdown(escape=True, plugins=["table", "strikethrough", "task_lists", "url"])
_HTML_FRAGMENT_RE = re.compile(
    r"</(?:p|div|h[1-6]|ul|ol|li|strong|em|b|i|a|code|pre|blockquote|table)>|"
    r"<(?:p|div|h[1-6]|ul|ol|table)(?:\s[^>]*)?>|<a\s[^>]*\bhref\s*=|<hr(?:\s[^>]*)?/?>",
    re.I,
)
_BARE_AUTOLINK_RE = re.compile(
    r"(<(?:code|pre|a)\b[^>]*>.*?</(?:code|pre|a)>)|<(https?://[^\s<>]+)>|(<[^>]+>)",
    re.I | re.S,
)
_VOID_HTML_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr",
}
_UNSAFE_HTML_TAGS = {"script", "iframe", "object", "embed", "style"}
_EMAIL_TAG_STYLES = {
    "h1": "margin:20px 0 10px;font-size:20px;font-weight:600;line-height:1.3;",
    "h2": "margin:18px 0 8px;font-size:17px;font-weight:600;line-height:1.35;",
    "h3": "margin:16px 0 6px;font-size:15px;font-weight:600;line-height:1.4;",
    "h4": "margin:14px 0 6px;font-size:15px;font-weight:600;line-height:1.4;",
    "p": "margin:0 0 12px;",
    "ul": "margin:0 0 12px;padding-left:22px;",
    "ol": "margin:0 0 12px;padding-left:22px;",
    "li": "margin:4px 0;",
    "hr": "border:0;border-top:1px solid #d0d7de;margin:18px 0;",
    "blockquote": "margin:0 0 12px;padding:4px 0 4px 12px;border-left:3px solid #d0d7de;color:#59636e;",
    "pre": (
        "margin:0 0 12px;padding:12px 14px;background:rgba(127,127,127,0.1);border-radius:6px;"
        "overflow-x:auto;font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;"
        "font-size:13px;line-height:1.45;"
    ),
    "code": (
        "font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;font-size:0.9em;"
        "background:rgba(127,127,127,0.12);padding:2px 5px;border-radius:4px;"
    ),
    "table": "border-collapse:collapse;margin:0 0 12px;font-size:14px;",
    "th": "border:1px solid #d0d7de;padding:6px 10px;text-align:left;font-weight:600;",
    "td": "border:1px solid #d0d7de;padding:6px 10px;text-align:left;",
}


class _EmailHTMLStyler(HTMLParser):
    """Sanitize and add email-client-safe inline styles to an HTML fragment."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.in_pre = 0
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _UNSAFE_HTML_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag == "pre":
            self.in_pre += 1
        clean_attrs = []
        inline_style = ""
        for key, value in attrs:
            name = key.lower()
            if name.startswith("on"):
                continue
            val = "" if value is None else str(value)
            if name in {"href", "src"} and val.strip().lower().startswith(("javascript:", "vbscript:", "data:text/html")):
                continue
            if name == "style":
                inline_style = val.strip()
            else:
                clean_attrs.append((name, val))
        default_style = _EMAIL_TAG_STYLES.get(tag, "")
        if tag == "code" and self.in_pre:
            default_style = "font-family:inherit;font-size:inherit;background:none;padding:0;"
        merged = f"{default_style}{inline_style}".strip()
        if merged:
            clean_attrs.append(("style", merged))
        attr_str = "".join(f' {name}="{html.escape(val, quote=True)}"' for name, val in clean_attrs)
        self.out.append(f"<{tag}{attr_str}>")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        lowered = tag.lower()
        if not self.skip_depth and lowered not in _VOID_HTML_TAGS:
            self.out.append(f"</{lowered}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _UNSAFE_HTML_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth or tag in _VOID_HTML_TAGS:
            return
        if tag == "pre":
            self.in_pre = max(0, self.in_pre - 1)
        self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.skip_depth:
            self.out.append(html.escape(data, quote=False))


class _EmailTextExtractor(HTMLParser):
    """Convert rendered email HTML into clean plain text without Markdown syntax."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.list_stack = []
        self.in_pre = False
        self.skip_depth = 0
        self.link_href = None
        self.link_start = 0

    def _newline(self, count=1):
        text = "".join(self.parts)
        trailing = len(text) - len(text.rstrip("\n"))
        if trailing < count:
            self.parts.append("\n" * (count - trailing))

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in {"script", "style", "head"}:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "table"}:
            if self.parts:
                self._newline(2)
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "hr":
            if self.parts:
                self._newline(2)
        elif tag == "pre":
            if self.parts:
                self._newline(2)
            self.in_pre = True
        elif tag in {"ul", "ol"}:
            if self.parts:
                self._newline(1 if self.list_stack else 2)
            self.list_stack.append([tag, 0])
        elif tag == "li":
            self._newline(1)
            indent = "  " * max(0, len(self.list_stack) - 1)
            if self.list_stack and self.list_stack[-1][0] == "ol":
                self.list_stack[-1][1] += 1
                self.parts.append(f"{indent}{self.list_stack[-1][1]}. ")
            else:
                self.parts.append(f"{indent}• ")
        elif tag == "tr":
            if self.parts:
                self._newline(1)
        elif tag in {"td", "th"}:
            if self.parts and not self.parts[-1].endswith(("\n", " | ")):
                self.parts.append(" | ")
        elif tag == "a":
            self.link_href = (dict(attrs).get("href") or "").strip()
            self.link_start = len(self.parts)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in {"script", "style", "head"}:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if tag == "pre":
            self.in_pre = False
            self._newline(2)
        elif tag in {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "table"}:
            self._newline(2)
        elif tag in {"ul", "ol"}:
            if self.list_stack:
                self.list_stack.pop()
            self._newline(2 if not self.list_stack else 1)
        elif tag == "a":
            href = self.link_href
            self.link_href = None
            if href and href.startswith(("http://", "https://", "mailto:")):
                label = "".join(self.parts[self.link_start:]).strip()
                if not label:
                    self.parts.append(href)
                elif href not in label:
                    self.parts.append(f" ({href})")

    def handle_data(self, data):
        if self.skip_depth:
            return
        if self.in_pre:
            self.parts.append(data)
            return
        cleaned = re.sub(r"[ \t\r\n]+", " ", data)
        if cleaned == " " and (not self.parts or self.parts[-1].endswith(("\n", " "))):
            return
        self.parts.append(cleaned)


def _replace_bare_autolinks(raw_html):
    def _sub(match):
        if match.group(2):
            url = match.group(2)
            escaped = html.escape(url, quote=True)
            return f'<a href="{escaped}">{html.escape(url)}</a>'
        return match.group(0)

    return _BARE_AUTOLINK_RE.sub(_sub, raw_html)


def _wrap_email_html(fragment):
    styler = _EmailHTMLStyler()
    styler.feed(fragment)
    styler.close()
    styled = "".join(styler.out).strip()
    return (
        "<!doctype html>\n"
        "<html>\n"
        '<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>\n'
        "<body style=\"margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
        'font-size:15px;line-height:1.55;">\n'
        '<div style="max-width:680px;margin:0 auto;padding:16px 20px;">\n'
        f"{styled}\n"
        "</div>\n"
        "</body>\n"
        "</html>"
    )


def _html_to_text(raw_html):
    extractor = _EmailTextExtractor()
    extractor.feed(raw_html)
    extractor.close()
    text = "".join(extractor.parts)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def format_email_bodies(body, *, html_body=None):
    """Return (plain_text, full_html) for an outbound email, converting Markdown if present."""
    if html_body is not None:
        fragment = _replace_bare_autolinks(str(html_body))
    else:
        raw = str(body or "").strip()
        if _HTML_FRAGMENT_RE.search(raw):
            fragment = _replace_bare_autolinks(raw)
        else:
            fragment = _EMAIL_MD(raw)
    full_html = _wrap_email_html(fragment)
    plain_text = _html_to_text(full_html)
    return plain_text, full_html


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


def _is_sensitive_issue(issue):
    blob = f"{issue.get('title') or ''}\n{issue.get('description') or ''}"
    return bool(SENSITIVE_RE.search(blob))


def _is_research_issue(issue, *, has_topic_doc=False):
    title = str(issue.get("title") or "")
    if RESEARCH_RE.search(title):
        return True
    if has_topic_doc:
        desc = str(issue.get("description") or "").split("## Proposed Plan", 1)[0][:800]
        if RESEARCH_RE.search(desc):
            return True
    return False


def _can_autofix_issue(issue, *, allow_autofix):
    est = issue.get("estimate")
    return (
        allow_autofix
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


def _find_ffmpeg():
    found = shutil.which("ffmpeg")
    if found:
        return found
    for root in (Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "/opt/playwright-browsers"),):
        if root.is_dir():
            for candidate in sorted(root.glob("ffmpeg-*/ffmpeg-linux"), reverse=True):
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate)
    return ""


def _extract_preview_frames(video_path, *, max_frames=3):
    """Best-effort extract up to max_frames PNG keyframes from a preview WebM for inline email review."""
    ffmpeg = _find_ffmpeg()
    if not ffmpeg or not video_path.is_file():
        return []
    frames = []
    try:
        with TemporaryDirectory(prefix="symphony-preview-frames-") as tmp:
            out_pattern = str(Path(tmp) / "preview-%02d.png")
            subprocess.run(
                [
                    ffmpeg, "-v", "error", "-y", "-i", str(video_path),
                    "-vf", "fps=1/2,scale='min(1280,iw)':-2",
                    "-frames:v", str(max_frames), out_pattern,
                ],
                check=False, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            for idx, path in enumerate(sorted(Path(tmp).glob("preview-*.png"))[:max_frames], start=1):
                raw = path.read_bytes()
                if raw and len(raw) <= REPLY_IMAGE_BYTES:
                    frames.append((f"preview-{idx}.png", "image/png", raw))
    except (OSError, subprocess.SubprocessError):
        return []
    return frames


def _bare_msg_id(raw):
    return str(raw or "").strip().strip("<>").strip()


def _normalize_subject(subject):
    text = str(subject or "").strip()
    while True:
        updated = re.sub(r"^(?:(?:re|fwd|fw)\s*:\s*)+", "", text, flags=re.I).strip()
        if updated == text:
            break
        text = updated
    return re.sub(r"\s+", " ", text).lower()


def _sniff_image_type(raw):
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def _extract_jmap_body(msg):
    values = msg.get("bodyValues") or {}
    for part in msg.get("textBody") or []:
        if not isinstance(part, dict):
            continue
        pid = part.get("partId")
        val = (values.get(pid) or {}).get("value") if pid in values else ""
        if isinstance(val, str) and val.strip():
            return val
    for part in msg.get("htmlBody") or []:
        if not isinstance(part, dict):
            continue
        pid = part.get("partId")
        val = (values.get(pid) or {}).get("value") if pid in values else ""
        if isinstance(val, str) and val.strip():
            return html.unescape(TAG_RE.sub(" ", val)).strip()
    return ""


def _collect_jmap_image_blobs(msg):
    candidates = []
    seen = set()

    def _visit(part):
        if not isinstance(part, dict):
            return
        sub = part.get("subParts")
        if isinstance(sub, list):
            for child in sub:
                _visit(child)
            return
        blob_id = str(part.get("blobId") or "").strip()
        if not blob_id or blob_id in seen:
            return
        ctype = str(part.get("type") or "").lower()
        disposition = str(part.get("disposition") or "").lower()
        if not (ctype.startswith("image/") or disposition in {"attachment", "inline"}):
            return
        if ctype.startswith("text/"):
            return
        size = int(part.get("size") or 0)
        if size > REPLY_IMAGE_BYTES:
            return
        seen.add(blob_id)
        candidates.append((blob_id, size))

    for item in msg.get("attachments") or []:
        _visit(item)
    _visit(msg.get("bodyStructure"))
    return candidates


def verify_reply_sender(msg, *, allowed_senders, local_domain, authserv_id=MAIL_AUTHSERV_ID):
    """Return the verified sender email or None if untrusted/spoofed."""
    senders = msg.get("from") or []
    if len(senders) != 1 or not isinstance(senders[0], dict):
        return None
    sender_email = str(senders[0].get("email") or "").strip().lower()
    if not sender_email or sender_email not in allowed_senders or "@" not in sender_email:
        return None
    sender_domain = sender_email.rsplit("@", 1)[1]
    received = [str(h or "") for h in (msg.get("header:Received:all") or [])]
    via_external_bridge = any("bridge." in h.lower() for h in received)
    if local_domain and sender_domain == local_domain and not via_external_bridge:
        return sender_email
    auth_headers = msg.get("header:Authentication-Results:all") or []
    if not auth_headers:
        return None
    top = re.sub(r"\s+", " ", str(auth_headers[0] or "")).strip().lower()
    if not top.startswith(authserv_id.lower()):
        return None
    for clause in top.split(";")[1:]:
        clause = clause.strip()
        if DKIM_PASS_RE.search(clause):
            d_match = DKIM_DOMAIN_RE.search(clause)
            if d_match:
                dkim_domain = d_match.group(1).rstrip(".")
                if dkim_domain == sender_domain or dkim_domain.endswith("." + sender_domain):
                    return sender_email
    return None


class MailClient:
    """Minimal stdlib JMAP client talking directly to in-cluster Stalwart (klever.lol Mail)."""

    def __init__(self, config_path, *, base_url=None, authserv_id=MAIL_AUTHSERV_ID):
        self.config_path = config_path
        self.base_url = str(base_url or os.environ.get("SYMPHONY_MAIL_URL") or MAIL_JMAP_BASE_URL).rstrip("/")
        self.authserv_id = authserv_id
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
        register_secrets([data.get("password")])

    def status(self):
        data, malformed = self._read_raw()
        if malformed:
            return {"configured": False, "malformed": True, "email": "", "recipient": ""}
        email = str((data or {}).get("email") or "").strip()
        pw = str((data or {}).get("password") or "").strip()
        recipient = str((data or {}).get("recipient") or "").strip()
        return {
            "configured": bool(email and pw and recipient),
            "malformed": False,
            "email": email,
            "recipient": recipient,
        }

    def configured(self):
        return self.status()["configured"]

    def _credentials(self):
        data, malformed = self._read_raw()
        if malformed or not data:
            raise RuntimeError("Email is not configured in Config.")
        email = str(data.get("email") or "").strip()
        pw = str(data.get("password") or "").strip()
        recipient = str(data.get("recipient") or "").strip()
        if not (email and pw and recipient):
            raise RuntimeError("Email is not configured in Config.")
        return {"email": email, "password": pw, "recipient": recipient}

    @staticmethod
    def _auth_header(email, password):
        token = base64.b64encode(f"{email}:{password}".encode("utf-8")).decode("ascii")
        return "Basic " + token

    def _http_json(self, path, email, password, payload=None):
        headers = {
            "Authorization": self._auth_header(email, password),
            "Accept": "application/json",
        }
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        req = Request(self.base_url + path, data=body, headers=headers, method="POST" if body is not None else "GET")
        try:
            with urlopen(req, timeout=MAIL_NET_TIMEOUT) as resp:
                return json.load(resp)
        except HTTPError as error:
            raise RuntimeError(f"Mail server HTTP {error.code}") from None
        except (URLError, OSError, TimeoutError, ValueError) as error:
            raise RuntimeError(f"Mail request failed: {redact(str(error))[:200]}") from None

    def _http_blob(self, account_id, blob_id, email, password, limit):
        url = f"{self.base_url}/jmap/download/{quote(account_id, safe='')}/{quote(blob_id, safe='')}/attachment"
        req = Request(url, headers={"Authorization": self._auth_header(email, password)}, method="GET")
        try:
            with urlopen(req, timeout=MAIL_NET_TIMEOUT) as resp:
                data = resp.read(limit + 1)
                return None if len(data) > limit else data
        except (HTTPError, URLError, OSError, TimeoutError):
            return None

    def _http_upload(self, account_id, data, content_type, email, password):
        url = f"{self.base_url}/jmap/upload/{quote(account_id, safe='')}/"
        req = Request(
            url,
            data=data,
            headers={
                "Authorization": self._auth_header(email, password),
                "Content-Type": content_type,
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=max(MAIL_NET_TIMEOUT, 30)) as resp:
                payload = json.load(resp)
        except HTTPError as error:
            raise RuntimeError(f"Mail attachment upload HTTP {error.code}") from None
        except (URLError, OSError, TimeoutError, ValueError) as error:
            raise RuntimeError(f"Mail attachment upload failed: {redact(str(error))[:200]}") from None
        blob_id = str((payload or {}).get("blobId") or "").strip()
        if not blob_id:
            raise RuntimeError("Mail server uploaded attachment without returning blobId.")
        return blob_id

    def _jmap_call(self, email, password, method_calls, *, using=JMAP_USING_MAIL):
        data = self._http_json("/jmap/", email, password, {"using": list(using), "methodCalls": method_calls})
        responses = data.get("methodResponses") if isinstance(data, dict) else None
        if not isinstance(responses, list):
            raise RuntimeError("Mail server returned malformed JMAP response.")
        for name, body, _call_id in responses:
            if name == "error":
                detail = body.get("description") or body.get("type") or str(body) if isinstance(body, dict) else str(body)
                raise RuntimeError(f"JMAP error: {redact(str(detail))[:200]}")
        return responses

    def _resolve_context(self, email, password):
        session = self._http_json("/jmap/session", email, password)
        primary = (session or {}).get("primaryAccounts") or {}
        account_id = str(primary.get("urn:ietf:params:jmap:mail") or "").strip()
        if not account_id or not primary.get("urn:ietf:params:jmap:submission"):
            raise RuntimeError("Mailbox does not advertise JMAP mail and submission capabilities.")
        responses = self._jmap_call(
            email, password,
            [
                ["Mailbox/get", {"accountId": account_id, "ids": None}, "m1"],
                ["Identity/get", {"accountId": account_id, "ids": None}, "i1"],
            ],
            using=JMAP_USING_SEND,
        )
        mailboxes = {}
        identities = []
        for name, body, _ in responses:
            if name == "Mailbox/get":
                for mb in body.get("list") or []:
                    role = str(mb.get("role") or "").lower()
                    if role and mb.get("id"):
                        mailboxes[role] = mb["id"]
            elif name == "Identity/get":
                identities = body.get("list") or []
        for required in ("inbox", "drafts", "sent"):
            if required not in mailboxes:
                raise RuntimeError(f"Mailbox is missing required {required} folder.")
        identity = next(
            (item for item in identities if str(item.get("email") or "").strip().lower() == email.lower()),
            identities[0] if identities else None,
        )
        if not identity or not identity.get("id"):
            raise RuntimeError("Mailbox has no sending identity.")
        return {
            "account_id": account_id,
            "inbox_id": mailboxes["inbox"],
            "drafts_id": mailboxes["drafts"],
            "sent_id": mailboxes["sent"],
            "identity_id": identity["id"],
        }

    def _verify_sync(self, email, password):
        self._resolve_context(email, password)

    async def save_credentials(self, email, password, recipient):
        clean_email = str(email or "").strip().lower()
        clean_pw = str(password or "").strip()
        clean_recipient = str(recipient or "").strip().lower()
        if not EMAIL_RE.fullmatch(clean_email):
            raise ValueError("Enter a valid mailbox address (e.g. symphony@klever.lol).")
        if len(clean_pw) < 8:
            raise ValueError("Enter the mailbox password (at least 8 characters).")
        if not EMAIL_RE.fullmatch(clean_recipient):
            raise ValueError("Enter a valid recipient email address.")
        register_secrets([clean_pw])
        await asyncio.to_thread(self._verify_sync, clean_email, clean_pw)
        payload = {"email": clean_email, "password": clean_pw, "recipient": clean_recipient}
        write_private_text(self.config_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
        return self.status()

    def clear_credentials(self):
        if self.config_path.exists() or self.config_path.is_symlink():
            self.config_path.unlink()
        return self.status()

    def _send_sync(self, subject, body, *, html_body=None, thread_id="", in_reply_to="", references="", attachments=()):
        creds = self._credentials()
        ctx = self._resolve_context(creds["email"], creds["password"])
        sender_domain = creds["email"].rsplit("@", 1)[1]
        bare_id = f"symphony-{uuid4().hex}@{sender_domain}"
        rfc_id = f"<{bare_id}>"
        text_body, rendered_html = format_email_bodies(body, html_body=html_body)
        email_obj = {
            "mailboxIds": {ctx["drafts_id"]: True},
            "from": [{"name": "Symphony", "email": creds["email"]}],
            "to": [{"email": creds["recipient"]}],
            "subject": subject,
            "messageId": [bare_id],
            f"header:{SYMPHONY_ORIGIN_HEADER}:asText": SYMPHONY_ORIGIN_VALUE,
            "bodyValues": {
                "text": {"value": text_body, "isEncodingProblem": False, "isTruncated": False},
                "html": {"value": rendered_html, "isEncodingProblem": False, "isTruncated": False},
            },
            "textBody": [{"partId": "text", "type": "text/plain"}],
            "htmlBody": [{"partId": "html", "type": "text/html"}],
        }
        uploaded = []
        for filename, content_type, raw_bytes in attachments or ():
            if not raw_bytes:
                continue
            blob_id = self._http_upload(ctx["account_id"], raw_bytes, content_type, creds["email"], creds["password"])
            uploaded.append({
                "blobId": blob_id,
                "type": content_type,
                "name": filename,
                "disposition": "attachment",
            })
        if uploaded:
            email_obj["attachments"] = uploaded
        if in_reply_to:
            in_reply_bare = _bare_msg_id(in_reply_to)
            email_obj["inReplyTo"] = [in_reply_bare]
            ref_ids = list(dict.fromkeys(
                _bare_msg_id(token)
                for chunk in (thread_id, references, in_reply_to)
                if chunk
                for token in str(chunk).split()
                if _bare_msg_id(token)
            ))
            email_obj["references"] = ref_ids
        responses = self._jmap_call(
            creds["email"], creds["password"],
            [
                ["Email/set", {"accountId": ctx["account_id"], "create": {"draft1": email_obj}}, "e1"],
                ["EmailSubmission/set", {
                    "accountId": ctx["account_id"],
                    "create": {
                        "sub1": {
                            "identityId": ctx["identity_id"],
                            "emailId": "#draft1",
                            "envelope": {
                                "mailFrom": {"email": creds["email"]},
                                "rcptTo": [{"email": creds["recipient"]}],
                            },
                        }
                    },
                    "onSuccessUpdateEmail": {
                        "#sub1": {
                            f"mailboxIds/{ctx['drafts_id']}": None,
                            f"mailboxIds/{ctx['sent_id']}": True,
                            "keywords/$draft": None,
                            "keywords/$seen": True,
                        }
                    },
                }, "s1"],
            ],
            using=JMAP_USING_SEND,
        )
        for name, body, _ in responses:
            if name in ("Email/set", "EmailSubmission/set") and body.get("notCreated"):
                raise RuntimeError(f"Mail send rejected ({name}): {redact(str(body['notCreated']))[:200]}")
        return {
            "id": rfc_id,
            "threadId": thread_id or rfc_id,
            "rfcMessageId": rfc_id,
            "to": creds["recipient"],
        }

    async def send(self, subject, body, *, html_body=None, thread_id="", in_reply_to="", references="", attachments=()):
        return await asyncio.to_thread(
            self._send_sync, subject, body,
            html_body=html_body, thread_id=thread_id, in_reply_to=in_reply_to, references=references, attachments=attachments,
        )

    def _find_reply_sync(self, thread_id, *, after_message_id="", subject="", after_ts=0.0):
        creds = self._credentials()
        ctx = self._resolve_context(creds["email"], creds["password"])
        responses = self._jmap_call(
            creds["email"], creds["password"],
            [
                ["Email/query", {
                    "accountId": ctx["account_id"],
                    "filter": {"inMailbox": ctx["inbox_id"]},
                    "sort": [{"property": "receivedAt", "isAscending": False}],
                    "limit": 50,
                }, "q1"],
                ["Email/get", {
                    "accountId": ctx["account_id"],
                    "#ids": {"resultOf": "q1", "name": "Email/query", "path": "/ids"},
                    "properties": [
                        "id", "messageId", "inReplyTo", "references", "from", "subject", "receivedAt",
                        "header:Authentication-Results:all", "header:Received:all",
                        f"header:{SYMPHONY_ORIGIN_HEADER}:asText",
                        "textBody", "htmlBody", "bodyValues", "attachments", "bodyStructure",
                    ],
                    "fetchTextBodyValues": True,
                    "fetchHTMLBodyValues": True,
                    "maxBodyValueBytes": 65536,
                }, "g1"],
            ],
            using=JMAP_USING_MAIL,
        )
        messages = []
        for name, body, _ in responses:
            if name == "Email/get":
                messages = list(reversed(body.get("list") or []))
                break

        thread_bare = _bare_msg_id(thread_id)
        anchor_bare = _bare_msg_id(after_message_id)
        norm_subject = _normalize_subject(subject)
        allowed_senders = {creds["recipient"].lower()}
        local_domain = creds["email"].rsplit("@", 1)[1].lower()

        for msg in messages:
            if str(msg.get(f"header:{SYMPHONY_ORIGIN_HEADER}:asText") or "").strip() == SYMPHONY_ORIGIN_VALUE:
                continue
            msg_ids = [_bare_msg_id(m) for m in (msg.get("messageId") or []) if _bare_msg_id(m)]
            bare_mid = msg_ids[0] if msg_ids else f"jmap-{msg.get('id') or 'unknown'}"
            if anchor_bare and bare_mid == anchor_bare:
                continue
            refs = {
                _bare_msg_id(item)
                for field in ("inReplyTo", "references")
                for item in (msg.get(field) or [])
                if _bare_msg_id(item)
            }
            ref_match = (anchor_bare in refs) if anchor_bare else (bool(thread_bare) and thread_bare in refs)
            if not ref_match:
                msg_ts = _parse_iso_timestamp(msg.get("receivedAt")) or 0.0
                subj_match = bool(norm_subject) and _normalize_subject(msg.get("subject")) == norm_subject
                if not (subj_match and msg_ts > float(after_ts or 0.0)):
                    continue
            verified_from = verify_reply_sender(
                msg, allowed_senders=allowed_senders, local_domain=local_domain, authserv_id=self.authserv_id,
            )
            if not verified_from:
                continue
            body = strip_quoted_reply(_extract_jmap_body(msg))
            images = []
            total_bytes = 0
            for blob_id, _size in _collect_jmap_image_blobs(msg):
                if len(images) >= REPLY_IMAGE_COUNT:
                    break
                raw = self._http_blob(ctx["account_id"], blob_id, creds["email"], creds["password"], REPLY_IMAGE_BYTES)
                if not raw:
                    continue
                detected = _sniff_image_type(raw)
                if not detected or total_bytes + len(raw) > REPLY_IMAGES_BYTES:
                    continue
                mime, ext = detected
                images.append((mime, ext, raw))
                total_bytes += len(raw)
            if not body and not images:
                continue
            rfc_mid = f"<{bare_mid}>"
            return {
                "messageId": rfc_mid,
                "rfcMessageId": rfc_mid,
                "subject": str(msg.get("subject") or ""),
                "from": verified_from,
                "body": body[:8000],
                "images": images,
                "receivedAt": str(msg.get("receivedAt") or ""),
            }
        return None

    async def find_reply(self, thread_id, *, after_message_id="", subject="", after_ts=0.0):
        return await asyncio.to_thread(
            self._find_reply_sync, thread_id,
            after_message_id=after_message_id, subject=subject, after_ts=after_ts,
        )


def build_idle_nudge_prompt(issue, repo, *, age_days, stale_days, allow_autofix, mail_ready):
    labels = [
        str(item.get("name") or "")
        for item in ((issue.get("labels") or {}).get("nodes") if isinstance(issue.get("labels"), dict)
                     else (issue.get("labels") or []))
        if isinstance(item, dict) and item.get("name")
    ]
    est = issue.get("estimate")
    can_autofix = _can_autofix_issue(issue, allow_autofix=allow_autofix)
    can_plan_email = mail_ready and age_days >= stale_days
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
1. Clear, well-scoped issue ({'eligible for auto-dispatch' if can_autofix else 'NOT eligible for auto-dispatch on this issue'}): Kian already created this Linear issue because he wants it built—just make sensible defaults yourself and ship it! NEVER email Kian to bikeshed minor naming, copy, or trivial defaults, and NEVER email just to ask "Reply 'go' to start". Save a crisp `## Proposed Plan` with `symphony.set_plan` (pass `preview=True` for visual/UI work so Symphony emails him the walkthrough before merging) and move it directly to `Todo` with `symphony.set_issue_state` so a worker executes it. Never auto-dispatch billing, credentials, security, destructive/irreversible changes, or genuinely ambiguous work.
2. Genuinely blocked on ONE high-impact product, cost, security, or UX decision ({'Email ready' if mail_ready else 'Email not configured'}): ONLY email if picking the wrong option would waste substantial work or break Kian's expectations—never invent nitpick questions. Call `symphony.send_email` with `repo="{repo}"`, `issue_id="{issue.get('identifier')}"`, subject starting with `[{project_name} · {issue.get('identifier')}]`. Write in plain everyday English (assume Kian does NOT know the code—no file paths, env vars, CLI flags, or model IDs). Format `body` as clean HTML (`<p>`, `<strong>`, `<ol>`/`<ul>`/`<li>`, `<hr>`, `<a href="...">`)—never raw Markdown syntax (`**bold**`, backticks, `---`, `##`, or `<url>` angle brackets):
   - Top section: keep it short and scannable—what matters, one simple question with numbered options, a brief recommendation, and how to reply. If this is visual/UI work (or already has the `Preview` label) and should run as a Preview task, mention that clearly right at the top (e.g. "Preview task — I'll email you walkthrough screenshots and video to approve before merging.") so Kian knows upfront and can opt out if he wants.
   - Below an `<hr>` divider, a `Context` section with: Project ({project_name}), Issue ({issue.get('identifier')} — title), clickable Link (<a href="{issue.get('url') or ''}">...</a>), and a brief plain-English explanation of what the app/issue is trying to do and the background Kian needs to answer.
3. Genuinely underspecified / vague (missing what Kian actually wants, {'eligible to email a plan' if can_plan_email else f'too young ({age_days:.1f}d < {stale_days}d) or Email not configured'}): ONLY use this when the issue truly lacks enough intent to build—never for clear tickets. Inspect the repo, propose concrete direction, and call `symphony.send_email` with `repo="{repo}"`, `issue_id="{issue.get('identifier')}"`, subject starting with `[{project_name} · {issue.get('identifier')}]`. Write in plain everyday English (no file paths or code jargon) and format `body` as clean HTML (`<p>`, `<strong>`, `<ol>`/`<ul>`/`<li>`, `<hr>`, `<a href="...">`)—never raw Markdown syntax:
   - Top section: keep it short and scannable—if visual/UI work, state right at the top that it's a Preview task ("Preview task — I'll email you a walkthrough video and screenshots to approve before anything merges."), then briefly explain the proposed direction and ask what Kian wants adjusted or confirmed.
   - Below an `<hr>` divider, a `Context` section with: Project ({project_name}), Issue ({issue.get('identifier')} — title), clickable Link (<a href="{issue.get('url') or ''}">...</a>), and a brief plain-English explanation of what the app/issue is about and why this direction makes sense.
4. Otherwise (blocked on humans/hardware/secrets, or genuinely vague and younger than {stale_days} days): leave it in Backlog and briefly note why in chat."""


class BacklogGardener:
    """Thin idle-Backlog nudge timer + klever.lol Mail send_email/reply bridge into each repo's coordinator chat."""

    def __init__(self, app):
        self.app = app
        self.runner = app.runner
        self.coordinator = app.coordinator
        self.linear = app.linear
        mail_path = self.coordinator.home_dir / ".gemini" / "antigravity-cli" / MAIL_CONFIG_NAME
        self.mail = MailClient(mail_path)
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
        mail_budget = self.mail.configured() and self._emails_sent_today() < cfg["dailyEmailLimit"]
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
                if not mail_budget and not _can_autofix_issue(issue, allow_autofix=allow_autofix):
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
        """Generic coordinator MCP tool: send or reply to an email thread and track replies for this repo."""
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
        if not self.mail.configured():
            raise ValueError("Email is not configured in Config → Email.")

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

        sent = await self.mail.send(subject, body, thread_id=thread_id, in_reply_to=in_reply_to)
        now = time.time()
        if existing:
            now = max(now, float(existing["updated"] or 0.0) + 1.0)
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

            mail_ready = self.mail.configured() and self._emails_sent_today() < cfg["dailyEmailLimit"]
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
                allow_autofix=cfg["autoFixBugs"], mail_ready=mail_ready,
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
        if not self.mail.configured():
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
                in_preview = False
                try:
                    if issue_id:
                        preview_rows = self.runner.rows(
                            "SELECT phase FROM tasks WHERE issue=?", (issue_id,),
                        )
                        in_preview = bool(preview_rows and preview_rows[0]["phase"] == "preview")
                        live = await self.linear.issue(issue_id)
                        if _is_paused_project(live.get("project")):
                            continue
                        live_state = live.get("state") or {}
                        if live_state.get("type") in CLOSED_STATES or (
                            not in_preview and live_state.get("name") in {"Todo", "In Progress"}
                        ):
                            with self.runner.db:
                                self.runner.db.execute(
                                    "UPDATE email_threads SET active=0, updated=? WHERE thread_id=?",
                                    (time.time(), thread_id),
                                )
                            await self._sync_awaiting_label(issue_id, False, live=live)
                            continue
                    reply = await self.mail.find_reply(
                        thread_id,
                        after_message_id=row["last_message_id"],
                        subject=row["subject"],
                        after_ts=row["updated"],
                    )
                    if not reply:
                        if issue_id and live and not has_label(live, AWAITING_REPLY_LABEL):
                            await self._sync_awaiting_label(issue_id, True, live=live)
                        continue
                    coord_model = self.coordinator.current_model()
                    allowed, quota_reason = self.coordinator.can_run_worker(coord_model, reserve=0)
                    if not allowed:
                        self.last_error = quota_reason
                        break
                    reply_ts = _parse_iso_timestamp(reply.get("receivedAt")) or 0.0
                    updated_ts = max(time.time(), reply_ts)
                    with self.runner.db:
                        self.runner.db.execute(
                            "UPDATE email_threads SET last_message_id=?, rfc_message_id=?, active=0, updated=? WHERE thread_id=?",
                            (reply["messageId"], reply.get("rfcMessageId") or row["rfc_message_id"], updated_ts, thread_id),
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
                    if in_preview:
                        prompt = (
                            f"[Email Reply Received] Kian replied to your Preview walkthrough email on thread `{thread_id}`"
                            + f" regarding Linear issue `{issue_id}` (Subject: {row['subject']}):\n\n{prompt_body}\n\n"
                            f"Note: `{issue_id}` currently has a Preview walkthrough ready for review. "
                            "Handle Kian's reply with `symphony.preview_action`: "
                            f"if he approved it, call `symphony.preview_action(task_id={issue_id!r}, action='approve')` and send a 1-sentence confirmation "
                            f"with `symphony.send_email(repo={repo!r}, thread_id={thread_id!r}, expect_reply=False, ...)`. "
                            f"If he wants changes, call `symphony.preview_action(task_id={issue_id!r}, action='feedback', feedback=...)` with clear technical instructions and confirm in 1 sentence (`expect_reply=False`—Symphony will automatically email him the updated preview once recorded). "
                            f"If he wants to cancel/discard the preview, call `symphony.preview_action(task_id={issue_id!r}, action='discard')` and confirm in 1 sentence (`expect_reply=False`). "
                            "If he asked a question before deciding, answer naturally in plain English on the same thread with `expect_reply=True`."
                        )
                    else:
                        prompt = (
                            f"[Email Reply Received] Kian replied to your email thread `{thread_id}`"
                            + (f" regarding Linear issue `{issue_id}`" if issue_id else "")
                            + f" (Subject: {row['subject']}):\n\n{prompt_body}\n\n"
                            "Handle Kian's reply naturally using your normal Symphony tools: "
                            "if he approved or answered your question, save the finalized technical plan with `symphony.set_plan` "
                            "(pass `preview=True` for visual/UI work or Preview tasks unless Kian asked to skip preview), "
                            "move the issue to `Todo` with `symphony.set_issue_state` (pass `preview=True` for Preview tasks, `preview=False` if Kian opted out), "
                            "and send a brief plain-English confirmation "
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

    async def notify_preview_ready(self, issue_id, *, repo="", revision=""):
        """Email walkthrough screenshots and video when a triaged or emailed Preview task is ready for approval."""
        if not self.mail.configured():
            return False
        email_rows = self.runner.rows(
            "SELECT thread_id, repo, subject, rfc_message_id, updated FROM email_threads WHERE issue=? ORDER BY updated DESC LIMIT 1",
            (issue_id,),
        )
        nudge_rows = [] if email_rows else self.runner.rows(
            "SELECT repo FROM triage_nudges WHERE issue=? LIMIT 1", (issue_id,),
        )
        if not email_rows and not nudge_rows:
            return False
        thread = email_rows[0] if email_rows else None
        target_repo = repo or (thread["repo"] if thread else nudge_rows[0]["repo"])
        try:
            async with asyncio.timeout(45):
                live = await self.linear.issue(issue_id)
                title = (live or {}).get("title") or issue_id
                url = (live or {}).get("url") or ""
                project_name = str(((live or {}).get("project") or {}).get("name") or "").strip() or (target_repo.split("/")[-1] if target_repo else "Symphony")
                video_path = self.runner.artifacts(issue_id) / VIDEO_NAME
                attachments = []
                if video_path.is_file() and not video_path.is_symlink():
                    frames = await asyncio.to_thread(_extract_preview_frames, video_path)
                    attachments.extend(frames)
                    video_bytes = await asyncio.to_thread(video_path.read_bytes)
                    if video_bytes and len(video_bytes) <= VIDEO_LIMIT:
                        attachments.append((f"{issue_id}-preview.webm", "video/webm", video_bytes))
                if thread:
                    subject = thread["subject"] or f"[{project_name} · {issue_id}] Preview ready"
                    if not subject.lower().startswith("re:"):
                        subject = f"Re: {subject}"
                    send_thread_id = thread["thread_id"]
                    send_in_reply_to = thread["rfc_message_id"]
                else:
                    subject = f"[{project_name} · {issue_id}] Preview ready: {title}"[:200]
                    send_thread_id = ""
                    send_in_reply_to = ""
                has_frames = any(ctype == "image/png" for _, ctype, _ in attachments)
                has_video = any(ctype == "video/webm" for _, ctype, _ in attachments)
                media_desc = (
                    "the walkthrough video and preview screenshots" if (has_frames and has_video)
                    else "the walkthrough video" if has_video
                    else "the preview screenshots" if has_frames
                    else "the preview"
                )
                html_parts = [
                    f"<p>Preview is ready for <strong>{html.escape(issue_id)}</strong> ({html.escape(title)}).</p>",
                    f"<p>I attached {html.escape(media_desc)} so you can review how it looks before anything merges to main.</p>",
                    "<p>Reply with:</p>",
                    "<ul>"
                    '<li><strong>"approve"</strong> to merge to main</li>'
                    '<li><strong>"discard"</strong> to cancel</li>'
                    "<li>or any changes you want me to make</li>"
                    "</ul>",
                ]
                if url:
                    safe_url = html.escape(url, quote=True)
                    html_parts.append(f'<p><strong>Linear:</strong> <a href="{safe_url}">{html.escape(url)}</a></p>')
                sent = await self.mail.send(
                    subject,
                    "".join(html_parts),
                    thread_id=send_thread_id,
                    in_reply_to=send_in_reply_to,
                    attachments=attachments,
                )
                now = time.time()
                if thread:
                    now = max(now, float(thread["updated"] or 0.0) + 1.0)
                with self.runner.db:
                    self.runner.db.execute(
                        """INSERT INTO email_threads (
                               thread_id, repo, issue, subject, last_message_id, rfc_message_id, active, sent_at, updated
                           ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                           ON CONFLICT(thread_id) DO UPDATE SET
                               last_message_id=excluded.last_message_id,
                               rfc_message_id=excluded.rfc_message_id,
                               active=1,
                               updated=excluded.updated""",
                        (
                            sent["threadId"], target_repo, issue_id, subject[:300],
                            sent["id"], sent["rfcMessageId"], now, now,
                        ),
                    )
                await self._sync_awaiting_label(issue_id, True, live=live)
            if target_repo:
                self.runner.chat(
                    "system",
                    f"Emailed preview walkthrough ({len(attachments)} attachment{'s' if len(attachments) != 1 else ''}) for {issue_id}.",
                    repo=target_repo,
                )
            return True
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            self.last_error = redact(str(error))[:400]
            return False

    async def _collect_research_docs(self, issue_id, repo, revision):
        docs = []
        if repo and revision:
            repo_path = self.runner.repo_dir(repo)
            if repo_path.is_dir():
                with suppress(RuntimeError, OSError, TimeoutError):
                    changed = (await command(
                        "git", "-C", str(repo_path), "diff-tree", "--no-commit-id", "--name-only", "-r", revision,
                        timeout=15,
                    )).splitlines()
                    md_files = [p.strip() for p in changed if p.strip().lower().endswith(".md")]
                    topic_docs = [p for p in md_files if p not in RESEARCH_INDEX_DOCS]
                    chosen = (topic_docs or md_files)[:3]
                    for rel in chosen:
                        with suppress(RuntimeError, OSError, TimeoutError):
                            content = await command(
                                "git", "-C", str(repo_path), "show", f"{revision}:{rel}",
                                timeout=15,
                            )
                            if content.strip():
                                docs.append((rel, content.strip()))
        if not docs:
            notes = self.runner.artifacts(issue_id) / "notes.md"
            if notes.is_file() and not notes.is_symlink():
                with suppress(OSError, UnicodeError):
                    text = notes.read_text(encoding="utf-8", errors="replace").strip()
                    if text:
                        docs.append(("notes.md", text))
        return docs

    async def _email_research_results(self, issue_id, live, *, target_repo, tier_label, revision, docs):
        if not self.mail.configured():
            return False
        email_rows = self.runner.rows(
            "SELECT thread_id, subject, rfc_message_id FROM email_threads WHERE issue=? ORDER BY updated DESC LIMIT 1",
            (issue_id,),
        )
        title = (live or {}).get("title") or issue_id
        url = (live or {}).get("url") or ""
        project_name = str(((live or {}).get("project") or {}).get("name") or "").strip() or (
            target_repo.split("/")[-1] if target_repo else "Symphony"
        )
        if email_rows:
            thread = email_rows[0]
            subject = thread["subject"] or f"[{project_name} · {issue_id}] Research results: {title}"
            if not subject.lower().startswith("re:"):
                subject = f"Re: {subject}"
            send_thread_id = thread["thread_id"]
            send_in_reply_to = thread["rfc_message_id"]
        else:
            subject = f"[{project_name} · {issue_id}] Research results: {title}"[:200]
            send_thread_id = ""
            send_in_reply_to = ""
        meta_items = []
        if url:
            safe_url = html.escape(url, quote=True)
            meta_items.append(f'<li><strong>Linear:</strong> <a href="{safe_url}">{html.escape(url)}</a></li>')
        if target_repo:
            for rel, _ in docs:
                if rel != "notes.md":
                    doc_url = f"https://github.com/{target_repo}/blob/main/{rel}"
                    meta_items.append(
                        f'<li><strong>Saved doc:</strong> <a href="{html.escape(doc_url, quote=True)}">{html.escape(rel)}</a></li>'
                    )
            if revision:
                commit_url = f"https://github.com/{target_repo}/commit/{revision}"
                meta_items.append(
                    f'<li><strong>Commit:</strong> <a href="{html.escape(commit_url, quote=True)}">{html.escape(revision[:12])}</a></li>'
                )
        sections = [
            f"<p>Research completed for <strong>{html.escape(issue_id)}</strong>: {html.escape(title)} ({html.escape(tier_label)}).</p>"
        ]
        if meta_items:
            sections.append(f"<ul>{''.join(meta_items)}</ul>")
        remaining = RESEARCH_EMAIL_MAX_CHARS
        for rel, content in docs:
            if remaining <= 0:
                break
            chunk = content[:remaining]
            truncated = len(content) > remaining
            sections.append(f"<hr><h2>{html.escape(rel)}</h2>{_EMAIL_MD(chunk)}")
            if truncated:
                sections.append("<p><em>... (truncated — see saved doc link above for full text)</em></p>")
            remaining -= len(chunk)
        await self.mail.send(
            subject,
            "".join(sections),
            thread_id=send_thread_id,
            in_reply_to=send_in_reply_to,
        )
        if target_repo:
            self.runner.chat("system", f"Emailed research results for {issue_id}.", repo=target_repo)
        return True

    async def notify_autonomous_completion(self, issue_id, *, repo="", tier_label="Tier 1", revision=""):
        """Mention the workspace owner in Linear for triaged completions, and email results for research tasks."""
        nudge_rows = self.runner.rows(
            "SELECT repo, notified FROM triage_nudges WHERE issue=?", (issue_id,),
        )
        should_mention = bool(nudge_rows and not nudge_rows[0]["notified"])
        had_email = bool(self.runner.rows("SELECT 1 FROM email_threads WHERE issue=? LIMIT 1", (issue_id,)))
        target_repo = repo or (nudge_rows[0]["repo"] if nudge_rows else "")
        if should_mention:
            with self.runner.db:
                self.runner.db.execute("UPDATE triage_nudges SET notified=1 WHERE issue=?", (issue_id,))
        try:
            async with asyncio.timeout(30):
                live = await self.linear.issue(issue_id)
                did_any = False
                if should_mention:
                    owner_url = await self.linear.owner_profile_url()
                    prefix = f"{owner_url} " if owner_url else ""
                    via = "after your email approval" if had_email else "autonomously via Idle Backlog Triage"
                    lines = [
                        f"{prefix}Shipped this issue {via} ({tier_label}).",
                        "",
                        f"- Repository: `{target_repo}`",
                    ]
                    if revision:
                        lines.append(f"- Commit: `{revision[:12]}`")
                    await self.linear.comment(live["id"], "\n".join(lines))
                    if target_repo:
                        self.runner.chat(
                            "system",
                            f"Posted Linear completion mention for {issue_id} ({tier_label}).",
                            repo=target_repo,
                        )
                    did_any = True
                docs = await self._collect_research_docs(issue_id, target_repo, revision)
                has_topic_doc = any(rel not in RESEARCH_INDEX_DOCS and rel != "notes.md" for rel, _ in docs)
                if _is_research_issue(live, has_topic_doc=has_topic_doc) and docs:
                    if await self._email_research_results(
                        issue_id, live, target_repo=target_repo, tier_label=tier_label, revision=revision, docs=docs,
                    ):
                        did_any = True
                return did_any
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
