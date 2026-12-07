import pandas as pd

from kapsam import ozet


def test_events_and_digest():
    g = {"sirket": {"TUPRS": {"haberler": [{"baslik": "Tüpraş temettü kararını açıkladı", "link": "u", "tarih": "2026-12-01"},
                                           {"baslik": "Tüpraş temettü kararını açıkladı", "link": "u2", "tarih": "2026-12-01"},
                                           {"baslik": "Piyasalarda gün sonu", "link": "u3", "tarih": "2026-12-01"}]}}}
    ol = ozet.olaylar(g)
    assert [x["etiket"] for x in ol["TUPRS"]] == ["TEMETTÜ"] and "olaylar" in ozet.olay_section(ol)
    sc = pd.DataFrame({"seviye": ["AL", "TUT"], "potansiyel": [0.3, 0.1]}, index=["AAA", "BBB"])
    ch = pd.DataFrame({"tarih": ["2026-12-07"], "kod": ["AAA"], "onceki": ["TUT"], "yeni": ["AL"]})
    mp = pd.DataFrame({"agirlik": [0.15]}, index=["AAA"])
    t = ozet.metin(sc, ch, mp, None, {"politika_faizi": 0.36, "enflasyon_beklentisi_12a": 0.24}, ol, "2026-12-07")
    assert "AAA: TUT → AL" in t and "nakit %85,0" in t and "TEMETTÜ" in t


def test_send_channels():
    class R:
        def raise_for_status(self):
            pass
    calls = []

    class H:
        def post(self, url, data, timeout):
            calls.append((url, data["chat_id"]))
            return R()

    class S:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def login(self, u, p):
            calls.append(("login", u))

        def send_message(self, m):
            calls.append(("mail", m["To"]))
    assert ozet.gonder("x", {}) == []
    env = {"TELEGRAM_TOKEN": "t", "TELEGRAM_CHAT_ID": "1", "SMTP_HOST": "h", "SMTP_USER": "u", "SMTP_PASS": "p", "OZET_EPOSTA": "a@b"}
    assert ozet.gonder("KAPSAM\nx", env, H(), S()) == ["telegram", "e-posta"] and ("mail", "a@b") in calls
