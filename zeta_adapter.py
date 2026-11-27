"""Zed Zeta 2.1 -> chat-model adapter.

Zed (provider = open_ai_compatible_api, prompt_format = zeta2_1) POSTs a
Zeta 2.1 prompt to /v1/completions. This server:

  1. parses the Zeta prompt (suffix / related files / edit history / target file
     with <|marker_N|> block markers and <|user_cursor|>),
  2. asks a chat model to predict an edit in the marked regions,
  3. repairs the model output into a strict marker span,
  4. answers with an OpenAI-compatible text completion.

Run:
    ZETA_API_KEY=... python zeta_adapter.py
"""

import json
import os
import re
import time
import traceback
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN_HOST = os.environ.get("ZETA_LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("ZETA_LISTEN_PORT", "8765"))
UPSTREAM = os.environ.get(
    "ZETA_UPSTREAM", "http://192.168.6.233:18080/v1/chat/completions"
)
MODEL = os.environ.get("ZETA_MODEL", "deepseek-flash")
TIMEOUT = float(os.environ.get("ZETA_TIMEOUT", "90"))
TEMPERATURE = float(os.environ.get("ZETA_TEMPERATURE", "0.2"))

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.environ.get("ZETA_LOG_PATH") or os.path.join(HERE, "zeta_adapter.jsonl")

# off  = no request log at all (default)
# meta = timing/outcome/markers only, no code
# full = complete prompts and model output
LOG_LEVEL = os.environ.get("ZETA_LOG", "off").strip().lower()
if LOG_LEVEL in {"1", "true", "on", "yes"}:
    LOG_LEVEL = "full"
if LOG_LEVEL not in {"off", "meta", "full"}:
    LOG_LEVEL = "off"

META_FIELDS = (
    "time",
    "path",
    "prompt_len",
    "requested_max_tokens",
    "is_zeta",
    "is_raw_fim",
    "file",
    "markers",
    "span",
    "outcome",
    "latency_ms",
    "chat_finish",
    "chat_usage",
    "chat_reasoning_len",
    "authorization_present",
    "authorization_injected",
    "error",
)


def load_api_key():
    key = os.environ.get("ZETA_API_KEY", "").strip()
    if key:
        return key
    key_file = os.environ.get("ZETA_API_KEY_FILE", "").strip()
    if key_file:
        with open(os.path.expanduser(key_file), encoding="utf-8") as handle:
            return handle.read().strip()
    return ""


API_KEY = load_api_key()

FIM_SUFFIX = "<[fim-suffix]>"
FIM_PREFIX = "<[fim-prefix]>"
FIM_MIDDLE = "<[fim-middle]>"
CURSOR = "<|user_cursor|>"
END_MARKER = "<[end\u2581of\u2581sentence]>"
MARKER_RE = re.compile(r"<\|marker_(\d+)\|>")
FENCE_RE = re.compile(r"```[A-Za-z0-9_+.-]*[ \t]*\r?\n(.*?)```", re.S)

SYSTEM_PROMPT = """You are Zeta, an IDE next-edit prediction engine.

Predict the next edit based on the code and the developer's last change. It may span multiple editable blocks.

When the developer just renamed a symbol:
1. Infer the old and new names from edit history first. If history is unavailable, use clear evidence such as a definition near the cursor and unresolved references to its old name. Update every editable stale reference that refers to that same symbol, not just the first call. Leave unrelated symbols, strings, and already-correct names unchanged. The definition already uses the new name, so do not require it to be inside the editable span to fix stale references.
2. If the rename shows a reusable naming change (such as adding or removing a prefix or suffix, or changing case style), apply that same change to neighboring symbols of the same kind and role that still use the old convention. One clearly evidenced rename is enough; do not wait for two peers to be renamed. For each peer, edit its definition and all visible references together. Skip that peer if a visible reference or its definition is outside editable regions, or if the new name would collide. Still fix the original symbol's stale references when a peer cannot be safely renamed.
3. Include both kinds of updates in the same prediction when possible. The latest rename determines the direction even when most peers still follow the old convention. For local arithmetic helpers:
   - add -> _add: update all old add references and rename sub, mul, and div to _sub, _mul, and _div in their definitions and references.
   - _add -> add: update all old _add references and rename _sub, _mul, and _div to sub, mul, and div in their definitions and references. Remove exactly one leading underscore; do not suggest adding it back to add.
   Do not rename main or external/library symbols.

Other next edits include fixing call sites after a signature change, updating matching branches or tests, and deleting accidental duplicate definitions while keeping the original. Even without a recent rename, a clear convention shared by two or more peers can justify a consistent rename. Do not invent unrelated identifiers.

The user message contains FILE, CODE (blocks delimited by <|marker_N|>), CODE AFTER CURSOR, RELATED FILES / EDIT HISTORY, and the CURRENT CURSOR BLOCK.

Output rules:
- Output only marker spans that already exist in CODE. The first tag is the start tag of the first changed block; the last tag is the end tag of the last changed block. Keep intervening markers in their original order and copy any unchanged code between the edits verbatim.
- Place <|user_cursor|> on the line where the cursor should land, usually the first changed line.
- Output nothing else: no explanations, no markdown fences, no labels.
- Keep the edit minimal; preserve indentation, style and language.
- To delete an entire marked region, output its distinct start and end tags with nothing between them (for example, <|marker_0|><|marker_1|> if those are the region's tags). If the region also contains code to keep, output that code without the redundant lines.
- If the file is fully consistent and no further edit is needed, repeat the cursor block start tag twice with nothing between."""


def build_zeta_messages(parsed):
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": build_user_message(parsed)},
    ]


def parse_zeta_prompt(prompt):
    """Return a dict describing the Zeta 2.1 prompt, or None."""
    if not prompt.startswith(FIM_SUFFIX):
        return None

    body = prompt[len(FIM_SUFFIX) :]
    prefix_at = body.find(FIM_PREFIX)
    if prefix_at < 0:
        return None

    suffix = body[:prefix_at]
    rest = body[prefix_at + len(FIM_PREFIX) :]
    middle_at = rest.find(FIM_MIDDLE)
    if middle_at >= 0:
        rest = rest[:middle_at]

    sections = []
    for chunk in rest.split("<filename>")[1:]:
        path, sep, content = chunk.partition("\n")
        if not sep:
            content = ""
        sections.append({"path": path.strip(), "content": content})

    if not sections:
        return None

    target = None
    for section in reversed(sections):
        if MARKER_RE.search(section["content"]):
            target = section
            break
    if target is None:
        return None

    content = target["content"]
    tags = [(m.start(), m.end(), int(m.group(1))) for m in MARKER_RE.finditer(content)]
    if len(tags) < 2:
        return None

    cursor_at = content.find(CURSOR)
    if cursor_at >= 0:
        before = [t for t in tags if t[0] <= cursor_at]
        after = [t for t in tags if t[0] > cursor_at]
        if before and after:
            start_tag, end_tag = before[-1], after[0]
        elif len(after) >= 2:
            start_tag, end_tag = after[0], after[1]
        else:
            return None
    else:
        start_tag, end_tag = tags[0], tags[1]

    clean_content = MARKER_RE.sub("", content).replace(CURSOR, "")
    definitions = extract_definitions(clean_content)
    old_body = content[start_tag[1] : end_tag[0]]
    return {
        "path": target["path"],
        "suffix": suffix,
        "content": content,
        "clean_content": clean_content,
        "sections": sections,
        "target": target,
        "start_tag": f"<|marker_{start_tag[2]}|>",
        "end_tag": f"<|marker_{end_tag[2]}|>",
        "start_num": start_tag[2],
        "end_num": end_tag[2],
        "marker_numbers": {t[2] for t in tags},
        "old_body": old_body,
        "definitions": definitions,
        "stale_calls": find_stale_calls(clean_content, definitions),
    }


C_DEF_RE = re.compile(
    r"(?m)^[ \t]*(?:[A-Za-z_][\w \t\*]*?[ \t\*]+)([A-Za-z_]\w*)[ \t]*\([^;{}]*\)[ \t\r\n]*\{"
)
PY_DEF_RE = re.compile(r"(?m)^[ \t]*(?:async[ \t]+)?def[ \t]+([A-Za-z_]\w*)")
JS_DEF_RE = re.compile(
    r"(?m)^[ \t]*(?:export[ \t]+)?(?:async[ \t]+)?function[ \t]+([A-Za-z_]\w*)"
)


def extract_definitions(content):
    names = set()
    for regex in (C_DEF_RE, PY_DEF_RE, JS_DEF_RE):
        names.update(match.group(1) for match in regex.finditer(content))
    return sorted(names)


def find_stale_calls(content, definitions):
    """Find calls to names that are not defined but look like a renamed symbol."""
    known = set(definitions) | KEYWORDS
    found = []
    seen = set()
    for match in IDENT_CALL_RE.finditer(content):
        name = match.group(1)
        if name in known or name in seen:
            continue
        seen.add(name)
        # An exact single-underscore change is stronger evidence than a shared
        # suffix, and also works for short names such as id -> _id.
        prefix_matches = [d for d in definitions if d == "_" + name or name == "_" + d]
        if len(prefix_matches) == 1:
            found.append((name, prefix_matches[0]))
            continue
        candidates = []
        for definition in definitions:
            shared = 0
            for a, b in zip(reversed(definition), reversed(name)):
                if a != b:
                    break
                shared += 1
            if shared >= 3:
                candidates.append(definition)
        if len(candidates) == 1:
            found.append((name, candidates[0]))
    return found


def build_user_message(parsed):
    others = [s for s in parsed["sections"] if s is not parsed["target"]]
    related = "\n\n".join(
        f"--- FILE: {s['path']} ---\n{s['content'].strip()}" for s in others
    )
    suffix = parsed["suffix"].strip("\n")
    definitions = parsed.get("definitions") or []
    stale = parsed.get("stale_calls") or []
    stale_text = ", ".join(f"{old} -> {new}" for old, new in stale)
    return (
        f"FILE: {parsed['path']}\n\n"
        f"CODE (blocks delimited by <|marker_N|>, cursor marked <|user_cursor|>):\n{parsed['content']}\n\n"
        f"SYMBOLS DEFINED IN THIS FILE: {', '.join(definitions) if definitions else '(none)'}\n\n"
        f"POSSIBLE STALE CALLS: {stale_text if stale_text else '(none)'}\n"
        "If these calls are consequences of the developer's last edit, update them in this prediction.\n\n"
        f"CODE AFTER CURSOR:\n{suffix if suffix else '(end of file)'}\n\n"
        f"RELATED FILES / EDIT HISTORY:\n{related if related else '(none)'}\n\n"
        f"CURRENT CURSOR BLOCK: {parsed['start_tag']} .. {parsed['end_tag']}\n"
        "Output the marker span(s) for the next edit now."
    )


def call_chat(messages, max_tokens):
    payload = {
        "model": MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": TEMPERATURE,
        "top_p": 0.9,
        "stream": False,
        # deepseek-flash reasons by default; that would blow up latency.
        "reasoning_effort": "none",
    }
    request = urllib.request.Request(
        UPSTREAM,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {API_KEY}",
        },
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        data = json.load(response)
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    return (
        message.get("content") or "",
        message.get("reasoning_content") or "",
        choice.get("finish_reason"),
        data.get("usage") or {},
    )


FIM_SYSTEM_PROMPT = """You are an IDE code-completion engine. You receive the code before and after the cursor and must output ONLY the code that belongs at the cursor. No explanations, no markdown fences, no repeated surrounding code."""


def parse_raw_fim_prompt(prompt):
    """Handle plain FIM prompts in case Zed routes through its FIM path."""
    for start, end, middle in (
        ("<|fim_prefix|>", "<|fim_suffix|>", "<|fim_middle|>"),
        ("<fim_prefix>", "<fim_suffix>", "<fim_middle>"),
    ):
        if prompt.startswith(start):
            body = prompt[len(start) :]
            end_at = body.find(end)
            if end_at < 0:
                return None
            prefix = body[:end_at]
            suffix = body[end_at + len(end) :]
            middle_at = suffix.find(middle)
            if middle_at >= 0:
                suffix = suffix[:middle_at]
            return prefix, suffix
    return None


def build_fim_messages(prefix, suffix):
    return [
        {"role": "system", "content": FIM_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"CODE BEFORE CURSOR:\n{prefix}\n\n"
                f"CODE AFTER CURSOR:\n{suffix if suffix.strip() else '(end of file)'}\n\n"
                "Output only the code to insert at the cursor."
            ),
        },
    ]


def clean_fim_text(raw):
    text = (raw or "").strip()
    if not text:
        return ""
    text = text.replace(END_MARKER, "")
    if FENCE_RE.search(text):
        text = FENCE_RE.search(text).group(1).strip("\n")
    if CHATTER_RE.match(text):
        return ""
    for token in ("<|fim_middle|>", "<fim_middle>", "<|fim_suffix|>", "<fim_suffix>"):
        at = text.find(token)
        if at >= 0:
            text = text[:at]
    return text.strip("\n")


def normalize_body(body, old_body):
    if not old_body.startswith("\n"):
        body = body.lstrip("\r\n")
    if old_body.endswith("\n") and not body.endswith("\n"):
        body += "\n"
    if not old_body.endswith("\n"):
        body = body.rstrip("\r\n")
    return body


CHATTER_RE = re.compile(
    r"^\s*(here|sure|certainly|the (new|rewritten|revised|updated)|this (code|block)|"
    r"i (have|will)|below|note:)",
    re.I,
)


def span_between(content, start_tag, end_tag):
    start_at = content.find(start_tag)
    if start_at < 0:
        return None
    end_at = content.find(end_tag, start_at + len(start_tag))
    if end_at < 0:
        return None
    return content[start_at + len(start_tag) : end_at]


def inject_cursor(body, old_body):
    if CURSOR in body:
        return body
    old_lines = old_body.splitlines(keepends=True)
    new_lines = body.splitlines(keepends=True)
    index = 0
    while index < min(len(old_lines), len(new_lines)) and old_lines[index] == new_lines[index]:
        index += 1
    if index >= len(new_lines):
        return body
    line = new_lines[index]
    if line.endswith("\r\n"):
        new_lines[index] = line[:-2] + CURSOR + "\r\n"
    elif line.endswith("\n"):
        new_lines[index] = line[:-1] + CURSOR + "\n"
    else:
        new_lines[index] = line + CURSOR
    return "".join(new_lines)


KEYWORDS = {
    "if", "for", "while", "switch", "return", "sizeof", "case", "do", "else",
    "printf", "fprintf", "sprintf", "snprintf", "scanf", "sscanf", "malloc",
    "calloc", "realloc", "free", "memcpy", "memset", "strlen", "strcmp",
    "print", "len", "range", "super", "typeof", "defined",
}
IDENT_CALL_RE = re.compile(r"\b([A-Za-z_]\w*)[ \t]*\(")


def fix_unknown_calls(body, definitions):
    """Prefer an existing definition when the model invents a near-duplicate."""
    known = set(definitions) - KEYWORDS
    # An edited definition can intentionally introduce a new name. Keep the
    # definition and calls to it instead of rewriting them back to the old name.
    edited_definitions = set(extract_definitions(body.replace(CURSOR, "")))

    def replace(match):
        name = match.group(1)
        if name in KEYWORDS or name in known or name in edited_definitions:
            return match.group(0)
        candidates = []
        for definition in known:
            if definition == name:
                continue
            shared = 0
            for a, b in zip(reversed(definition), reversed(name)):
                if a != b:
                    break
                shared += 1
            if shared >= 3:
                candidates.append(definition)
        if len(candidates) == 1:
            return match.group(0).replace(name, candidates[0], 1)
        return match.group(0)

    return IDENT_CALL_RE.sub(replace, body)


def repair_output(raw, parsed):
    """Turn a chat answer into a valid marker span, or return ''."""
    text = (raw or "").strip()
    if not text:
        return ""

    text = text.replace(END_MARKER, "").strip()

    if FENCE_RE.search(text):
        fenced = FENCE_RE.search(text).group(1)
        if MARKER_RE.search(text) is None:
            text = fenced.strip("\n")

    known = parsed["marker_numbers"]
    matches = list(MARKER_RE.finditer(text))

    if len(matches) >= 2:
        first, last = matches[0], matches[-1]
        start_num, end_num = int(first.group(1)), int(last.group(1))

        if start_num == end_num:
            return ""

        if start_num in known and end_num in known and start_num < end_num:
            span_text = text[first.start() : last.end()]
            old_span = span_between(parsed["content"], first.group(0), last.group(0))
            inner = span_text[len(first.group(0)) : -len(last.group(0))]
            has_inner_tags = bool(MARKER_RE.search(inner))

            if not has_inner_tags:
                new_cmp = inner.replace(CURSOR, "").strip()
                if not new_cmp:
                    # Distinct tags around an empty replacement delete the region.
                    if old_span is None or not old_span.replace(CURSOR, "").strip():
                        return ""
                    cursor = CURSOR if CURSOR in inner else ""
                    return f"{first.group(0)}{cursor}{last.group(0)}"
                if old_span is not None and new_cmp == old_span.replace(CURSOR, "").strip():
                    return ""

            if has_inner_tags:
                return span_text

            body = normalize_body(inner, old_span or "")
            if not body.strip():
                return ""
            body = fix_unknown_calls(body, parsed["definitions"])
            body = inject_cursor(body, old_span or "")
            text = f"{first.group(0)}{body}{last.group(0)}"

            if len(body.splitlines()) > 80 or len(body) > 8000:
                return ""
            return text

    # Fallback: no usable span in the answer. Only wrap plain code into the
    # cursor block if the model clearly returned code rather than chatter.
    body = text
    if any(mark in body for mark in ("<filename>", FIM_SUFFIX, FIM_PREFIX, FIM_MIDDLE)):
        return ""
    if MARKER_RE.search(body):
        return ""
    if CHATTER_RE.match(body):
        return ""
    body = re.sub(r"^[ \t]*(START|BEGIN|OUTPUT)[ \t]*\r?\n", "", body)
    body = re.sub(r"\r?\n[ \t]*(END|DONE|STOP)[ \t]*$", "", body)
    body = normalize_body(body, parsed["old_body"])
    body = fix_unknown_calls(body, parsed["definitions"])

    old_cmp = parsed["old_body"].replace(CURSOR, "").strip()
    new_cmp = body.replace(CURSOR, "").strip()
    if not new_cmp or new_cmp == old_cmp:
        return ""
    if len(new_cmp.splitlines()) > 80 or len(new_cmp) > 8000:
        return ""
    return f"{parsed['start_tag']}{body}{parsed['end_tag']}"


def completion_payload(text, usage=None):
    usage = usage or {}
    return {
        "id": str(uuid.uuid4()),
        "object": "text_completion",
        "created": int(time.time()),
        "model": "zeta2.1",
        "choices": [{"text": text, "index": 0, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or 0),
        },
    }


def log_record(record):
    if LOG_LEVEL == "off":
        return
    if LOG_LEVEL == "meta":
        record = {key: record[key] for key in META_FIELDS if key in record}
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/health"):
            self._send_json(
                200,
                {"ok": True, "model": MODEL, "log": LOG_LEVEL},
            )
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        started = time.time()
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length)
        record = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "path": self.path}

        try:
            request = json.loads(raw_body)
        except Exception as exc:  # noqa: BLE001
            record["error"] = f"bad json: {exc}"
            log_record(record)
            self._send_json(400, {"error": "bad json"})
            return

        prompt = request.get("prompt") or ""
        requested_max = int(request.get("max_tokens") or 512)
        max_tokens = max(256, min(requested_max, 1024))

        parsed = parse_zeta_prompt(prompt)
        fim_parts = None if parsed else parse_raw_fim_prompt(prompt)
        record.update(
            {
                "prompt_len": len(prompt),
                "requested_max_tokens": requested_max,
                "is_zeta": parsed is not None,
                "is_raw_fim": fim_parts is not None,
            }
        )

        if parsed is None and fim_parts is not None:
            usage = {}
            try:
                content, reasoning, finish, usage = call_chat(
                    build_fim_messages(*fim_parts), max_tokens
                )
                text = clean_fim_text(content)
                record.update(
                    {
                        "chat_finish": finish,
                        "chat_usage": usage,
                        "chat_content": content,
                        "chat_reasoning_len": len(reasoning),
                        "final_text": text,
                        "outcome": "fim_ok" if text else "fim_no_edit",
                    }
                )
            except Exception as exc:  # noqa: BLE001
                record["error"] = f"{type(exc).__name__}: {exc}"
                record["outcome"] = "error"
                text = ""

            record["latency_ms"] = round((time.time() - started) * 1000)
            log_record(record)
            self._send_json(200, completion_payload(text, usage))
            return

        if parsed is None:
            record["outcome"] = "not_zeta_prompt"
            log_record(record)
            self._send_json(200, completion_payload(""))
            return

        record.update(
            {
                "file": parsed["path"],
                "markers": sorted(parsed["marker_numbers"]),
                "span": [parsed["start_num"], parsed["end_num"]],
                "old_body": parsed["old_body"],
                "full_prompt": prompt,
            }
        )

        try:
            content, reasoning, finish, usage = call_chat(
                build_zeta_messages(parsed), max_tokens
            )
            record.update(
                {
                    "chat_finish": finish,
                    "chat_usage": usage,
                    "chat_content": content,
                    "chat_reasoning_len": len(reasoning),
                }
            )
            text = repair_output(content, parsed)
            record["final_text"] = text
            record["outcome"] = "ok" if text else "no_edit"
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:2000]
            record["error"] = f"upstream {exc.code}: {detail}"
            record["outcome"] = "upstream_error"
            text = ""
        except Exception as exc:  # noqa: BLE001
            record["error"] = f"{type(exc).__name__}: {exc}"
            record["traceback"] = traceback.format_exc()[-2000:]
            record["outcome"] = "error"
            text = ""

        record["latency_ms"] = round((time.time() - started) * 1000)
        log_record(record)
        self._send_json(200, completion_payload(text))


def main():
    if not API_KEY:
        raise SystemExit("ZETA_API_KEY is not set")
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    print(
        f"listening on http://{LISTEN_HOST}:{LISTEN_PORT}/v1/completions "
        f"-> {UPSTREAM} model={MODEL} log={LOG_LEVEL}",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
