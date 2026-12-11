"""Tailscale phone voice-intake service powered by Antigravity and Linear MCP."""

import asyncio
import base64
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import urllib.error
from urllib.parse import urlsplit
import urllib.request
from uuid import uuid4

from .runner import WORKER_MODEL


ASSETS = Path(__file__).resolve().parent
LINEAR_MCP_URL = "https://mcp.linear.app/mcp"
INTAKE_TIMEOUT_SECONDS = 180
HISTORY_LIMIT = 50
RECENT_CONTEXT_COUNT = 5
RECENT_CONTEXT_AGE_SECONDS = 3600
RECENT_CONTEXT_MAX_CHARS = 1500
NTFY_TIMEOUT_SECONDS = 5
SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,128}\Z")
JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.I)
HTTP_SHORTCUTS_VERSION = 90
HTTP_SHORTCUTS_CATEGORY_ID = "c8f43b10-9a1e-4b2c-8d11-1a2b3c4d5e01"
HTTP_SHORTCUTS_SHORTCUT_ID = "a7e29d44-5c3f-4a8e-9b21-2b3c4d5e6f02"
HTTP_SHORTCUTS_TEXT_VAR_ID = "3f5f8d88-61a8-4f4c-98c0-6e9e8b9b6a01"
HTTP_SHORTCUTS_SESSION_VAR_ID = "4a8c1f2e-7b3d-4e91-a210-3c4d5e6f7a02"
HTTP_SHORTCUTS_QUESTION_VAR_ID = "9b2e6d14-8c5a-4f73-b421-4d5e6f7a8b03"
HTTP_SHORTCUTS_PAYLOAD_VAR_ID = "6d1e9a40-3c7b-4f82-9e54-5e6f7a8b9c05"
HTTP_SHORTCUTS_TOKEN_VAR_ID = "8c4d7e12-1b9a-4f3e-a765-9f8e7d6c5b04"
HTTP_SHORTCUTS_PREPARE_JS = (
    'const text = getVariable("symphony_intake_text");\n'
    'if (!text || !text.trim()) { abort(); }\n'
    'const body = { text };\n'
    'const sessionId = getVariable("symphony_intake_session");\n'
    'if (sessionId) body.sessionId = sessionId;\n'
    'const question = getVariable("symphony_intake_question");\n'
    'if (question) body.question = question;\n'
    'setVariable("symphony_intake_payload", JSON.stringify(body));'
)
HTTP_SHORTCUTS_SUCCESS_JS = (
    'const data = JSON.parse(response.body);\n'
    'if (data.status === "needs_reply" && data.sessionId && data.question) {\n'
    '  const answer = prompt(data.question, "", { multiline: true });\n'
    '  if (answer && answer.trim()) {\n'
    '    enqueueShortcut("Linear Dictation", {\n'
    '      symphony_intake_text: answer,\n'
    '      symphony_intake_session: data.sessionId,\n'
    '      symphony_intake_question: data.question,\n'
    '    });\n'
    '  }\n'
    '} else if (data.url) {\n'
    '  if (confirm((data.summary || "Updated Linear") + "\\n\\nOpen in Linear?")) {\n'
    '    openUrl(data.url);\n'
    '  }\n'
    '} else {\n'
    '  showDialog(data.summary || "Updated Linear", "Linear Dictation");\n'
    '}'
)
FALLBACK_VOCABULARY = ("Clusterfork", "Symphony", "Guaranine", "KLEVER", "Codeview", "BioCadence", "Hex")
ISSUE_METADATA_POLICY = """Every Symphony Linear issue, including agent-created and follow-up issues,
must have an explicit priority (1 Urgent, 2 High, 3 Normal, or 4 Low) and an
estimate from its team's configured estimate scale. No priority (0) and a
missing estimate are incomplete. Choose values from the issue's urgency, scope,
complexity and verification work; preserve priorities and estimates already
supplied by the user. An explicit zero estimate is valid only when the team
allows it and the scope justifies it. Fill missing fields autonomously before
implementation; missing metadata alone never requires human review.
"""


@dataclass(frozen=True)
class IntakeAgentResult:
    text: str
    session_id: str | None
    notifications: tuple[dict, ...]
    reply_question: str | None = None
    error: str | None = None
    usage: tuple[tuple[int | None, int | None, int | None, float | None], ...] = ()


def linear_url(value):
    if not isinstance(value, str) or any(ord(char) <= 32 for char in value):
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.netloc == "linear.app" and bool(
        re.fullmatch(r"/[^/]+/(?:issue|project)/[^/]+(?:/[^?#]*)?", parsed.path)
    )


def http_shortcuts_export(origin, *, require_token=False):
    """Build an importable Android HTTP Request Shortcuts (v90) JSON payload."""
    cleaned = (origin or "").strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("Invalid Symphony origin for HTTP Shortcuts export.")

    headers = [{"key": "X-Symphony", "value": "1"}]
    variables = [
        {
            "id": HTTP_SHORTCUTS_TEXT_VAR_ID,
            "key": "symphony_intake_text",
            "type": "text",
            "title": "Linear Dictation",
            "message": "Dictate or type your Linear request",
            "isMultiline": True,
            "isShareText": True,
            "rememberValue": False,
        },
        {
            "id": HTTP_SHORTCUTS_SESSION_VAR_ID,
            "key": "symphony_intake_session",
            "type": "constant",
            "value": "",
        },
        {
            "id": HTTP_SHORTCUTS_QUESTION_VAR_ID,
            "key": "symphony_intake_question",
            "type": "constant",
            "value": "",
        },
        {
            "id": HTTP_SHORTCUTS_PAYLOAD_VAR_ID,
            "key": "symphony_intake_payload",
            "type": "constant",
            "value": "",
            "isExcludeValueFromExport": True,
        },
    ]
    if require_token:
        headers.append({
            "key": "Authorization",
            "value": f"Bearer {{{{{HTTP_SHORTCUTS_TOKEN_VAR_ID}}}}}",
        })
        variables.append({
            "id": HTTP_SHORTCUTS_TOKEN_VAR_ID,
            "key": "symphony_intake_token",
            "type": "constant",
            "value": "",
            "isSecret": True,
            "isExcludeValueFromExport": True,
        })

    return {
        "version": HTTP_SHORTCUTS_VERSION,
        "compatibilityVersion": HTTP_SHORTCUTS_VERSION,
        "categories": [
            {
                "id": HTTP_SHORTCUTS_CATEGORY_ID,
                "name": "Symphony",
                "layoutType": "linear_list",
                "shortcuts": [
                    {
                        "id": HTTP_SHORTCUTS_SHORTCUT_ID,
                        "executionType": "app",
                        "name": "Linear Dictation",
                        "description": "Dictate a Linear issue into Symphony over Tailscale",
                        "iconName": "flat_color_rocket",
                        "method": "POST",
                        "url": f"{cleaned}/api/intake",
                        "requestBodyType": "custom_text",
                        "contentType": "application/json",
                        "bodyContent": f"{{{{{HTTP_SHORTCUTS_PAYLOAD_VAR_ID}}}}}",
                        "timeout": INTAKE_TIMEOUT_SECONDS * 1000,
                        "launcherShortcut": True,
                        "quickSettingsTileShortcut": True,
                        "runInForegroundService": True,
                        "headers": headers,
                        "responseHandling": {
                            "uiType": "dialog",
                            "successOutput": "none",
                            "failureOutput": "detailed",
                        },
                        "codeOnPrepare": HTTP_SHORTCUTS_PREPARE_JS,
                        "codeOnSuccess": HTTP_SHORTCUTS_SUCCESS_JS,
                    },
                ],
            },
        ],
        "variables": variables,
    }


def _write_private_json(path, payload):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", prefix=f".{path.name}-",
                            dir=path.parent, delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            os.chmod(temp_path, 0o600)
            json.dump(payload, temp, ensure_ascii=False, indent=2)
            temp.write("\n")
            temp.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def parse_intake_response(text, *, session_id=None, usage=(), error=None):
    raw_text = text.decode("utf-8", errors="replace") if isinstance(text, (bytes, bytearray)) else str(text or "")
    clean_session = session_id if (isinstance(session_id, str) and SESSION_ID_RE.fullmatch(session_id)) else None
    if error:
        return IntakeAgentResult(raw_text, clean_session, (), None, error, tuple(usage))
    payload = None
    fenced = JSON_FENCE_RE.findall(raw_text)
    for candidate in reversed(fenced):
        with suppress(ValueError):
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                payload = parsed
                break
    if payload is None:
        stripped = raw_text.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            with suppress(ValueError):
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    payload = parsed
    if payload is None:
        return IntakeAgentResult(
            raw_text, clean_session, (), None,
            "Antigravity finished without returning a structured JSON result.", tuple(usage),
        )
    reply_question = None
    question = payload.get("question")
    if isinstance(question, str) and question.strip():
        reply_question = question.strip()
    notifications = []
    for item in payload.get("issues") or ():
        if not isinstance(item, dict):
            continue
        if linear_url(item.get("url")):
            notifications.append(item)
        else:
            error = error or "Antigravity supplied an invalid Linear notification URL."
    message = str(payload.get("message") or raw_text).strip()
    return IntakeAgentResult(message, clean_session, tuple(notifications), reply_question, error, tuple(usage))


def _ntfy_header_value(value):
    cleaned = " ".join(str(value or "").splitlines()).strip()[:200]
    if cleaned.isascii():
        return cleaned
    encoded = base64.b64encode(cleaned.encode("utf-8")).decode("ascii")
    return f"=?UTF-8?B?{encoded}?="


def _push_ntfy_sync(url, token, title, body, click_url=""):
    headers = {
        "Content-Type": "text/plain; charset=utf-8",
        "Title": _ntfy_header_value(title),
    }
    if click_url:
        headers["Click"] = click_url
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=body.encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=NTFY_TIMEOUT_SECONDS) as response:
        response.read(256)


class IntakeService:
    """Handle phone voice-to-Linear requests using Antigravity and Linear MCP."""

    def __init__(self, root, runner, linear_token_getter, coordinator=None):
        self.runner = runner
        self._linear_token = linear_token_getter
        self.coordinator = coordinator
        self.root = Path(root) / "intake"
        self.workspace = self.root / "workspace"

    def _prepare_workspace(self, linear_token):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for sub in ("workspace", "home"):
            (self.root / sub).mkdir(mode=0o700, parents=True, exist_ok=True)
        intake_home = self.root / "home"
        mcp_path = intake_home / ".gemini" / "config" / "mcp_config.json"
        _write_private_json(mcp_path, {
            "mcpServers": {
                "linear": {
                    "serverUrl": LINEAR_MCP_URL,
                    "headers": {"Authorization": f"Bearer {linear_token}"},
                },
            },
        })
        if self.coordinator is not None:
            token_src = getattr(self.coordinator, "token_path", None)
            if token_src is not None and token_src.exists():
                token_dst = intake_home / ".gemini" / "antigravity-cli" / token_src.name
                token_dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not (token_dst.is_symlink() and token_dst.resolve() == token_src.resolve()):
                    with suppress(OSError):
                        token_dst.unlink(missing_ok=True)
                        token_dst.symlink_to(token_src.resolve())

    def _intake_env(self, linear_token):
        env = self.runner.worker_env()
        intake_home = self.root / "home"
        env["HOME"] = str(intake_home)
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={intake_home}/.no-dbus"
        env["PWD"] = str(self.workspace)
        env["LINEAR_API_KEY"] = linear_token
        return env

    def load_history(self, limit=HISTORY_LIMIT):
        path = self.root / "history.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        return [entry for entry in data[:limit] if isinstance(entry, dict)]

    def record_history(self, request_id, transcript, suggested_project, notifications):
        entry = {
            "id": request_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "transcript": transcript,
            "suggested_project": suggested_project,
            "issues": list(notifications),
        }
        existing = [item for item in self.load_history(HISTORY_LIMIT) if item.get("id") != request_id]
        with suppress(OSError):
            _write_private_json(self.root / "history.json", [entry, *existing][:HISTORY_LIMIT])

    def recent_context(self, exclude_id="", now=None):
        current = now or datetime.now(timezone.utc)
        selected = []
        for entry in self.load_history(HISTORY_LIMIT):
            if exclude_id and entry.get("id") == exclude_id:
                continue
            raw_time = entry.get("created_at")
            if not isinstance(raw_time, str):
                continue
            try:
                moment = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
            except ValueError:
                continue
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            age = (current - moment).total_seconds()
            if age < -60 or age > RECENT_CONTEXT_AGE_SECONDS:
                continue
            excerpt = " ".join(str(entry.get("transcript") or "").split())
            if not excerpt:
                continue
            if len(excerpt) > 220:
                excerpt = excerpt[:217] + "..."
            issues = [
                f"{item.get('title') or ''} ({item.get('url') or ''})".strip()
                for item in (entry.get("issues") or ())
                if isinstance(item, dict) and (item.get("title") or item.get("url"))
            ]
            line = f"- {excerpt}" + (f" [-> {', '.join(issues)}]" if issues else "")
            selected.append(line)
            if len(selected) >= RECENT_CONTEXT_COUNT:
                break
        lines, total = [], 0
        for line in reversed(selected):
            if total + len(line) + 1 > RECENT_CONTEXT_MAX_CHARS:
                continue
            lines.append(line)
            total += len(line) + 1
        return "\n".join(lines)

    def vocabulary_hints(self):
        vocab_path = self.runner.repo_dir("kianbahasadri/clusterfork") / "hex/vocabulary.json"
        entries = None
        if vocab_path.is_file():
            with suppress(OSError, ValueError):
                parsed = json.loads(vocab_path.read_text(encoding="utf-8"))
                if isinstance(parsed, list):
                    entries = parsed
        aliases, terms = [], []
        if entries:
            for entry in entries:
                if isinstance(entry, str) and entry.strip():
                    terms.append(entry.strip())
                elif isinstance(entry, dict) and isinstance(entry.get("term"), str) and entry["term"].strip():
                    term = entry["term"].strip()
                    sounds = [item.strip() for item in (entry.get("sounds_like") or ())
                              if isinstance(item, str) and item.strip()]
                    if sounds:
                        aliases.append(f"- {term} (may be transcribed as: {', '.join(sounds)})")
                    else:
                        terms.append(term)
        else:
            terms.extend(FALLBACK_VOCABULARY)
        lines = list(aliases)
        if terms:
            lines.append(f"- Terms: {', '.join(terms)}")
        return "\n".join(lines)

    def build_prompt(self, request_id, transcript, *, project=None, question=None, session_id=None):
        lines = []
        if not session_id:
            lines.append((ASSETS / "linear-agent.md").read_text(encoding="utf-8").strip())
            lines.append("")
        lines += [
            ISSUE_METADATA_POLICY,
            f"Local date: {date.today().isoformat()}",
            f"Hex request: {request_id}",
            "Foreground window: Android HTTP Shortcuts",
        ]
        if project:
            lines.append(f"Suggested project (non-binding hint): {project}")
        recent = self.recent_context(exclude_id=request_id)
        if recent:
            lines += [
                "\nRecent prior Hex requests (background reference context only; "
                "do not re-create or re-edit them unless explicitly asked):",
                recent,
            ]
        vocab = self.vocabulary_hints()
        if vocab:
            lines += [
                "\nHex vocabulary (spelling and speech-to-text reference only; "
                "use only when context clearly shows the speaker meant that term):",
                vocab,
            ]
        lines += [
            "\nLoad the current projects, their summaries and descriptions through Linear MCP before choosing a project.",
            "Use the project catalog already in this session when continuing a reply, refreshing it if needed.",
        ]
        if session_id and question:
            lines += ["\nFollow-up question", question, "Follow-up answer", transcript]
        else:
            lines += ["\nVerbatim transcript", transcript]
        lines += [
            "\nEnd your response with a single ```json fenced block matching one of these shapes:",
            '- Completed: {"status": "completed", "message": "brief summary", "issues": [{"title": "Created KIAN-123", "issueTitle": "...", "message": "...", "url": "https://linear.app/..."}]}',
            '- Needs clarification: {"status": "needs_reply", "question": "one specific question", "issues": []}',
        ]
        return "\n".join(lines)

    async def _run_intake(self, prompt, env, *, model, session_id=None):
        if self.coordinator is None:
            return IntakeAgentResult("", session_id, (), error="Antigravity coordinator is unavailable.")
        try:
            raw = await self.coordinator.run_text_prompt(
                prompt,
                model=model,
                timeout=INTAKE_TIMEOUT_SECONDS,
                cwd=self.workspace,
                env=env,
                conv_id=session_id or "",
            )
        except TimeoutError:
            return IntakeAgentResult(
                "", session_id, (), error=f"Voice intake timed out after {INTAKE_TIMEOUT_SECONDS} seconds.",
            )
        except (OSError, RuntimeError, ValueError) as error:
            return IntakeAgentResult("", session_id, (), error=str(error) or "Antigravity voice intake failed.")
        usage_dict = (raw or {}).get("usage")
        usage = ()
        if isinstance(usage_dict, dict):
            usage = ((
                usage_dict.get("input_tokens"),
                usage_dict.get("output_tokens"),
                usage_dict.get("total_tokens"),
                None,
            ),)
        return parse_intake_response(
            (raw or {}).get("text") or "",
            session_id=(raw or {}).get("conversation_id") or session_id,
            usage=usage,
        )

    async def _maybe_notify_ntfy(self, title, body, click_url=""):
        ntfy_url = (os.environ.get("SYMPHONY_NTFY_URL") or "").strip()
        if not ntfy_url:
            return
        token = (os.environ.get("SYMPHONY_NTFY_TOKEN") or "").strip()
        with suppress(OSError, ValueError, urllib.error.URLError):
            await asyncio.to_thread(_push_ntfy_sync, ntfy_url, token, title, body, click_url)

    async def submit(self, text, *, project=None, session_id=None, question=None):
        linear_token = (self._linear_token() or "").strip()
        if not linear_token:
            raise ValueError("Linear credentials are not configured on Symphony.")
        if self.coordinator is None or not getattr(self.coordinator, "account", ""):
            raise ValueError("Sign in to Antigravity in Symphony Config before using voice intake.")
        self._prepare_workspace(linear_token)
        request_id = str(uuid4())
        model = os.environ.get("SYMPHONY_INTAKE_MODEL") or self.runner.tier_model("tier1") or WORKER_MODEL
        prompt = self.build_prompt(
            request_id,
            text,
            project=project,
            question=question,
            session_id=session_id,
        )
        env = self._intake_env(linear_token)
        result = await self._run_intake(prompt, env, model=model, session_id=session_id)
        for inp, out, total, cost in result.usage:
            self.runner.record_token_usage(
                "intake", "", model,
                input_tokens=inp, output_tokens=out, total_tokens=total, cost_usd=cost,
            )
        if result.error:
            raise RuntimeError(result.error)
        if not result.notifications and not result.reply_question:
            raise RuntimeError("Antigravity finished without confirming a Linear result.")
        if result.notifications:
            self.record_history(request_id, text, project, result.notifications)

        first_url = result.notifications[0]["url"] if result.notifications else ""
        if result.reply_question:
            summary = f"Needs reply: {result.reply_question}"
            await self._maybe_notify_ntfy("Linear dictation needs a reply", result.reply_question, first_url)
            return {
                "ok": True,
                "status": "needs_reply",
                "requestId": request_id,
                "sessionId": result.session_id,
                "summary": summary,
                "question": result.reply_question,
                "url": first_url,
                "issues": list(result.notifications),
            }

        parts = []
        for item in result.notifications:
            label = item.get("title") or "Updated Linear"
            issue_title = item.get("issueTitle")
            parts.append(f"{label}: {issue_title}" if issue_title else label)
        summary = " · ".join(parts)
        ntfy_body = "\n".join(
            f"{item.get('title', 'Linear')}: {item.get('issueTitle') or item.get('message', '')} — {item.get('url', '')}"
            for item in result.notifications
        )
        await self._maybe_notify_ntfy(result.notifications[0].get("title", "Linear dictation"), ntfy_body, first_url)
        return {
            "ok": True,
            "status": "completed",
            "requestId": request_id,
            "sessionId": result.session_id,
            "summary": summary,
            "message": result.text,
            "url": first_url,
            "issues": list(result.notifications),
        }
