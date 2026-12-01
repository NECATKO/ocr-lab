"""Otomatik dil algılama (`--dil otomatik`): sayfanın metninden tesseract dil dizisi (ör. "tur+ara").

Ana model dilden bağımsız okur; dili yalnız tesseract'a (satır kutuları, sarı işaret, aranabilir PDF katmanı) söylemek
gerekir. Önce harflerin yazı sistemleri sayılır (Latin, Arap, Kiril, Yunan, İbrani); Latin metinde dil, sık geçen
kelimelerden ve dile özgü harflerden puanlanır. Yalnız kurulu tesseract dilleri seçilir; kurulu olmayan gerekli
diller ayrıca bildirilir (uyarı ve kurulum komutu için). Baskın yazı sisteminin dili başa gelir.
"""
import os
import re
import subprocess
import unicodedata
from collections import Counter
from functools import lru_cache

AUTO = "otomatik"
VERSION = 3                  # algılama kuralı değişince önbellek kimliği de değişsin
MIN_SCRIPT_LETTERS = 15      # bir yazı sisteminin sayılması için gereken harf sayısı (tek tük gürültü sayılmaz)
MIN_SCRIPT_SHARE = 0.01

# yazı sistemi → (o sistemin varsayılan dili, Latin dışı sistemler için aday diller)
SCRIPT_LANGS = {"arap": ("ara", ("ara", "fas")), "kiril": ("rus", ("rus", "ukr", "bul", "srp")),
                "yunan": ("ell", ("ell",)), "ibrani": ("heb", ("heb",))}
LATIN_DEFAULT = "tur"

_STOPWORDS = {
    "tur": "ve bir bu da de ile için olarak gibi daha çok olan ama ki ne o şu her en sonra kadar mi mı değil",
    "eng": "the and of to in is that for it with as was on be by this are from at or which have an not",
    "deu": "der die und das den ist nicht mit sich auf dem des ein eine zu von im auch es für sie",
    "fra": "le la les et des est une dans du que pour qui pas sur au avec il ne ce sont par",
    "ita": "il di che la per non una sono della del con gli le si nel alla anche come più",
    "spa": "el la de que los las del por con una para es su al lo se como más pero",
    "lat": "et in est non ad cum quod qui ut sed per esse sunt enim ab quae autem vel",
}
_STOPSETS = {lang: frozenset(words.split()) for lang, words in _STOPWORDS.items()}
# Dile özgü harfler; Türkçede de geçenler (ö ü ç â î û) ayırt edici sayılmaz, yoksa Türkçe sayfa Fransızca/Almanca görünür
_SPECIAL = {"tur": "ğışİĞŞ", "deu": "äßÄ", "fra": "éèêàœùô", "spa": "ñ¿¡áíóú", "ita": "àèìòù"}
MIN_STOPWORDS = 3            # bir Latin dilinin seçilmesi için en az bu kadar sık kelime geçmeli
_WORD = re.compile(r"[^\W\d_]+")


def script_of(ch: str) -> str | None:
    """Harfin yazı sistemi (Latin/Arap/Kiril/Yunan/İbrani); harf değilse ya da başka sistemse None."""
    if not ch.isalpha():
        return None
    cp = ord(ch)
    if 0x0600 <= cp <= 0x06FF or 0x0750 <= cp <= 0x077F or 0x08A0 <= cp <= 0x08FF or 0xFB50 <= cp <= 0xFDFF \
            or 0xFE70 <= cp <= 0xFEFF:
        return "arap"
    if cp < 0x0250 or 0x1E00 <= cp <= 0x1EFF:
        return "latin"
    if 0x0400 <= cp <= 0x052F:
        return "kiril"
    if 0x0370 <= cp <= 0x03FF or 0x1F00 <= cp <= 0x1FFF:
        return "yunan"
    if 0x0590 <= cp <= 0x05FF:
        return "ibrani"
    name = unicodedata.name(ch, "")
    return "arap" if name.startswith("ARABIC") else None


def scripts(text: str) -> Counter:
    return Counter(s for ch in text if (s := script_of(ch)))


def latin_languages(text: str) -> list[str]:
    """Latin harfli metnin olası dilleri, puan sırasıyla (ilk sıradakinin en az dörtte biri puanı alanlar)."""
    words = [w.lower() for w in _WORD.findall(text) if all(script_of(c) == "latin" for c in w)]
    hits = Counter()
    for w in words:
        for lang, stops in _STOPSETS.items():
            if w in stops:
                hits[lang] += 1
    score = Counter({lang: n + sum(text.count(c) for c in _SPECIAL.get(lang, "")) // 3 for lang, n in hits.items()})
    chosen = [lang for lang, s in score.most_common() if hits[lang] >= MIN_STOPWORDS]
    if not chosen:
        return [LATIN_DEFAULT]
    top = score[chosen[0]]
    return [lang for lang in chosen if score[lang] >= top / 4]


@lru_cache(maxsize=1)
def installed() -> frozenset[str]:
    """Kurulu tesseract dilleri (osd hariç)."""
    from ocrnow import paths
    try:
        out = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=10,
                             env=paths.subprocess_env()).stdout
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(line.strip() for line in out.splitlines()[1:] if line.strip() and line.strip() != "osd")


def detect(text: str, available: frozenset[str] | None = None) -> tuple[str, list[str]]:
    """(tesseract dil dizisi, kurulu olmayan gerekli diller). Metin yoksa ya da hiçbir dil kurulu değilse varsayılan."""
    available = installed() if available is None else available
    counts = scripts(text)
    total = sum(counts.values())
    wanted: list[str] = []
    for script, n in counts.most_common():
        if n < MIN_SCRIPT_LETTERS or n < total * MIN_SCRIPT_SHARE:
            continue
        if script == "latin":
            wanted += latin_languages(text)
        else:
            default, candidates = SCRIPT_LANGS[script]
            have = [c for c in candidates if c in available]
            wanted.append(have[0] if have else default)
    if not wanted:
        wanted = [LATIN_DEFAULT]
    wanted = list(dict.fromkeys(wanted))
    usable = [lang for lang in wanted if lang in available]
    missing = [lang for lang in wanted if lang not in available]
    if not usable:
        usable = [default_lang(available)]
    return "+".join(usable), missing


def default_lang(available: frozenset[str] | None = None) -> str:
    """Metin olmadan okunacak dil: TESS_LANG (kuruluysa), yoksa kurulu ilk dil."""
    available = installed() if available is None else available
    want = os.environ.get("TESS_LANG", LATIN_DEFAULT)
    if not available or all(p in available for p in want.split("+")):
        return want
    return sorted(available)[0]


def all_installed(available: frozenset[str] | None = None) -> str:
    """Metin ipucu olmayan okuma için (tesseract motorunun kendisi): kurulu bütün diller, Türkçe başta."""
    available = installed() if available is None else available
    order = [LATIN_DEFAULT, "eng"] + sorted(available)
    langs = [lang for lang in dict.fromkeys(order) if lang in available]
    return "+".join(langs) or default_lang(available)


RTL_LANGS = frozenset({"ara", "fas", "urd", "heb", "yid", "uig", "pus", "snd"})


def split_directions(lang: str) -> tuple[str, str]:
    """"tur+ara" → ("tur", "ara"): soldan sağa ve sağdan sola dillerin ayrı dizileri (biri boş olabilir)."""
    parts = lang.split("+")
    return ("+".join(p for p in parts if p not in RTL_LANGS), "+".join(p for p in parts if p in RTL_LANGS))


def install_hint(missing: list[str]) -> str:
    return "sudo apt install -y " + " ".join(f"tesseract-ocr-{lang}" for lang in missing)
