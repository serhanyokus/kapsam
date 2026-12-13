"""Son seans fiyatı: Yahoo'nun boş bıraktığı son kapanış İş Yatırım'dan dolar, seans içi anlık fiyat kaydedilmez."""
import json

import numpy as np
import pandas as pd
import pytest

from kapsam.data.market import Market, completed_sessions, fill_last_close


def _px():
    # 12 Aralık 2026 çalıştırmasındaki durum: 11 Aralık'ta endeks var, hisseler boş
    idx = pd.to_datetime(["2026-12-09", "2026-12-10", "2026-12-11"])
    return pd.DataFrame({"THYAO": [309.5, 314.0, np.nan], "ASELS": [350.0, 350.0, np.nan],
                         "XU100": [10812.2, 10839.5, 10776.0]}, index=idx)


def test_fill_last_close_only_blank_cells():
    out, filled = fill_last_close(_px(), {"THYAO": 334.0, "ASELS": 349.0, "XU100": 1.0})
    assert out.loc["2026-12-11", "THYAO"] == 334.0 and out.loc["2026-12-11", "ASELS"] == 349.0
    assert out.loc["2026-12-11", "XU100"] == 10776.0 and sorted(filled) == ["ASELS", "THYAO"]
    assert out.loc["2026-12-10", "THYAO"] == 314.0                       # eski günlere dokunulmaz
    full = _px().fillna(1.0)
    same, none = fill_last_close(full, {"THYAO": 999.0})
    assert none == [] and same.equals(full)                               # dolu hücre değişmez


def test_fill_last_close_rejects_implausible_value():
    out, filled = fill_last_close(_px(), {"THYAO": 3340.0})                 # %25'ten fazla sapma: başka tarih/birim
    assert filled == [] and pd.isna(out.loc["2026-12-11", "THYAO"])


def test_completed_sessions_drops_intraday_row():
    px = _px().copy()
    px.loc["2026-12-11"] = [320.5, 345.5, 10713.0]
    ist = "Europe/Istanbul"
    seans_ici = completed_sessions(px, pd.Timestamp("2026-12-11 11:04", tz=ist))
    assert seans_ici.index[-1] == pd.Timestamp("2026-12-10")
    kapanis_sonrasi = completed_sessions(px, pd.Timestamp("2026-12-11 19:00", tz=ist))
    assert kapanis_sonrasi.index[-1] == pd.Timestamp("2026-12-11")
    utc = completed_sessions(px, pd.Timestamp("2026-12-11 08:04", tz="UTC"))   # 11:04 İstanbul
    assert utc.index[-1] == pd.Timestamp("2026-12-10")


def test_step_prices_fills_from_fresh_universe(tmp_path):
    update = pytest.importorskip("kapsam.update")

    def dl(symbols, start):
        px = _px()
        return pd.DataFrame({s: px[s.removesuffix(".IS")] for s in symbols})

    (tmp_path / "config").mkdir()
    cfg = {"baslangic": "2026-12-01", "hisseler": [{"kod": "THYAO", "hisse_sayisi": 1e9}, {"kod": "ASELS", "hisse_sayisi": 1e9}],
           "olaylar": []}
    (tmp_path / "config" / "takip.json").write_text(json.dumps(cfg))
    p = update.Paths(tmp_path)
    now = pd.Timestamp("2026-12-12 11:00", tz="Europe/Istanbul")

    uni = pd.DataFrame({"kod": ["THYAO", "ASELS"], "kapanis": [334.0, 349.0]})
    uni.attrs["taze"] = True
    st = update.Status()
    update.step_prices(p, cfg, st, Market(dl, lambda s: 1e9), uni, now=now)
    saved = pd.read_csv(p.data / "fiyatlar.csv", index_col=0, parse_dates=True)
    assert saved.loc["2026-12-11", "THYAO"] == 334.0
    assert st.steps["fiyat"]["durum"] == "tamam" and "İş Yatırım" in st.steps["fiyat"]["detay"]

    stale = pd.DataFrame({"kod": ["THYAO", "ASELS"], "kapanis": [334.0, 349.0]})   # dosyadan okunmuş eski evren
    st2 = update.Status()
    update.step_prices(p, cfg, st2, Market(dl, lambda s: 1e9), stale, now=now)
    assert st2.steps["fiyat"]["durum"] == "hata" and "fiyatı boş" in st2.steps["fiyat"]["detay"]
