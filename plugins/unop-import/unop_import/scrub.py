"""Find secrets in a file of somebody else, and never let one out.

Two lines of defense: text() looks at each text before it goes into the IR, and data() looks in the complete IR for each secret that text() found, before emit.py writes code from it.
"""

import base64
import binascii
import re
from collections.abc import Mapping
from dataclasses import fields, is_dataclass, replace
from typing import Any
from urllib.parse import quote, unquote

REMOVED = "[REMOVED]"
MIN = 6  # characters. A shorter text is in many usual words
KEYS = re.compile(r"(?:^|[^a-z])(?:pass(?:word|wd|phrase|code)?|pwd|secrets?|tokens?|api[-_ ]?keys?|access[-_ ]?keys?|private[-_ ]?keys?|signing[-_ ]?keys?|auth(?:orization|entication)?|"
                  r"credentials?|cookies?|session[-_ ]?(?:id|key)|bearer|webhook[-_ ]?(?:url|secret)|connection[-_ ]?string|dsn|x[-_]api[-_]key|sig(?:nature)?)(?:$|[^a-z])", re.I)
# A file can have one word of a megabyte. Thus no pattern looks again at a long text for each of its places: a limit, or ++ and *+, which give nothing back.
KNOWN = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\b(?:sk|rk|pk)[-_](?:live|test|proj|ant|or|svcacct|admin)?[-_]?[A-Za-z0-9_-]{16,}"
    r"|\bxox[a-z]-[A-Za-z0-9-]{8,}|\bxapp-[A-Za-z0-9-]{8,}"
    r"|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}|\bgithub_pat_[A-Za-z0-9_]{16,}|\bgl[a-z]{2,6}-[A-Za-z0-9_-]{16,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{12,}|\bAIza[A-Za-z0-9_-]{20,}|\bya29\.[A-Za-z0-9_-]{10,}"
    r"|\beyJ[A-Za-z0-9_-]{8,4000}+\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)?|\bSG\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|\b(?:hf|npm|dop_v1|shpat|shpss|pat|lin_api|ntn|secret|dapi|figd|gsk|xai|tvly|pplx|r8|nvapi|whsec|re)_?[-_]?(?=[A-Za-z0-9_]{20})(?=[A-Za-z0-9_-]{0,200}[0-9])[A-Za-z0-9_]{20,}"
    r"|(?<=/)bot\d{6,}:[A-Za-z0-9_-]{20,}|\b\d{8,10}:AA[A-Za-z0-9_-]{30,}"
    r"|(?<=hooks\.slack\.com/)(?:services|workflows|triggers)/[A-Za-z0-9/_-]+|(?<=/api/webhooks/)\d+/[A-Za-z0-9_-]+"
    r"|(?<=/hooks/catch/)[A-Za-z0-9/]+|(?<=\.webhook\.office\.com/)[^\s\"'<>]+|\b(?:hook\.[a-z0-9.]{0,100}make\.com/|hook\.integromat\.com/)[A-Za-z0-9]{16,}", re.S)
LOGIN = re.compile(r"(?i)\b(bearer|basic|token|apikey|digest|key)(\s+|=)([A-Za-z0-9._~+/=:-]{6,})")
USERINFO = re.compile(r"(?<=://)([^\s/@{}$<>\"']+)@")
PAIR = re.compile(r"""(?ix) (["']?) (?<![A-Za-z0-9_.-]) (?= [A-Za-z0-9_.-]++ \1 \s*+ [=:"'] )  # a complete name before a sign, then a word of a secret after its last dot
    (?= (?:[A-Za-z0-9_-]*+\.)*+ [A-Za-z0-9_-]*? (?:pass(?:word|wd|phrase)?|pwd|secret|token|api[-_]?key|access[-_]?key|private[-_]?key|authorization|credential|sig(?:nature)?|code(?=[^A-Za-z]*=[A-Za-z0-9_%-]{20})) )
    ([A-Za-z0-9_.-]++) \1
    (\s*(?:=|:|=>)\s* | \s+(?=["'])) (?: "([^"\n]{4,})" | '([^'\n]{4,})' | ([^\s"'&;,)}\]]{4,}) )""")
FLAG = re.compile(r"""(?ix) ( (?:^|\s) (?: --(?:pass(?:word)?|token|secret|api-?key|auth(?:-token)?|user) (?:=|\s+) | -[up]\s+ | -p(?=\S{6}) ) ) (?: "([^"\n]+)" | '([^'\n]+)' | (\S+) )""")
DENSE = re.compile(r"(?<![A-Za-z0-9+/_=.-])(?=[A-Za-z0-9+/_-]*[a-z])(?=[A-Za-z0-9+/_-]*[A-Z])(?=(?:[A-Za-z0-9+/_-]*[0-9]){3})[A-Za-z0-9+/_-]{32,}={0,2}(?![A-Za-z0-9+/_=-])|(?<![A-Za-z0-9-])(?=[a-f]*[0-9])(?=[0-9]*[a-f])[0-9a-f]{32,}(?![A-Za-z0-9-])")
VARIABLE = re.compile(r"\$\{?\{?|\{\{|^\s*=|<[A-Za-z_ -]+>|^@|\[REMOVED\]|^\*+$|^(?:true|false|null|none|undefined|example|changeme|string|required|optional|bearer|basic|x+)$|^(?:env|vault|oauth|file)://", re.I)
IDS = re.compile(r"(?:^|_|[a-z])(?:id|ids|uuid|guid|sha|digest|hash|checksum|version|image|integrity|commit)$|^(?:__rl|cached.*|path|filepath)$", re.I)

MADE = {"id", "next", "first", "step", "result", "sources", "op", "kind", "method", "connection", "cases", "answer", "undo", "preset", "secret_ref"}  # fields of the IR that are not data of the source


class Scrubber:
    def __init__(self) -> None:
        self.found: dict[str, None] = {}  # the secrets. Only seal() and data() use them, and nothing prints them
        self.fields: dict[tuple[str, str], str] = {}  # (place, field) -> what replaces it
        self._size, self._forms = 0, re.compile(r"(?!)")  # the pattern of seal(), and the number of secrets in it

    def _take(self, raw: str, where: str, field: str, instead: str = "") -> str:
        if raw.strip() and raw.strip() in REMOVED:  # a part of its own mark, on a second look
            return raw
        for part in {raw, unquote(raw)}:
            if len(part) >= MIN:
                self.found[part] = None
        with_scheme = re.fullmatch(r"(?i)basic\s+([A-Za-z0-9+/=]+)", raw.strip())
        if with_scheme:
            self.found[with_scheme[1]] = None
            try:
                plain = base64.b64decode(with_scheme[1], validate=True).decode()
                self.found |= dict.fromkeys(part for part in (plain, plain.partition(":")[2]) if len(part) >= MIN)
            except (binascii.Error, UnicodeDecodeError):
                pass
        self.fields.setdefault((where, field), instead or REMOVED)
        return instead or REMOVED

    def secret(self, raw: str, where: str, field: str, instead: str = "") -> None:
        """This text is a secret, because of its place. instead: the reference that replaces it."""
        raw = raw.strip()
        login = re.fullmatch(r"(?i)(?:bearer|token|apikey|digest|key)\s+(.+)", raw, re.S)
        if raw and not VARIABLE.search(login[1] if login else raw):
            self._take(login[1] if login else raw, where, field, instead)
            if login:
                self.found[raw] = None
        elif instead:
            self.fields.setdefault((where, field), instead)

    def text(self, raw: str, where: str, field: str = "") -> str:
        """The text without its secrets."""
        if not raw or raw == REMOVED:
            return raw
        if KEYS.search(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", field)) and len(raw) >= 4 and not VARIABLE.search(raw) and " " not in raw.strip() and not IDS.search(field):
            return self._take(raw, where, field)
        name = field or "text"
        raw = KNOWN.sub(lambda match: self._take(match[0], where, name), raw)
        raw = USERINFO.sub(lambda match: self._take(match[1], where, name) + "@" if ":" in match[1] else match[0], raw)
        raw = LOGIN.sub(lambda match: match[0] if VARIABLE.search(match[3]) or match[1].lower() not in ("bearer", "basic") and not re.search(r"\d", match[3])
                        else match[1] + match[2] + self._take(match[3], where, name), raw)

        def pair(match: re.Match[str]) -> str:
            found = match[4] or match[5] or match[6]
            if VARIABLE.search(found) or re.fullmatch(r"[A-Za-z_]+(?:[.\[(].*)?|[\d.]+", found) and not match[4] and not match[5]:  # a name in code, or a number
                return match[0]
            return match[0].replace(found, self._take(found, where, match[2]))

        def flag(match: re.Match[str]) -> str:
            found = match[2] or match[3] or match[4]
            if VARIABLE.search(found) or match[1].strip().rstrip("=") in ("-u", "--user") and ":" not in found or match[1].strip() == "-p" and re.fullmatch(r"[\d:./]+", found):
                return match[0]
            return match[1] + self._take(found, where, match[1].strip().rstrip("="))

        raw = FLAG.sub(flag, PAIR.sub(pair, raw))
        if IDS.search(field):
            return raw
        return DENSE.sub(lambda match: match[0] if re.search(r"(?:sha\d+[:-]|@)$", raw[max(0, match.start() - 20):match.start()]) else self._take(match[0], where, name), raw)

    def tree(self, value: Any, where: str, field: str = "") -> Any:
        """The same JSON without its secrets. A list of {name, value} rows uses the name as the field."""
        if isinstance(value, str):
            return self.text(value, where, field)
        if isinstance(value, Mapping):
            name = next((str(value[key]) for key in ("name", "key", "Name", "Key") if isinstance(value.get(key), str)), "")
            return {self.text(str(key), where): self.tree(item, where, name if key in ("value", "Value", "default", "defaultValue") and name else str(key)) for key, item in value.items()}
        return [self.tree(item, where, field) for item in value] if isinstance(value, list) else value

    def seal(self, output: str) -> str:
        """The text without the secrets that are known now. Never use it for code: a secret can have a part of its syntax, such as the \\ before a quote."""
        if len(self.found) != self._size:
            forms = {form for raw in self.found for form in (raw, quote(raw, safe=""), raw.replace("\\", "\\\\").replace('"', '\\"'), raw.replace("\n", "\\n")) if len(form) >= MIN}
            self._size, self._forms = len(self.found), re.compile("|".join(map(re.escape, sorted(forms, key=lambda form: (-len(form), form)))) or r"(?!)")
        return self._forms.sub(REMOVED, output)

    def data(self, value: Any) -> Any:
        """The same data without these secrets. The names that unop-import made stay, because they connect the steps."""
        if isinstance(value, str):
            return self.seal(value)
        if isinstance(value, Mapping):
            return {self.data(key): self.data(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(map(self.data, value))
        if is_dataclass(value) and not isinstance(value, type):
            return replace(value, **{field.name: self.data(getattr(value, field.name)) for field in fields(value) if field.name not in MADE})
        return value
