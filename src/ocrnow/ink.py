"""Mürekkepten satır ve kelime kutuları: tesseract'ın bulamadığı satırlar için (çoğu kez Arapça paragrafın kısa son
satırı ya da tek satırlık Arapça blok).

Metin modelden gelir; burada yalnız kutu aranır. Bölge gri tona çevrilir, Otsu eşiğiyle mürekkep ayrılır. Yatay
izdüşümde mürekkepli satır dizileri metin satırlarıdır (harekeler ana gövdeye yakın küçük diziler olarak katılır),
dikey izdüşümde satır yüksekliğine göre geniş boşluklar kelime aralarıdır.
"""
from pathlib import Path

from PIL import Image

Box = tuple[int, int, int, int]

ROW_INK = 0.004          # bir piksel satırında bu orandan az mürekkep: boş satır
JOIN_GAP = 0.35          # satır yüksekliğinin bu katından dar boşlukla ayrılan diziler aynı satırdır (harekeler)
MIN_LINE = 0.45          # satır yüksekliğinin bu katından alçak birleşik dizi satır sayılmaz (leke, alt satırdan taşma)
WORD_GAP = 0.2           # satır yüksekliğinin bu katından geniş mürekkepsiz sütun dizisi kelime aralığıdır
MIN_WORD_INK = 0.02      # kelime kutusunun en az bu oranı mürekkep değilse gürültüdür
TALL = 1.5               # satır yüksekliğinin bu katından yüksek dizi birden çok satırdır (harekeler değmiş)
SPLIT_SEARCH = 0.35      # bölme noktası beklenen yerin ± bu kadar satır yüksekliği içinde en ince yerdir
EDGE = 0.2               # satırın üst/alt bu kadarına değen ve
FRAGMENT = 0.4           # satır yüksekliğinin bu katından alçak parça komşu satırın kuyruğu/harekesidir, kelime değil


def _otsu(hist: list[int]) -> int:
    total = sum(hist)
    sum_all = sum(i * h for i, h in enumerate(hist))
    best, threshold, w0, sum0 = -1.0, 128, 0, 0.0
    for t in range(256):
        w0 += hist[t]
        if w0 == 0 or w0 == total:
            continue
        sum0 += t * hist[t]
        m0, m1 = sum0 / w0, (sum_all - sum0) / (total - w0)
        between = w0 * (total - w0) * (m0 - m1) ** 2
        if between > best:
            best, threshold = between, t
    return threshold


def _runs(values: list[float], limit: float) -> list[tuple[int, int]]:
    """values[i] > limit olan ardışık dizilerin [başlangıç, bitiş) aralıkları."""
    out, start = [], None
    for i, v in enumerate(values + [0.0]):
        if v > limit and start is None:
            start = i
        elif v <= limit and start is not None:
            out.append((start, i))
            start = None
    return out


def _profile(im: Image.Image, horizontal: bool) -> list[float]:
    """Mürekkep oranı: horizontal ise her piksel satırının, değilse her sütunun (0–1)."""
    w, h = im.size
    small = im.resize((1, h) if horizontal else (w, 1), Image.Resampling.BOX)
    data = small.get_flattened_data() if hasattr(small, "get_flattened_data") else small.getdata()
    return [v / 255 for v in data]


def _split(run: tuple[int, int], profile: list[float], line_height: float, pitch: float) -> list[tuple[int, int]]:
    """Birden çok satır yüksekliğindeki diziyi satır aralığına göre beklenen yerlerin yakınındaki en ince piksel
    satırlarından böler."""
    a, b = run
    k = max(1, round((b - a) / pitch))
    if k == 1:
        return [run]
    cuts, reach = [a], int(SPLIT_SEARCH * line_height)
    for j in range(1, k):
        mid = a + (b - a) * j // k
        lo, hi = max(cuts[-1] + 1, mid - reach), min(b - 1, mid + reach)
        cuts.append(min(range(lo, hi + 1), key=lambda y: (profile[y], abs(y - mid))) if lo <= hi else mid)
    cuts.append(b)
    return list(zip(cuts, cuts[1:]))


def lines(img: Path | Image.Image, box: Box, line_height: float,
          pitch: float | None = None) -> list[tuple[Box, list[Box]]]:
    """Bölgedeki metin satırları ve her satırın kelime kutuları (sayfa koordinatlarında, kelimeler soldan sağa).
    pitch: satır aralığı (yoksa satır yüksekliği × 1,3); çok satırlık dizileri bölmek için."""
    pitch = pitch or line_height * 1.3
    im = Image.open(img) if isinstance(img, Path) else img
    x1, y1, x2, y2 = (max(0, box[0]), max(0, box[1]), min(im.width, box[2]), min(im.height, box[3]))
    if x2 - x1 < 4 or y2 - y1 < 4 or line_height <= 0:
        return []
    gray = im.crop((x1, y1, x2, y2)).convert("L")
    threshold = min(_otsu(gray.histogram()), 160)    # açık arka plan (arka sayfa gölgesi) mürekkep sayılmasın
    ink = gray.point(lambda v: 255 if v <= threshold else 0)
    rows = _profile(ink, True)
    runs = _runs(rows, ROW_INK)
    merged: list[list[int]] = []
    for a, b in runs:
        if merged and a - merged[-1][1] < JOIN_GAP * line_height:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    split: list[tuple[int, int]] = []
    for a, b in merged:
        split += _split((a, b), rows, line_height, pitch) if b - a > TALL * line_height else [(a, b)]
    out = []
    for a, b in split:
        if b - a < MIN_LINE * line_height:
            continue
        row = ink.crop((0, a, ink.width, b))
        cols = _profile(row, False)
        spans = _runs(cols, 0.0)
        words: list[list[int]] = []
        for c1, c2 in spans:
            if words and c1 - words[-1][1] < WORD_GAP * line_height:
                words[-1][1] = c2
            else:
                words.append([c1, c2])
        boxes = []
        h = b - a
        for c1, c2 in words:
            if sum(cols[c1:c2]) / max(c2 - c1, 1) < MIN_WORD_INK:
                continue
            inked = row.crop((c1, 0, c2, h)).getbbox()
            if inked and inked[3] - inked[1] < FRAGMENT * h and (inked[1] < EDGE * h or inked[3] > (1 - EDGE) * h):
                continue
            boxes.append((x1 + c1, y1 + a, x1 + c2, y1 + b))
        if boxes:
            out.append(((boxes[0][0], y1 + a, boxes[-1][2], y1 + b), boxes))
    return out
