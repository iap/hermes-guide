"""Credential redaction for hook and doctor output.

Extracted from checks.py. The regex set and the continuation-aware matcher
are pure functions of their input, so they live here and checks.py re-exports
every name as a facade.
"""

from __future__ import annotations

import re
from bisect import bisect_right

# `AUTH` must not stand alone: a bare `AUTH` word matched `--author` and
# `AUTHOR=Jane Doe`, corrupting the report with no credential involved. But
# dropping it outright also exposed credential-bearing names such as
# `BASIC_AUTH=alice:private-value` and `AUTH_HEADER='Basic ...'` (Greptile
# regression). So keep compound `AUTH` names and exclude the AUTHOR shape.
_CRED_WORDS = (
    r"TOKEN|SECRET|PASSWORD|PASSWD|PWD|API[-_]?KEY|"
    r"ACCESS[-_]?KEY[-_]?ID|CREDENTIAL|"
    r"AUTH(?:ORIZATION|[-_]?(?:TOKEN|KEY|SECRET|BEARER|HEADER|CREDENTIALS?)|S)?"
    r"(?!OR)"
)

# A credential key is a bare name (`API_KEY`), a quoted JSON name
# (`"api_key"`), or an explicit flag (`--api-key`).
# The leading lookbehind anchors a match at the START of a name run. Without it,
# every position inside a long run retried the whole word alternation, which was
# quadratic on a multi-KB token; with it, the run is scanned once and the name
# length stays unbounded (a 65+ char name must still be recognised).
_CRED_KEY = r'(?<![A-Za-z0-9_-])"?[A-Z0-9_-]*(?:' + _CRED_WORDS + r')[A-Z0-9_-]*"?'
# `--user`/`--username` and curl's `--proxy-user` carry HTTP auth too; keep
# them separate so `--user-agent` is not mistaken for a credential flag.
_CRED_FLAG_KEY = (
    r'(?:(?<![\w-])--(?!auth[-_]?(?:mode|type|method)(?:[\s=]|$))[A-Z0-9_-]*(?:' + _CRED_WORDS + r')[A-Z0-9_-]*'
    r'|--(?:proxy-)?user(?:name)?)'
)

# A shell word may concatenate adjacent bare, quoted and escaped segments
# (`top'secret'`, `top\ secret`). Consume every segment but stop at an
# unescaped separator so the next argument is left intact.
# The bare run is ONE character per outer iteration (and the Bearer branch is
# atomic) on purpose: a `(?:[^\s...]+)+` shape lets one long unbroken token be
# partitioned exponentially many ways, which stalled redaction of a 20 KB
# doctor line for tens of seconds.
_CRED_VALUE = (
    r'(?:"(?:(?!\n[ \t]*[\u2717\u26a0])(?:[^"\\]|\\.))*"|\'[^\']*\'|(?>Bearer\s+\S+)|(?:\\.|[^\s,;\'"\\]))+'
)

# Ordinary keys need a real `:` or `=` separator. Requiring it is what stops
# `_CRED_RE` from reading a hook NAME as a credential key: without it,
# `auth-hook PASSWORD="..."` matched `auth-hook` as the key and swallowed only
# the first word of the real value (Greptile regression).
_CRED_RE = re.compile(
    r"(?i)(?P<key>" + _CRED_KEY + r")[ \t]*(?P<sep>[:=])[ \t]*(?P<val>" + _CRED_VALUE + r")"
)

# Flag-style keys (`--api-key ***`, `--user=***`) separate key from value
# with whitespace or `=`.
_CRED_FLAG_RE = re.compile(
    r"(?i)(?P<key>" + _CRED_FLAG_KEY + r")(?:[ \t]*=[ \t]*|[ \t]+)(?P<val>" + _CRED_VALUE + r")"
)

# `-u` is curl's short basic-auth flag, but `python -u` means unbuffered and
# `sort -u` means unique. Mask it only when the value contains the `user:pass`
# separator, so a script path such as `python -u /tmp/hook.py` survives.
_CRED_SHORT_USER_RE = re.compile(
    r"(?i)(?P<key>(?<![\w-])-u)"
    r"(?P<sep>[ \t]*=[ \t]*|[ \t]+|(?=[^\s=]))(?P<val>" + _CRED_VALUE + r")"
)

_BEARER_RE = re.compile(
    # `Authorization: Basic <cred>` / `Authorization: Bearer *** <cred>` — the
    # scheme word and the credential are both dropped; no stray token remains.
    r'(?i)\b(?P<key>Authorization|X-Auth|X-Authorization|Proxy-Authorization)[ \t]*[:=][ \t]*(?:"(?:(?!\n[ \t]*[\u2717\u26a0])(?:[^"\\]|\\.))*"|\'[^\']*\'|(?:[A-Za-z]+\s+)?\S+)'
)
# Standalone bearer credentials (`--oauth2-bearer <jwt>`, `Bearer <token>`) are
# not tied to an Authorization header.
_BEARER_TOKEN_RE = re.compile(
    r'(?i)(?<![\w-])(?:"?Bearer"?|--oauth2-bearer)[ \t]+'
    r'(?P<val>(?:"(?:[^"\\\r\n]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|[^\s"\'])+)'
)
_PROVIDER_KEY_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|sk[-_][A-Za-z0-9_-]{16,})\b")
_URL_CRED_RE = re.compile(r"(?i)\b(?P<scheme>[a-z][a-z0-9+.-]*://)[^/@\s]+@")

# Redaction input budget: a DoS backstop, not a display limit. An over-budget
# stream is replaced by an omission notice instead of being redacted partially:
# a quoted credential that starts inside the prefix but closes past the cut
# would otherwise keep its unmasked beginning.
_REDACT_INPUT_CAP = 32768

_RECORD_MARKERS = "\u2717\u26a0\u2713\u2139"
_RECORD_BOUNDARY_RE = re.compile(r"[ \t]*[" + _RECORD_MARKERS + r"](?=[ \t\r\n]|$)")


def _continuation_spans(text):
    """Spans of backslash-newlines that continue the shell word.

    Quote-aware: a doctor marker at the start of the continuation line is a
    record boundary only when it is outside a quoted credential. A regex
    lookahead cannot know that state, so a password split as
    ``PASSWORD="correct\\`` / ``✗ horse"`` used to stay unfolded and leak the
    tail. Fold inside single/double quotes unconditionally; outside quotes,
    preserve a genuine marker record. Escaped backslash pairs are consumed
    unchanged, matching shell rules.
    """
    spans = []
    quote = None
    i = 0
    length = len(text)
    while i < length:
        char = text[i]
        if char == "\n":
            # A bare newline ends the logical record. Reset quote state so a
            # malformed/unclosed quote in one record cannot swallow a later
            # record's marker as credential text (Qodo finding).
            quote = None
            i += 1
            continue
        if quote is not None:
            if char == "\\":
                if quote == "'" and i + 1 < length and text[i + 1] == "'":
                    # Single quotes have no escapes: the quote closes here.
                    quote = None
                    i += 2
                    continue
                if i + 1 < length and text[i + 1] == "\\":
                    i += 2  # escaped backslash is a literal
                    continue
                if i + 1 < length and text[i + 1] == quote:
                    i += 2  # escaped quote, stays inside the string
                    continue
                j = i + 1
                if j < length and text[j] == "\r":
                    j += 1
                if j < length and text[j] == "\n":
                    spans.append((i, j + 1))
                    i = j + 1
                    continue
                i += 1
                continue
            if char == quote:
                quote = None
            i += 1
            continue
        if char in ("'", '"'):
            quote = char
            i += 1
            continue
        if char == "\\":
            if i + 1 < length and text[i + 1] == "\\":
                i += 2  # escaped backslash is a literal, not a continuation
                continue
            j = i + 1
            if j < length and text[j] == "\r":
                j += 1
            if j < length and text[j] == "\n":
                if _RECORD_BOUNDARY_RE.match(text, j + 1):
                    i = j + 1  # genuine doctor record boundary
                    continue
                spans.append((i, j + 1))
                i = j + 1
                continue
            if i + 1 < length and text[i + 1] not in ("\n", "\r"):
                # Escaped character outside quotes (`\"`, `\'`): the quote is
                # literal and must not open quote state (Qodo finding).
                i += 2
                continue
        i += 1
    return spans


def _redact_hook_matches(pattern, replacement, text):
    """Match logical shell words, replacing only their original source spans.

    A continuation can split a credential key, separator or value. Matching a
    folded view covers each form without changing unrelated doctor evidence.
    Rebuild that view per pass to preserve the existing nested-value ordering.
    """
    if "\\\n" not in text and "\\\r\n" not in text:
        return pattern.sub(replacement, text)

    spans = _continuation_spans(text)
    if not spans:
        return pattern.sub(replacement, text)

    chunks = []
    boundaries = []
    skipped = [0]
    cursor = 0
    for start, end in spans:
        chunks.append(text[cursor:start])
        boundaries.append(start - skipped[-1])
        skipped.append(skipped[-1] + (end - start))
        cursor = end
    chunks.append(text[cursor:])
    logical = "".join(chunks)

    chunks = []
    cursor = 0
    for match in pattern.finditer(logical):
        redacted = replacement(match)
        if redacted == match.group():
            # In particular, python/sort -u are not basic-auth credentials.
            continue
        start = match.start() + skipped[bisect_right(boundaries, match.start())]
        # Map the last matched character, excluding any continuation after it.
        last = match.end() - 1
        end = last + skipped[bisect_right(boundaries, last)] + 1
        chunks.extend((text[cursor:start], redacted))
        cursor = end
    chunks.append(text[cursor:])
    return "".join(chunks)


def _redact_hook_output(text):
    """Strip credential-looking values from `hermes hooks doctor` output.

    The doctor prints configured hook commands, and a command may carry a
    token (`API_KEY=*** `Authorization: Bearer ***`). The report is returned
    into a session that a gateway can deliver to a chat channel, so raw
    stdout cannot be copied through. Hook names, the script path and the
    ✗/⚠ markers are preserved; only the credential VALUE is replaced — never
    the rest of the line.

    The regex set runs over a BOUNDED input (``_REDACT_INPUT_CAP``). An
    over-budget stream is replaced by a fixed omission notice containing no raw
    output: redacting only a prefix could leave a quoted credential's beginning
    unmasked when its closing quote lies past the cut.
    """
    if len(text) > _REDACT_INPUT_CAP:
        return (
            f"[{len(text)} chars of hooks-doctor output omitted: "
            f"over the {_REDACT_INPUT_CAP}-char redaction budget]"
        )
    if not text:
        return text

    def _red(m):
        d = m.groupdict()
        key = d.get("key") or ""
        sep = d.get("sep") or ""
        if not key:
            return m.group(0)
        # Keep the separator's shape: `:` and `=` keep theirs, a whitespace
        # separator becomes a single space so `--api-key***` reads as `--api-key ***`.
        return f"{key}{sep if sep else ' '}***"

    # Flag-style keys FIRST: a quoted flag value may itself contain an
    # assignment or an auth header (`--password "…TOKEN=x"` or
    # `--password "private X-Auth: Bearer abc"`), and masking the whole
    # quoted value first stops the inner rule from consuming part of it and
    # leaving the rest of the password visible (Greptile / CodeRabbit
    # regression). `_BEARER_RE` runs after so an unquoted
    # `Authorization: Bearer <token>` is still masked before `_CRED_RE`.
    text = _redact_hook_matches(_CRED_FLAG_RE, lambda m: f"{m.group('key')} ***", text)
    # Standalone bearer pairs next: the flag rule already masked a quoted value
    # as a whole, so `--password "private Bearer abc"` cannot leak here;
    # an unquoted `"Bearer" <token>` must be masked before `_CRED_RE`
    # consumes the scheme word.
    text = _redact_hook_matches(_BEARER_TOKEN_RE, lambda m: f"{m.group(0).split()[0]} ***", text)
    # Authorization (and common proxy/auth header variants): its value is
    # `scheme credential`, and the generic key rule would otherwise match the
    # header name and leave the token behind.
    text = _redact_hook_matches(_BEARER_RE, lambda m: f"{m.group('key')}=***", text)
    text = _redact_hook_matches(_CRED_RE, _red, text)
    text = _redact_hook_matches(
        _CRED_SHORT_USER_RE,
        lambda m: (
            f"{m.group('key')} ***"
            if ":" in (m.group("val") or "")
            else m.group(0)
        ),
        text,
    )
    text = _redact_hook_matches(_PROVIDER_KEY_RE, lambda m: "***", text)
    text = _redact_hook_matches(_URL_CRED_RE, lambda m: f"{m.group('scheme')}***@", text)
    return text


