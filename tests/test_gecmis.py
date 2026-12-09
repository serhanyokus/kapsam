import numpy as np
import pandas as pd

from kapsam import gecmis_test as gt


def test_dates_and_slice(tmp_path):
    d = gt.tarihler(pd.Timestamp("2025-09-30"))
    assert d[0] == (pd.Timestamp("2025-04-10"), pd.Period("2024Q4")) and d[-1][1] == pd.Period("2025Q2")
    for n in ("AAA_2024_12.csv", "AAA_2025_3.csv", "AAA_2025_6.csv"):
        (tmp_path / n).write_text("x")
    out = tmp_path / "o"
    out.mkdir()
    assert gt.kesit(tmp_path, pd.Period("2025Q1"), out) == 2


def test_run_point_in_time(tmp_path):
    kap = tmp_path / "kap"
    kap.mkdir()
    for n in ("AAA_2024_12.csv", "BBB_2024_12.csv", "AAA_2025_3.csv", "BBB_2025_3.csv"):
        (kap / n).write_text("x")
    seen = []

    def fake_screen(folder, cpi, fx, market_caps=None, meta=None):
        import os
        files = sorted(os.listdir(folder))
        seen.append(files)
        per = max(f.split("_", 1)[1] for f in files)
        q = "2025Q1" if per.startswith("2025") else "2024Q4"
        return pd.DataFrame({"son_ceyrek": [q, q], "sektor": ["X", "X"], "tur": ["sanayi"] * 2, "net_kar_ana_ttm_mn": [10.0, -1.0],
                             "fk_ttm": [8.0, 9.0], "ozkaynak_karliligi_yillik": [0.2, 0.2], "isletme_na_ttm_mn": [12.0, 5.0],
                             "nakit_donusumu": [1.2, 1.0]}, index=["AAA", "BBB"])
    idx = pd.bdate_range("2025-04-01", "2025-09-30")
    px = pd.DataFrame({"AAA": np.linspace(10, 20, len(idx)), "BBB": np.linspace(10, 5, len(idx))}, index=idx)
    bist = pd.Series(np.linspace(100, 110, len(idx)), index=idx)
    meta = pd.DataFrame({"kod": ["AAA", "BBB"], "ad": ["A", "B"], "sektor": ["X", "X"], "sermaye_mn_tl": [1, 1]})
    cpi = pd.Series([1.0], index=pd.PeriodIndex(["2024Q4"], freq="Q"))
    d = gt.calistir(kap, cpi, cpi, meta, px, bist, pd.Timestamp("2025-09-30"), screen=fake_screen)
    assert seen[0] == ["AAA_2024_12.csv", "BBB_2024_12.csv"]            # ilk tarihte 2025 dosyaları görünmez
    assert list(d["hisseler"])[:2] == ["AAA", "AAA"] and d["portfoy"].iloc[0] > 0 and d["portfoy_kum"].iloc[-1] > 100
    assert "Geçmiş testi" in gt.section(d) and "dolduruluyor" in gt.section(pd.DataFrame())
