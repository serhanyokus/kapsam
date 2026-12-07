"""Politika faizi ve 12 ay sonrası enflasyon beklentisi: her çalıştırmada kendiliğinden güncellenir.

Sıra: (1) TCMB EVDS (seri kodları EVDS üst verisinden bulunur ve önbelleğe alınır),
(2) Google Haberler başlıkları ("politika faizini yüzde X", "12 ay sonrası enflasyon beklentisi yüzde X"),
(3) önceki kayıt (data/gercek/oranlar.json), (4) config/takip.json, (5) varsayılan.
Sonuç data/gercek/oranlar.json'a yazılır; kiyas ve deger modülleri buradan okur.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

DOSYA = ("data", "gercek", "oranlar.json")
VARSAYILAN = {"politika_faizi": 0.36, "enflasyon_beklentisi_12a": 0.2395}
TAZE_GUN = 75                       # bu kadar günden eski canlı değer yerine config kullanılır

# EVDS üst verisinde aranacak adlar (küçük harf)
ARAMA = {
    "politika_faizi": {"grup": ["politika faiz", "faiz oran", "açık piyasa", "repo"],
                       "seri": [["bir hafta", "repo", "faiz"], ["politika faiz"], ["1 hafta", "repo", "faiz"]]},
    "enflasyon_beklentisi_12a": {"grup": ["piyasa katılımcıları", "beklenti anketi", "market participants"],
                                 "seri": [["12 ay sonra", "tüfe"], ["12 ay sonra", "enflasyon"], ["12 ay", "yıllık", "tüfe"], ["12 ay sonra", "yıllık"]]},
}
ONCELIKLI_GRUP = {"enflasyon_beklentisi_12a": ["bie_pkauo"]}   # TCMB PKA, uygun ortalamalar (güncel seri)
HARIC = ("arsiv", "olasilik", "gozlem sayisi", "dagilim")
ARALIK = {"politika_faizi": (0.02, 0.80), "enflasyon_beklentisi_12a": (0.02, 0.40)}
HABER = {
    "politika_faizi": ("TCMB politika faizi", re.compile(r"politika faiz\w*\D{0,40}?(?:yüzde|%)\s*(\d{1,2}(?:[.,]\d{1,2})?)", re.I)),
    "enflasyon_beklentisi_12a": ("piyasa katılımcıları anketi 12 ay sonrası enflasyon beklentisi",
                                 re.compile(r"piyasa katılımcıları anketi.{0,80}?12 ay sonrası\D{0,60}?(?:yüzde|%)\s*(\d{1,2}(?:[.,]\d{1,2})?)", re.I)),
}


def yol(root: Path) -> Path:
    return Path(root).joinpath(*DOSYA)


def oku(root: Path) -> dict:
    try:
        return json.loads(yol(root).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def deger(root: Path, key: str, today: pd.Timestamp | None = None) -> tuple[float, str, str]:
    """(oran, tarih, kaynak). Canlı değer tazeyse o; değilse config; o da yoksa varsayılan."""
    today = today or pd.Timestamp.today().normalize()
    o = oku(root).get(key) or {}
    if o.get("deger") is not None:
        t = pd.to_datetime(o.get("tarih"), errors="coerce")
        if pd.notna(t) and (today - t).days <= TAZE_GUN:
            return float(o["deger"]), str(o.get("tarih", "")), str(o.get("kaynak", ""))
    try:
        cfg = json.loads((Path(root) / "config" / "takip.json").read_text(encoding="utf-8"))
        if cfg.get(key) is not None:
            return float(cfg[key]), str(cfg.get(key.split("_")[0] + "_tarih", "") or ""), "config/takip.json"
    except Exception:  # noqa: BLE001
        pass
    if o.get("deger") is not None:
        return float(o["deger"]), str(o.get("tarih", "")), str(o.get("kaynak", "")) + " (eski)"
    return VARSAYILAN[key], "", "varsayılan"


def _evds(client, key: str, cache: dict, debug: dict | None = None) -> tuple[float, str, str] | None:
    from .textutil import norm
    code = cache.get(key, {}).get("kod")
    if not code:
        groups = client._meta("datagroups/mode=0&type=json")
        spec = ARAMA[key]
        gw = [norm(w) for w in spec["grup"]]
        pri = ONCELIKLI_GRUP.get(key, [])
        cands = [g for g in groups if str(g.get("DATAGROUP_CODE")) in pri]
        cands += [g for g in groups if g not in cands and not any(h in norm(g.get("DATAGROUP_NAME", "")) for h in HARIC)
                  and any(w in norm(g.get("DATAGROUP_NAME", "")) or w in norm(g.get("DATAGROUP_NAME_ENG", "")) for w in gw)]
        if not any(str(g.get("DATAGROUP_CODE")) in pri for g in cands):
            cands = [{"DATAGROUP_CODE": c, "DATAGROUP_NAME": c} for c in pri] + cands
        if debug is not None:
            debug.setdefault("_ilgili_gruplar", [f"{g.get('DATAGROUP_CODE')}: {g.get('DATAGROUP_NAME')}" for g in groups
                                                 if any(w in norm(g.get("DATAGROUP_NAME", "")) for w in ("politika", "anket", "beklenti"))][:40])
        if debug is not None:
            debug[key] = {"grup_sayisi": len(groups), "aday": [f"{g.get('DATAGROUP_CODE')}: {g.get('DATAGROUP_NAME')}" for g in cands[:8]]}
        for gi, g in enumerate(cands[:8]):
            sl = client._meta(f"serieList/type=json&code={g.get('DATAGROUP_CODE')}")
            if debug is not None and gi < 3:
                debug[key].setdefault("seriler", {})[str(g.get("DATAGROUP_CODE"))] = [f"{x.get('SERIE_CODE')}: {x.get('SERIE_NAME')}" for x in sl[:15]]
            for s_ in sl:
                name = norm(s_.get("SERIE_NAME", ""))
                if any(h in name for h in HARIC):
                    continue
                if any(all(norm(w) in name for w in ws) for ws in spec["seri"]):
                    code = s_.get("SERIE_CODE")
                    break
            if code:
                break
    if not code:
        return None
    end = pd.Timestamp.today()
    s = client.series(code, (end - pd.Timedelta(days=400)).strftime("%d-%m-%Y"), end.strftime("%d-%m-%Y")).dropna()
    if not len(s):
        return None
    v = float(s.iloc[-1])
    v = v / 100 if v > 1 else v
    lo, hi = ARALIK[key]
    if not lo < v < hi:
        return None
    return v, s.index[-1].strftime("%Y-%m-%d"), f"TCMB EVDS {code}"


def _haber(key: str, rss) -> tuple[float, str, str] | None:
    q, rx = HABER[key]
    for it in rss(q, days=45, limit=30):
        m = rx.search(it.get("baslik", ""))
        if m:
            v = float(m.group(1).replace(",", ".")) / 100
            lo, hi = ARALIK[key]
            if lo < v < hi:
                return v, it.get("tarih", ""), f"haber: {it.get('kaynak', '')}"
    return None


def guncelle(root: Path, client=None, rss=None) -> dict:
    root = Path(root)
    old = oku(root)
    out = {"guncelleme": datetime.now(timezone.utc).isoformat(timespec="minutes"), "hatalar": []}
    if client is None:
        try:
            from .data.evds import EVDSClient
            client = EVDSClient()
        except Exception as e:  # noqa: BLE001
            out["hatalar"].append(f"EVDS: {e}")
    if rss is None:
        from .gundem import rss as _rss
        rss = _rss
    for key in VARSAYILAN:
        got = None
        if client is not None:
            try:
                dbg = out.setdefault("evds_arama", {})
                got = _evds(client, key, old, dbg)
            except Exception as e:  # noqa: BLE001
                out["hatalar"].append(f"EVDS {key}: {e}")
        if got is None:
            try:
                got = _haber(key, rss)
            except Exception as e:  # noqa: BLE001
                out["hatalar"].append(f"haber {key}: {e}")
        if got is not None:
            v, t, src = got
            out[key] = {"deger": round(v, 4), "tarih": t, "kaynak": src}
            if src.startswith("TCMB EVDS"):
                out[key]["kod"] = src.split()[-1]
        elif isinstance(old.get(key), dict) and ARALIK[key][0] < float(old[key].get("deger", -1)) < ARALIK[key][1]:
            out[key] = old[key]
    yol(root).parent.mkdir(parents=True, exist_ok=True)
    yol(root).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out
