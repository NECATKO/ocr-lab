"""Karışık Türkçe/Arapça sayfada metin katmanı: yöne göre ayrı tesseract okuması, harekesiz hizalama ve tesseract'ın
kaçırdığı Arapça satırların mürekkepten kutulanması."""
import json

from PIL import Image, ImageDraw

from ocrnow import engines, ink, langdetect, pipeline
from ocrnow.layout import Block, Page
from ocrnow.pages import SourcePage
from ocrnow.pdf_textlayer import _match_boxes, _skeleton, place_words
from ocrnow.tesslines import (
    PLACEHOLDER, TSV_HEADER, TessLine, assign_by_script, drop_lines, ink_tsv, is_placeholder, parse_tsv,
)


def tsv_line(block, line, box, words):
    """words: [(kutu, metin)] → TSV satırları (başlıksız)."""
    x1, y1, x2, y2 = box
    rows = [f"4\t1\t{block}\t1\t{line}\t0\t{x1}\t{y1}\t{x2 - x1}\t{y2 - y1}\t-1\t"]
    for k, ((a, b, c, d), w) in enumerate(words, 1):
        rows.append(f"5\t1\t{block}\t1\t{line}\t{k}\t{a}\t{b}\t{c - a}\t{d - b}\t90\t{w}")
    return "\n".join(rows)


def page_image(lines):
    """Beyaz sayfaya her satır için siyah 'kelime' dikdörtgenleri: lines = [(y1, y2, [(x1, x2), …])]."""
    im = Image.new("RGB", (800, 400), "white")
    dr = ImageDraw.Draw(im)
    for y1, y2, words in lines:
        for x1, x2 in words:
            dr.rectangle((x1, y1, x2, y2), fill="black")
    return im


# ---- mürekkep ----

def test_ink_finds_lines_and_words():
    im = page_image([(20, 60, [(600, 700), (450, 560), (300, 420)]), (100, 140, [(560, 700), (480, 530)])])
    found = ink.lines(im, (0, 0, 800, 200), line_height=40)
    assert [len(words) for _, words in found] == [3, 2]
    assert found[0][1][0] == (300, 20, 421, 61) and found[1][0] == (480, 100, 701, 141)


def test_ink_splits_touching_lines_and_drops_neighbour_tails():
    im = page_image([(20, 60, [(500, 700)]), (60, 100, [(500, 700)])])        # iki satır bitişik
    assert len(ink.lines(im, (0, 0, 800, 200), line_height=40)) == 2
    tail = page_image([(10, 14, [(100, 108)]), (20, 60, [(300, 700)])])      # üst satırdan sarkan kuyruk
    (box, words), = ink.lines(tail, (0, 8, 800, 70), line_height=40)
    assert [(x1, x2) for x1, _, x2, _ in words] == [(300, 701)]             # kuyruk ayrı kelime sayılmaz


def test_ink_ignores_empty_region():
    assert ink.lines(page_image([]), (0, 0, 800, 200), line_height=40) == []


# ---- kutu eşleştirme ----

def test_match_boxes_merges_narrowest_gaps_when_ink_breaks_words():
    spans = [(600, 700, 0), (590, 595, 0), (400, 500, 0)]                    # "kelime" bitişmeyen harfle bölünmüş
    assert [s[:2] for s in _match_boxes(["قال", "نعم"], spans)] == [(590.0, 700.0), (400.0, 500.0)]


def test_match_boxes_splits_widest_when_space_not_visible():
    out = _match_boxes(["قال", "نعم", "لا"], [(500, 700, 0), (300, 340, 0)])
    assert [round(x1) for x1, _, _ in out] == [600, 500, 300]               # sağdan sola: ilk kelime sağda


def test_match_boxes_uses_line_direction_for_digits_and_dashes():
    out = _match_boxes(["٨٨", "-", "عن"], [(500, 700, 0)], {0: True})
    assert [round(x1) for x1, _, _ in out] == [620, 580, 500]              # sağdan sola: ٨٨ en sağda


def test_match_boxes_takes_line_breaks_from_ink():
    words = ["كيف", "حلفت", "أي", "بنية"]
    out = _match_boxes(words, [(600, 700, 0), (480, 580, 0), (600, 650, 1), (500, 590, 1)])
    assert [row for _, _, row in out] == [0, 0, 1, 1]


# ---- TSV yardımcıları ----

def test_drop_lines_and_ink_tsv_round_trip():
    tsv = "\n".join([TSV_HEADER, tsv_line(1, 1, (0, 0, 100, 40), [((0, 0, 100, 40), "abc")]),
                     tsv_line(1, 2, (0, 50, 100, 90), [((0, 50, 100, 90), "def")])])
    assert [tl.text for tl in parse_tsv(drop_lines(tsv, {(0, 0, 100, 40)}))] == ["def"]
    line, = parse_tsv(TSV_HEADER + "\n" + ink_tsv((10, 0, 300, 40), [(10, 0, 100, 40), (200, 0, 300, 40)], 900))
    assert is_placeholder(line) and [box[0] for box, _ in line.words] == [200, 10]   # okuma sırası sağdan sola


def test_assign_by_script_gives_rtl_blocks_rtl_lines_in_reading_order():
    blocks = [Block("Text", (0, 0, 500, 200), "قال رسول الله صلى الله عليه وسلم"),
              Block("Text", (0, 300, 500, 400), "Hadisin açıklaması")]
    ltr = [TessLine((0, 10, 500, 50), "Şİ GE", [((0, 10, 500, 50), "Şİ")]),
           TessLine((0, 310, 500, 350), "Hadisin", [((0, 310, 500, 350), "Hadisin")])]
    rtl = [TessLine((0, 110, 500, 150), "وسلم", [((0, 110, 500, 150), "وسلم")]),
           TessLine((0, 10, 500, 50), "قال", [((0, 10, 500, 50), "قال")])]
    out = assign_by_script(blocks, ltr, rtl)
    assert [tl.text for tl in out[0]] == ["قال", "وسلم"] and [tl.text for tl in out[1]] == ["Hadisin"]


# ---- yerleşim ----

def _page(block):
    return Page(source="k.pdf", index=1, width=800, height=400, engine="dots.mocr", mode="duzen", blocks=[block])


def test_diacritics_do_not_block_matching():
    assert _skeleton("حَضَرَ")[0] == "حضر"
    block = Block("Text", (0, 0, 800, 60), "لَقَدْ حَضَرَ رَسُولَ")
    line = TessLine((100, 10, 700, 50), "", [((500, 10, 700, 50), "لقد"), ((300, 10, 480, 50), "حضر"),
                                              ((100, 10, 280, 50), "رسول")])
    words = place_words(block, [line], _page(block), 40, 60)
    assert [w.how for w in words] == ["tess"] * 3 and [w.box[0] for w in words] == [500, 300, 100]


def test_unread_arabic_line_uses_ink_boxes():
    block = Block("Text", (0, 0, 800, 120), "قال رسول الله صلى الله عليه وسلم جعل أنسا منه")
    first = TessLine((100, 10, 700, 50), "", [((620, 10, 700, 50), "قال"), ((520, 10, 600, 50), "رسول"),
                                              ((440, 10, 500, 50), "الله"), ((360, 10, 420, 50), "صلى"),
                                              ((280, 10, 340, 50), "الله"), ((190, 10, 260, 50), "عليه"),
                                              ((100, 10, 170, 50), "وسلم")])
    ink_line = TessLine((400, 70, 700, 110), "", [((620, 70, 700, 110), PLACEHOLDER),
                                                  ((520, 70, 600, 110), PLACEHOLDER),
                                                  ((400, 70, 500, 110), PLACEHOLDER)])
    words = place_words(block, [first, ink_line], _page(block), 40, 60)
    tail = [(w.text, w.how, w.box[0]) for w in words[-3:]]
    assert tail == [("جعل", "murekkep", 620.0), ("أنسا", "murekkep", 520.0), ("منه", "murekkep", 400.0)]


def test_mixed_page_reads_missing_arabic_line_from_ink(tmp_path, monkeypatch):
    """Arapça okuma bloğun ikinci satırını kaçırdı: mürekkepten bulunur ve TSV'ye eklenir."""
    img = tmp_path / "syf1.png"
    page_image([(20, 60, [(600, 700), (450, 560)]), (80, 120, [(600, 700), (500, 580)])]).save(img)
    monkeypatch.setattr(langdetect, "installed", lambda: frozenset({"tur", "ara"}))
    rtl_tsv = TSV_HEADER + "\n" + tsv_line(1, 1, (450, 20, 700, 60), [((600, 20, 700, 60), "قال"),
                                                                       ((450, 20, 560, 60), "رسول")])
    monkeypatch.setattr(engines, "tesseract_tsv", lambda path, lang=None: rtl_tsv if lang == "ara" else TSV_HEADER)
    text = "قَالَ رَسُولُ اللَّهِ صَلَّى اللَّهُ عَلَيْهِ وَسَلَّمَ جَعَلَ أَنَسًا " * 2
    raw = json.dumps([{"category": "Text", "bbox": [440, 15, 710, 125], "text": text},
                      {"category": "Text", "bbox": [10, 300, 790, 390],
                       "text": "Bu kitapta hadisler ve onların açıklamaları için de bir dil kullanıldı ve her şey"}])
    opts = pipeline.Options(engine="dots.mocr", mode="duzen", lang=langdetect.AUTO, apostrophes=False)
    ocr = pipeline.ocr_page(img, opts, lambda *_: raw, size=(800, 400))
    lines = parse_tsv(ocr.tsv_rtl)
    assert len(lines) == 2 and is_placeholder(lines[1]) and lines[1].box[1] >= 75
    page = pipeline.build_page(ocr, SourcePage(tmp_path / "k.pdf", 1), opts)
    assert page.tess_tsv_rtl == ocr.tsv_rtl


def test_pdf_layer_text_is_written_nfc(tmp_path, monkeypatch):
    """Model şeddeyi ötreden önce yazar; katmana standart (NFC) sırayla yazılır (Acrobat gibi okuyucularda arama)."""
    import unicodedata
    from ocrnow import export_pdf
    src = tmp_path / "k.png"
    Image.new("RGB", (800, 400), "white").save(src)
    block = Block("Text", (100, 50, 700, 120), "الد\u0651\u064fنْيَا")
    page = Page(source=str(src), index=1, width=800, height=400, engine="dots.mocr", mode="duzen", blocks=[block])
    seen = []
    real = export_pdf._layer_stream
    monkeypatch.setattr(export_pdf, "_layer_stream", lambda pg, lines, *a: seen.extend(lines) or real(pg, lines, *a))
    export_pdf.write_pdf([page], tmp_path / "k.pdf", harakat=True)
    assert seen and all(ln.text == unicodedata.normalize("NFC", ln.text) for ln in seen)
    assert "\u064f" in "".join(ln.text for ln in seen)


def test_pdf_layer_drops_harakat_by_default_so_plain_search_works(tmp_path):
    import pypdfium2 as pdfium
    from ocrnow import export_pdf
    src = tmp_path / "k.png"
    Image.new("RGB", (800, 400), "white").save(src)
    block = Block("Text", (100, 50, 700, 120), "مِنْ خَيْرِ الدُّنْيَا وَالْآخِرَةِ")
    page = Page(source=str(src), index=1, width=800, height=400, engine="dots.mocr", mode="duzen", blocks=[block])
    tp = pdfium.PdfDocument(str(export_pdf.write_pdf([page], tmp_path / "k.pdf")))[0].get_textpage()
    assert tp.search("الدنيا").get_next() is not None and tp.search("والآخرة").get_next() is not None
    assert export_pdf.strip_harakat("رَسُولُ اللَّهِ ـ") == "رسول الله "


def test_harakat_option_parsed_by_cli():
    from ocrnow import cli
    assert cli.parse_args(["k.pdf", "--hareke"]).hareke and not cli.parse_args(["k.pdf"]).hareke


def test_directionless_words_take_their_rows_direction():
    """"٨٨" ve "-" kendi başına yönsüzdür; Arapça satırda sağdan sola yazılır, Türkçe satırda soldan sağa."""
    from ocrnow.pdf_textlayer import Word, _word_lines
    ar = [Word("٨٨", (600, 0, 700, 40), 0, "tess"), Word("-", (560, 0, 590, 40), 0, "tess"),
          Word("عن", (450, 0, 550, 40), 0, "tess")]
    tr = [Word("Sayfa", (100, 100, 200, 140), 1, "tess"), Word("12", (210, 100, 250, 140), 1, "tess")]
    out = _word_lines(0, ar + tr)
    pieces = {ln.text.strip(): ln for ln in out if ln.text.strip()}
    assert pieces["٨٨"].rtl and pieces["-"].rtl and pieces["عن"].rtl
    assert not pieces["12"].rtl and pieces["12"].row_rtl is False
