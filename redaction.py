#!/usr/bin/env python3
"""UpDate — rédaction automatique des fiches (lancée chaque nuit par .github/workflows/redaction.yml).

Garde toujours JOURS_AVANCE jours de fiches d'avance. Pour chaque jour manquant (MAX_FICHES au plus par exécution) :
  1. choisit une catégorie (préférences anonymes des lecteurs, jamais la même que la veille) ;
  2. demande à Claude (API, avec recherche web) de rédiger la fiche en vérifiant les faits ;
  3. vérifie que les 3 sources citées font bien partie des pages trouvées par la recherche ;
  4. cherche une photo sur Wikimedia Commons et contrôle sa licence via l'API officielle de Commons
     (auteur et licence lus dans Commons, jamais rédigés par le modèle) ;
  5. ajoute la fiche à fiches.json.
Écrit aussi etat-redaction.json (compte-rendu). Le workflow publie ensuite et lance l'audio.

Secret nécessaire : ANTHROPIC_API_KEY.
"""
import datetime, hashlib, html, io, json, os, random, re, sys, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

from PIL import Image

API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
MODEL = os.environ.get("MODEL", "").strip() or "claude-sonnet-5-5"
MAX_FICHES = int(os.environ.get("MAX_FICHES") or 3)
JOURS_AVANCE = int(os.environ.get("JOURS_AVANCE") or 7)
TZ = ZoneInfo("Europe/Paris")
UA = "UpDateApp/1.0 (https://update-culture.github.io/; educational app)"
CATS = ["Histoire", "Sciences", "Espace", "Animaux", "Corps humain", "Planète Terre", "Art", "Inventions",
        "Géographie", "Langue", "Économie", "Portrait", "Architecture", "Sciences du quotidien"]
LICENCES_OK = re.compile(r"^(public domain|pd\b|pd-|cc0|cc[ -]by(-sa)?[ -]?\d|cc by(-sa)? \d|gfdl|attribution)", re.I)

problemes = []


def log(*a):
    print(*a, flush=True)


def http(url, data=None, headers=None, timeout=120):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------------------------------------------------------- Claude
def claude(system, messages, max_searches=10):
    """Appelle l'API Messages avec la recherche web ; suit les pauses (pause_turn). Renvoie (texte, urls_trouvées)."""
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": max_searches}]
    msgs = list(messages)
    urls, text = set(), ""
    for _ in range(6):
        body = json.dumps({"model": MODEL, "max_tokens": 16000, "system": system, "messages": msgs, "tools": tools}).encode()
        for essai in range(4):
            try:
                raw = http("https://api.anthropic.com/v1/messages", body, {
                    "x-api-key": API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"}, timeout=600)
                break
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:500]
                if e.code in (429, 500, 502, 503, 529) and essai < 3:
                    log(f"API occupée (HTTP {e.code}), nouvel essai dans 30 s…"); time.sleep(30); continue
                raise RuntimeError(f"API Claude : HTTP {e.code} : {detail}")
        r = json.loads(raw)
        for b in r.get("content", []):
            if b.get("type") == "web_search_tool_result" and isinstance(b.get("content"), list):
                for res in b["content"]:
                    if res.get("url"):
                        urls.add(res["url"])
            if b.get("type") == "text":
                for c in b.get("citations") or []:
                    if c.get("url"):
                        urls.add(c["url"])
        text = "".join(b.get("text", "") for b in r.get("content", []) if b.get("type") == "text")
        if r.get("stop_reason") == "pause_turn":
            msgs = msgs + [{"role": "assistant", "content": r["content"]}]
            continue
        return text, urls
    return text, urls


def extract_json(text):
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    s = m.group(1) if m else text[text.find("{"): text.rfind("}") + 1]
    return json.loads(s)


# ---------------------------------------------------------------- Choix de la catégorie
def preferences():
    try:
        cfg = open("config.js", encoding="utf-8").read()
        url = re.search(r'supabaseUrl:\s*"([^"]+)"', cfg).group(1)
        key = re.search(r'supabaseAnonKey:\s*"([^"]+)"', cfg).group(1)
        rows = json.loads(http(f"{url}/rest/v1/rpc/theme_totals", b"{}", {"apikey": key, "Content-Type": "application/json"}, 20))
        return {r["cat"]: (int(r.get("liked") or 0), int(r.get("less") or 0)) for r in rows if r.get("cat") in CATS}
    except Exception as e:
        log("Préférences des lecteurs indisponibles :", e)
        return {}


def choisir_categorie(fiches, prefs):
    recents = [f["cat"] for f in fiches[-14:]]
    veille = recents[-1] if recents else None
    poids = {}
    for c in CATS:
        if c == veille:
            continue
        liked, less = prefs.get(c, (0, 0))
        w = 1.0 + 2.0 * liked - 1.0 * less
        if less > liked and c in recents:  # thème peu aimé : au plus une fois toutes les deux semaines
            continue
        w /= (1 + recents.count(c))  # varier
        poids[c] = max(w, 0.15)
    cats, ws = zip(*poids.items())
    return random.choices(cats, ws)[0]


# ---------------------------------------------------------------- Photo (Wikimedia Commons)
def texte_brut(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def photo(fid, candidats):
    for cand in candidats[:6]:
        name = (cand.get("fichier") or "").strip()
        if not name:
            continue
        if not name.lower().startswith("file:"):
            name = "File:" + name
        try:
            q = urllib.parse.urlencode({"action": "query", "titles": name, "prop": "imageinfo", "format": "json",
                                        "iiprop": "url|extmetadata|mime", "iiurlwidth": 1280})
            data = json.loads(http("https://commons.wikimedia.org/w/api.php?" + q, timeout=30))
            page = next(iter(data["query"]["pages"].values()))
            if "imageinfo" not in page:
                log("  photo introuvable :", name); continue
            ii = page["imageinfo"][0]
            meta = ii.get("extmetadata", {})
            lic = texte_brut(meta.get("LicenseShortName", {}).get("value"))
            artist = texte_brut(meta.get("Artist", {}).get("value"))
            nonfree = texte_brut(meta.get("NonFree", {}).get("value")).lower() == "true"
            if nonfree or not lic or not LICENCES_OK.search(lic):
                log(f"  licence refusée ({lic or 'inconnue'}) :", name); continue
            if not artist and not lic.lower().startswith(("public domain", "pd", "cc0")):
                log("  auteur inconnu :", name); continue
            if ii.get("mime") not in ("image/jpeg", "image/png", "image/webp", "image/tiff", "image/svg+xml"):
                continue
            img = Image.open(io.BytesIO(http(ii.get("thumburl") or ii["url"], timeout=60))).convert("RGB")
            if min(img.size) < 300:
                log("  image trop petite :", name); continue
            img.thumbnail((1000, 1000))
            img.save(f"{fid}.jpg", "JPEG", quality=80)
            cr = f"{artist[:120]}, {lic}" if artist else lic
            return {"img": f"{fid}.jpg", "commons": page.get("title", name), "cr": cr, "cap": cand.get("legende") or None}
        except Exception as e:
            log("  photo ignorée :", name, e)
    return None


# ---------------------------------------------------------------- Contrôle d'une fiche
def slug(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:24] or "fiche"


def norm_url(u):
    u = re.sub(r"^https?://(www\.)?", "", (u or "").strip().lower())
    return u.split("#")[0].rstrip("/")


def controler(f, cat, urls_trouvees, titres):
    err = []
    for k in ("title", "lede"):
        if not isinstance(f.get(k), str) or len(f[k]) < 20:
            err.append(f"champ {k} manquant ou trop court")
    if f.get("cat") != cat:
        err.append(f"la catégorie doit être exactement « {cat} »")
    body = f.get("body") or []
    hs = [b for b in body if isinstance(b, list) and len(b) == 2 and b[0] == "h"]
    ps = [b for b in body if isinstance(b, list) and len(b) == 2 and b[0] == "p"]
    if len(hs) != 3 or not 5 <= len(ps) <= 7 or len(hs) + len(ps) != len(body):
        err.append("body doit contenir 3 intertitres ['h', …] et 5 à 6 paragraphes ['p', …]")
    mots = sum(len(p[1].split()) for p in ps)
    if not 230 <= mots <= 520:
        err.append(f"longueur : {mots} mots (attendu 300 à 450)")
    if any("<" in p[1] for p in ps):
        err.append("pas de balises HTML dans les paragraphes")
    for k, n in (("figs", 3), ("keep", 3), ("quiz", 3), ("src", 3)):
        if not isinstance(f.get(k), list) or len(f[k]) != n:
            err.append(f"{k} doit contenir exactement {n} éléments")
    for q in f.get("quiz") or []:
        if not (isinstance(q, dict) and isinstance(q.get("o"), list) and len(q["o"]) == 3 and q.get("a") in (0, 1, 2) and q.get("q") and q.get("e")):
            err.append("chaque question : {q, o (3 choix), a (0, 1 ou 2), e}"); break
    trouvees = {norm_url(u) for u in urls_trouvees}
    for s in f.get("src") or []:
        if not (isinstance(s, list) and len(s) == 2 and str(s[1]).startswith("http")):
            err.append("chaque source : [titre, url]"); break
        if norm_url(s[1]) not in trouvees:
            err.append(f"la source {s[1]} ne fait pas partie des pages trouvées par la recherche : cite uniquement des pages trouvées")
    if (f.get("title") or "").strip().lower() in titres:
        err.append("sujet déjà traité")
    return err


# ---------------------------------------------------------------- Rédaction d'une fiche
SYSTEM = """Tu rédiges les fiches d'UpDate, une application française de culture générale : chaque jour, une fiche avec un fait surprenant mais vérifié, expliqué clairement pour un large public.

Règles :
- Vérifie chaque fait, chaque date et chaque chiffre avec la recherche web, dans au moins deux sources sérieuses. Ne garde aucune affirmation qu'une source trouvée ne confirme pas. N'invente rien.
- Les 3 sources citées (src) doivent être des pages renvoyées par tes recherches, avec leur URL exacte.
- Français simple, phrases claires et courtes, ton chaleureux et précis. 3 intertitres, 5 à 6 paragraphes, 350 à 450 mots au total. Pas de HTML, pas de Markdown.
- Le quiz porte sur la fiche ; varie la position de la bonne réponse (a = 0, 1 ou 2).
- Photo : propose jusqu'à 5 fichiers de Wikimedia Commons qui existent vraiment (vérifie-les avec la recherche, par exemple « site:commons.wikimedia.org … »), sous licence libre, qui illustrent bien le sujet. Tu n'as pas à donner l'auteur ni la licence : elles seront vérifiées automatiquement.

Réponds uniquement par un objet JSON (dans un bloc ```json), avec exactement ces champs :
{"id": "mot-court-sans-accent", "cat": "...", "title": "...", "lede": "2 phrases d'accroche", "body": [["h", "Intertitre"], ["p", "Paragraphe"], ...], "figs": [["valeur courte", "explication"], ×3], "keep": ["phrase à retenir", ×3], "quiz": [{"q": "question", "o": ["choix", "choix", "choix"], "a": 0, "e": "explication"}, ×3], "src": [["Titre de la page (Site)", "https://…"], ×3], "photos": [{"fichier": "File:Nom exact.jpg", "legende": "légende courte décrivant la photo"}, …]}"""


def rediger(date, cat, fiches):
    titres = [f["title"] for f in fiches]
    d = datetime.date.fromisoformat(date)
    jour = d.strftime("%d/%m")
    user = (f"Rédige la fiche du {date} (catégorie : {cat}).\n"
            f"Si un anniversaire notable lié à cette catégorie tombe le {jour}, privilégie-le ; sinon choisis librement un fait surprenant.\n"
            f"Sujets déjà traités (à ne pas reprendre) :\n- " + "\n- ".join(titres[-120:]) + "\n\n"
            f"Pour référence, voici une fiche existante (même format, sans les champs techniques) :\n"
            + json.dumps({k: v for k, v in fiches[-1].items() if k in ("id", "cat", "title", "lede", "body", "figs", "keep", "quiz", "src")}, ensure_ascii=False))
    messages = [{"role": "user", "content": user}]
    urls_total = set()
    for essai in range(3):
        text, urls = claude(SYSTEM, messages)
        urls_total |= urls
        try:
            f = extract_json(text)
        except Exception as e:
            err = [f"JSON illisible ({e})"]
            f = None
        else:
            f["cat"] = f.get("cat") or cat
            err = controler(f, cat, urls_total, {t.strip().lower() for t in titres})
        if not err:
            return f
        log(f"  essai {essai + 1} refusé :", "; ".join(err))
        messages = messages + [{"role": "assistant", "content": text or "(vide)"},
                               {"role": "user", "content": "Corrige ces points puis renvoie le JSON complet : " + "; ".join(err)}]
    raise RuntimeError("fiche refusée après 3 essais : " + "; ".join(err))


# ---------------------------------------------------------------- Programme principal
def main():
    if not API_KEY:
        problemes.append("le secret ANTHROPIC_API_KEY est absent")
        return []
    fiches = sorted(json.load(open("fiches.json", encoding="utf-8")), key=lambda f: f["date"])
    today = datetime.datetime.now(TZ).date()
    cible = today + datetime.timedelta(days=JOURS_AVANCE)
    last = datetime.date.fromisoformat(fiches[-1]["date"]) if fiches else today - datetime.timedelta(days=1)
    jour = max(last + datetime.timedelta(days=1), today)  # on ne rattrape pas les jours passés
    a_faire = []
    while jour <= cible and len(a_faire) < MAX_FICHES:
        a_faire.append(jour.isoformat()); jour += datetime.timedelta(days=1)
    log(f"Aujourd'hui {today}, dernière fiche {last}, fiches à rédiger : {a_faire or 'aucune'}")
    prefs = preferences() if a_faire else {}
    ajoutees = []
    for date in a_faire:
        cat = choisir_categorie(fiches, prefs)
        log(f"\n— Fiche du {date} ({cat})")
        try:
            f = rediger(date, cat, fiches)
        except Exception as e:
            problemes.append(f"rédaction du {date} : {e}")
            log("  échec :", e)
            break  # pas de trou dans les dates : on s'arrête là
        ids = {x["id"] for x in fiches}
        fid = slug(f.get("id") or f["title"])
        base, n = fid, 2
        while fid in ids:
            fid = f"{base}-{n}"; n += 1
        p = photo(fid, f.get("photos") or [])
        fiche = {"id": fid, "date": date, "cat": cat, "title": f["title"].strip(), "lede": f["lede"].strip(),
                 "img": p["img"] if p else None, "commons": p["commons"] if p else None,
                 "cap": (p["cap"] if p else None), "cr": p["cr"] if p else None,
                 "body": f["body"], "figs": f["figs"], "keep": f["keep"], "quiz": f["quiz"], "src": f["src"]}
        if p and not fiche["cap"]:
            fiche["cap"] = fiche["title"]
        fiches.append(fiche)
        fiches.sort(key=lambda x: x["date"])
        json.dump(fiches, open("fiches.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        ajoutees.append({"date": date, "id": fid, "titre": fiche["title"], "categorie": cat, "photo": bool(p)})
        log(f"  ajoutée : {fiche['title']} (photo : {'oui' if p else 'non'})")
    return ajoutees


if __name__ == "__main__":
    try:
        ajoutees = main()
    except Exception as e:
        ajoutees = []
        problemes.append(f"erreur inattendue : {e}")
    fiches = json.load(open("fiches.json", encoding="utf-8"))
    last = max(f["date"] for f in fiches)
    today = datetime.datetime.now(TZ).date()
    avance = (datetime.date.fromisoformat(last) - today).days
    etat = {"execution": datetime.datetime.now(TZ).strftime("%Y-%m-%d %H:%M"), "modele": MODEL,
            "fiches_ajoutees": ajoutees, "derniere_fiche": last, "fiches_davance": avance, "problemes": problemes}
    json.dump(etat, open("etat-redaction.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(json.dumps(etat, ensure_ascii=False, indent=1))
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as out:
        out.write(f"ajoutees={len(ajoutees)}\n")
        out.write(f"probleme={'oui' if problemes else 'non'}\n")
        out.write(f"avance={avance}\n")
    # Échec visible seulement si rien n'a pu être ajouté alors qu'il en manquait.
    sys.exit(1 if problemes and not ajoutees and avance < 3 else 0)
