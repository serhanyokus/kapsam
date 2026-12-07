"""Şirket olayları (haber başlıklarından) ve günlük özet bildirimi (gizli sürüm).

Olaylar: takip edilen şirketlerin son 14 günlük haber başlıklarında temettü, bedelsiz, geri alım, sözleşme/ihale, birleşme/satın alma,
bedelli sermaye artırımı, ceza/soruşturma, hedef fiyat gibi anahtar kelimeler aranır. Başlıktan çıkarılır; kesin bilgi için KAP'a bakılmalıdır.

Günlük özet: seviye değişimleri, AL listesi ve model portföy, portföy performansı, faiz/enflasyon, şirket olayları.
docs/rapor/gunluk_ozet.md'ye yazılır ve GitHub Actions iş özetine eklenir. İsteğe bağlı gönderim (gizli anahtarlar tanımlıysa):
  * Telegram: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
  * E-posta (SMTP): SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, OZET_EPOSTA (alıcı)
Tanımlı değilse hiçbir şey gönderilmez.
"""
from __future__ import annotations

import html
import os
from pathlib import Path

import pandas as pd

from .textutil import norm

OLAY = [("TEMETTÜ", ["temettu", "kar payi", "kâr payı"]), ("BEDELSİZ", ["bedelsiz"]), ("BEDELLİ", ["bedelli"]),
        ("GERİ ALIM", ["geri alim", "pay geri"]), ("SÖZLEŞME/İHALE", ["sozlesme", "ihale", "siparis", "anlasma imzal"]),
        ("BİRLEŞME/SATIN ALMA", ["birlesme", "satin al", "devral", "satin alim"]), ("CEZA/SORUŞTURMA", ["ceza", "sorusturma", "dava"]),
        ("HEDEF FİYAT", ["hedef fiyat"]), ("YATIRIM/KAPASİTE", ["yatirim karari", "kapasite", "yeni tesis", "fabrika"])]


def olaylar(g: dict) -> dict[str, list[dict]]:
    """kod → [{etiket, baslik, link, tarih}] (yinelenen başlıklar ayıklanır)."""
    out: dict[str, list[dict]] = {}
    for t, d in (g.get("sirket") or {}).items():
        seen = set()
        for it in d.get("haberler", []):
            b = it.get("baslik", "")
            nb = norm(b)
            for etk, kws in OLAY:
                if any(norm(k) in nb for k in kws) and (etk, nb[:60]) not in seen:
                    seen.add((etk, nb[:60]))
                    out.setdefault(t, []).append({"etiket": etk, "baslik": b, "link": it.get("link", ""), "tarih": it.get("tarih", "")})
                    break
    return out


def olay_section(ol: dict[str, list[dict]]) -> str:
    if not ol:
        return ""
    e = html.escape
    rows = "".join(f"<tr><td class='l'><a href='{e(t)}.html'><b>{e(t)}</b></a></td><td class='l'>{e(x['etiket'])}</td>"
                   f"<td class='l'><a href='{e(x['link'])}' target='_blank' rel='noopener'>{e(x['baslik'][:140])}</a></td>"
                   f"<td class='l'>{e(x['tarih'])}</td></tr>"
                   for t, xs in sorted(ol.items()) for x in xs[:3])
    return (f"<h2 id='olaylar'>Şirket olayları <span class='muted'>son 14 gün · {len(ol)} şirket</span></h2>"
            "<p class='muted'>Haber başlıklarından anahtar kelimeyle çıkarılır; kesin bilgi için KAP bildirimine bakın.</p>"
            f"<div class='wrap'><table><tr><th class='l'>Kod</th><th class='l'>Olay</th><th class='l'>Başlık</th><th class='l'>Tarih</th></tr>{rows}</table></div>")


def metin(sc: pd.DataFrame, ch: pd.DataFrame | None, mp: pd.DataFrame | None, nav: pd.DataFrame | None, es: dict | None,
          ol: dict | None, tarih: str) -> str:
    def p(x):
        return f"%{x*100:.1f}".replace(".", ",") if pd.notna(x) else "–"
    L = [f"KAPSAM günlük özet · {tarih}", ""]
    if ch is not None and len(ch):
        today = ch[ch["tarih"].astype(str).str[:10] == ch["tarih"].astype(str).str[:10].max()]
        L.append(f"Seviye değişimleri ({len(today)}):")
        L += [f"  {r['kod']}: {r['onceki']} → {r['yeni']}" for _, r in today.head(25).iterrows()]
    else:
        L.append("Seviye değişimi yok.")
    al = sc[sc.get("seviye", pd.Series(index=sc.index, dtype=str)) == "AL"] if "seviye" in sc else sc.iloc[0:0]
    L += ["", f"AL ({len(al)}): " + (", ".join(f"{t} ({p(r.get('potansiyel'))})" for t, r in al.iterrows()) or "–")]
    if mp is not None and len(mp):
        w = pd.to_numeric(mp["agirlik"], errors="coerce").fillna(0)
        L.append("Model portföy: " + ", ".join(f"{t} {p(v)}" for t, v in w.items()) + f", nakit {p(max(0.0, 1 - w.sum()))}")
    if nav is not None and len(nav):
        n = nav.iloc[-1]
        L.append(f"Performans ({nav['tarih'].iloc[0]}'den beri): model {p(n['model']/100-1)}, BIST 100 {p(n['bist100']/100-1)}, "
                 f"mevduat {p(n['mevduat']/100-1)}")
    if es:
        L.append(f"Politika faizi {p(es.get('politika_faizi'))}, 12 ay enflasyon beklentisi {p(es.get('enflasyon_beklentisi_12a'))}")
    if ol:
        L += ["", "Şirket olayları:"]
        L += [f"  {t} [{x['etiket']}] {x['baslik'][:110]}" for t, xs in sorted(ol.items()) for x in xs[:1]][:20]
    L += ["", "Model çıktısıdır; yatırım tavsiyesi değildir."]
    return "\n".join(L)


def gonder(text: str, env: dict | None = None, http=None, smtp=None) -> list[str]:
    """Tanımlı kanallara gönderir; dönen: gönderilen kanallar ya da hata notları."""
    env = env if env is not None else os.environ
    out = []
    tok, chat = env.get("TELEGRAM_TOKEN"), env.get("TELEGRAM_CHAT_ID")
    if tok and chat:
        try:
            if http is None:
                import requests as http
            r = http.post(f"https://api.telegram.org/bot{tok}/sendMessage", data={"chat_id": chat, "text": text[:4000]}, timeout=20)
            r.raise_for_status()
            out.append("telegram")
        except Exception as e:  # noqa: BLE001
            out.append(f"telegram hata: {type(e).__name__}")
    host, user, pw, to = env.get("SMTP_HOST"), env.get("SMTP_USER"), env.get("SMTP_PASS"), env.get("OZET_EPOSTA")
    if host and user and pw and to:
        try:
            from email.message import EmailMessage
            m = EmailMessage()
            m["Subject"], m["From"], m["To"] = text.splitlines()[0], user, to
            m.set_content(text)
            if smtp is None:
                import smtplib
                smtp = smtplib.SMTP_SSL(host, int(env.get("SMTP_PORT") or 465), timeout=30)
            with smtp as s:
                s.login(user, pw)
                s.send_message(m)
            out.append("e-posta")
        except Exception as e:  # noqa: BLE001
            out.append(f"e-posta hata: {type(e).__name__}")
    return out


def yaz(out_dir: Path, text: str) -> None:
    Path(out_dir).joinpath("gunluk_ozet.md").write_text("```\n" + text + "\n```\n", encoding="utf-8")
    sm = os.environ.get("GITHUB_STEP_SUMMARY")
    if sm:
        with open(sm, "a", encoding="utf-8") as fh:
            fh.write("## Günlük özet\n```\n" + text + "\n```\n")
