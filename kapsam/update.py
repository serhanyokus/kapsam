"""Otomatik gerçek veri güncellemesi.

GitHub Actions bu modülü her iş günü çalıştırır (bkz. .github/workflows/guncelle.yml):

1. TCMB EVDS: aylık TÜFE ve günlük USD/TRY  → data/gercek/tufe_aylik.csv, kur_gunluk.csv, makro_ceyrek.csv
2. Piyasa: takip listesindeki hisselerin ve XU100'ün günlük fiyatları → data/gercek/fiyatlar.csv
3. KAP finansal tabloları: data/gercek/kap/ klasörüne bırakılan HISSE_YYYY_A.xlsx dosyaları
   → her şirket için araştırma notu ve Excel modeli (docs/rapor/)
4. Olay çalışması: config/takip.json'daki olaylar için gerçek fiyatlarla CAR
5. Durum sayfası: docs/rapor/index.html ve durum.json

Bir kaynak hata verirse önceki veri korunur ve hata durum sayfasında gösterilir; hiçbir adım
diğerlerini durdurmaz.
"""
from __future__ import annotations

import base64
import html
import io
import json
import os
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from . import graph as kg
from . import i18n, pipeline, report, risk, sectors, theme, valuation
from .data import evds as evds_mod
from .data.market import Market, completed_sessions, fill_last_close, returns, summary

ROOT = Path(__file__).resolve().parents[1]


@dataclass
class Paths:
    root: Path = ROOT

    @property
    def config(self): return self.root / "config" / "takip.json"
    @property
    def data(self): return self.root / "data" / "gercek"
    @property
    def kap(self): return self.data / "kap"
    @property
    def out(self): return self.root / "docs" / "rapor"


@dataclass
class Status:
    started: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    steps: dict = field(default_factory=dict)

    def ok(self, step, detail=""):
        self.steps[step] = {"durum": "tamam", "detay": detail}

    def fail(self, step, err):
        self.steps[step] = {"durum": "hata", "detay": str(err)[:300]}

    def skip(self, step, why):
        self.steps[step] = {"durum": "atlandı", "detay": why}


def gizli() -> bool:
    """Gizli sürüm (KAPSAM_GIZLI=1): sınıf etiketleri üretilir, site yayınlanmaz, zip olarak indirilir."""
    return os.environ.get("KAPSAM_GIZLI", "") == "1"


def load_config(p: Paths) -> dict:
    cfg = json.loads(p.config.read_text(encoding="utf-8"))
    cfg.setdefault("baslangic", "2022-01-01")
    cfg.setdefault("hisseler", [])
    cfg.setdefault("olaylar", [])
    return cfg


def _ddmmyyyy(d: str) -> str:
    return pd.Timestamp(d).strftime("%d-%m-%Y")


def step_macro(p: Paths, cfg: dict, st: Status, client=None):
    key = os.getenv("EVDS_API_KEY")
    if client is None and not key:
        st.skip("makro", "EVDS_API_KEY tanımlı değil (GitHub → Settings → Secrets → Actions)")
        return
    try:
        c = client or evds_mod.EVDSClient(key)
        start, end = _ddmmyyyy(cfg["baslangic"]), datetime.now().strftime("%d-%m-%Y")
        cpi_old = c.series(evds_mod.SERIES["cpi"], start, end)   # TÜFE 2003=100 (Ocak 2026'da durdu)
        fx = c.series(evds_mod.SERIES["usdtry"], start, end)
        if cpi_old.empty or fx.empty:
            raise ValueError("EVDS boş yanıt döndü")
        code_new = cfg.get("tufe_2025_kodu") or (c.find_cpi_2025() if hasattr(c, "find_cpi_2025") else None)
        cpi_new = None
        if code_new:
            try:
                cpi_new = c.series(code_new, start, end)
            except Exception:  # noqa: BLE001
                cpi_new = None
        tf = p.data / "tufe_aylik.csv"
        existing, src = None, pd.Series(dtype=object)
        if tf.exists():
            old_df = pd.read_csv(tf, index_col=0, parse_dates=True)
            old_df.index = old_df.index + pd.offsets.MonthEnd(0)
            existing = old_df.iloc[:, 0]
            src = old_df["kaynak"] if "kaynak" in old_df else src
        cpi_old.index = cpi_old.index + pd.offsets.MonthEnd(0)
        if cpi_new is not None:
            cpi_new.index = cpi_new.index + pd.offsets.MonthEnd(0)
        cpi, note = evds_mod.merge_cpi(existing, cpi_old, cpi_new)
        kaynak = src.reindex(cpi.index)
        kaynak.loc[cpi_old.index] = "TÜİK TÜFE 2003=100 (EVDS TP.FG.J0)"
        if cpi_new is not None:
            kaynak.loc[cpi.index > cpi_old.index[-1]] = f"zincirlenmiş: TÜİK 2025=100 (EVDS {code_new}) aylık değişim"
        p.data.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"tufe": cpi, "kaynak": kaynak.fillna("kayıtlı seri")}).to_csv(tf, index_label="tarih")
        fx.rename("usdtry").to_csv(p.data / "kur_gunluk.csv", index_label="tarih")
        q = evds_mod.to_quarter_end(cpi, fx)
        mq = p.data / "makro_ceyrek.csv"
        if mq.exists():   # kur verisi gelmeyen eski çeyrekleri koru
            prev = pd.read_csv(mq).set_index("period")
            q.index = q.index.astype(str)
            q = q.combine_first(prev[["cpi", "usdtry"]])
        pd.DataFrame({"period": q.index.astype(str), "cpi": q["cpi"].values, "usdtry": q["usdtry"].values}).to_csv(
            mq, index=False)
        st.ok("makro", f"TÜFE son: {cpi.index[-1]:%Y-%m} ({note}{'; 2025=100 kodu: ' + code_new if code_new else '; 2025=100 serisi bulunamadı, config/takip.json → tufe_2025_kodu'}), kur son: {fx.index[-1]:%Y-%m-%d}")
    except Exception as e:  # noqa: BLE001
        st.fail("makro", e)


def _download_chunks(m: Market, tickers: list[str], start: str, chunk: int = 60, pause: float = 1.0) -> tuple[pd.DataFrame, list[str]]:
    """Çok sayıda hisseyi parça parça indirir; bir parça hata verirse diğerleri etkilenmez."""
    import time
    frames, failed = [], []
    for i in range(0, len(tickers), chunk):
        part = tickers[i:i + chunk]
        try:
            df = m.prices(part, start, with_index=(i == 0))
            frames.append(df)
        except Exception:  # noqa: BLE001
            failed += part
        if pause and i + chunk < len(tickers):
            time.sleep(pause)
    if not frames:
        return pd.DataFrame(), failed
    px = pd.concat(frames, axis=1)
    px = px.loc[:, ~px.columns.duplicated()].sort_index()
    return px, failed


def step_prices(p: Paths, cfg: dict, st: Status, market: Market | None = None, universe_df: pd.DataFrame | None = None,
                now: pd.Timestamp | None = None):
    """Takip listesi + (evren='tum' ise) borsadaki TÜM hisselerin günlük düzeltilmiş fiyatları.
    Tüm hisseler data/gercek/fiyat/YYYY.csv dosyalarına yıllara bölünerek yazılır; fiyatlar.csv takip listesidir."""
    watch = [h["kod"] for h in cfg["hisseler"]]
    every = list(universe_df["kod"]) if (cfg.get("evren") == "tum" and universe_df is not None and len(universe_df)) else []
    tickers = list(dict.fromkeys(watch + every))
    if not tickers:
        st.skip("fiyat", "Takip listesi boş")
        return
    try:
        m = market or Market()
        px, failed = _download_chunks(m, tickers, cfg["baslangic"], pause=0 if market else 1.0)
        if px.empty:
            raise ValueError("Fiyat verisi boş")
        px = completed_sessions(px, now)                       # seans içindeki anlık fiyatı kapanış diye kaydetme
        if px.empty:
            raise ValueError("Kapanmış seans fiyatı yok")
        closes = {}
        if universe_df is not None and universe_df.attrs.get("taze") and "kapanis" in universe_df:
            closes = pd.to_numeric(universe_df.set_index("kod")["kapanis"], errors="coerce").dropna().to_dict()
        px, filled = fill_last_close(px, closes)               # Yahoo'nun boş bıraktığı son kapanışlar: İş Yatırım
        p.data.mkdir(parents=True, exist_ok=True)
        cols = [c for c in watch if c in px.columns] + (["XU100"] if "XU100" in px.columns else [])
        px[cols].dropna(how="all").to_csv(p.data / "fiyatlar.csv", index_label="tarih")
        if every:
            risk.save_prices_by_year(px, p.data / "fiyat")
        shares = {}
        for h in cfg["hisseler"]:
            shares[h["kod"]] = h.get("hisse_sayisi") or m.shares(h["kod"])
        (p.data / "hisse_sayilari.json").write_text(json.dumps(shares, indent=1), encoding="utf-8")
        have = [t for t in tickers if t in px.columns and px[t].notna().any()]
        miss_w = [t for t in watch if t not in have]
        bos = [t for t in watch if t in px.columns and px[t].notna().any() and pd.isna(px[t].iloc[-1])]
        detail = (f"{len(have)}/{len(tickers)} hisse (takip listesi {len(watch) - len(miss_w)}/{len(watch)}), "
                  f"son tarih {px.index[-1]:%Y-%m-%d}" + (f"; takipte eksik: {', '.join(miss_w)}" if miss_w else "")
                  + (f"; son kapanış İş Yatırım'dan: {len(filled)} hisse" if filled else ""))
        if bos:
            st.fail("fiyat", f"{detail}; son gün ({px.index[-1]:%Y-%m-%d}) fiyatı boş: {', '.join(bos)}; değerleme önceki kapanışla yapıldı")
        else:
            st.ok("fiyat", detail)
    except Exception as e:  # noqa: BLE001
        st.fail("fiyat", e)


def _all_prices(p: Paths) -> pd.DataFrame:
    full = risk.load_prices(p.data / "fiyat") if (p.data / "fiyat").exists() else pd.DataFrame()
    if not full.empty:
        return full
    fp = p.data / "fiyatlar.csv"
    return pd.read_csv(fp, index_col=0, parse_dates=True) if fp.exists() else pd.DataFrame()


def step_risk(p: Paths, cfg: dict, st: Status, universe_df: pd.DataFrame | None = None,
              today: pd.Timestamp | None = None) -> pd.DataFrame | None:
    """Tüm hisseler için risk tablosu; takip listesi ve sektör korelasyonu her gün, tüm piyasa matrisleri haftalık."""
    px = _all_prices(p)
    if px.empty or "XU100" not in px:
        st.skip("risk", "Fiyat verisi yok")
        return None
    try:
        today = today or pd.Timestamp.today()
        out = p.out / "risk"
        out.mkdir(parents=True, exist_ok=True)
        r = risk.window(risk.log_returns(px))
        cov, corr = risk.cov_corr(r)
        cpi = _read_csv_series(p.data / "tufe_aylik.csv") if (p.data / "tufe_aylik.csv").exists() else None
        fx = _read_csv_series(p.data / "kur_gunluk.csv") if (p.data / "kur_gunluk.csv").exists() else None
        tab = risk.risk_table(px, cpi_monthly=cpi, usdtry=fx, corr=corr)
        meta = universe_df.set_index("kod")[["ad", "sektor"]] if universe_df is not None and len(universe_df) else None
        if meta is None and (p.root / "config" / "bist_evren.csv").exists():
            meta = pd.read_csv(p.root / "config" / "bist_evren.csv").set_index("kod")[["ad", "sektor"]]
        if meta is not None:
            attrs = dict(tab.attrs)
            tab = meta.reindex(tab.index).join(tab)
            tab.attrs.update(attrs)
        tab = tab.replace([np.inf, -np.inf], np.nan)
        tab.to_csv(out / "risk_ozet.csv")
        watch = [h["kod"] for h in cfg["hisseler"] if h["kod"] in corr.index]
        corr.loc[watch, watch].round(4).to_csv(out / "takip_korelasyon.csv")
        cov.loc[watch, watch].round(6).to_csv(out / "takip_kovaryans.csv")
        sec = risk.sector_corr(corr.drop(index="XU100", columns="XU100", errors="ignore"), meta["sektor"]) if meta is not None else None
        if sec is not None:
            sec.round(3).to_csv(out / "sektor_korelasyon.csv")
        corr.round(4).to_csv(out / "korelasyon_tum.csv.gz", compression="gzip")
        cov.round(6).to_csv(out / "kovaryans_tum.csv.gz", compression="gzip")
        lw, delta = risk.ledoit_wolf_all(r.drop(columns="XU100", errors="ignore"))
        lw.round(6).to_csv(out / "kovaryans_ledoit_wolf.csv.gz", compression="gzip")
        info = {"tarih": f"{today:%Y-%m-%d}", "pencere": tab.attrs.get("baslangic", "") + " – " + tab.attrs.get("bitis", ""),
                "hisse_sayisi": int(len(corr)), "lw_hisse_sayisi": int(len(lw)), "lw_kucultme": delta,
                "az_veri_hisse": int((tab["gozlem"] < risk.RELIABLE_OBS).sum())}
        (out / "matris_bilgi.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
        (out / "index.html").write_text(theme.restyle(risk_page(tab, corr.loc[watch, watch], sec, info, st.started), "risk/index.html", "../", "tr", "risk/index.html"),
                                        encoding="utf-8")
        avg = tab["ort_korelasyon"].median() if "ort_korelasyon" in tab else np.nan
        st.ok("risk", f"{len(tab)} hisse; medyan yıllık oynaklık %{tab['oynaklik_yillik'].median()*100:.0f}, "
              f"medyan beta {tab['beta'].median():.2f}, ort. korelasyon {avg:.2f}; korelasyon, kovaryans ve Ledoit–Wolf "
              f"matrisleri {len(lw)} hisse (az veri: {info['az_veri_hisse']})")
        return tab
    except Exception as e:  # noqa: BLE001
        st.fail("risk", e)
        return None



PORTFOLIO_TOOL = """<h2>Portföy aracı</h2>
<p class="muted">Hisse ekleyin (en fazla 25). Araç, tüm piyasanın Ledoit–Wolf kovaryans matrisini tarayıcıda açar ve seçiminiz için korelasyonu,
portföy oynaklığını ve her hissenin riske katkısını hesaplar. Ağırlıkları değiştirebilirsiniz (toplam otomatik 100'e ölçeklenir).</p>
<div class="card">
<div class="search" style="max-width:420px"><input id="pi" list="pl" placeholder="Hisse kodu yazın ve Enter'a basın (ör. THYAO)" autocomplete="off"></div>
<datalist id="pl"></datalist>
<div class="chips" id="pc"></div>
<div style="display:flex;gap:10px;flex-wrap:wrap"><button class="btn" id="pe">Eşit ağırlık</button><button class="btn sec" id="px">Temizle</button>
<button class="btn sec" id="pb">Örnek: BIST-30 bankaları</button></div>
<div id="po" class="muted" style="margin-top:14px">Matris yükleniyor…</div>
</div>
<script>
(async()=>{
const out=document.getElementById('po'),inp=document.getElementById('pi'),chips=document.getElementById('pc');
let T=[],M=null,ix={},sel=[],w={};
try{const r=await fetch('kovaryans_ledoit_wolf.csv.gz');if(!r.ok)throw 0;
 const txt=await new Response(r.body.pipeThrough(new DecompressionStream('gzip'))).text();
 const L=txt.trim().split(/\\r?\\n/);T=L[0].split(',').slice(1);M=L.slice(1).map(l=>l.split(',').slice(1).map(Number));
 T.forEach((t,i)=>ix[t]=i);document.getElementById('pl').innerHTML=T.map(t=>`<option value="${t}">`).join('');
 out.textContent='Hazır: '+T.length+' hisse. Başlamak için hisse ekleyin.';
}catch(e){out.textContent='Matris yüklenemedi (sayfa yerel dosyadan açılmış olabilir). Yayımlanan sitede çalışır.';return}
const pct=v=>(v*100).toFixed(1).replace('.',',')+'%';
function add(t){t=t.trim().toUpperCase();if(!(t in ix)||sel.includes(t)||sel.length>=25)return;sel.push(t);w[t]=1;render()}
function render(){chips.innerHTML=sel.map(t=>`<span class="chip"><b>${t}</b><input data-t="${t}" value="${w[t]}" style="width:56px;padding:4px 8px;margin:0;font-size:13px" title="Ağırlık"><button data-x="${t}" title="Çıkar">×</button></span>`).join('');
 chips.querySelectorAll('input').forEach(i=>i.oninput=()=>{w[i.dataset.t]=Math.max(0,parseFloat(i.value.replace(',','.'))||0);calc()});
 chips.querySelectorAll('button').forEach(b=>b.onclick=()=>{sel=sel.filter(x=>x!==b.dataset.x);delete w[b.dataset.x];render()});calc()}
function calc(){if(sel.length<2){out.innerHTML=sel.length?'En az iki hisse ekleyin.':'Başlamak için hisse ekleyin.';return}
 const n=sel.length,id=sel.map(t=>ix[t]),C=id.map(i=>id.map(j=>M[i][j]));let s=sel.reduce((a,t)=>a+w[t],0);if(!s){out.textContent='Ağırlıkların toplamı sıfır.';return}
 const W=sel.map(t=>w[t]/s),vol=id.map((i,k)=>Math.sqrt(C[k][k]));const CW=C.map(r=>r.reduce((a,c,j)=>a+c*W[j],0));
 const pv=W.reduce((a,x,k)=>a+x*CW[k],0),ps=Math.sqrt(pv),avg=W.reduce((a,x,k)=>a+x*vol[k],0),rc=W.map((x,k)=>x*CW[k]/pv);
 const col=v=>{const a=Math.min(1,Math.abs(v));return v>=0?`rgba(215,0,21,${a*0.55})`:`rgba(0,113,227,${a*0.55})`};
 let h=`<div class="kpis" style="margin:8px 0 18px"><div class="kpi"><span>Portföy yıllık oynaklık</span><b>${pct(ps)}</b><span>${n} hisse</span></div>`+
 `<div class="kpi"><span>Ağırlıklı ortalama oynaklık</span><b>${pct(avg)}</b><span>çeşitlendirme olmasaydı</span></div>`+
 `<div class="kpi"><span>Çeşitlendirme oranı</span><b>${(avg/ps).toFixed(2).replace('.',',')}</b><span>1'den büyük = fayda</span></div>`+
 `<div class="kpi"><span>Riskin en büyük kaynağı</span><b>${sel[rc.indexOf(Math.max(...rc))]}</b><span>${pct(Math.max(...rc))} katkı</span></div></div>`;
 h+='<div class="tw"><table><tr><th class="l">Hisse</th><th>Ağırlık</th><th>Oynaklık</th><th>Riske katkı</th>'+sel.map(t=>`<th>${t}</th>`).join('')+'</tr>'+
 sel.map((t,k)=>`<tr><td class="l"><a href="../${t}.html"><b>${t}</b></a></td><td>${pct(W[k])}</td><td>${pct(vol[k])}</td><td>${pct(rc[k])}</td>`+
 sel.map((u,j)=>{const c=C[k][j]/(vol[k]*vol[j]);return `<td style="background:${col(k===j?0:c)}">${c.toFixed(2).replace('.',',')}</td>`}).join('')+'</tr>').join('')+'</table></div>'+
 '<p class="m">Korelasyonlar ve oynaklıklar Ledoit–Wolf küçültülmüş kovaryanstan (son 1 yıl, yıllık). Riske katkı: hissenin portföy varyansındaki payı.</p>';
 out.innerHTML=h}
inp.onkeydown=e=>{if(e.key==='Enter'){add(inp.value);inp.value=''}};inp.onchange=()=>{if(inp.value in ix){add(inp.value);inp.value=''}};
document.getElementById('pe').onclick=()=>{sel.forEach(t=>w[t]=1);render()};
document.getElementById('px').onclick=()=>{sel=[];w={};render()};
document.getElementById('pb').onclick=()=>{['AKBNK','GARAN','ISCTR','YKBNK','VAKBN'].forEach(add)};
['THYAO','BIMAS','ASELS','TUPRS','AKBNK'].forEach(add);
})();
</script>"""


def risk_page(tab: pd.DataFrame, wcorr: pd.DataFrame, sec: pd.DataFrame | None, info: dict, stamp: str) -> str:
    e = html.escape
    cols = [("ad", "Şirket", "t"), ("sektor", "Sektör", "t"), ("guvenilirlik", "Güvenilirlik", "t"), ("gozlem", "Gün", "n"),
            ("getiri_yillik", "Getiri 1Y", "p"), ("reel_getiri_yillik", "Reel getiri", "p"),
            ("usd_getiri_yillik", "USD getiri", "p"), ("oynaklik_yillik", "Oynaklık", "p"), ("beta", "Beta", "x"),
            ("korelasyon_xu100", "Kor. XU100", "x"), ("ozgun_oynaklik", "Özgün oynaklık", "p"), ("max_dusus", "Max düşüş", "p"),
            ("var95_gunluk", "VaR95 (gün)", "p"), ("es95_gunluk", "ES95 (gün)", "p"), ("getiri_oynaklik_orani", "Getiri/oynaklık", "x"),
            ("ort_korelasyon", "Ort. korelasyon", "x"), ("en_yakin_3", "En çok birlikte hareket eden", "t")]
    cols = [c for c in cols if c[0] in tab.columns]

    def cell(v, kind):
        if kind == "t" or isinstance(v, str):
            return f"<td class='l'>{e('' if pd.isna(v) else str(v))}</td>"
        if pd.isna(v):
            return "<td data-v=''>–</td>"
        if kind == "n":
            return f"<td data-v='{v}'>{int(v)}</td>"
        return f"<td data-v='{v:.6f}'>{theme.pct(v)}</td>" if kind == "p" else f"<td data-v='{v:.6f}'>{theme.num(v)}</td>"
    head = "<th class='l'>Kod</th>" + "".join(f"<th{' class=l' if k == 't' else ''}>{e(lab)}</th>" for _, lab, k in cols)
    body = "".join(f"<tr><td class='l'><b>{e(t)}</b></td>" + "".join(cell(r.get(c), k) for c, _, k in cols) + "</tr>"
                   for t, r in tab.iterrows())
    imgs = ""
    if len(wcorr) > 2:
        order = risk.cluster_order(wcorr)
        imgs += f"<h2>Takip listesi korelasyon ısı haritası (kümelenmiş)</h2><img src='{risk.heatmap_png(wcorr.loc[order, order])}' alt='Korelasyon'>"
    if sec is not None and len(sec) > 2:
        imgs += f"<h2>Sektörler arası ortalama korelasyon</h2><img src='{risk.heatmap_png(sec)}' alt='Sektör korelasyonu'>"
    files = [("risk_ozet.csv", "Risk tablosu (tüm hisseler)"), ("takip_korelasyon.csv", "Takip listesi korelasyon"),
             ("takip_kovaryans.csv", "Takip listesi kovaryans (yıllık)"), ("sektor_korelasyon.csv", "Sektör korelasyonu"),
             ("korelasyon_tum.csv.gz", "Tüm hisseler korelasyon matrisi"), ("kovaryans_tum.csv.gz", "Tüm hisseler kovaryans (yıllık, örnek)"),
             ("kovaryans_ledoit_wolf.csv.gz", "Tüm hisseler Ledoit–Wolf kovaryans (pozitif tanımlı)")]
    links = " · ".join(f"<a href='{f}'>{e(lab)}</a>" for f, lab in files)
    lw = info.get("lw_kucultme")
    return f"""<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>KAPSAM · Risk ve korelasyon</title><style>
body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;margin:16px;color:#1d2433}}h2{{font-size:15px;margin-top:22px}}
input{{font-size:14px;padding:6px 10px;width:280px;max-width:100%}}.wrap{{overflow-x:auto}}img{{max-width:100%}}
table{{border-collapse:collapse;font-size:12px;white-space:nowrap}}th{{position:sticky;top:0;background:#f5f7fb;cursor:pointer}}
th,td{{border-bottom:1px solid #eef1f5;padding:4px 8px;text-align:right}}.l{{text-align:left}}.m{{color:#6b7385;font-size:12px}}
</style></head><body><div class="eyebrow">Risk</div><h1>Riski ölçün. Birlikte hareketi görün.</h1>
<p class="lead">Her hisse için oynaklık, beta, VaR ve en büyük düşüş; tüm piyasa için korelasyon, kovaryans ve Ledoit–Wolf matrisleri.</p>
<p class="m">{len(tab)} hisse · pencere: son 252 işlem günü ({e(tab.attrs.get('baslangic', ''))} – {e(tab.attrs.get('bitis', ''))}) · {e(stamp[:16].replace('T', ' '))} UTC.
Günlük log getiri; yıllıklaştırma 252 gün. Beta ve korelasyon BIST 100'e göre. Reel getiri TÜFE, USD getiri TCMB kuru ile.
Yıllık enflasyon: {'' if pd.isna(tab.attrs.get('yillik_enflasyon')) else f"%{tab.attrs['yillik_enflasyon']*100:.1f}"}.
Tüm matrisler her gün güncellenir ({e(str(info.get('tarih', '–')))}): Ledoit–Wolf küçültme katsayısı {'' if lw is None else f'{lw:.2f}'}, {info.get('lw_hisse_sayisi', '–')} hisse.
120 işlem gününden az verisi olan {info.get('az_veri_hisse', 0)} hisse (yeni halka arzlar) dahildir; 'Güvenilirlik' sütununa bakın.</p>
<p>İndir: {links}</p>
{PORTFOLIO_TOOL}
{imgs}
<h2>Risk tablosu</h2><input id="q" placeholder="Kod, şirket veya sektör ara" oninput="f()">
<div class="wrap"><table id="t"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>
<p class="m">VaR95/ES95: günlük %5 en kötü getiri eşiği ve o günlerin ortalama kaybı (tarihsel). Özgün oynaklık: piyasa (beta) etkisi çıkarıldıktan sonra kalan.
Getiri/oynaklık: risksiz faiz düşülmemiş basit oran. Fiyatlar Yahoo Finance (gecikmeli, bölünme ve bedelsize göre düzeltilmiş). Yatırım tavsiyesi değildir.</p>
<script>
function f(){{const q=document.getElementById('q').value.toLocaleLowerCase('tr');for(const r of document.querySelectorAll('#t tbody tr'))r.style.display=r.innerText.toLocaleLowerCase('tr').includes(q)?'':'none'}}
document.querySelectorAll('#t th').forEach((th,i)=>th.onclick=()=>{{const tb=document.querySelector('#t tbody');const rs=[...tb.rows];const d=th.dataset.d=th.dataset.d==='1'?'0':'1';
rs.sort((a,b)=>{{const x=a.cells[i].dataset.v??a.cells[i].innerText,y=b.cells[i].dataset.v??b.cells[i].innerText;const nx=parseFloat(x),ny=parseFloat(y);
const c=(isNaN(nx)||isNaN(ny))?String(x).localeCompare(String(y),'tr'):nx-ny;return d==='1'?-c:c}});rs.forEach(r=>tb.appendChild(r))}});
</script></body></html>"""


def _read_csv_series(path: Path) -> pd.Series:
    df = pd.read_csv(path, index_col=0, parse_dates=True)
    return df.iloc[:, 0]


FILING_LAG_DAYS = {1: 75, 2: 75, 3: 75, 4: 100}     # çeyrek sonundan sonra raporun beklendiği en geç gün (yaklaşık)
WINDOW_OPEN_DAYS = 25                                 # bu günden itibaren yeni rapor gelebilir
RECHECK_DAYS = 3


def expected_latest(today: pd.Timestamp) -> pd.Period:
    """Bugün itibarıyla tüm şirketlerin yayımlamış olması beklenen en son çeyrek."""
    q = pd.Period(today, freq="Q") - 1
    while today < q.end_time + pd.Timedelta(days=FILING_LAG_DAYS[q.quarter]):
        q -= 1
    return q


def needs_check(today: pd.Timestamp, latest_stored: pd.Period | None, last_check: pd.Timestamp | None) -> bool:
    """Yeni bir rapor gelmiş olabilir mi ve son kontrolden beri yeterli zaman geçti mi?"""
    if latest_stored is None or last_check is None:
        return True
    exp = expected_latest(today)
    if latest_stored < exp:                                   # beklenen rapor eksik: kontrol et
        return (today - last_check).days >= RECHECK_DAYS
    nxt = latest_stored + 1
    window_open = today >= nxt.end_time + pd.Timedelta(days=WINDOW_OPEN_DAYS)
    return window_open and (today - last_check).days >= RECHECK_DAYS


def step_universe(p: Paths, cfg: dict, st: Status, getter=None) -> pd.DataFrame | None:
    """Tüm BIST hisselerinin listesi, sektörü, fiyatı ve piyasa değeri (tek istek)."""
    from .data import universe
    path = p.root / "config" / "bist_evren.csv"
    if cfg.get("evren", "takip") != "tum" and getter is None and not cfg.get("evren_fiyat", True):
        st.skip("evren", "Evren kapalı")
        return universe.load(path) if path.exists() else None
    try:
        df = universe.fetch(getter)
        if len(df) < 50 and getter is None:
            raise ValueError(f"yalnızca {len(df)} hisse okundu; kaynak düzeni değişmiş olabilir")
        path.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(path, index=False)
        df.attrs["taze"] = True        # bu çalıştırmada indirildi: 'kapanis' son kapanmış seansın fiyatı
        counts = df["tur"].value_counts().to_dict()
        st.ok("evren", f"{len(df)} hisse ({', '.join(f'{k}: {v}' for k, v in counts.items())})")
        return df
    except Exception as e:  # noqa: BLE001
        if path.exists():
            st.fail("evren", f"{e}; son kayıtlı liste kullanıldı")
            return universe.load(path)
        st.fail("evren", e)
        return None


def _latest_stored(folder: Path) -> dict[str, pd.Period]:
    out: dict[str, pd.Period] = {}
    for t, files in pipeline.discover(folder).items() if folder.exists() else []:
        out[t] = max(pd.Period(year=int(f.stem.split("_")[1]), quarter=(int(f.stem.split("_")[2]) - 1) // 3 + 1, freq="Q")
                     for f in files)
    return out


def plan_tables(p: Paths, cfg: dict, universe_df: pd.DataFrame | None, today: pd.Timestamp | None = None) -> list[str]:
    """Bugün hangi hisselerin tabloları okunacak: takip listesi önce, sonra hiç bakılmamışlar, sonra en eski kontrol."""
    today = today or pd.Timestamp.today().normalize()
    watch = [h["kod"] for h in cfg["hisseler"]]
    pool = list(dict.fromkeys(watch + (list(universe_df["kod"]) if cfg.get("evren") == "tum" and universe_df is not None else [])))
    track = json.loads((p.data / "kontrol.json").read_text()) if (p.data / "kontrol.json").exists() else {}
    stored = _latest_stored(p.kap)
    due = []
    for t in pool:
        last = pd.Timestamp(track[t]["son_kontrol"]) if t in track else None
        if track.get(t, {}).get("durum") == "desteklenmiyor" and last is not None and (today - last).days < 90:
            continue
        if needs_check(today, stored.get(t), last):
            due.append((0 if t in watch else 1, 0 if last is None else 1, last or pd.Timestamp(0), t))
    due.sort()
    limit = int(cfg.get("gunluk_limit", 150))
    return [t for *_, t in due[:limit]]


def step_tables(p: Paths, cfg: dict, st: Status, source=None, universe_df: pd.DataFrame | None = None,
                today: pd.Timestamp | None = None) -> None:
    """Takip listesindeki her hisse için finansal tabloları çeker; yalnızca YENİ dönemleri kaydeder."""
    if cfg.get("tablo_kaynagi", "ekofin") in (None, "yok"):
        st.skip("tablo", "Otomatik tablo kaynağı kapalı (config: tablo_kaynagi)")
        return
    today = today or pd.Timestamp.today().normalize()
    tickers = plan_tables(p, cfg, universe_df, today)
    if not tickers:
        st.ok("tablo", "Yeni rapor beklenen hisse yok (tüm kayıtlar güncel)")
        return
    from .data.sources import EkofinSource, UnsupportedFormat, store
    src = source or EkofinSource()
    track_path = p.data / "kontrol.json"
    track = json.loads(track_path.read_text()) if track_path.exists() else {}
    new, notes, failed, unsupported = 0, [], [], 0
    for t in tickers:
        rec = {"son_kontrol": str(today.date())}
        try:
            f = src.fetch(t)
            n = len(store(f, p.kap))
            new += n
            notes += f.warnings[:1]
            rec.update(durum="tamam", tur=f.kind, son_donem=max(f.periods) if f.periods else None, yeni=n)
        except UnsupportedFormat as e:
            unsupported += 1
            rec.update(durum="desteklenmiyor", neden=str(e))
        except Exception as e:  # noqa: BLE001
            failed.append(f"{t}: {e}")
            rec.update(durum="hata", neden=str(e)[:200])
        track[t] = rec
        p.data.mkdir(parents=True, exist_ok=True)
        track_path.write_text(json.dumps(track, ensure_ascii=False, indent=1), encoding="utf-8")
    detail = (f"{len(tickers)} hisse kontrol edildi, {new} yeni rapor kaydedildi"
              + (f", {unsupported} desteklenmiyor" if unsupported else "") + (f", {len(failed)} hata" if failed else ""))
    if notes:
        detail += "; " + "; ".join(notes[:5]) + (" …" if len(notes) > 5 else "")
    if failed and len(failed) == len(tickers):
        st.fail("tablo", "; ".join(failed[:5]))
    else:
        st.ok("tablo", detail)


COMPARE = [("Raporlanan net marj", "raporlanan_net_marj", "p"), ("Temel net marj (parasal etki hariç)", "temel_net_marj", "p"),
           ("Parasal kazanç / net kâr (YB)", "parasal_kazanc_net_kar_ytd", "p"), ("Reel hasılat büyümesi (yıllık)", "reel_hasilat_yillik", "p"),
           ("F/K (son 12 ay)", "fk_ttm", "x"), ("PD/DD", "pd_dd", "x"), ("Reel getiri (1 yıl)", "reel_getiri_yillik", "p"),
           ("Yıllık oynaklık", "oynaklik_yillik", "p"), ("Beta", "beta", "n")]


def step_tamamla(p: Paths, st: Status, universe_df: pd.DataFrame | None, today: pd.Timestamp | None = None, limit: int = 150,
                 fetcher=None) -> None:
    """Eksik tablolu şirketleri İş Yatırım mali tablo servisinden tamamlar (gizli sürüm)."""
    from .data import isyatirim
    if universe_df is None or "kod" not in universe_df:
        st.skip("tamamla", "evren yok")
        return
    today = today or pd.Timestamp.today().normalize()
    last = expected_latest(today)
    todo = isyatirim.incomplete(p.kap, list(universe_df["kod"]))[:limit]   # her gün en fazla `limit` şirket; kalanlar ertesi gün
    if not todo:
        st.ok("tamamla", "Eksik tablolu şirket yok")
        return
    done, fail = [], []
    for t in todo:
        try:
            fin = isyatirim.is_financial(p.kap, t) or (universe_df.set_index("kod").get("tur", pd.Series(dtype=str)).get(t, "sanayi") != "sanayi")
            have = [pd.Period(year=int(f.stem.split("_")[-2]), quarter=int(f.stem.split("_")[-1]) // 3, freq="Q")
                    for f in p.kap.glob(f"{t}_*.csv")]
            last_t = max(have + [last]) if have else last          # şirketin en son yayımladığı dönemden geriye
            data = isyatirim.fetch(t, last_t, fin=fin) if fetcher is None else fetcher(t, last_t)
            if data and isyatirim.write(t, data, p.kap):
                done.append(t)
        except Exception as e:  # noqa: BLE001
            fail.append(f"{t}: {str(e)[:60]}")
    if done:                                                  # veri karantinası için tamamlanma tarihleri
        tf = p.data / "tamamlanan.json"
        rec = json.loads(tf.read_text()) if tf.exists() else {}
        rec.update({t: str(today.date()) for t in done})
        tf.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    left = isyatirim.incomplete(p.kap, todo)
    geri = _geri_doldur(p, universe_df, max(0, min(GERI_LIMIT, limit - len(todo))), fetcher) if gizli() else 0   # geçmiş testi yalnız gizli sürümde
    st.ok("tamamla", f"{len(todo)} eksik şirket denendi, {len(done)} tamamlandı (İş Yatırım), {len(left)} hâlâ eksik"
          + (f"; {len(fail)} hata" if fail else "") + (f"; geçmiş {geri} şirket için geriye dolduruldu" if geri else ""))


GERI_BAS = pd.Period("2023Q4")   # geçmiş testi için tablo geçmişi bu döneme kadar geriye doldurulur (TMS 29'un ilk yıl sonu)
GERI_LIMIT = 40                  # günde en fazla bu kadar şirket (kibar kullanım; kalanlar sonraki günlere)


def _geri_doldur(p: Paths, universe_df: pd.DataFrame, limit: int, fetcher=None) -> int:
    """En eski raporu GERI_BAS'tan yeni olan şirketlerin önceki 8 çeyreğini İş Yatırım'dan indirir (geçmiş testi için)."""
    from .data import isyatirim
    if limit <= 0:
        return 0
    adaylar = []
    for t in universe_df["kod"]:
        have = [pd.Period(year=int(f.stem.split("_")[-2]), quarter=int(f.stem.split("_")[-1]) // 3, freq="Q") for f in p.kap.glob(f"{t}_*.csv")]
        if have and min(have) > GERI_BAS:
            adaylar.append((min(have), t))
    n = 0
    for first, t in sorted(adaylar, reverse=True)[:limit]:     # en kısa geçmişi olanlar önce
        try:
            fin = isyatirim.is_financial(p.kap, t)
            data = isyatirim.fetch(t, first - 1, fin=fin) if fetcher is None else fetcher(t, first - 1)
            data = {k: v for k, v in (data or {}).items() if k >= GERI_BAS}
            if data and isyatirim.write(t, data, p.kap):
                n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


def write_seo_files(out: Path) -> int:
    """sitemap.xml, robots.txt ve paylaşım görseli (og.png)."""
    today = pd.Timestamp.today().strftime("%Y-%m-%d")
    urls = sorted(f.relative_to(out).as_posix() for f in out.rglob("*.html"))
    body = "".join(f"<url><loc>{theme.SITE}{html.escape(u)}</loc><lastmod>{today}</lastmod>"
                   f"<changefreq>{'daily' if u.count('/') <= 1 else 'weekly'}</changefreq></url>" for u in urls)
    (out / "sitemap.xml").write_text("<?xml version='1.0' encoding='UTF-8'?><urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
                                     + body + "</urlset>", encoding="utf-8")
    (out / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {theme.SITE}sitemap.xml\n", encoding="utf-8")
    if not (out / "og.png").exists():
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig = plt.figure(figsize=(12, 6.3), dpi=100)
        fig.patch.set_facecolor("#f5f5f7")
        fig.text(0.07, 0.62, "KAPSAM", fontsize=64, fontweight="bold", color="#1d1d1f")
        fig.text(0.07, 0.46, "Borsa İstanbul, enflasyondan arındırılmış.", fontsize=28, color="#1d1d1f")
        fig.text(0.07, 0.30, "TMS 29 düzeltmeli çeyrekler · temel kâr · İNA · kâr kalitesi · risk", fontsize=18, color="#6e6e73")
        fig.text(0.07, 0.12, "serhanyokus.github.io/kapsam", fontsize=18, color="#0071e3")
        fig.savefig(out / "og.png", facecolor=fig.get_facecolor())
        plt.close(fig)
    return len(urls)


def _turnover(tickers: list[str], days: int = 60) -> dict[str, float]:
    """Son `days` iş gününde ortalama günlük işlem hacmi (TL = kapanış × adet), Yahoo Finance."""
    if not tickers:
        return {}
    import yfinance as yf
    from .data.market import yahoo_symbol
    syms = {yahoo_symbol(t): t for t in tickers}
    d = yf.download(list(syms), period="6mo", auto_adjust=False, progress=False, group_by="column")
    close, vol = d["Close"], d["Volume"]
    if isinstance(close, pd.Series):
        close, vol = close.to_frame(list(syms)[0]), vol.to_frame(list(syms)[0])
    tv = (close * vol).tail(days).mean()
    return {syms[s]: float(v) for s, v in tv.items() if s in syms and pd.notna(v)}


def step_oran_kurum(p: Paths, st: Status, universe_df: pd.DataFrame | None) -> None:
    """Aracı kurum hedef fiyatları (haber/araştırma sayfası taraması), yalnızca gizli sürüm."""
    from . import kurumlar
    try:
        if universe_df is None or "kod" not in universe_df:
            raise RuntimeError("hisse listesi yok")
        px = {k: v for k, v in zip(universe_df["kod"], pd.to_numeric(universe_df.get("kapanis"), errors="coerce")) if pd.notna(v)}
        r = kurumlar.guncelle(p.root, universe_df, px)
        try:
            kods = sorted(set(pd.read_csv(p.root.joinpath(*kurumlar.KAYIT))["kod"].dropna()))
            kurumlar.bolunmeler(p.root, kods)
        except Exception as e:  # noqa: BLE001
            r["hatalar"].append(f"bölünme: {e}")
        st.ok("kurum_hedef", f"{r['haber']} haber açıldı, {r['yeni']} yeni hedef, toplam {r['toplam']} kayıt"
              + (f"; {len(r['hatalar'])} uyarı" if r["hatalar"] else ""))
    except Exception as e:  # noqa: BLE001
        st.fail("kurum_hedef", e)


def step_gundem(p: Paths, st: Status, universe_df: pd.DataFrame | None) -> None:
    """Türkiye/dünya göstergeleri ve haber başlıkları (gizli sürüm)."""
    from . import gundem
    try:
        names = dict(zip(universe_df["kod"], universe_df["ad"])) if universe_df is not None and "ad" in universe_df else {}
        g = gundem.build(p.root, names, gundem.focus_list(p.out, universe_df))
        try:                                                  # faiz ve enflasyon beklentisi (her iki sürüm; nötr makro veri)
            from . import oranlar
            o = oranlar.guncelle(p.root)
            g["oranlar"] = o
            parts = [f"{k}: %{v['deger']*100:.2f} ({v.get('tarih', '')}, {v.get('kaynak', '')})" for k, v in o.items()
                     if isinstance(v, dict) and "deger" in v]
            (st.ok if parts else st.fail)("oranlar", "; ".join(parts) or ("; ".join(o.get("hatalar", [])) or "veri yok"))
        except Exception as e:  # noqa: BLE001
            st.fail("oranlar", e)
        if gizli():                                           # gizli sürümde gündem, seviyeler sayfasının içinde
            (p.out / "gundem.html").write_text("<!doctype html><meta charset='utf-8'><meta http-equiv='refresh' content='0;url=siniflar.html#gundem'>"
                                               "<a href='siniflar.html#gundem'>Gündem</a>", encoding="utf-8")
        else:
            (p.out / "gundem.html").write_text(theme.restyle(gundem.page(g, st.started), "gundem.html", "", "tr", "gundem.html"), encoding="utf-8")
        st.ok("gundem", f"{len(g.get('gostergeler', {}))} gösterge, {len(g.get('makro_tr', [])) + len(g.get('makro_global', []))} makro başlık, "
              f"{len(g.get('sirket', {}))} şirketin haberleri; risk primi eki %{g.get('erp_ek', 0)*100:.0f}"
              + (f"; {len(g['hatalar'])} uyarı" if g.get("hatalar") else ""))
    except Exception as e:  # noqa: BLE001
        st.fail("gundem", e)


def sector_table(screen: pd.DataFrame | None, risk_tab: pd.DataFrame | None, universe_df: pd.DataFrame | None) -> pd.DataFrame:
    """Şirket başına tarama + risk göstergeleri ve sektör adı (sektör medyanları ve sektör sayfaları için)."""
    parts = [x for x in (screen, risk_tab) if x is not None and len(x)]
    if not parts:
        return pd.DataFrame()
    df = parts[0].copy()
    for c in df.columns:                                       # tarama satırları karışık türde gelir: sayısal sütunları sayıya çevir
        if c not in ("ad", "sektor", "tur", "son_ceyrek", "not", "en_yakin_3", "guvenilirlik"):
            conv = pd.to_numeric(df[c], errors="coerce")
            if conv.notna().sum() >= df[c].notna().sum() * 0.9:
                df[c] = conv
    if len(parts) == 2:
        extra = [c for c in risk_tab.columns if c not in df.columns]
        df = df.join(risk_tab[extra], how="outer")
    if universe_df is not None and len(universe_df):
        u = universe_df.drop_duplicates("kod").set_index("kod")
        for c in ("ad", "sektor", "piyasa_degeri_mn_tl"):
            if c in u:
                vals = u[c].reindex(df.index)
                df[c] = df[c].fillna(vals) if c in df else vals
    return df


def step_sectors(p: Paths, st: Status, stab: pd.DataFrame) -> None:
    if stab is None or stab.empty or "sektor" not in stab:
        st.skip("sektor", "Sektör bilgisi yok")
        return
    f = p.out / "risk" / "sektor_korelasyon.csv"
    n = sectors.build(p.out, stab, pd.read_csv(f, index_col=0) if f.exists() else None)
    st.ok("sektor", f"{n} sektör sayfası")


def step_reports(p: Paths, cfg: dict, st: Status, universe_df: pd.DataFrame | None = None,
                 risk_tab: pd.DataFrame | None = None, screen: pd.DataFrame | None = None) -> list[dict]:
    """Her şirket için not ve Excel (cfg['notlar']: 'tum' → tablosu olan TÜM şirketler; 'takip' → takip listesi).
    Sanayi: TMS 29 + reel İNA + formüllü model; banka/sigorta: finansal sektör notu; İNA'ya uygun olmayan (hasılatsız
    holding/GYO): temel not. Hepsinde piyasa riski bölümü vardır. Hisse sayısı yoksa evrendeki piyasa değeri / kapanıştan."""
    made = []
    mq = p.data / "makro_ceyrek.csv"
    if not p.kap.exists() or not any(p.kap.iterdir()):
        st.skip("rapor", f"KAP dosyası yok: tabloları {p.kap.relative_to(p.root)}/HISSE_YYYY_A.xlsx olarak ekleyin")
        return made
    if not mq.exists():
        st.skip("rapor", "Makro veri yok (EVDS anahtarı gerekli)")
        return made
    cpi, fx = pipeline.load_macro_csv(mq)
    px = pd.read_csv(p.data / "fiyatlar.csv", index_col=0, parse_dates=True) if (p.data / "fiyatlar.csv").exists() else None
    shares = json.loads((p.data / "hisse_sayilari.json").read_text()) if (p.data / "hisse_sayilari.json").exists() else {}
    if universe_df is None and (p.root / "config" / "bist_evren.csv").exists():
        universe_df = pd.read_csv(p.root / "config" / "bist_evren.csv")
    uni = universe_df.set_index("kod") if universe_df is not None and len(universe_df) else None
    watch = [h["kod"] for h in cfg.get("hisseler", [])]
    have = set(pipeline.discover(p.kap))
    scope = cfg.get("notlar", "tum" if cfg.get("evren") == "tum" else "takip")
    tickers = sorted(have) if scope == "tum" or not watch else [t for t in watch if t in have]
    p.out.mkdir(parents=True, exist_ok=True)
    errors, kinds = [], {"İNA": 0, "finansal": 0, "temel": 0}
    allpx = _all_prices(p)
    xu = allpx["XU100"] if "XU100" in allpx else None
    stab = sector_table(screen, risk_tab, universe_df)
    med = stab.groupby("sektor")[[c for _, c, _ in COMPARE if c in stab]].median(numeric_only=True) if "sektor" in stab else None
    cnt = stab.groupby("sektor").size() if "sektor" in stab else None

    def context(t):
        sec = stab.at[t, "sektor"] if t in stab.index and "sektor" in stab and pd.notna(stab.at[t, "sektor"]) else None
        comp = []
        if sec is not None and med is not None and sec in med.index:
            comp = [(lab, stab.at[t, c] if c in stab else float("nan"), med.at[sec, c] if c in med else float("nan"), k)
                    for lab, c, k in COMPARE if c in stab]
        pxs = allpx[t] if t in allpx else None
        return report.context_section(t, pxs, xu, comp, sec, int(cnt[sec]) if sec is not None and cnt is not None else 0)
    for t in tickers:
        try:
            a = pipeline.analyze(t, pipeline.load_company(p.kap, t), cpi, fx)
            price = float(px[t].dropna().iloc[-1]) if px is not None and t in px and px[t].notna().any() else None
            sh = shares.get(t)
            u = uni.loc[t] if uni is not None and t in uni.index else None
            if u is not None:
                price = price or (float(u["kapanis"]) if pd.notna(u.get("kapanis")) else None)
                if not sh and pd.notna(u.get("piyasa_degeri_mn_tl")) and u.get("kapanis"):
                    sh = float(u["piyasa_degeri_mn_tl"]) * 1e6 / float(u["kapanis"])
            name = str(u["ad"]) if u is not None and "ad" in u else None
            rr = risk_tab.loc[t] if risk_tab is not None and t in risk_tab.index else None
            mcap = price * float(sh) if (price and sh) else None
            base = {"hisse": t, "son_ceyrek": str(a.last), "fiyat": price, "takip": (t in watch) or not watch}
            if report.is_financial(a):
                (p.out / f"{t}.html").write_text(report.financial_note(a, mcap, name, rr, context=context(t)), encoding="utf-8")
                report.data_excel(a, p.out / f"{t}_model.xlsx", rr, "Banka/sigorta: TMS 29 uygulanmaz, nominal mod")
                made.append({**base, "tur": "finansal", "ima_edilen_marj": float("nan"),
                             "temel_net_marj": float(a.metrics.at["net_margin", a.last])})
                kinds["finansal"] += 1
                continue
            try:
                if not mcap:
                    raise report.NoDCF("fiyat veya hisse sayısı yok")
                inp = report.inputs_from_analysis(a, shares=float(sh))
                if pd.isna(inp.net_debt):
                    inp = report.val.DCFInputs(**{**inp.__dict__, "net_debt": 0.0})
                (p.out / f"{t}.html").write_text(report.html_note(a, inp, mcap, risk_row=rr, name=name, context=context(t)), encoding="utf-8")
                report.excel_model(a, inp, mcap, p.out / f"{t}_model.xlsx")
                res = valuation.dcf(inp)
                made.append({**base, "tur": "sanayi", "ina_deger": res["per_share"],
                             "ima_edilen_reel_buyume": valuation.implied_growth(mcap + inp.net_debt, inp),
                             "ima_edilen_marj": valuation.implied_margin(mcap + inp.net_debt, inp),
                             "temel_net_marj": float(a.metrics.at["core_net_margin", a.last])})
                kinds["İNA"] += 1
            except (report.NoDCF, ValueError, KeyError, ZeroDivisionError) as why:
                (p.out / f"{t}.html").write_text(report.basic_note(a, mcap, name, rr, str(why), context=context(t)), encoding="utf-8")
                report.data_excel(a, p.out / f"{t}_model.xlsx", rr, f"İNA uygulanmadı: {why}")
                made.append({**base, "tur": "temel", "ima_edilen_marj": float("nan"),
                             "temel_net_marj": float(a.metrics.at["core_net_margin", a.last]) if "core_net_margin" in a.metrics.index else float("nan")})
                kinds["temel"] += 1
        except Exception as e:  # noqa: BLE001
            errors.append(f"{t}: {e}")
    detail = f"{len(made)} şirket notu + Excel (İNA {kinds['İNA']}, finansal {kinds['finansal']}, temel {kinds['temel']})"
    if made:
        st.ok("rapor", detail + (f"; hatalar: {'; '.join(errors[:10])}" if errors else ""))
    elif errors:
        st.fail("rapor", "; ".join(errors[:10]))
    else:
        st.skip("rapor", "Not üretilecek şirket tablosu yok")
    return made


def step_events(p: Paths, cfg: dict, st: Status) -> pd.DataFrame | None:
    if not cfg["olaylar"]:
        st.skip("olay", "config/takip.json içinde olay yok")
        return None
    px = _all_prices(p)
    if px.empty:
        st.skip("olay", "Fiyat verisi yok")
        return None
    try:
        r = returns(px)
        graph = kg.load_with_disclosures(p.data / "ag.json")[0] if (p.data / "ag.json").exists() else None
        rows = []
        for ev in cfg["olaylar"]:
            t = ev["hisse"]
            targets, expected = [t], {}
            if graph is not None and t in graph.g and ev.get("sok", 0):
                imps = graph.propagate(t, ev["sok"])[:5]
                targets += [i.ticker for i in imps]
                expected = {i.ticker: i.score for i in imps}
            targets = [x for x in dict.fromkeys(targets) if x in r.columns]
            if not targets or "XU100" not in r.columns:
                continue
            es = kg.event_study(r[targets].dropna(how="all").fillna(0), r["XU100"].fillna(0), ev["tarih"], targets)
            for tk, row in es.iterrows():
                exp = ev.get("sok", float("nan")) if tk == t else expected.get(tk, float("nan"))
                rows.append({"olay": ev.get("baslik", ""), "tarih": ev["tarih"], "hisse": tk,
                             "rol": "olay şirketi" if tk == t else "ağın öngördüğü", "beklenen": exp,
                             "CAR": row["CAR"], "t": row["t_istatistigi"], "kaynak": ev.get("kaynak", "")})
        df = pd.DataFrame(rows)
        if not df.empty:
            df.to_csv(p.data / "olay_calismasi.csv", index=False)
        msg = f"{len(cfg['olaylar'])} olay, {len(df)} hisse-olay gözlemi"
        if not df.empty:
            own = df[(df["rol"] == "olay şirketi") & (df["beklenen"].fillna(0) != 0)]
            if len(own):
                hit = (np.sign(own["CAR"]) == np.sign(own["beklenen"])).mean()
                msg += f"; olay şirketinde yön isabeti %{hit*100:.0f}, |t|>2: {(own['t'].abs() > 2).sum()}/{len(own)}"
        st.ok("olay", msg)
        return df
    except Exception as e:  # noqa: BLE001
        st.fail("olay", e)
        return None


def _png(fig) -> str:
    import matplotlib.pyplot as plt
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, bbox_inches="tight")
    plt.close(fig)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def build_status_page(p: Paths, st: Status, reports: list[dict], events: pd.DataFrame | None,
                      screen: pd.DataFrame | None = None) -> Path:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    e = html.escape
    p.out.mkdir(parents=True, exist_ok=True)
    blocks = []
    cpi = _read_csv_series(p.data / "tufe_aylik.csv") if (p.data / "tufe_aylik.csv").exists() else None
    if cpi is not None and len(cpi) > 13:
        yoy = (cpi / cpi.shift(12) - 1).dropna() * 100
        fig, ax = plt.subplots(figsize=(6.4, 2.6))
        ax.plot(yoy.index, yoy.values, color=theme.ACCENT, linewidth=2)
        ax.fill_between(yoy.index, yoy.values, color=theme.ACCENT, alpha=0.08)
        theme.style_axes(ax, f"Yıllık TÜFE (%) · son: %{yoy.iloc[-1]:.1f}".replace(".", ","))
        blocks.append(f"<h2>Enflasyon</h2><p class='muted'>Yıllık TÜFE <b>%{yoy.iloc[-1]:.1f}</b> ({yoy.index[-1]:%m/%Y}). Tüm reel hesaplar bu seriye dayanır.".replace(".", ",", 1)
                      + f"</p><img class='narrow' src='{_png(fig)}' alt='Enflasyon'>")
    if (p.data / "fiyatlar.csv").exists():
        px = pd.read_csv(p.data / "fiyatlar.csv", index_col=0, parse_dates=True)
        sm = summary(px, cpi)
        cols = [c for c in ["son_fiyat", "getiri_1a", "getiri_3a", "getiri_1y", "reel_getiri_1y"] if c in sm]
        lab = {"son_fiyat": "Son fiyat", "getiri_1a": "1 ay", "getiri_3a": "3 ay", "getiri_1y": "1 yıl", "reel_getiri_1y": "1 yıl reel"}
        head = "".join(f"<th>{lab[c]}</th>" for c in cols)
        col = lambda v: "var(--pos)" if v > 0 else "var(--neg)"  # noqa: E731
        body = "".join(f"<tr><td><a href='{e(t)}.html'><b>{e(t)}</b></a></td>" + "".join(
            f"<td>{theme.num(v)}</td>" if c == "son_fiyat" else f"<td style='color:{col(v)}'>{theme.pct(v, 1, True)}</td>"
            for c, v in row[cols].items()) + "</tr>"
            for t, row in sm.iterrows() if t != "XU100")
        blocks.append(f"<h2>Takip listesi: piyasa</h2><table><tr><th>Hisse</th>{head}</tr>{body}</table>"
                      "<p class='m'>Reel getiri, aynı dönemin TÜFE'siyle arındırılmıştır.</p>")
    if reports:
        f2 = lambda v, fmt: "–" if v is None or pd.isna(v) else format(v, fmt)  # noqa: E731
        shown = [r for r in reports if r.get("takip", True)]
        body = "".join(f"<tr><td><a href='{e(r['hisse'])}.html'>{e(r['hisse'])}</a></td><td>{e(r['son_ceyrek'])}</td><td>{e(r.get('tur', ''))}</td>"
                       f"<td>{theme.num(r.get('fiyat'))}</td><td>{theme.pct(r.get('ima_edilen_marj'))}</td>"
                       f"<td>{theme.pct(r.get('temel_net_marj'))}</td><td><a href='{e(r['hisse'])}_model.xlsx'>Excel</a></td></tr>"
                       for r in shown)
        blocks.append(f"<h2>Şirket notları ({len(reports)} şirket; burada takip listesi, tümü <a href='tarama.html'>taramada</a>)</h2>"
                      "<table><tr><th>Hisse</th><th>Son çeyrek</th><th>Tür</th><th>Fiyat</th>"
                      f"<th>Fiyatlanan kalıcı faaliyet marjı</th><th>Temel net marj</th><th></th></tr>{body}</table>"
                      "<p class='m'>sanayi: TMS 29 düzeltmeli reel İNA ve formüllü model · finansal: banka/sigorta, nominal tablolar, PD/DD, F/K, "
                      "özkaynak kârlılığı · temel: İNA'ya uygun olmayan (hasılatsız holding/GYO), TMS 29 analizi ve çarpanlar. Hepsinde piyasa riski bölümü vardır.</p>")
    if screen is not None and not screen.empty:
        pct = theme.pct
        screen = screen.sort_values("duz_fark_hatasi_hasilat", ascending=False, na_position="last") if "duz_fark_hatasi_hasilat" in screen else screen
        body = "".join(
            f"<tr><td>{e(t)}</td><td>{e(str(r.get('son_ceyrek', '–')))}</td><td>{pct(r.get('duz_fark_hatasi_net_kar'))}</td>"
            f"<td>{pct(r.get('duz_fark_hatasi_hasilat'))}</td><td>{pct(r.get('parasal_kazanc_net_kar_ytd'))}</td>"
            f"<td>{pct(r.get('raporlanan_net_marj'))}</td><td>{pct(r.get('temel_net_marj'))}</td><td class='l'>{e(str(r.get('not', '') or ''))}</td></tr>"
            for t, r in screen.head(25).iterrows())
        blocks.append(f"<h2>TMS 29 taraması ({len(screen)} şirket; ilk 25, <a href='tarama.html'>tümü</a>)</h2><table><tr><th>Hisse</th><th>Son çeyrek</th>"
                      "<th>Düz fark hatası: net kâr</th><th>Düz fark hatası: hasılat</th><th>Parasal kazanç / net kâr (YB)</th>"
                      f"<th>Net marj</th><th>Temel net marj</th><th class='l'>Not</th></tr>{body}</table>"
                      "<p class='m'>Düz fark hatası: 9A−6A gibi kümülatif rakamları TÜFE düzeltmesi yapmadan çıkarmanın son çeyrekteki sapması.</p>")
    if events is not None and not events.empty:
        def _src(u):
            return f"<a href='{e(u)}'>kaynak</a>" if isinstance(u, str) and u.startswith("http") else ""

        def _dir(exp, car):
            if pd.isna(exp) or exp == 0:
                return "–"
            return "✓" if np.sign(exp) == np.sign(car) else "✗"
        ev_sorted = events.sort_values(["tarih", "rol"], ascending=[False, False])
        body = "".join(f"<tr><td class='l'>{e(str(r.olay))} {_src(getattr(r, 'kaynak', ''))}</td><td>{e(str(r.tarih))}</td><td>{e(r.hisse)}</td>"
                       f"<td>{e(r.rol)}</td><td>{'–' if pd.isna(getattr(r, 'beklenen', float('nan'))) else format(r.beklenen, '+.2f')}</td>"
                       f"<td>{theme.pct(r.CAR, 2, True)}</td><td>{theme.num(r.t)}</td><td>{_dir(getattr(r, 'beklenen', float('nan')), r.CAR)}</td></tr>"
                       for r in ev_sorted.itertuples())
        blocks.append("<h2>Olay çalışması: KAP açıklamaları ve gerçek fiyat tepkisi</h2><table><tr><th class='l'>Olay</th><th>0. gün</th><th>Hisse</th>"
                      f"<th>Rol</th><th>Beklenen</th><th>CAR [-1,+3]</th><th>t</th><th>Yön</th></tr>{body}</table>"
                      "<p class='m'>CAR: piyasa modeline (BIST 100) göre kümülatif anormal getiri, [-1,+3] işlem günü. |t| &gt; 2 kabaca %5 düzeyinde anlamlı. "
                      "Beklenen: olay şirketinde analist varsayımı (−1..+1), bağlantılı şirketlerde ilişki ağının öngördüğü etki. "
                      "18:10'dan sonraki açıklamalarda 0. gün ertesi işlem günüdür.</p>")
    rf = p.out / "risk" / "risk_ozet.csv"
    if rf.exists():
        rt = pd.read_csv(rf, index_col=0)
        top = lambda col, asc: ", ".join(f"{t} {theme.pct(v, 0, True)}" for t, v in rt[col].dropna().sort_values(ascending=asc).head(5).items())  # noqa: E731
        blocks.append(f"<h2>Risk ve korelasyon ({len(rt)} hisse, <a href='risk/index.html'>tümü ve matrisler</a>)</h2>"
                      f"<p>Medyan yıllık oynaklık {theme.pct(rt['oynaklik_yillik'].median(), 0)} · medyan beta {theme.num(rt['beta'].median())}"
                      + (f" · ortalama korelasyon {theme.num(rt['ort_korelasyon'].median())}" if "ort_korelasyon" in rt else "") + "</p>"
                      + (f"<p class='m'>Son 1 yılda en yüksek reel getiri: {e(top('reel_getiri_yillik', False))}<br>"
                         f"En düşük reel getiri: {e(top('reel_getiri_yillik', True))}</p>" if "reel_getiri_yillik" in rt else "")
                      + "<p class='m'>Korelasyon ve kovaryans matrisleri (örnek ve Ledoit–Wolf), sektör korelasyonu ve takip listesi ısı haritası risk sayfasındadır.</p>")
    icon = {"tamam": "✓", "hata": "✗", "atlandı": "–"}
    names = {"makro": "TÜFE ve kur (TCMB)", "evren": "Hisse listesi", "fiyat": "Fiyatlar", "tablo": "KAP tabloları", "risk": "Risk ve korelasyon",
             "rapor": "Şirket notları", "olay": "Olay çalışması", "tarama": "TMS 29 taraması", "sektor": "Sektör sayfaları",
             "ingilizce": "İngilizce sürüm", "seviye": "Seviye rozetleri", "deger": "İNA değerleri", "seviye_gecmis": "Seviye geçmişi",
             "tamamla": "Eksik veri tamamlama", "gundem": "Gündem (gösterge ve haber)",
             "kalite": "Kalite bayrakları"}
    dot = {"tamam": "<span style='color:var(--pos)'>●</span>", "hata": "<span style='color:var(--neg)'>●</span>", "atlandı": "<span style='color:var(--muted)'>●</span>"}
    srows = "".join(f"<tr><td>{dot[v['durum']]} {e(names.get(k, k))}</td><td class='l muted'>{e(v['detay'])}</td></tr>"
                    for k, v in st.steps.items())
    ok_all = all(v["durum"] != "hata" for v in st.steps.values())
    rt_f = p.out / "risk" / "risk_ozet.csv"
    rt_k = pd.read_csv(rt_f, index_col=0) if rt_f.exists() else None
    infl = (cpi.iloc[-1] / cpi.iloc[-13] - 1) if cpi is not None and len(cpi) > 13 else None
    kpi = lambda label, val, sub="": f"<div class='kpi'><span>{label}</span><b>{val}</b><span>{sub}</span></div>"  # noqa: E731
    tiles = "".join([
        kpi("Şirket notu ve model", f"{len(reports)}" if reports else "–", "her iş günü yenilenir"),
        kpi("TMS 29 taraması", f"{len(screen)}" if screen is not None else "–", "şirket, 0 hata" if screen is not None and not
            screen.get("not", pd.Series(dtype=str)).astype(str).str.startswith("hata").any() else "şirket"),
        kpi("Yıllık enflasyon", f"%{infl*100:.1f}".replace(".", ",") if infl is not None else "–", "TÜFE, TCMB EVDS"),
        kpi("Medyan oynaklık", f"%{rt_k['oynaklik_yillik'].median()*100:.0f}" if rt_k is not None else "–",
            f"{len(rt_k)} hisse, son 1 yıl" if rt_k is not None else ""),
    ])
    gcard = ("<div class='card'><div class='eyebrow'>Gizli sürüm</div><h3 style='margin:0 0 6px'>Seviyeler: AL, TUT, AZALT, SAT</h3>"
             "<p class='muted' style='margin:0'>Kâr kalitesi, nakit, borç ve değerlemeye göre beş sınıf; her satırda gerekçe ve risk notu.</p>"
             "<a class='more' href='siniflar.html'>Seviyeleri aç →</a></div>") if (p.out / "siniflar.html").exists() and gizli() else ""
    cards = ("<div class='grid2'>" + gcard +
             "<div class='card'><div class='eyebrow'>Tarama</div>"
             "<h3 style='margin:0 0 6px'>Tüm BIST, tek tabloda</h3><p class='muted' style='margin:0'>Her şirketin düzeltmesiz çeyrek hatası, parasal kazanç payı, "
             "temel marj, çarpanlar, beta ve reel getiri.</p><a class='more' href='tarama.html'>Taramayı aç →</a></div>"
             "<div class='card'><div class='eyebrow'>Sektörler</div>"
             "<h3 style='margin:0 0 6px'>Sektörler, yan yana</h3><p class='muted' style='margin:0'>Her sektörün medyan kârlılığı, çarpanları, "
             "reel getirisi ve sektör içi korelasyonu.</p><a class='more' href='sektor/index.html'>Sektörleri aç →</a></div>"
             "<div class='card'><div class='eyebrow'>Risk</div>"
             "<h3 style='margin:0 0 6px'>Korelasyon ve kovaryans</h3><p class='muted' style='margin:0'>Oynaklık, beta, VaR, en büyük düşüş; "
             "kendi portföyünüzün oynaklığını hesaplayan araç.</p><a class='more' href='risk/index.html'>Risk sayfasını aç →</a></div>"
             "<div class='card'><div class='eyebrow'>Yöntem</div>"
             "<h3 style='margin:0 0 6px'>Neden düzeltme gerekli?</h3><p class='muted' style='margin:0'>TMS 29 altında her rapor kendi tarihinin TL'siyle yazılır. "
             "Kümülatif rakamları düz çıkarmak son çeyrek hasılatını şişirir; KAPSAM önceki dönemi TÜFE ile taşıyarak doğru çeyreği bulur.</p>"
             "<a class='more' href='yontem.html'>Yöntemi aç →</a></div></div>")
    comp = []
    if screen is not None and not screen.empty:
        for t, r in screen.iterrows():
            comp.append([str(t), str(r.get("ad", "") if pd.notna(r.get("ad", "")) else ""), str(r.get("sektor", "") if pd.notna(r.get("sektor", "")) else "")])
    search = ("<div class='search'><input id='s' placeholder='Şirket ara: kod veya ad (ör. THYAO, Aselsan)' autocomplete='off'>"
              "<div class='hits' id='h' hidden></div></div>"
              "<script>const C=" + json.dumps(comp, ensure_ascii=False) + ";"
              "const s=document.getElementById('s'),h=document.getElementById('h');let k=-1,res=[];"
              "const n=x=>x.toLocaleLowerCase('tr');"
              "function show(){const q=n(s.value.trim());if(!q){h.hidden=true;return}"
              "res=C.filter(c=>n(c[0]).startsWith(q)||n(c[1]).includes(q)).slice(0,8);k=res.length?0:-1;"
              "h.innerHTML=res.map((c,i)=>`<a href='${c[0]}.html' class='${i===k?'sel':''}'><b>${c[0]}</b> ${c[1]}<span>${c[2]}</span></a>`).join('')"
              "||'<a>Sonuç yok</a>';h.hidden=false}"
              "s.oninput=show;s.onkeydown=e=>{if(e.key==='ArrowDown'||e.key==='ArrowUp'){k=(k+(e.key==='ArrowDown'?1:-1)+res.length)%res.length;"
              "[...h.children].forEach((a,i)=>a.className=i===k?'sel':'');e.preventDefault()}"
              "if(e.key==='Enter'&&res[k])location.href=res[k][0]+'.html';if(e.key==='Escape')h.hidden=true};"
              "document.addEventListener('click',e=>{if(!h.contains(e.target)&&e.target!==s)h.hidden=true});</script>") if comp else ""
    page = f"""<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>KAPSAM · BIST araştırma asistanı</title><style></style></head><body>
<div class="eyebrow">{'Tüm sistemler çalışıyor' if ok_all else 'Bazı adımlarda hata var'} · güncelleme {e(st.started[:16].replace('T', ' '))} UTC</div>
<h1>Borsa İstanbul'un tamamı,<br>enflasyondan arındırılmış.</h1>
<p class="lead">KAPSAM, KAP finansal tablolarını TMS 29'a göre doğru çeyreklere ayırır; her şirket için not, model ve risk analizi üretir.</p>
{search}
<div class="kpis">{tiles}</div>
{cards}
{''.join(blocks)}
<p class="muted">{'<span style="color:var(--pos)">●</span> Tüm sistemler çalışıyor' if ok_all else '<span style="color:var(--neg)">●</span> Bazı adımlarda hata var'} ·
<a href='durum.html'>Sistem durumu</a> · <a href='yontem.html'>Yöntem</a></p>
<p class="m">Kaynaklar: KAP finansal tabloları, TCMB EVDS (TÜFE, kur), İş Yatırım (hisse listesi, eksik tablolar), Yahoo Finance (gecikmeli fiyatlar),
Google Haberler (başlıklar).</p></body></html>"""
    page = theme.restyle(page, "index.html", "", "tr", "index.html")
    out = p.out / "index.html"
    out.write_text(page, encoding="utf-8")
    durum = f"""<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sistem durumu · KAPSAM</title><style></style></head><body>
<div class="eyebrow">Sistem durumu</div><h1>{'Tüm sistemler çalışıyor.' if ok_all else 'Bazı adımlarda hata var.'}</h1>
<p class="lead">Son güncelleme {e(st.started[:16].replace('T', ' '))} UTC. Güncelleme hafta içi her gün 18:40'ta (İstanbul) otomatik çalışır.</p>
<table>{srows}</table>
<p class="m">Kaynaklar: KAP finansal tabloları, TCMB EVDS (TÜFE, kur), İş Yatırım (hisse listesi, eksik tablolar), Yahoo Finance (gecikmeli fiyatlar),
Google Haberler (başlıklar).</p></body></html>"""
    (p.out / "durum.html").write_text(theme.restyle(durum, "", "", "tr", "durum.html"), encoding="utf-8")
    from . import yontem as _yontem
    (p.out / "yontem.html").write_text(theme.restyle(_yontem.page("tr"), "", "", "tr", "yontem.html"), encoding="utf-8")
    (p.out / "durum.json").write_text(json.dumps({"guncelleme": st.started, "adimlar": st.steps}, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    return out


def step_screen(p: Paths, st: Status, universe_df: pd.DataFrame | None = None,
                risk_tab: pd.DataFrame | None = None) -> pd.DataFrame | None:
    mq = p.data / "makro_ceyrek.csv"
    if not mq.exists() or not p.kap.exists() or not pipeline.discover(p.kap):
        return None
    cpi, fx = pipeline.load_macro_csv(mq)
    px = pd.read_csv(p.data / "fiyatlar.csv", index_col=0, parse_dates=True) if (p.data / "fiyatlar.csv").exists() else None
    prices = {t: float(px[t].dropna().iloc[-1]) for t in (px.columns if px is not None else []) if px[t].notna().any()}
    shares = json.loads((p.data / "hisse_sayilari.json").read_text()) if (p.data / "hisse_sayilari.json").exists() else {}
    from .data.universe import market_caps
    caps = market_caps(universe_df) if universe_df is not None else {}
    sc = pipeline.screen(p.kap, cpi, fx, prices, shares, market_caps=caps, meta=universe_df)
    sc = sc.replace([np.inf, -np.inf], np.nan)
    if risk_tab is not None and len(risk_tab):
        rc = [c for c in ["reel_getiri_yillik", "oynaklik_yillik", "beta", "max_dusus"] if c in risk_tab]
        sc = sc.join(risk_tab[rc].astype(float), how="left")
    p.out.mkdir(parents=True, exist_ok=True)
    if gizli():                                               # gizli sürüm: İNA değeri → seviyeler → gerekçe → değişimler → model portföy
        from . import deger, siniflar
        infl = np.nan
        try:
            allp = dict(prices)
            try:                                              # tüm evrenin günlük fiyatları (fiyatlar.csv yalnızca takip listesi)
                ap = _all_prices(p)
                allp.update({t: float(ap[t].dropna().iloc[-1]) for t in ap.columns if ap[t].notna().any()})
            except Exception:  # noqa: BLE001
                pass
            if universe_df is not None and "kapanis" in universe_df:         # fiyat serisi olmayanlar: evrendeki son kapanış
                for t, v in universe_df.set_index("kod")["kapanis"].dropna().items():
                    allp.setdefault(t, float(v))
            dg = deger.build(p.root, sc, allp)
            sc = sc.join(dg[[c for c in dg.columns if c not in sc.columns]], how="left")
            _, infl = deger._cpi_today_factor(p.root, pd.Period(pd.Timestamp.today(), "Q") - 1, cpi)
            st.ok("deger", f"{int((pd.to_numeric(sc['deger'], errors='coerce') > 0).sum())} hissede İNA değeri")
        except Exception as e:  # noqa: BLE001
            st.fail("deger", e)
        try:
            from . import gundem as _gd
            comp = _gd.load(p.root).get("sirket", {})
            sc["haber_bayrak"] = pd.Series({t: d.get("bayrak", "") for t, d in comp.items()})
            sc["haber_ozet"] = pd.Series({t: f"son 14 gün {d.get('olumlu', 0)} olumlu / {d.get('olumsuz', 0)} olumsuz başlık" for t, d in comp.items()})
        except Exception:  # noqa: BLE001
            pass
        from . import gundem as _gd2
        gd_now = _gd2.load(p.root)
        rg = _gd2.regime(gd_now)
        try:                                                  # veri karantinası: son 7 günde İş Yatırım'dan tamamlanan şirketler
            tf = p.data / "tamamlanan.json"
            rec = json.loads(tf.read_text()) if tf.exists() else {}
            lim = pd.Timestamp.today().normalize() - pd.Timedelta(days=siniflar.KARANTINA_GUN)
            sc["karantina"] = pd.Series({t: d for t, d in rec.items() if pd.Timestamp(d) > lim})
        except Exception:  # noqa: BLE001
            pass
        on = siniflar.build(sc, rg["al_esik"])                # ön sınıflama → yalnız AL adayları için likidite verisi
        try:
            cand = list(on.index[on["seviye"] == "AL"])
            sc["islem_hacmi_tl"] = pd.Series(_turnover(cand))
        except Exception as e:  # noqa: BLE001
            st.fail("likidite", e)
        sc = siniflar.build(sc, rg["al_esik"])
        sc["kural"] = siniflar.KURAL_SURUM
        sc["azaltma"] = [deger.azaltma_orani(r.get("seviye"), r.get("bayraklar"), pd.to_numeric(r.get("potansiyel"), errors="coerce"))
                         for _, r in sc.iterrows()]
        ch = pd.DataFrame()
        try:
            stamp = pd.Timestamp.now(tz="Europe/Istanbul").strftime("%Y-%m-%d %H:%M")
            ch = deger.update_history(p.root, sc, stamp)
            ch.to_csv(p.out / "seviye_degisim.csv", index=False)
            st.ok("seviye_gecmis", f"{len(ch)} seviye değişimi (son 30 gün)")
        except Exception as e:  # noqa: BLE001
            st.fail("seviye_gecmis", e)
        kiyas_html = ""
        try:
            from . import kiyas
            kd, kes = kiyas.build(sc, p.root, infl)
            kd.to_csv(p.out / "kiyas.csv")
            kiyas_html = kiyas.section(kd, kes)
            sm = os.environ.get("GITHUB_STEP_SUMMARY")
            if sm:
                with open(sm, "a", encoding="utf-8") as fh:
                    fh.write(kiyas.summary_md(kd, kes) + "\n")
            st.ok("kiyas", f"{int((kd['grup'] == 'Faizi geçiyor').sum())} şirket faizi, {int((kd['grup'] == 'Enflasyonu geçiyor').sum())} enflasyonu geçiyor")
        except Exception as e:  # noqa: BLE001
            st.fail("kiyas", e)
        perf_html, nav, olay_html, ol = "", None, "", {}
        gt_html = ""
        try:                                                  # geçmiş testi: haftada bir (cuma) ya da ilk kez; geçmiş yeterliyse
            from . import gecmis_test as _gt
            gf = p.out / "gecmis_test.csv"
            eski = sum(1 for f in p.kap.glob("*_2024_12.csv"))
            if eski < 150:
                gt_html = _gt.section(pd.DataFrame())
                st.skip("gecmis_test", f"geçmiş henüz yetersiz ({eski} şirketin 2024 yıl sonu raporu var; 150 gerekiyor)")
            elif pd.Timestamp.today().weekday() == 4 or not gf.exists():
                import yfinance as yf
                from .data.market import yahoo_symbol
                kods = list(universe_df["kod"]) if universe_df is not None else list(sc.index)
                raw = yf.download([yahoo_symbol(k) for k in kods] + ["XU100.IS"], start="2025-01-01", auto_adjust=True, progress=False)["Close"]
                px = raw.rename(columns={yahoo_symbol(k): k for k in kods})
                bist = px.pop("XU100.IS").dropna() if "XU100.IS" in px else pd.Series(dtype=float)
                cpi_s, fx_s = pipeline.load_macro_csv(p.data / "makro_ceyrek.csv")
                gd = _gt.calistir(p.kap, cpi_s, fx_s, universe_df if universe_df is not None else pd.DataFrame({"kod": list(sc.index)}), px, bist)
                gd.to_csv(gf, index=False)
                gt_html = _gt.section(gd)
                st.ok("gecmis_test", f"{len(gd)} dönem; portföy {gd['portfoy_kum'].iloc[-1]-100:+.1f}%, BIST 100 {gd['bist100_kum'].iloc[-1]-100:+.1f}%")
            else:
                gt_html = _gt.section(pd.read_csv(gf))
        except Exception as e:  # noqa: BLE001
            st.fail("gecmis_test", e)
        try:                                                  # haber başlıklarından şirket olayları (temettü, bedelsiz, geri alım…)
            from . import ozet
            ol = ozet.olaylar(gd_now or {})
            olay_html = ozet.olay_section(ol)
        except Exception as e:  # noqa: BLE001
            st.fail("olaylar", e)
        try:                                                  # model portföyün ileriye dönük gerçekleşen performansı
            from . import oranlar, portfoy_takip
            pxs = {t: float(v) for t, v in pd.to_numeric(sc.get("fiyat"), errors="coerce").items() if pd.notna(v)}
            b100 = ((gd_now or {}).get("gostergeler", {}).get("XU100.IS", {}) or {}).get("son", np.nan)
            nav = portfoy_takip.guncelle(p.root, siniflar.model_portfolio(sc), pxs, float(b100) if b100 is not None else np.nan,
                                         oranlar.deger(p.root, "politika_faizi")[0])
            perf_html = portfoy_takip.section(nav)
            st.ok("portfoy_takip", f"{len(nav)} kayıt; model {nav['model'].iloc[-1]:.1f}, BIST 100 {nav['bist100'].iloc[-1]:.1f}, "
                                   f"mevduat {nav['mevduat'].iloc[-1]:.1f} (başlangıç 100)")
        except Exception as e:  # noqa: BLE001
            st.fail("portfoy_takip", e)
        (p.out / "siniflar.html").write_text(theme.restyle(siniflar.page(sc, st.started, deger.changes_section(ch), infl, gd_now, ch,
                                                                         perf_html + gt_html + kiyas_html + olay_html), "siniflar.html", "",
                                                           "tr", "siniflar.html"), encoding="utf-8")
        (p.out / "deger.html").write_text("<!doctype html><meta charset='utf-8'><meta http-equiv='refresh' content='0;url=siniflar.html'>"
                                          "<a href='siniflar.html'>Seviyeler ve değerleme</a>", encoding="utf-8")
        cols = ["ad", "sektor", "seviye", "gerekce", "fiyat", "deger", "deger_kotu", "deger_iyi", "potansiyel", "hedef_12a", "guven", "azaltma", "bayraklar", "yontem",
                "deger_not", "islem_hacmi_tl", "karantina", "kural"]
        sc[[c for c in cols if c in sc]].to_csv(p.out / "siniflar.csv")
        siniflar.model_portfolio(sc).to_csv(p.out / "model_portfoy.csv")
        try:                                                  # günlük özet: dosya + iş özeti + (tanımlıysa) Telegram/e-posta
            from . import kiyas as _ky, ozet
            text = ozet.metin(sc, ch, siniflar.model_portfolio(sc), nav, _ky.esikler(p.root), ol,
                              pd.Timestamp.now(tz="Europe/Istanbul").strftime("%Y-%m-%d"))
            ozet.yaz(p.out, text)
            sent = ozet.gonder(text)
            st.ok("ozet", "günlük özet yazıldı" + (f"; gönderildi: {', '.join(sent)}" if sent else "; gönderim kanalı tanımlı değil"))
        except Exception as e:  # noqa: BLE001
            st.fail("ozet", e)
    else:                                                     # herkese açık sürüm: yalnızca nötr kalite bayrakları (seviye/öneri yok)
        try:
            from . import gundem as _gdp, siniflar
            comp = _gdp.load(p.root).get("sirket", {})
            sc["haber_bayrak"] = pd.Series({t: d.get("bayrak", "") for t, d in comp.items()})
            sc["haber_ozet"] = pd.Series({t: f"son 14 gün {d.get('olumlu', 0)} olumlu / {d.get('olumsuz', 0)} olumsuz başlık" for t, d in comp.items()})
            q = siniflar.build(sc)
            sc["bayraklar"] = q["bayraklar"]
            sc["bayrak_metin"] = q["bayraklar"].fillna("").map(siniflar.bayrak_metin)
            (p.out / "kalite.html").write_text(theme.restyle(siniflar.kalite_page(q, st.started), "kalite.html", "", "tr", "kalite.html"),
                                               encoding="utf-8")
            q.reindex(columns=["ad", "sektor", "bayraklar"]).to_csv(p.out / "kalite.csv")
            st.ok("kalite", f"{int((q['bayraklar'].fillna('') == '').sum())} şirkette bayrak yok, "
                  f"{int((q['bayraklar'].fillna('') != '').sum())} şirkette en az bir bayrak")
        except Exception as e:  # noqa: BLE001
            st.fail("kalite", e)
    sc.to_csv(p.out / "tarama.csv")
    notes = set(sc.index)                                     # her taranan şirketin notu üretilir
    page = theme.restyle(screen_page(sc, st.started, notes), "tarama.html", "", "tr", "tarama.html")
    if gizli():
        from . import siniflar
        page = siniflar.badgify(page)
    (p.out / "tarama.html").write_text(page, encoding="utf-8")
    ok = sc["not"].astype(str).str.startswith("hata").sum() if "not" in sc else 0
    st.ok("tarama", f"{len(sc)} şirket tarandı" + (f", {ok} şirkette hata" if ok else ""))
    return sc


def screen_page(sc: pd.DataFrame, stamp: str, notes: set[str] | None = None) -> str:
    """Tüm şirketler için sıralanabilir, aranabilir tarama sayfası (tek dosya, dış bağımlılık yok)."""
    e = html.escape
    cols = [("ad", "Şirket", "t"), ("sektor", "Sektör", "t"), ("seviye", "Seviye", "t"), ("bayrak_metin", "Kalite bayrakları", "t"), ("deger", "İNA değeri (TL)", "n"),
            ("potansiyel", "Potansiyel", "p"), ("azaltma", "Azaltma oranı", "p"), ("tur", "Tür", "t"), ("son_ceyrek", "Son çeyrek", "t"),
            ("duz_fark_hatasi_hasilat", "Düz fark hatası: hasılat", "p"), ("duz_fark_hatasi_net_kar", "Düz fark hatası: net kâr", "p"),
            ("parasal_kazanc_net_kar_ytd", "Parasal kazanç / net kâr (YB)", "p"), ("raporlanan_net_marj", "Net marj", "p"),
            ("temel_net_marj", "Temel net marj", "p"), ("reel_hasilat_yillik", "Reel büyüme (yıllık)", "p"),
            ("ozkaynak_karliligi_yillik", "ÖK kârlılığı (yıllık)", "p"), ("fk_ttm", "F/K", "x"), ("pd_dd", "PD/DD", "x"),
            ("fiyatlanan_faaliyet_marji", "Fiyatlanan faaliyet marjı", "p"), ("reel_getiri_yillik", "Reel getiri 1Y", "p"),
            ("oynaklik_yillik", "Oynaklık", "p"), ("beta", "Beta", "x"), ("max_dusus", "Max düşüş", "p"), ("not", "Not", "t")]
    cols = [c for c in cols if c[0] in sc.columns]

    def cell(v, kind):
        if v is None or (isinstance(v, float) and pd.isna(v)) or v == "":
            return "<td data-v=''>–</td>"
        if kind in ("p", "x", "n"):
            try:
                fv = float(v)
            except (TypeError, ValueError):
                return "<td data-v=''>–</td>"
            txt = theme.pct(fv) if kind == "p" else theme.mult(fv) if kind == "x" else theme.num(fv)
            return f"<td data-v='{fv:.6f}'>{txt}</td>"
        return f"<td data-v='{e(str(v))}' class='l'>{e(str(v))}</td>"
    head = "<th class='l'>Kod</th>" + "".join(f"<th{' class=l' if k == 't' else ''}>{e(lab)}</th>" for _, lab, k in cols)
    notes = notes or set()
    link = lambda t: f"<a href='{e(str(t))}.html'>{e(str(t))}</a>" if t in notes else e(str(t))  # noqa: E731
    body = "".join(f"<tr><td class='l'><b>{link(t)}</b></td>" + "".join(cell(r.get(c), k) for c, _, k in cols) + "</tr>"
                   for t, r in sc.iterrows())
    return f"""<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>KAPSAM · BIST taraması</title><style>
body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;margin:16px;color:#1d2433}}
input{{font-size:14px;padding:6px 10px;width:280px;max-width:100%}}.wrap{{overflow-x:auto}}
table{{border-collapse:collapse;font-size:12px;white-space:nowrap}}th{{position:sticky;top:0;background:#f5f7fb;cursor:pointer}}
th,td{{border-bottom:1px solid #eef1f5;padding:4px 8px;text-align:right}}.l{{text-align:left}}.m{{color:#6b7385;font-size:12px}}
</style></head><body><div class="eyebrow">Tarama</div><h1>Tüm BIST, tek tabloda.</h1>
<p class="lead">Düzeltmesiz çeyrek hesabının hatası, parasal kazancın kârdaki payı, temel marj, çarpanlar ve piyasa riski. Bir koda tıklayın, şirketin notu açılır.</p>
<p class="m">{len(sc)} şirket · {e(stamp[:16].replace('T', ' '))} UTC · Sütun başlığına tıklayarak sıralayın. Banka ve sigorta şirketleri TMS 29 uygulamaz; nominal modda gösterilir. Yatırım tavsiyesi değildir.</p>
<input id="q" placeholder="Kod, şirket veya sektör ara" oninput="f()">
<div class="wrap"><table id="t"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>
<script>
function f(){{const q=document.getElementById('q').value.toLocaleLowerCase('tr');for(const r of document.querySelectorAll('#t tbody tr'))r.style.display=r.innerText.toLocaleLowerCase('tr').includes(q)?'':'none'}}
document.querySelectorAll('#t th').forEach((th,i)=>th.onclick=()=>{{const tb=document.querySelector('#t tbody');const rs=[...tb.rows];const d=th.dataset.d=th.dataset.d==='1'?'0':'1';
rs.sort((a,b)=>{{const x=a.cells[i].dataset.v??a.cells[i].innerText,y=b.cells[i].dataset.v??b.cells[i].innerText;const nx=parseFloat(x),ny=parseFloat(y);
const c=(isNaN(nx)||isNaN(ny))?String(x).localeCompare(String(y),'tr'):nx-ny;return d==='1'?-c:c}});rs.forEach(r=>tb.appendChild(r))}});
</script></body></html>"""


def run(root: Path = ROOT, evds_client=None, market: Market | None = None, source=None,
        universe_getter=None, today: pd.Timestamp | None = None) -> Status:
    p = Paths(root)
    st = Status()
    try:
        cfg = load_config(p)
    except Exception as e:  # noqa: BLE001
        st.fail("ayar", e)
        build_status_page(p, st, [], None)
        return st
    step_macro(p, cfg, st, evds_client)
    uni = step_universe(p, cfg, st, universe_getter) if (cfg.get("evren") == "tum" or universe_getter) else None
    step_prices(p, cfg, st, market, uni)
    step_tables(p, cfg, st, source, uni, today)
    if cfg.get("tablo_kaynagi", "ekofin") not in (None, "yok"):
        step_tamamla(p, st, uni, today)                       # eksik tabloları İş Yatırım'dan tamamla (her iki sürüm)
    rk = step_risk(p, cfg, st, uni, today)
    p.out.mkdir(parents=True, exist_ok=True)
    if market is None and cfg.get("gundem", True):            # gerçek piyasa verisiyle çalışırken (testlerde sahte piyasa verilir)
        step_gundem(p, st, uni)
        if gizli():
            step_oran_kurum(p, st, uni)
            try:                                              # ikinci piyasa: ABD (S&P 500), SEC EDGAR
                from . import abd
                st.ok("abd", abd.step(p.root, p.out))
            except Exception as e:  # noqa: BLE001
                st.fail("abd", e)
    sc = None
    try:
        sc = step_screen(p, st, uni, rk)
    except Exception as e:  # noqa: BLE001
        st.fail("tarama", e)
    reports = []
    try:
        reports = step_reports(p, cfg, st, uni, rk, sc)
    except Exception:  # noqa: BLE001
        st.fail("rapor", traceback.format_exc(limit=1))
    if gizli() and sc is not None and "seviye" in sc:
        try:
            from . import siniflar
            st.ok("seviye", f"{siniflar.badge_pages(p.out, sc)} şirket notuna seviye rozeti eklendi")
        except Exception as e:  # noqa: BLE001
            st.fail("seviye", e)
    events = step_events(p, cfg, st)
    try:
        step_sectors(p, st, sector_table(sc, rk, uni))
    except Exception as e:  # noqa: BLE001
        st.fail("sektor", e)
    build_status_page(p, st, reports, events, sc)
    try:
        n = i18n.build_site(p.out)
        from . import yontem as _yontem
        (p.out / "en" / "yontem.html").write_text(theme.restyle(_yontem.page("en"), "", "", "en", "yontem.html"), encoding="utf-8")
        st.ok("ingilizce", f"{n} sayfa (/en/)")
    except Exception as e:  # noqa: BLE001
        st.fail("ingilizce", e)
    if not gizli():
        try:
            n = write_seo_files(p.out)
            st.ok("seo", f"sitemap.xml ({n} adres), robots.txt, paylaşım görseli")
        except Exception as e:  # noqa: BLE001
            st.fail("seo", e)
    return st
