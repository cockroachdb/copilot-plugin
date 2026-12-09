#!/usr/bin/env python3
"""Pre-execution SQL validation for CockroachDB.
Blocks dangerous patterns before they reach the database.
Receives JSON on stdin from a PreToolUse hook.

Output is written so both hook contracts understand it:
- GitHub Copilot CLI reads a top-level ``permissionDecision`` (and
  ``additionalContext`` for guidance).
- VS Code Copilot and Claude Code read ``hookSpecificOutput`` (and
  ``systemMessage``).
Emitting both keeps this one script working across all three surfaces.

OpenAI Codex rejects any top-level key it does not know (its hook output
schema uses deny_unknown_fields), so the Codex hooks.json passes ``--codex``
and this script then emits only the Codex shape.
"""

import json
import re
import sys

CODEX = "--codex" in sys.argv[1:]


IDENT_START = r"[A-Za-z_\x80-\U0010ffff]"
IDENT_CHARS = r"A-Za-z_0-9\x80-\U0010ffff"
# An identifier may contain '$'. A dollar-quote tag may use the same characters
# except '$' itself. Consume whole identifiers before considering another opener.
SQL_TOKEN = re.compile(
    rf"""--[^\n]* | /\* | [eEb]' | ["'] | \$(?:{IDENT_START}[{IDENT_CHARS}]*)?\$
       | {IDENT_START}[{IDENT_CHARS}$]* | [0-9]+ | [ \t\r\f\n]+ | .""",
    re.VERBOSE | re.DOTALL,
)
COMMENT_DELIMITER = re.compile(r"/\*|\*/")
CONTINUED_STRING = re.compile(r"[ \t\r\f]*\n[ \t\r\f\n]*'")


def deny(reason):
    hook_output = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }
    if CODEX:
        payload = {"hookSpecificOutput": hook_output}
    else:
        payload = {
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
            "hookSpecificOutput": hook_output,
        }
    json.dump(payload, sys.stdout)
    sys.exit(0)


def warn(message):
    if CODEX:
        payload = {
            "systemMessage": message,
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": message,
            },
        }
    else:
        payload = {"systemMessage": message, "additionalContext": message}
    json.dump(payload, sys.stdout)
    sys.exit(0)


def block_comment_end(sql, pos):
    depth = 1
    for delimiter in COMMENT_DELIMITER.finditer(sql, pos):
        depth += 1 if delimiter.group() == "/*" else -1
        if depth == 0:
            return delimiter.end()
    return len(sql)


def quoted_end(sql, pos, opener):
    quote = opener[-1]
    # CockroachDB gives E'...', e'...' and lowercase b'...' backslash escapes.
    escapes = len(opener) == 2
    while pos < len(sql):
        char = sql[pos]
        pos += 1
        if escapes and char == "\\":
            pos += 1
        elif char == quote:
            if sql.startswith(quote, pos):
                pos += 1
                continue
            # A newline can join another literal to the same escape string.
            if escapes:
                continuation = CONTINUED_STRING.match(sql, pos)
                if continuation:
                    pos = continuation.end()
                    continue
            break
    return min(pos, len(sql))


def executable_sql(sql):
    """Keep SQL code and statement boundaries, masking comments and quoted tokens."""
    parts = []
    pos = 0
    while pos < len(sql):
        match = SQL_TOKEN.match(sql, pos)
        token = match.group()
        pos = match.end()
        if token == "/*":
            end = block_comment_end(sql, pos)
            parts.append("\n" if sql.find("\n", pos, end) != -1 else " ")
            pos = end
        elif token.startswith("--"):
            parts.append(" ")
        elif token in ("'", '"', "E'", "e'", "b'"):
            pos = quoted_end(sql, pos, token)
            parts.append("?")
        elif len(token) >= 2 and token.startswith("$") and token.endswith("$"):
            close = sql.find(token, pos)
            pos = len(sql) if close == -1 else close + len(token)
            parts.append("?")
        elif "$" in token or not token.isascii():
            # Such an identifier cannot be one of the ASCII policy keywords.
            parts.append("?")
        else:
            parts.append(token.upper())
    return "".join(parts)


def main():
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError):
        sys.exit(0)

    if not isinstance(data, dict):
        sys.exit(0)

    # tool_input (Codex / VS Code / Claude) or toolArgs (Copilot CLI camelCase,
    # which can arrive as a JSON string)
    tool_input = (
        data.get("tool_input") or data.get("toolInput") or data.get("toolArgs") or {}
    )
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except json.JSONDecodeError:
            sys.exit(0)
    if not isinstance(tool_input, dict):
        sys.exit(0)
    sql = tool_input.get("sql", "") or tool_input.get("statement", "")
    if not isinstance(sql, str) or not sql:
        sys.exit(0)

    sql_upper = executable_sql(sql)

    if re.search(r"\bDROP\s+DATABASE\b", sql_upper):
        deny("DROP DATABASE is blocked by CockroachDB plugin safety hook. "
             "Use DROP TABLE for individual tables instead.")

    if re.search(r"(?:^|[;\n])[ \t\r\f]*TRUNCATE\b(?!\s*\()", sql_upper):
        deny("TRUNCATE is blocked by CockroachDB plugin safety hook. "
             "Use DELETE with a WHERE clause for targeted row removal.")

    if re.search(r"\b(SERIAL|BIGSERIAL)\b", sql_upper):
        warn("WARNING: SERIAL/BIGSERIAL creates sequential IDs that cause write "
             "hotspots in CockroachDB. Use UUID with gen_random_uuid() instead: "
             "id UUID PRIMARY KEY DEFAULT gen_random_uuid()")

    ddl_count = len(re.findall(
        r"\b(CREATE|ALTER|DROP)\s+(TABLE|INDEX|VIEW|SEQUENCE|TYPE|SCHEMA)\b",
        sql_upper
    ))
    if ddl_count > 1:
        warn("WARNING: Multiple DDL statements detected. CockroachDB supports "
             "only one DDL per transaction. Split into separate statements or "
             "use SET autocommit_before_ddl = true.")

    sys.exit(0)


if __name__ == "__main__":
    main()
