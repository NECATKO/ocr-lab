"""Otomatik dil algılama (`--dil otomatik`): yazı sistemi + Latin dil puanı → tesseract dil dizisi."""
import json

from PIL import Image

from ocrnow import engines, identity, langdetect, pipeline

ALL = frozenset({"tur", "eng", "ara", "deu"})
TR = ("Bu kitapta Hz. Peygamber ile ilgili hadisler ve bunların açıklamaları yer alır. Çocuklar için de "
      "anlaşılır bir dil kullanılmıştır, ama bazı kelimeler daha eski bir dönemden gelir.")
AR = "قال رسول الله صلى الله عليه وسلم إنما الأعمال بالنيات وإنما لكل امرئ ما نوى"
EN = "The book of the prophet is one of the most important sources and it was written in the old style."


def test_turkish_page_reads_turkish():
    assert langdetect.detect(TR, ALL) == ("tur", [])


def test_mixed_turkish_arabic_page_keeps_dominant_first():
    assert langdetect.detect(TR * 3 + AR, ALL) == ("tur+ara", [])
    assert langdetect.detect(AR * 5 + TR, ALL) == ("ara+tur", [])


def test_english_and_german_are_told_apart_from_turkish():
    assert langdetect.detect(EN, ALL)[0] == "eng"
    assert langdetect.detect("Der Prophet und die Gefährten sind nicht mit dem Buch auf der Reise.", ALL)[0] == "deu"


def test_turkish_letters_shared_with_french_and_german_do_not_add_them():
    text = ("Kâinatın yaratıcısı için söylenen bu sözler, çocukların gönlünde yer etti. Hâlâ ve dâima ölçülü "
            "davranmak gerekir; üstün ahlâk ve îman ile kadar güzel bir şey yoktur. Ne de olsa her şey onun.") * 3
    assert langdetect.detect(text, ALL | {"fra"}) == ("tur", [])


def test_missing_language_is_reported_and_installed_one_is_used():
    lang, missing = langdetect.detect(TR * 3 + AR, frozenset({"tur", "eng"}))
    assert lang == "tur" and missing == ["ara"]
    assert langdetect.install_hint(missing) == "sudo apt install -y tesseract-ocr-ara"


def test_stray_letters_and_empty_text_fall_back_to_turkish():
    assert langdetect.detect("ب 12 ، 34", ALL) == ("tur", [])
    assert langdetect.detect("", ALL) == ("tur", [])


def test_all_installed_puts_turkish_first():
    assert langdetect.all_installed(ALL) == "tur+eng+ara+deu"


def test_auto_reads_model_text_first_then_tesseract_with_detected_language(tmp_path, monkeypatch):
    img = tmp_path / "syf1.png"
    Image.new("RGB", (100, 100), "white").save(img)
    monkeypatch.setattr(langdetect, "installed", lambda: ALL)
    asked = []
    monkeypatch.setattr(engines, "tesseract_tsv", lambda path, lang=None: asked.append(lang) or "")
    raw = json.dumps([{"category": "Text", "bbox": [1, 1, 50, 50], "text": TR * 2},
                      {"category": "Text", "bbox": [1, 60, 50, 90], "text": AR}])
    opts = pipeline.Options(engine="dots.mocr", mode="duzen", lang=langdetect.AUTO)
    ocr = pipeline.ocr_page(img, opts, lambda *_: raw)
    # karışık sayfa: her yön ayrı tesseract okuması (tek "tur+ara" okuması Arapça satıra Latin çöp karıştırır)
    assert asked == ["tur", "ara"] and ocr.lang == "tur+ara" and ocr.missing_langs == ()


def test_missing_language_becomes_page_warning(tmp_path, monkeypatch):
    img = tmp_path / "syf1.png"
    Image.new("RGB", (100, 100), "white").save(img)
    monkeypatch.setattr(langdetect, "installed", lambda: frozenset({"tur"}))
    monkeypatch.setattr(engines, "tesseract_tsv", lambda path, lang=None: "")
    raw = json.dumps([{"category": "Text", "bbox": [1, 1, 50, 50], "text": AR * 2}])
    opts = pipeline.Options(engine="dots.mocr", mode="duzen", lang=langdetect.AUTO, apostrophes=False)
    from ocrnow.pages import SourcePage
    page = pipeline.process_page(img, SourcePage(tmp_path / "k.pdf", 1), opts, lambda *_: raw)
    assert any(pipeline.MISSING_LANG_WARNING in w and "tesseract-ocr-ara" in w for w in page.warnings)


def test_auto_language_has_its_own_cache_identity(monkeypatch):
    monkeypatch.setattr(langdetect, "installed", lambda: ALL)
    auto = identity.tesseract_profile(lang=langdetect.AUTO)
    assert auto["language"] == f"otomatik/v{langdetect.VERSION}" and set(auto["data_files"]) == ALL
    assert identity.tesseract_profile(lang="tur")["language"] == "tur"
