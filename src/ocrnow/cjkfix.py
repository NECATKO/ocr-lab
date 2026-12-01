"""Model metnine sızan CJK (Çince/Japonca/Korece) karakterlerini tesseract'ın aynı yerdeki okumasıyla onarır.

dots.mocr Türkçe metinde bazen bir heceyi ya da kelimeyi Çince karakterle yazar: "sev常im" (sevdiğim),
"Resûlullah'ın物质的 okçularındandı" ("ünlü" yerine). Tesseract aynı satırı okuduğu için doğru kelime çoğu kez
elimizdedir. Blok metni kelime düzeyinde tesseract metniyle hizalanır (CJK'lı kelime, kelimeye bitişik CJK dizisi ayrı
kelime sayılır); CJK'lı model kelimesinin karşısına düşen tesseract kelimesi:

- kelimenin içinde CJK varsa (ön + CJK + son): ön ve son eki tutan tesseract kelimesinin ortası CJK'nın yerine geçer;
- yalnız CJK'dan oluşan kelimeyse: karşısındaki (en çok MAX_WORDS) tesseract kelimesi yerine geçer.

Eşleşme kesin değilse dokunulmaz; CJK kalır ve sayfa uyarısı yine yazılır.
"""
import re
from collections.abc import Callable
from difflib import SequenceMatcher

CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿豈-﫿가-힯]+")
MAX_WORDS = 3
_TOKEN = re.compile(r"\S+")
_EDGE = re.compile(r"^[^\w぀-ヿ㐀-䶿一-鿿豈-﫿가-힯]+|"
                   r"[^\w぀-ヿ㐀-䶿一-鿿豈-﫿가-힯]+$")
_SAME = str.maketrans({"’": "'", "‘": "'", "û": "u", "î": "i", "â": "a", "ü": "u"})


def _key(token: str) -> str:
    return _EDGE.sub("", token.replace("İ", "i").replace("I", "ı").lower().translate(_SAME))


def _model_tokens(text: str) -> list[tuple[int, int]]:
    """Model kelimeleri (başlangıç, bitiş); kelimenin başına ya da sonuna bitişik CJK dizisi ayrı kelimedir."""
    out = []
    for m in _TOKEN.finditer(text):
        s, e = m.span()
        parts = [s]
        for c in CJK.finditer(text, s, e):
            if c.start() > s and c.end() == e:          # "Resûlullah'ın物质的"
                parts.append(c.start())
            elif c.start() == s and c.end() < e and not text[c.end()].isalpha():   # "物质的,"
                parts.append(c.end())
        parts.append(e)
        out += [(a, b) for a, b in zip(parts, parts[1:]) if a < b]
    return out


def repairs(text: str, tess_text: str) -> list[tuple[int, int, str]]:
    """Metindeki CJK onarımları: (başlangıç, bitiş, yerine), metin sırasıyla, çakışmasız."""
    if not CJK.search(text):
        return []
    spans = _model_tokens(text)
    tess = tess_text.split()
    if not tess:
        return []
    a = [_key(text[s:e]) for s, e in spans]
    b = [_key(t) for t in tess]
    out = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "replace":
            continue
        for i in range(i1, i2):
            s, e = spans[i]
            word = text[s:e]
            if not (c := CJK.search(word)):
                continue
            if c.start() == 0 and c.end() == len(word):          # yalnız CJK: karşısındaki kelime(ler)
                if i2 - i1 == 1 and 1 <= j2 - j1 <= MAX_WORDS:
                    new = " ".join(_EDGE.sub("", t) for t in tess[j1:j2])
                    lead = " " if s > 0 and not text[s - 1].isspace() else ""      # bitişik yazılmıştı
                    trail = " " if e < len(text) and text[e].isalnum() else ""
                    out.append((s, e, lead + new + trail))
                continue
            head, tail = _key(word[:c.start()]), _key(word[c.end():])
            hits = [t for t in tess[j1:j2] if (k := _key(t)).startswith(head) and k.endswith(tail)
                    and len(k) > len(head) + len(tail)]
            if len(hits) == 1:
                t = _EDGE.sub("", hits[0])
                k = _key(t)
                middle = t[len(head):len(t) - len(tail) if tail else len(t)] if len(k) == len(t) else None
                if middle and not CJK.search(middle):
                    out.append((s + c.start(), s + c.end(), middle))
    return out


def apply(text: str, fixes: list[tuple[int, int, str]]) -> tuple[str, list[tuple[int, int]], Callable[[int], int]]:
    """Onarımları uygular: (yeni metin, yeni metinde onarılan aralıklar, eski konum → yeni konum)."""
    parts, done, pos, shift = [], [], 0, []
    for s, e, new in fixes:
        parts.append(text[pos:s])
        start = sum(map(len, parts))
        parts.append(new)
        done.append((start + len(new) - len(new.lstrip()), start + len(new.rstrip())))
        shift.append((e, len(new) - (e - s), s))
        pos = e
    parts.append(text[pos:])

    def move(i: int) -> int:
        delta = 0
        for end, d, start in shift:
            if i >= end:
                delta += d
            elif i > start:                 # onarılan aralığın içi: yeni aralığın sonuna
                return i + delta + max(d, 0)
        return i + delta
    return "".join(parts), done, move
