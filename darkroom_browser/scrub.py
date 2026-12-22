from __future__ import annotations

import re

REMOVED = "[removed]"
SCRIPT_BODY = re.compile(r"(?is)(<script\b[^>]*>).*?(</script>)")
INPUT_TAG = re.compile(r"""(?is)<input\b(?:"[^"]*"|'[^']*'|[^>"'])*>""")
INPUT_ATTRIBUTE = re.compile(r"""(?s)(?<=[\s"'])([^\s"'>/=]+)(\s*=\s*)("[^"]*"|'[^']*'|[^\s>"']+)""")
KEPT_ON_INPUTS = frozenset(("type", "name", "id", "class", "role", "disabled", "hidden", "readonly", "required", "checked", "autocomplete"))
SECRET_ATTRIBUTE = re.compile(r"(?is)\b((?:data-)?(?:[\w-]*token[\w-]*|[\w-]*secret[\w-]*|[\w-]*cookie[\w-]*|authuser|nonce|csrf[\w-]*|xsrf[\w-]*|sid|ssid|hsid|sapisid|apisid|at|f\.req))\s*=\s*(\"[^\"]*\"|'[^']*')")
META_SECRET = re.compile(r"(?is)(<meta\b[^>]*\b(?:token|csrf|xsrf|secret|nonce|session)[^>]*\bcontent\s*=\s*)(\"[^\"]*\"|'[^']*')")
URL_QUERY = re.compile(r"(https?://[^\s?#\"'<>]+)\?[^\s#\"'<>]*")
RELATIVE_QUERY = re.compile(r"""(=\s*["'](?!https?:)[\w./-]+)\?[^\s#"'<>]*""")
COOKIE_PAIR = re.compile(r"(?i)\b(SID|HSID|SSID|APISID|SAPISID|NID|OSID|__Secure-[\w-]+|__Host-[\w-]+|SIDCC|1P_JAR|AEC)=[^;\s\"'<>]+")
JWT = re.compile(r"\beyJ[\w-]{4,}\.[\w-]+\.[\w-]*")
LONG_OPAQUE = re.compile(r"(?<![\w/.-])[A-Za-z0-9_\-]{40,}(?![\w/.-])")
NOTICE = "<!-- scrubbed by Darkroom: scripts, form values, token-like attributes and query strings removed -->\n"


def scrub_input(found: re.Match[str]) -> str:
    return INPUT_ATTRIBUTE.sub(lambda each: each.group() if each.group(1).lower() in KEPT_ON_INPUTS else f'{each.group(1)}{each.group(2)}"{REMOVED}"', found.group())


def scrub_html(html: str) -> str:
    text = SCRIPT_BODY.sub(rf"\1{REMOVED}\2", html)
    text = INPUT_TAG.sub(scrub_input, text)
    text = SECRET_ATTRIBUTE.sub(rf'\1="{REMOVED}"', text)
    text = META_SECRET.sub(rf'\1"{REMOVED}"', text)
    text = URL_QUERY.sub(rf"\1?{REMOVED}", text)
    text = RELATIVE_QUERY.sub(rf"\1?{REMOVED}", text)
    text = COOKIE_PAIR.sub(rf"\1={REMOVED}", text)
    text = JWT.sub(REMOVED, text)
    text = LONG_OPAQUE.sub(REMOVED, text)
    return NOTICE + text
