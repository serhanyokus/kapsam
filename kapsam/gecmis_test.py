"""Geçmiş testi (gizli sürüm): kalite + çarpan kurallarının geçmişte nasıl sonuç verdiği.

Nokta-zamanlı (point-in-time): her yeniden dengeleme tarihinde yalnızca O TARİHTE AÇIKLANMIŞ bilançolar kullanılır.
Açıklanma gecikmesi: çeyrek sonundan 75 gün (yıl sonu için 100 gün) sonra rapor "biliniyor" sayılır.
Kural (İNA'sız, çünkü geçmiş İNA girdileri — beta, sektör marjı, gündem — o tarihte üretilmemişti):
  ağır bayrak yok, en fazla 1 hafif bayrak, F/K > 0 ve ≤ min(15, sektör medyanı), temel ÖK kârlılığı ≥ %15.
Portföy eşit ağırlıklı, bir sonraki dengeleme tarihine kadar tutulur; işlem maliyeti, vergi, temettü yok.
Karşılaştırma: BIST 100 ve tüm evrenin eşit ağırlıklı ortalaması. Sonuç geçmiş verisi doldukça uzar.
"""
from __future__ import annotations

import html
import os
import re
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

GECIKME = {1: 75, 2: 75, 3: 75, 4: 100}
BAS = pd.Period("2024Q4")              # ilk dengeleme: 2024Q4 raporlarının bilindiği tarih (TTM için 2023Q4'ten geçmiş gerekir)
_F = re.compile(r"^([A-Z0-9]+)_(\d{4})_(\d{1,2})$")


def bilinme_tarihi(per: pd.Period) -> pd.Timestamp:
    return per.end_time.normalize() + pd.Timedelta(days=GECIKME[per.quarter])


def tarihler(son: pd.Timestamp, bas: pd.Period = BAS) -> list[tuple[pd.Timestamp, pd.Period]]:
    """(dengeleme tarihi, o tarihte bilinen son dönem) listesi, bugüne kadar."""
    out, p = [], bas
    while bilinme_tarihi(p) <= son:
        out.append((bilinme_tarihi(p), p))
        p += 1
    return out


def kesit(kap: Path, donem: pd.Period, hedef: Path) -> int:
    """`donem` ve öncesine ait dosyaları `hedef` klasörüne bağlar (nokta-zamanlı görünüm)."""
    n = 0
    for f in Path(kap).iterdir():
        m = _F.match(f.stem)
        if not m:
            continue
        per = pd.Period(year=int(m.group(2)), quarter=int(m.group(3)) // 3, freq="Q")
        if per <= donem:
            os.symlink(f.resolve(), hedef / f.name)
            n += 1
    return n


def secim(sc: pd.DataFrame, donem: pd.Period) -> list[str]:
    from .siniflar import AGIR, flags
    d = sc[sc.get("son_ceyrek", pd.Series(dtype=str)).astype(str) == str(donem)].copy()   # o dönemi raporlamış şirketler
    if not len(d):
        return []
    fk = pd.to_numeric(d.get("fk_ttm"), errors="coerce")
    sfk = fk.where(fk > 0).groupby(d.get("sektor", pd.Series("", index=d.index))).median()
    secilen = []
    for t, r in d.iterrows():
        s_fk = sfk.get(r.get("sektor"), np.nan)
        fl = [f for f in flags(r, s_fk) if f not in ("HABER-", "INA-", "INA0")]
        agir = [f for f in fl if f in AGIR]
        f_ = pd.to_numeric(r.get("fk_ttm"), errors="coerce")
        roe = pd.to_numeric(r.get("ozkaynak_karliligi_yillik"), errors="coerce")
        if (not agir and len(fl) <= 1 and pd.notna(f_) and 0 < f_ <= min(15.0, s_fk if pd.notna(s_fk) else 15.0)
                and pd.notna(roe) and roe >= 0.15):
            secilen.append(t)
    return secilen


def getiri(px: pd.DataFrame, kodlar: list[str], t0: pd.Timestamp, t1: pd.Timestamp) -> float:
    """Eşit ağırlıklı getiri (t0 sonrası ilk işlem günü → t1 öncesi son işlem günü); fiyatı olmayanlar çıkarılır."""
    k = [c for c in kodlar if c in px]
    if not k:
        return np.nan
    a = px.loc[px.index >= t0, k].bfill().iloc[0] if (px.index >= t0).any() else None
    b = px.loc[px.index <= t1, k].ffill().iloc[-1] if (px.index <= t1).any() else None
    if a is None or b is None:
        return np.nan
    r = (b / a - 1).replace([np.inf, -np.inf], np.nan).dropna()
    return float(r.mean()) if len(r) else np.nan


def calistir(kap: Path, cpi: pd.Series, fx: pd.Series, meta: pd.DataFrame, px: pd.DataFrame, bist: pd.Series,
             bugun: pd.Timestamp | None = None, screen=None) -> pd.DataFrame:
    """px: günlük kapanış (sütun = kod), bist: BIST 100. meta: kod, ad, sektor, sermaye_mn_tl (nominal sermaye ≈ hisse sayısı)."""
    from . import pipeline
    screen = screen or pipeline.screen
    bugun = bugun or pd.Timestamp.today().normalize()
    dates = tarihler(bugun)
    shares = dict(zip(meta["kod"], pd.to_numeric(meta.get("sermaye_mn_tl"), errors="coerce") * 1e6)) if "sermaye_mn_tl" in meta else {}
    rows = []
    for i, (t0, donem) in enumerate(dates):
        t1 = dates[i + 1][0] if i + 1 < len(dates) else bugun
        price0 = px.loc[px.index <= t0].ffill().iloc[-1] if (px.index <= t0).any() else pd.Series(dtype=float)
        mc = {k: float(price0[k]) * shares[k] for k in price0.index if k in shares and pd.notna(price0[k]) and shares[k] > 0}
        with tempfile.TemporaryDirectory() as tmp:
            kesit(kap, donem, Path(tmp))
            sc = screen(tmp, cpi[cpi.index <= donem], fx[fx.index <= donem], market_caps=mc, meta=meta)
        sec = secim(sc, donem)
        evren = [k for k in sc.index if str(sc.at[k, "son_ceyrek"]) == str(donem)] if "son_ceyrek" in sc else []
        b0 = bist[bist.index >= t0].iloc[0] if (bist.index >= t0).any() else np.nan
        b1 = bist[bist.index <= t1].iloc[-1] if (bist.index <= t1).any() else np.nan
        rows.append({"dengeleme": t0.strftime("%Y-%m-%d"), "bitis": t1.strftime("%Y-%m-%d"), "donem": str(donem),
                     "hisse_sayisi": len(sec), "evren": len(evren), "portfoy": getiri(px, sec, t0, t1),
                     "evren_ew": getiri(px, evren, t0, t1), "bist100": b1 / b0 - 1 if pd.notna(b0) and b0 else np.nan,
                     "hisseler": " ".join(sec)})
    d = pd.DataFrame(rows)
    for c in ("portfoy", "evren_ew", "bist100"):
        d[c + "_kum"] = (1 + d[c].fillna(0)).cumprod() * 100
    return d


def section(d: pd.DataFrame) -> str:
    from . import theme
    if d is None or not len(d):
        return ("<h2 id='gecmis-test'>Geçmiş testi</h2><p class='muted'>Bilanço geçmişi geriye dolduruluyor (2023 4. çeyreğe kadar); "
                "yeterli dönem olunca burada sonuç görünecek.</p>")
    e = html.escape
    last = d.iloc[-1]
    rows = "".join(f"<tr><td class='l'>{e(r['dengeleme'])} → {e(r['bitis'])}</td><td class='l'>{e(r['donem'])}</td><td>{int(r['hisse_sayisi'])}</td>"
                   f"<td>{theme.pct(r['portfoy'], 1, True)}</td><td>{theme.pct(r['bist100'], 1, True)}</td><td>{theme.pct(r['evren_ew'], 1, True)}</td>"
                   f"<td class='l'>{e(str(r['hisseler'])[:120])}</td></tr>" for _, r in d.iterrows())
    return f"""<h2 id='gecmis-test'>Geçmiş testi <span class='muted'>{len(d)} dönem</span></h2>
<p class='lead'>Kalite ve çarpan kurallarıyla seçilen eşit ağırlıklı portföy, yalnızca o tarihte açıklanmış bilançolarla kuruldu.
Toplam: portföy <b>{theme.pct(last['portfoy_kum']/100-1, 1, True)}</b>, BIST 100 {theme.pct(last['bist100_kum']/100-1, 1, True)},
eşit ağırlıklı evren {theme.pct(last['evren_ew_kum']/100-1, 1, True)}.</p>
<div class='wrap'><table><tr><th class='l'>Dönem</th><th class='l'>Bilinen son çeyrek</th><th>Hisse</th><th>Portföy</th><th>BIST 100</th>
<th>Evren (eşit)</th><th class='l'>Seçilenler</th></tr>{rows}</table></div>
<p class='m'>Nominal TL getirileri; işlem maliyeti, vergi ve temettü yok; açıklanma gecikmesi 75 gün (yıl sonu 100). İNA kullanılmaz.
Az sayıda dönem istatistiksel olarak anlamlı değildir; geçmiş sonuçlar gelecek için gösterge değildir; yatırım tavsiyesi değildir.</p>"""
