"""Arama motoru etiketleri: açıklama kesilmemeli, şirket sayfasının başlığında şirket adı olmalı."""
import re

from kapsam import i18n, theme

PAGE = ("<!doctype html><html lang=\"tr\"><head><title>THYAO · KAPSAM araştırma notu</title><style></style></head><body>"
        "<h1>THYAO · Türk Hava Yolları: Enflasyondan arındırılmış görünüm ve değerleme</h1></body></html>")


def _desc(page):
    return re.search(r"<meta name='description' content='([^']*)'>", page).group(1)


def test_turkish_head():
    p = theme.restyle(PAGE, here="THYAO.html")
    assert "<title>Türk Hava Yolları (THYAO) hisse analizi: bilanço ve değerleme · KAPSAM</title>" in p
    assert _desc(p).endswith("her iş günü güncellenir.") and "TMS 29&#39;a" in _desc(p)


def test_english_head():
    p = i18n.to_english(theme.restyle(PAGE, here="THYAO.html"), 0, "THYAO.html")
    assert "<title>Türk Hava Yolları (THYAO) stock analysis: financials and valuation · KAPSAM</title>" in p
    assert _desc(p).endswith("every business day.")


def test_home_has_one_address():
    assert "rel='canonical' href='" + theme.SITE + "'" in theme.seo_head("KAPSAM", "tr", "index.html")
    assert "rel='canonical' href='" + theme.SITE + "THYAO.html'" in theme.seo_head("x", "tr", "THYAO.html")


def test_other_titles_stay():
    assert "<title>Gündem · KAPSAM</title>" in theme.company_title("<title>Gündem · KAPSAM</title><h1>A · B</h1>")
