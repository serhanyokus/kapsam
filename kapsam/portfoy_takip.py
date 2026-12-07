"""Model portföyün gerçekleşen performansı (gizli sürüm).

Her çalıştırmada o günün model portföyü (ağırlıklar + kapanış fiyatları) kaydedilir. Bir sonraki çalıştırmada önceki portföyün
getirisi bugünkü fiyatlarla hesaplanır: hisse getirileri ağırlıkla, nakit kısmı politika faizinden günlük işletilir.
Aynı dönemde BIST 100 ve mevduat (politika faizi) ile karşılaştırılır. Başlangıç değeri 100.
Varsayımlar: işlem maliyeti, vergi ve temettü yok; portföy her çalıştırmada yeni ağırlıklara dengelenir. Geçmişe dönük simülasyon değildir:
yalnızca kayıt başladıktan sonraki gerçek fiyatlarla ilerler (geriye dönük iyileştirme yanlılığı yok).
"""
from __future__ import annotations

import html
from pathlib import Path

import numpy as np
import pandas as pd

from . import theme

POZ = ("data", "gercek", "portfoy_gecmis.csv")
NAV = ("data", "gercek", "portfoy_nav.csv")
NAKIT = "NAKIT"


def _read(f: Path, cols: list[str]) -> pd.DataFrame:
    try:
        return pd.read_csv(f)
    except Exception:  # noqa: BLE001
        return pd.DataFrame(columns=cols)


def guncelle(root: Path, mp: pd.DataFrame, prices: dict[str, float], bist100: float, faiz: float,
             tarih: str | None = None) -> pd.DataFrame:
    """mp: model_portfolio çıktısı (index kod, 'agirlik'). Dönen: NAV tablosu (tarih, model, bist100, mevduat)."""
    root = Path(root)
    pf, nf = root.joinpath(*POZ), root.joinpath(*NAV)
    tarih = tarih or pd.Timestamp.now(tz="Europe/Istanbul").strftime("%Y-%m-%d")
    poz = _read(pf, ["tarih", "kod", "agirlik", "fiyat"])
    nav = _read(nf, ["tarih", "model", "bist100", "mevduat", "bist100_seviye", "faiz"])
    poz = poz[poz["tarih"] != tarih]                          # aynı gün yeniden çalıştırma: bugünün kaydı yenilenir
    nav = nav[nav["tarih"] != tarih]
    if len(nav) and len(poz):
        last = nav.iloc[-1]
        prev = poz[poz["tarih"] == poz["tarih"].max()]
        days = max((pd.Timestamp(tarih) - pd.Timestamp(prev["tarih"].iloc[0])).days, 0)
        f_prev = float(last.get("faiz", faiz) if pd.notna(last.get("faiz", np.nan)) else faiz)
        dep = (1 + f_prev) ** (days / 365) - 1
        r = 0.0
        for _, h in prev.iterrows():
            if h["kod"] == NAKIT:
                r += h["agirlik"] * dep
            else:
                p1 = prices.get(h["kod"])
                r += h["agirlik"] * ((p1 / h["fiyat"] - 1) if p1 and h["fiyat"] and h["fiyat"] > 0 else 0.0)
        b_prev = last.get("bist100_seviye")
        b_ret = (bist100 / b_prev - 1) if pd.notna(b_prev) and b_prev and pd.notna(bist100) else 0.0
        row = {"tarih": tarih, "model": last["model"] * (1 + r), "bist100": last["bist100"] * (1 + b_ret),
               "mevduat": last["mevduat"] * (1 + dep), "bist100_seviye": bist100 if pd.notna(bist100) else b_prev, "faiz": faiz}
    else:
        row = {"tarih": tarih, "model": 100.0, "bist100": 100.0, "mevduat": 100.0, "bist100_seviye": bist100, "faiz": faiz}
    nav = pd.concat([nav, pd.DataFrame([row])], ignore_index=True)
    w = pd.to_numeric(mp.get("agirlik", pd.Series(dtype=float)), errors="coerce").fillna(0.0) if len(mp) else pd.Series(dtype=float)
    rows = [{"tarih": tarih, "kod": k, "agirlik": float(v), "fiyat": prices.get(k, np.nan)} for k, v in w.items() if v > 0]
    rows.append({"tarih": tarih, "kod": NAKIT, "agirlik": max(0.0, 1.0 - float(w.sum())), "fiyat": 1.0})
    poz = pd.concat([poz, pd.DataFrame(rows)], ignore_index=True)
    pf.parent.mkdir(parents=True, exist_ok=True)
    poz.to_csv(pf, index=False)
    nav.to_csv(nf, index=False)
    return nav


def _svg(nav: pd.DataFrame) -> str:
    if len(nav) < 2:
        return "<p class='muted'>Grafik için en az iki günlük kayıt gerekir; ilk kayıt bugün alındı.</p>"
    W, H, P = 720, 240, 36
    cols = [("model", "Model portföy", "var(--accent, #2563eb)"), ("bist100", "BIST 100", "#9ca3af"), ("mevduat", "Mevduat (politika faizi)", "#16a34a")]
    vals = nav[[c for c, _, _ in cols]].astype(float)
    lo, hi = float(vals.min().min()), float(vals.max().max())
    pad = (hi - lo) * 0.1 or 1.0
    lo, hi = lo - pad, hi + pad
    n = len(nav)
    x = lambda i: P + (W - 2 * P) * i / (n - 1)  # noqa: E731
    y = lambda v: H - P - (H - 2 * P) * (v - lo) / (hi - lo)  # noqa: E731
    lines = "".join(f"<polyline fill='none' stroke='{c}' stroke-width='2' points='"
                    + " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals[k])) + "'/>" for k, _, c in cols)
    legend = "".join(f"<tspan fill='{c}' dx='12'>■ {html.escape(lab)}</tspan>" for _, lab, c in cols)
    base = f"<line x1='{P}' x2='{W-P}' y1='{y(100):.1f}' y2='{y(100):.1f}' stroke='#d1d5db' stroke-dasharray='4 4'/>"
    ticks = (f"<text x='{P}' y='{H-10}' font-size='11' fill='#6b7280'>{nav['tarih'].iloc[0]}</text>"
             f"<text x='{W-P}' y='{H-10}' font-size='11' fill='#6b7280' text-anchor='end'>{nav['tarih'].iloc[-1]}</text>")
    return (f"<svg viewBox='0 0 {W} {H}' width='100%' role='img' aria-label='Model portföy, BIST 100 ve mevduat'>{base}{lines}{ticks}"
            f"<text x='{P-12}' y='18' font-size='12'>{legend}</text></svg>")


def section(nav: pd.DataFrame) -> str:
    if nav is None or not len(nav):
        return ""
    last = nav.iloc[-1]
    def r(k):
        return float(last[k]) / 100 - 1
    tiles = "".join(f"<div class='kpi'><span>{lab}</span><b>{theme.pct(r(k), 1, True)}</b></div>"
                    for k, lab in (("model", "Model portföy"), ("bist100", "BIST 100"), ("mevduat", "Mevduat")))
    fark = r("model") - r("bist100")
    return f"""<h2 id='performans'>Model portföyün gerçekleşen performansı</h2>
<p class='lead'>{html.escape(str(nav['tarih'].iloc[0]))} tarihinden beri, {len(nav)} kayıt. Her iş günü o günün model portföyü kaydedilir;
ertesi gün gerçek kapanış fiyatlarıyla getirisi hesaplanır. BIST 100'e göre fark: <b>{theme.pct(fark, 1, True)}</b>.</p>
<div class='kpis'>{tiles}</div>
{_svg(nav)}
<p class='m'>Varsayımlar: işlem maliyeti, vergi ve temettü yok; nakit kısmı politika faiziyle işler; portföy her gün yeni ağırlıklara dengelenir.
Kayıt ileriye doğru tutulur, geçmişe dönük simülasyon değildir. Geçmiş performans gelecek için gösterge değildir; yatırım tavsiyesi değildir.</p>"""
