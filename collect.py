#!/usr/bin/env python3
"""Qui en parle ? - collecte des flux RSS, detection des sujets, generation du site.

Usage :
    python collect.py              # collecte + detection + generation du site
    python collect.py --site-only  # regenere seulement le site (sans rien telecharger)
"""
import csv
import html
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml

ROOT = Path(__file__).parent
FEEDS_FILE = Path(os.environ.get("FEEDS_FILE", ROOT / "feeds.csv"))
MEDIAS_FILE = Path(os.environ.get("MEDIAS_FILE", ROOT / "medias.csv"))
TOPICS_FILE = Path(os.environ.get("TOPICS_FILE", ROOT / "sujets.yml"))
DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data"))
DOCS_DIR = Path(os.environ.get("DOCS_DIR", ROOT / "docs"))

POOL_DAYS = 4  # duree de conservation des articles non rattaches a un sujet
PARIS = ZoneInfo("Europe/Paris")
UA = ("QuiEnParle/0.1 (outil de veille non commercial; "
      "+https://github.com/dorianlibet-commits/quienparle)")
TRACKING = re.compile(r"^(utm_|at_|ns_)|^(xtor|fbclid|cmpid|ref|gclid|source)$", re.I)


# ---------------------------------------------------------------- utilitaires
def now_utc():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_dt(s):
    return datetime.fromisoformat(s) if s else None


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True),
                          encoding="utf-8")


def read_csv(path):
    with open(path, encoding="utf-8", newline="") as f:
        return [r for r in csv.DictReader(f) if r and (r.get(next(iter(r))) or "").strip()
                and not (r.get(next(iter(r))) or "").startswith("#")]


def clean_text(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def norm(s):
    """minuscules, sans accents ni ponctuation, entoure d'espaces (pour chercher des mots entiers)"""
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return f" {s.strip()} "


def canon_url(url):
    p = urlsplit(url.strip())
    q = [(k, v) for k, v in parse_qsl(p.query) if not TRACKING.match(k)]
    return urlunsplit((p.scheme, p.netloc.lower(), p.path, urlencode(q), ""))


# ---------------------------------------------------------------- collecte
def fetch(url):
    if url.startswith("http"):
        r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
        r.raise_for_status()
        return r.content
    return Path(url).read_bytes()  # utile pour les tests locaux


def entry_time(e):
    t = e.get("published_parsed") or e.get("updated_parsed")
    return datetime(*t[:6], tzinfo=timezone.utc) if t else None


def merge_record(old, new):
    """Fusionne deux versions d'un meme article : on garde les dates les plus anciennes
    et l'historique des titres ; `new` apporte le titre le plus recent."""
    if not old:
        return new
    out = dict(old)
    out["titre"] = new["titre"]
    anciens = list(old.get("anciens_titres", []))
    for t in [old["titre"], *new.get("anciens_titres", [])]:
        if t != new["titre"] and t not in anciens:
            anciens.append(t)
    out["anciens_titres"] = anciens
    for k in ("publie", "vu"):
        vals = [v for v in (old.get(k), new.get(k)) if v]
        out[k] = min(vals) if vals else None
    return out


def collect(feeds, pool, now):
    """Telecharge tous les flux, met a jour `pool`. Renvoie (etat des flux, textes pour detection)."""
    etat_prec = load_json(DATA_DIR / "flux_etat.json", {})
    etat, texts = {}, {}
    for f in feeds:
        key = f"{f['media']}|{f['rubrique']}"
        prec = etat_prec.get(key, {})
        try:
            parsed = feedparser.parse(fetch(f["url"]))
            if not parsed.entries:
                raise ValueError("aucun article dans le flux (adresse incorrecte ?)")
            n = 0
            for e in parsed.entries:
                url = canon_url(e.get("link") or "")
                titre = clean_text(e.get("title"))
                if not url or not titre:
                    continue
                rec = {"url": url, "media": f["media"], "titre": titre,
                       "publie": iso(entry_time(e)) if entry_time(e) else None,
                       "vu": iso(now), "anciens_titres": []}
                pool[url] = merge_record(pool.get(url), rec)
                texts[url] = norm(titre + " . " + clean_text(e.get("summary")))
                n += 1
            etat[key] = {"ok": True, "articles": n, "dernier_succes": iso(now), "erreur": "",
                         "url": f["url"]}
        except Exception as ex:  # un flux en panne ne doit pas bloquer les autres
            etat[key] = {"ok": False, "articles": 0, "url": f["url"],
                         "dernier_succes": prec.get("dernier_succes", ""),
                         "erreur": f"{type(ex).__name__}: {ex}"[:200]}
            print(f"[ERREUR] {key}: {ex}", file=sys.stderr)
    return etat, texts


# ---------------------------------------------------------------- sujets
def load_topics():
    cfg = yaml.safe_load(TOPICS_FILE.read_text(encoding="utf-8")) or {}
    topics = []
    for t in cfg.get("sujets") or []:
        if not t or not t.get("id"):
            continue
        t["_mots"] = [[norm(x).strip() for x in g] for g in (t.get("mots") or [])]
        t["_sauf"] = [norm(x).strip() for x in (t.get("sauf") or [])]
        t["_rejets"] = {canon_url(u) for u in (t.get("rejets") or [])}
        topics.append(t)
    return topics


def matches(topic, text):
    def has(term):
        return f" {term} " in text
    if not topic["_mots"]:
        return False
    return (all(any(has(x) for x in g) for g in topic["_mots"])
            and not any(has(x) for x in topic["_sauf"]))


def when(rec):
    """Horodatage de reference d'un article : publication, sinon premiere observation."""
    p, v = parse_dt(rec.get("publie")), parse_dt(rec["vu"])
    return p if p and p <= v + timedelta(hours=1) else v


def update_topics(topics, pool, texts):
    out = {}
    for t in topics:
        path = DATA_DIR / "sujets" / f"{t['id']}.json"
        arts = load_json(path, {})
        since = t.get("depuis")
        since_dt = (datetime.fromisoformat(str(since)).replace(tzinfo=PARIS).astimezone(timezone.utc)
                    if since else None)
        for url, rec in pool.items():
            if url in t["_rejets"]:
                continue
            # a l'ingestion : titre + chapeau ; ensuite (articles deja en memoire) : titre seul
            text = texts.get(url) or norm(" . ".join([rec["titre"], *rec.get("anciens_titres", [])]))
            if url in arts or (matches(t, text) and (not since_dt or when(rec) >= since_dt)):
                arts[url] = merge_record(arts.get(url), rec)
        for url in list(arts):
            if url in t["_rejets"]:
                del arts[url]
        save_json(path, arts)
        out[t["id"]] = arts
    return out


# ---------------------------------------------------------------- site
CSS = """
:root{--bg:#fff;--fg:#1b1f24;--mut:#5b6672;--line:#e3e7ec;--accent:#c2410c;--card:#f7f8fa}
@media(prefers-color-scheme:dark){:root{--bg:#12151a;--fg:#e8ebef;--mut:#9aa5b1;--line:#2a313a;--accent:#fb923c;--card:#1a1f26}}
*{box-sizing:border-box}body{font:16px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg);margin:0}
main{max-width:980px;margin:0 auto;padding:1.5rem 1rem 4rem}a{color:var(--accent)}
h1{font-size:1.6rem;margin:.2rem 0}h2{font-size:1.15rem;margin:2rem 0 .6rem}
.mut{color:var(--mut);font-size:.9rem}.card{background:var(--card);border:1px solid var(--line);
border-radius:10px;padding:.9rem 1.1rem;margin:.7rem 0}
.tl{list-style:none;padding:0;margin:0}.tl li{display:grid;grid-template-columns:7.5rem 1fr;gap:.8rem;
padding:.55rem 0;border-top:1px solid var(--line)}.tl .t{font-variant-numeric:tabular-nums;color:var(--mut);
font-size:.85rem}.tl .m{font-weight:600}.tl .g{color:var(--mut);font-size:.8rem;font-weight:400}
details{display:inline}summary{cursor:pointer;color:var(--mut);font-size:.8rem}
.hm{border-collapse:collapse;font-size:.75rem;overflow-x:auto;display:block}.hm th,.hm td{padding:.15rem .3rem;
text-align:center;border:1px solid var(--line);min-width:1.6rem}.hm th.l{text-align:left;white-space:nowrap;
font-weight:600;min-width:9rem}.hm td.c{background:color-mix(in srgb,var(--accent) calc(var(--i)*100%),transparent)}
.hm td.c{font-weight:600}table.s{border-collapse:collapse;width:100%}table.s td,table.s th{padding:.35rem .5rem;
border-bottom:1px solid var(--line);text-align:left;font-size:.9rem}.ko{color:#dc2626}.ok{color:#16a34a}
footer{margin-top:3rem;font-size:.8rem;color:var(--mut)}
"""


def esc(s):
    return html.escape(str(s or ""), quote=True)


def page(title, body, now):
    maj = now.astimezone(PARIS).strftime("%d/%m/%Y %H:%M")
    return f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>{esc(title)} - Qui en parle ?</title><style>{CSS}</style></head><body><main>
<p class="mut"><a href="index.html">Qui en parle ?</a> &middot; outil de veille</p>
{body}
<footer>Titres et liens issus de flux RSS publics ; les contenus appartiennent aux médias cités.
L'intensité correspond aux articles repérés dans les flux suivis, pas à l'ensemble des sites.
Mise à jour : {maj} (heure de Paris). <a href="etat.html">État des flux</a></footer></main></body></html>"""


def fmt(dt):
    return dt.astimezone(PARIS).strftime("%d/%m %H:%M")


def delay(dt, t0):
    m = int((dt - t0).total_seconds() // 60)
    if m <= 0:
        return "premier article"
    return f"+{m} min" if m < 60 else f"+{m // 60} h {m % 60:02d}"


def heatmap(items, medias):
    local = [when(r).astimezone(PARIS).replace(tzinfo=None) for r in items]
    daily = (max(local) - min(local)) > timedelta(hours=72)
    step = timedelta(days=1) if daily else timedelta(hours=1)

    def bucket(d):
        return d.replace(minute=0, second=0, microsecond=0, **({"hour": 0} if daily else {}))
    counts, order = {}, []
    for r, d in zip(items, local):
        counts[(r["media"], bucket(d))] = counts.get((r["media"], bucket(d)), 0) + 1
        if r["media"] not in order:
            order.append(r["media"])
    b0, b1 = bucket(min(local)), bucket(max(local))
    buckets = []
    while b0 <= b1:
        buckets.append(b0)
        b0 += step
    biggest = max(counts.values())
    head1, head2 = "", ""
    if daily:
        head2 = "".join(f"<th>{b:%d/%m}</th>" for b in buckets)
    else:
        days = []
        for b in buckets:
            if days and days[-1][0] == b.date():
                days[-1][1] += 1
            else:
                days.append([b.date(), 1])
        head1 = "<tr><th class='l'></th>" + "".join(
            f"<th colspan='{n}'>{d:%d/%m}</th>" for d, n in days) + "</tr>"
        head2 = "".join(f"<th>{b:%H}h</th>" for b in buckets)
    rows = ""
    for m in order:
        info = medias.get(m, {})
        cells = ""
        for b in buckets:
            n = counts.get((m, b), 0)
            cells += (f"<td class='c' style='--i:{max(n / biggest, .12):.2f}'>{n}</td>" if n
                      else "<td></td>")
        rows += f"<tr><th class='l'>{esc(info.get('nom', m))}</th>{cells}</tr>"
    unit = "jour" if daily else "heure"
    return (f"<p class='mut'>Nombre d'articles par média et par {unit} (heure de Paris), "
            f"médias classés par ordre d'apparition.</p><table class='hm'>{head1}"
            f"<tr><th class='l'></th>{head2}</tr>{rows}</table>")


def ownership(items, medias):
    groups = {}
    for m in dict.fromkeys(r["media"] for r in items):
        info = medias.get(m, {})
        if info.get("verifie_le") and info.get("groupe"):
            groups.setdefault((info["groupe"], info.get("proprietaire", ""), info.get("source", "")),
                              []).append(info["nom"])
    if not groups:
        return ""
    lis = ""
    for (g, p, src), noms in groups.items():
        link = f" (<a href='{esc(src)}' rel='noopener nofollow'>source</a>)" if src.startswith("http") else ""
        lis += (f"<li><b>{esc(g)}</b>{' - ' + esc(p) if p else ''}{link} : "
                f"{esc(', '.join(noms))}</li>")
    return f"<h2>Qui possède ces médias ?</h2><div class='card'><ul>{lis}</ul></div>"


def topic_page(topic, arts, medias, now):
    items = sorted(arts.values(), key=when)
    head = f"<h1>{esc(topic.get('titre', topic['id']))}</h1>"
    if topic.get("description"):
        head += f"<p>{esc(topic['description'])}</p>"
    if not items:
        return page(topic["id"], head + "<p>Aucun article repéré pour le moment.</p>", now)
    t0 = when(items[0])
    nm = len({r["media"] for r in items})
    head += (f"<p class='mut'>{len(items)} articles &middot; {nm} médias &middot; "
             f"du {fmt(t0)} au {fmt(when(items[-1]))}</p>")
    lis = ""
    for r in items:
        info = medias.get(r["media"], {})
        old = ""
        if r.get("anciens_titres"):
            old = ("<br><details><summary>titre modifié</summary>" +
                   "".join(f"<div class='mut'>avant : {esc(t)}</div>" for t in r["anciens_titres"]) +
                   "</details>")
        lis += (f"<li><div class='t'>{fmt(when(r))}<br>{delay(when(r), t0)}</div><div>"
                f"<span class='m'>{esc(info.get('nom', r['media']))}</span> "
                f"<span class='g'>{esc(info.get('type', ''))}</span><br>"
                f"<a href='{esc(r['url'])}' rel='noopener nofollow' target='_blank'>{esc(r['titre'])}</a>"
                f"{old}</div></li>")
    body = (head + ownership(items, medias) + "<h2>Intensité</h2>" + heatmap(items, medias) +
            f"<h2>Chronologie</h2><ul class='tl'>{lis}</ul>")
    return page(topic.get("titre", topic["id"]), body, now)


def build_site(topics, topic_arts, medias, feeds_state, now):
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    cards = []
    for t in topics:
        arts = topic_arts.get(t["id"], {})
        (DOCS_DIR / f"sujet-{t['id']}.html").write_text(topic_page(t, arts, medias, now), encoding="utf-8")
        if arts:
            ts = sorted(when(r) for r in arts.values())
            cards.append((ts[-1], f"<div class='card'><a href='sujet-{esc(t['id'])}.html'><b>"
                          f"{esc(t.get('titre', t['id']))}</b></a><br><span class='mut'>{len(arts)} articles"
                          f" &middot; {len({r['media'] for r in arts.values()})} médias &middot; "
                          f"dernier article {fmt(ts[-1])}</span></div>"))
    cards.sort(key=lambda c: c[0], reverse=True)
    body = ("<h1>Qui en parle ?</h1><p class='mut'>Comment les médias français traitent un même "
            "sujet : qui en a parlé, dans quel ordre, avec quelle intensité.</p>" +
            ("".join(c[1] for c in cards) or "<p>Aucun sujet pour le moment.</p>"))
    (DOCS_DIR / "index.html").write_text(page("Accueil", body, now), encoding="utf-8")
    rows = ""
    for key, s in sorted(feeds_state.items()):
        m, rub = key.split("|", 1)
        etat = "<span class='ok'>OK</span>" if s["ok"] else "<span class='ko'>ERREUR</span>"
        rows += (f"<tr><td>{esc(medias.get(m, {}).get('nom', m))}</td><td>{esc(rub)}</td><td>{etat}</td>"
                 f"<td>{s['articles']}</td><td>{esc(s['dernier_succes'][:16].replace('T', ' '))}</td>"
                 f"<td class='mut'>{esc(s['erreur'])}</td></tr>")
    ko = sum(1 for s in feeds_state.values() if not s["ok"])
    body = (f"<h1>État des flux</h1><p class='mut'>{len(feeds_state) - ko} flux OK, {ko} en erreur. "
            "Corrigez l'adresse dans feeds.csv pour les flux en erreur.</p><table class='s'>"
            "<tr><th>Média</th><th>Rubrique</th><th>État</th><th>Articles</th>"
            f"<th>Dernier succès (UTC)</th><th>Erreur</th></tr>{rows}</table>")
    (DOCS_DIR / "etat.html").write_text(page("État des flux", body, now), encoding="utf-8")


# ---------------------------------------------------------------- main
def main():
    site_only = "--site-only" in sys.argv
    now = now_utc()
    medias = {r["id"]: r for r in read_csv(MEDIAS_FILE)}
    topics = load_topics()
    pool = load_json(DATA_DIR / "pool.json", {})
    texts, etat = {}, load_json(DATA_DIR / "flux_etat.json", {})
    if not site_only:
        feeds = read_csv(FEEDS_FILE)
        etat, texts = collect(feeds, pool, now)
        cutoff = iso(now - timedelta(days=POOL_DAYS))
        pool = {u: r for u, r in pool.items() if r["vu"] >= cutoff}
        save_json(DATA_DIR / "pool.json", pool)
        save_json(DATA_DIR / "flux_etat.json", etat)
    topic_arts = update_topics(topics, pool, texts)
    build_site(topics, topic_arts, medias, etat, now)
    print(f"{len(pool)} articles en memoire, {len(topics)} sujets, "
          f"{sum(1 for s in etat.values() if not s['ok'])} flux en erreur")


if __name__ == "__main__":
    main()
