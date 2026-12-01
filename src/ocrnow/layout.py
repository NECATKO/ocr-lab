"""Sayfa veri modeli (Page/Block/Line/Mark), JSON'a yazma/okuma ve model çıktısını bloklara çevirme."""
import json
import math
import re
from dataclasses import asdict, dataclass, field

PLAIN_WARNING = "düz metin modu: başlık, dipnot ve sayfa numarası ayrılamadı"
PICTURE_TEXT = "[Görsel]"


@dataclass
class Mark:
    start: int
    end: int
    kind: str  # "belirsiz" | "kesme" (sarı) | "italik" | "kalin" | "ust" (biçim); Block.text içindeki karakter aralığı


@dataclass
class Line:
    start: int
    end: int
    hyphen: bool  # satır sonuna tire EKLENECEK (metinde yok)
    box: tuple[int, int, int, int] | None = None  # (x1, y1, x2, y2) piksel, okunan görüntüde; kurulamadıysa None


@dataclass
class Block:
    category: str
    bbox: tuple[int, int, int, int] | None
    text: str  # boşlukları sadeleştirilmiş tek satır
    lines: list[Line] = field(default_factory=list)
    indent: bool = False
    marks: list[Mark] = field(default_factory=list)


@dataclass
class Page:
    source: str
    index: int
    width: int
    height: int
    engine: str
    mode: str
    blocks: list[Block]
    tess_tsv: str = ""
    tess_tsv_rtl: str = ""  # karışık sayfada yalnız sağdan sola dillerle tesseract okuması (boşsa yok)
    book_page: str | None = None
    book_page_inferred: bool = False
    book_page_side: str | None = None  # "sol" | "orta" | "sag"
    book_page_check: bool = False  # okunan numara kitabın taraf–çiftlik kuralına aykırı: kontrol edilmeli (R25)
    warnings: list[str] = field(default_factory=list)
    failed: bool = False  # sayfa okunamadı (önbelleğe girmez); belgede yer tutucu durur
    needs_review: bool = False  # model okunabilir metin vermedi; gerçek boş sayfa da olabilir
    truncated: bool = False  # model uzunluk sınırına takıldı; kurtarılan metin eksik olabilir


def page_to_json(p: Page) -> str:
    return json.dumps(asdict(p), ensure_ascii=False)


def page_from_json(s: str) -> Page:
    d = json.loads(s)
    blocks = []
    for b in d.pop("blocks"):
        bbox = b.pop("bbox")
        lines = [Line(**{**x, "box": tuple(x["box"]) if x.get("box") is not None else None}) for x in b.pop("lines")]
        marks = [Mark(**x) for x in b.pop("marks")]
        blocks.append(Block(bbox=tuple(bbox) if bbox is not None else None, lines=lines, marks=marks, **b))
    return Page(blocks=blocks, **d)


def smart_resize(h: int, w: int, factor: int = 28, min_pixels: int = 3136,
                 max_pixels: int = 4_000_000) -> tuple[int, int]:
    """Qwen2-VL'nin görüntü yeniden boyutlandırması: modelin gerçekte gördüğü (yükseklik, genişlik)."""
    h_bar, w_bar = round(h / factor) * factor, round(w / factor) * factor
    if h_bar * w_bar > max_pixels:
        beta = math.sqrt(h * w / max_pixels)
        h_bar, w_bar = math.floor(h / beta / factor) * factor, math.floor(w / beta / factor) * factor
    elif h_bar * w_bar < min_pixels:
        beta = math.sqrt(min_pixels / (h * w))
        h_bar, w_bar = math.ceil(h * beta / factor) * factor, math.ceil(w * beta / factor) * factor
    return h_bar, w_bar


# satır başındaki Markdown başlık işareti ("# ", "## "): dots.mocr Title/Section-header'ı böyle yazar
_HEADING = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+")


def _norm(text: object, *, headings: bool = True) -> str:
    """Boşlukları sadeleştirir; metin listesi boşlukla birleştirilir, başka türler boş sayılır.
    headings: satır başındaki Markdown başlık işaretleri kaldırılır (Table'da kapalı: HTML'e dokunulmaz)."""
    if isinstance(text, list):
        text = "\n".join(t for t in text if isinstance(t, str))
    if not isinstance(text, str):
        return ""
    if headings:
        text = _HEADING.sub("", text)
    return " ".join(text.split())


# eşli Markdown vurgusu: *italik*, **kalın**, ***ikisi***; içi boşlukla başlamaz/bitmez, ")"/"]" ile başlamaz,
# "("/"[" ile bitmez ve harf ya da rakam içerir; işaretler bir harfe/rakama yapışık değil (kelime*, 3*4, metin(*)
# gibi yıldızlar dipnot simgesi olabilir: dokunulmaz)
_EMPHASIS = re.compile(r"(?<![\w*])(\*{1,3})(?=[^\s*)\]])((?:(?!\n[ \t]*\n).)+?)(?<=[^\s*(\[])\1(?![\w*])", re.S)
_ALNUM = re.compile(r"[^\W_]")
_EMPHASIS_KINDS = {1: ("italik",), 2: ("kalin",), 3: ("italik", "kalin")}


def _emphasis(text: str) -> tuple[str, list[Mark]]:
    """Eşli vurgu işaretlerini metinden kaldırır, aralıklarını Mark(italik/kalin) olarak verir (iç içe de olur)."""
    out: list[str] = []
    marks: list[Mark] = []
    pos = length = 0
    for m in _EMPHASIS.finditer(text):
        if not _ALNUM.search(m.group(2)):
            continue                      # "(*) … (*)", "*-*": vurgu değil, metinde kalır
        before = text[pos:m.start()]
        inner, inner_marks = _emphasis(m.group(2))
        start = length + len(before)
        marks += [Mark(start, start + len(inner), kind) for kind in _EMPHASIS_KINDS[len(m.group(1))]]
        marks += [Mark(start + x.start, start + x.end, x.kind) for x in inner_marks]
        out += [before, inner]
        length = start + len(inner)
        pos = m.end()
    out.append(text[pos:])
    return "".join(out), sorted(marks, key=lambda x: (x.start, x.end, x.kind))


def strip_emphasis(text: str) -> str:
    """Ölçüm için eşli Markdown işaretlerini kaldırır; iç satır sonlarına ve tek yıldızlara dokunmaz."""
    return _emphasis(text)[0]


_SUP_TAG = re.compile(r"<sup>([^<]+)</sup>", re.I)


def _strip_sup(text: str, existing: list[Mark]) -> tuple[str, list[Mark]]:
    """Eşli <sup>…</sup> etiketlerini metinden kaldırır, aralıklarını Mark(ust) yapar ve mevcut işaretleri kaydırır."""
    matches = list(_SUP_TAG.finditer(text))
    if not matches:
        return text, existing
    out: list[str] = []
    marks: list[Mark] = []
    remap = [0] * (len(text) + 1)
    pos = new_pos = 0
    for m in matches:
        for i in range(pos, m.start()):
            remap[i] = new_pos
            new_pos += 1
        out.append(text[pos:m.start()])
        inner = m.group(1)
        start = new_pos
        for i in range(m.start(), m.start(1)):
            remap[i] = new_pos
        for i in range(m.start(1), m.end(1)):
            remap[i] = new_pos
            new_pos += 1
        for i in range(m.end(1), m.end()):
            remap[i] = new_pos
        out.append(inner)
        marks.append(Mark(start, new_pos, "ust"))
        pos = m.end()
    for i in range(pos, len(text)):
        remap[i] = new_pos
        new_pos += 1
    remap[len(text)] = new_pos
    out.append(text[pos:])
    shifted = [Mark(remap[x.start], remap[x.end], x.kind) for x in existing if remap[x.start] < remap[x.end]]
    return "".join(out), sorted(shifted + marks, key=lambda x: (x.start, x.end, x.kind))


def _text_block(category: str, bbox: tuple[int, int, int, int] | None, text: str) -> Block:
    """Sadeleştirilmiş metinden blok; Markdown vurgu ve <sup> işaretleri biçim işaretine çevrilir (R26).
    Table'ın HTML'ine dokunulmaz (hücredeki yıldız dipnot simgesi olabilir; işaretleri zaten dışa aktarılmaz)."""
    if category == "Table":
        return Block(category, bbox, text)
    text, marks = _emphasis(text)
    text, marks = _strip_sup(text, marks)
    return Block(category, bbox, text, marks=marks)


def _strip_fences(raw: str) -> str:
    s = raw.strip()
    s = re.sub(r"^```[A-Za-z]*\s*", "", s)
    return re.sub(r"\s*```$", "", s).strip()


DEFAULT_RESIZE: tuple[int, int, int] = (28, 3136, 4_000_000)


def _scale_bbox(bbox: object, size: tuple[int, int],
                resize: tuple[int, int, int] | None = DEFAULT_RESIZE) -> tuple[int, int, int, int] | None:
    """Model bbox'ını orijinal piksellere ölçekler (resize None ise bbox zaten orijinal pikseldedir); geçersizse None."""
    if (not isinstance(bbox, (list, tuple)) or len(bbox) != 4
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                       for v in bbox)):
        return None
    w, h = size
    if w <= 0 or h <= 0:
        return None
    x1, y1, x2, y2 = bbox
    if resize is None:
        return (round(x1), round(y1), round(x2), round(y2))
    rh, rw = smart_resize(h, w, *resize)
    return (round(x1 * w / rw), round(y1 * h / rh), round(x2 * w / rw), round(y2 * h / rh))


def _block_from_item(item: object, size: tuple[int, int],
                     resize: tuple[int, int, int] | None = DEFAULT_RESIZE) -> tuple[Block | None, bool]:
    """(blok, bozuk_mu): nesne değilse blok yok; kategori ya da bbox eksik/geçersizse Text/None ile tamamlanır."""
    if not isinstance(item, dict):
        return None, True
    bbox = _scale_bbox(item.get("bbox"), size, resize)
    category = item.get("category")
    bad_category = not isinstance(category, str) or not category
    if bad_category:
        category = "Text"
    bad = bbox is None or bad_category
    if category == "Picture":
        return Block(category, bbox, PICTURE_TEXT), bad
    headings = category != "Table"
    if "text" in item:
        text = _norm(item["text"], headings=headings)
    else:  # "text" yoksa ve kategori dışında tek bir başka metin alanı varsa (ör. "content") o kullanılır
        others = [v for k, v in item.items() if k not in ("bbox", "category") and isinstance(v, str)]
        text = _norm(others[0], headings=headings) if len(others) == 1 else ""
    if category == "Page-footer" and _is_footnote(text):
        category = "Footnote"
    return _text_block(category, bbox, text), bad


# numarayla başlayan, harfle süren cümle: "15 Bk. Âyet 30.", "3) Aynı eser, s. 12", "1024 A.g.e."
_FOOTNOTE = re.compile(r"\d{1,4}[.)]?\s+([^\W\d_].*)")


def _is_footnote(text: str) -> bool:
    """Page-footer bloğu aslında dipnot mu: numara + küçük harf içeren cümle (nokta ile biter ya da virgül/noktalı
    virgül içerir). "412 TEZKİRE", "56 / Yazar Adı", "56 Yazar Adı" gibi sayfa altlıkları dipnot sayılmaz."""
    m = _FOOTNOTE.fullmatch(text)
    if not m or not any(c.islower() for c in m.group(1)):
        return False
    rest = m.group(1)
    return rest.endswith((".", "!", "?", "…", ")")) or any(c in rest for c in ",;:")


_TEXT_KEY = re.compile(r'"text"\s*:\s*"')
_START = re.compile(r'\[\s*(?=\{)|\{\s*(?="(?:bbox|category|text)")')
_NEXT_OBJ = re.compile(r'\{\s*"(?:bbox|category)"')
_FENCE = re.compile(r"```[A-Za-z]*")


def _decode_body(body: str) -> str:
    """JSON dizesinin (kapanış tırnağı olmayan) içeriğini çözer: kaçışlar çözülür, kaçışsız iç tırnaklar metin sayılır,
    yarım kalmış kaçış dışında hiçbir karakter atılmaz."""
    body = re.sub(r"\\u[0-9a-fA-F]{0,3}$", "", body)           # yarım \uXXXX
    if (len(body) - len(body.rstrip("\\"))) % 2:                # yarım kalmış kaçış
        body = body[:-1]
    escaped = re.sub(r'(?s)\\.|"', lambda m: '\\"' if m.group(0) == '"' else m.group(0), body)
    try:
        return json.loads('"' + escaped + '"', strict=False)
    except ValueError:
        return body


def _lenient_object(seg: str, final: bool) -> tuple[dict | None, str]:
    """Bozuk (ör. kaçışsız iç tırnaklı) ya da kesik nesneden bbox/kategori/metni gevşekçe çıkarır.

    seg bir sonraki nesne başlangıcına (final=False) ya da cevabın sonuna (final=True) kadar olan parçadır.
    (nesne ya da None, sondaki metin) döner; "text" değeri olmayan parça (Picture hariç) blok üretmez.
    """
    tail = ""
    if final:
        closes = list(re.finditer(r'"\s*\}\s*\]', seg))
        m = closes[-1] if closes else re.search(r'"\s*\}\s*$', seg)
        if m:
            tail = seg[m.end():]
            seg = seg[:m.start()]
        else:
            seg = re.sub(r'"\s*$', "", seg)
    else:
        m = re.search(r'"\s*\}[\s,\]]*$', seg)
        seg = seg[:m.start()] if m else re.sub(r'"?[\s,]*$', "", seg)
    tm = _TEXT_KEY.search(seg)
    head = seg[:tm.start()] if tm else seg
    obj: dict = {}
    bm = re.search(r'"bbox"\s*:\s*(\[[^\]]*\])', head)
    if bm:
        try:
            obj["bbox"] = json.loads(bm.group(1))
        except ValueError:
            pass
    cm = re.search(r'"category"\s*:\s*"([^"]*)', head)
    if cm:
        obj["category"] = cm.group(1)
    if tm:
        obj["text"] = _decode_body(seg[tm.end():])
    elif not (obj.get("category") == "Picture" and "bbox" in obj):
        return None, tail
    return obj, tail


def _recover(s: str) -> tuple[str, list[object], str]:
    """Geçersiz/kesik/önekli JSON'dan (ön metin, tamamlanmış nesneler, sondaki metin) çıkarır.

    Dizinin dışında kalan metin (önek, kapanıştan sonraki söz) ön/sondaki metne gider. Çözülemeyen bir nesne
    gevşekçe okunur ve bir sonraki nesne başlangıcından devam edilir; JSON bulunamazsa bütün cevap ön metin olur.
    """
    m = _START.search(s)
    if not m:
        return s, [], ""
    prefix, pos = s[:m.start()], m.end() if s[m.start()] == "[" else m.start()
    dec = json.JSONDecoder()
    items: list[object] = []
    while True:
        while pos < len(s) and (s[pos].isspace() or s[pos] == ","):
            pos += 1
        if pos >= len(s):
            return prefix, items, ""
        if s[pos] == "]":
            return prefix, items, s[pos + 1:]
        try:
            obj, pos = dec.raw_decode(s, pos)
        except ValueError:
            if s[pos] == "{":
                nxt = _NEXT_OBJ.search(s, pos + 1)
                lenient, tail = _lenient_object(s[pos:nxt.start() if nxt else len(s)], final=nxt is None)
                if lenient is not None:
                    items.append(lenient)
                if nxt:
                    pos = nxt.start()
                    continue
                return prefix, items, tail
            return prefix, items, _decode_body(s[pos + 1:]) if s[pos] == '"' else s[pos:]
        items.append(obj)


def parse_output(raw: str, layout: bool, size: tuple[int, int], *,
                 resize: tuple[int, int, int] | None = DEFAULT_RESIZE) -> tuple[list[Block], list[str]]:
    """Ham model cevabını bloklara çevirir. size=(genişlik, yükseklik) orijinal görüntünün pikselidir.

    Blok metnindeki eşli Markdown vurgusu (*italik*, **kalın**) kaldırılır, bloğun marks'ına italik/kalin olarak
    yazılır; tek başına yıldız dokunulmadan kalır."""
    if not layout:
        return [_text_block("Text", None, _norm(raw))], [PLAIN_WARNING]
    s = _strip_fences(raw)
    if not s:
        return [], ["model boş yanıt verdi"]
    warnings: list[str] = []
    head = tail = ""
    try:
        data = json.loads(s)
        if data is None:
            data = []
        elif isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise ValueError("liste değil")
        items = data
    except ValueError:
        head, items, tail = _recover(s)
        head, tail = _FENCE.sub("", head), _FENCE.sub("", tail)   # dizinin çevresindeki ```json çitleri
        recovered = sum(isinstance(i, dict) for i in items)
        warnings.append(f"model çıktısı eksik/bozuk JSON: {recovered} blok kurtarıldı")
    blocks: list[Block] = []
    if _norm(head):
        blocks.append(_text_block("Text", None, _norm(head)))
    bad_count = 0
    for item in items:
        block, bad = _block_from_item(item, size, resize)
        bad_count += bad
        if block is not None:
            blocks.append(block)
    if _norm(tail):
        blocks.append(_text_block("Text", None, _norm(tail)))
    if bad_count:
        warnings.append(f"model çıktısında {bad_count} bozuk öğe: eksik alanlar varsayılanla dolduruldu, nesne olmayanlar atlandı")
    return blocks, warnings
