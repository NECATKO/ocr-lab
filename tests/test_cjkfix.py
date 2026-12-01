"""Model metnine sızan CJK karakterlerinin tesseract okumasıyla onarımı."""
import json

from ocrnow import cjkfix, pipeline
from ocrnow.pages import SourcePage
from ocrnow.layout import Mark


def fixed(text, tess):
    return cjkfix.apply(text, cjkfix.repairs(text, tess))[0]


def test_syllable_inside_word_is_taken_from_tesseract():
    text = "\"En sev常im değil, en değer ver常im insan Ömer'dir."
    assert fixed(text, "“En sevdiğim değil, en değer verdiğim insan Ömer'dir.") == \
        "\"En sevdiğim değil, en değer verdiğim insan Ömer'dir."


def test_whole_word_glued_to_previous_word_gets_its_own_space():
    text = "katıldı. Resûlullah’ın物质的 okçularındandı."
    assert fixed(text, "katıldı. Resülullah'ın ünlü okçularındandı.") == "katıldı. Resûlullah’ın ünlü okçularındandı."


def test_no_change_without_clear_evidence():
    assert fixed("en sev常im insan", "en çok insan") == "en sev常im insan"           # tesseract kelimeyi okumamış
    assert fixed("en sev常im insan", "") == "en sev常im insan"
    assert cjkfix.repairs("hiç CJK yok", "hiç CJK yok") == []


def test_positions_after_repair_move():
    text, done, move = cjkfix.apply("a sev常im b", [(5, 6, "diğ")])
    assert text == "a sevdiğim b" and done == [(5, 8)] and move(9) == 11 and move(2) == 2


def test_page_build_repairs_marks_and_warns(tmp_path):
    raw = json.dumps([{"category": "Text", "bbox": [10, 10, 900, 60], "text": "En sev常im insan, *dedi*."}])
    tsv = "\n".join(["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
                     "4\t1\t1\t1\t1\t0\t10\t10\t880\t40\t-1\t",
                     *(f"5\t1\t1\t1\t1\t{k}\t{10 + 200 * k}\t10\t150\t40\t90\t{w}"
                       for k, w in enumerate(["En", "sevdiğim", "insan,", "dedi."]))])
    ocr = pipeline.RawPage(raw, tsv, 1000, 200)
    page = pipeline.build_page(ocr, SourcePage(tmp_path / "k.pdf", 1),
                               pipeline.Options(engine="dots.mocr", mode="duzen", apostrophes=False))
    block = page.blocks[0]
    assert block.text.startswith("En sevdiğim insan")
    assert Mark(6, 9, "belirsiz") in block.marks
    assert any(m.kind == "italik" and block.text[m.start:m.end] == "dedi" for m in block.marks)
    assert any(pipeline.CJK_REPAIRED_WARNING in w for w in page.warnings)
    assert not any(pipeline.UNEXPECTED_SCRIPT_WARNING in w for w in page.warnings)
