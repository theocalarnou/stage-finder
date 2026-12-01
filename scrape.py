"""Cherche les offres de stage sur les sites des entreprises et écrit offers.json.
Lancé automatiquement par GitHub Actions (voir .github/workflows/scrape.yml)."""
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
import yaml
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "StageFinder/1.0 (outil personnel de recherche de stage)",
    "Accept-Language": "fr,en;q=0.8",
}
TIMEOUT = 25
MAX_OFFERS_PER_COMPANY = 300
OUTPUT = os.environ.get("OUTPUT", "offers.json")
_robots_cache = {}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm(text):
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def load_yaml(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def clean_text(html_or_text, limit=4000):
    text = BeautifulSoup(html_or_text or "", "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text)[:limit]


class Profile:
    def __init__(self, cfg):
        self.internship = [norm(t) for t in cfg.get("internship_terms", [])]
        self.field = [norm(t) for t in cfg.get("field_keywords", [])]
        self.related = [norm(t) for t in cfg.get("related_keywords", [])]
        self.penalty = [norm(t) for t in cfg.get("penalty_keywords", [])]
        self.exclude = [norm(t) for t in cfg.get("exclude_terms", [])]

    @staticmethod
    def _has(term, text):
        if len(term) <= 5:  # mots courts : frontière de mot obligatoire
            return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text) is not None
        return term in text

    def is_internship(self, text):
        t = norm(text)
        return any(self._has(k, t) for k in self.internship)

    def excluded(self, text):
        t = norm(text)
        return any(k in t for k in self.exclude)

    def score(self, title, description=""):
        """Mots-clés du domaine : +3 dans le titre, +1 dans la description.
        Mots-clés proches (conception, essais, composites...) : +2 dans le titre, +1 dans la description (3 au plus).
        Mots qui signalent un autre métier (achats, commercial...) : -4 s'ils sont dans le titre."""
        t, d = norm(title), norm(description)
        total, desc_related = 0, 0
        for k in self.field:
            if self._has(k, t):
                total += 3
            elif self._has(k, d):
                total += 1
        for k in self.related:
            if self._has(k, t):
                total += 2
            elif desc_related < 3 and self._has(k, d):
                total += 1
                desc_related += 1
        for k in self.penalty:
            if self._has(k, t):
                total -= 4
        return total


def allowed_by_robots(url, respect=True):
    if not respect:
        return True
    parts = urlparse(url)
    base = f"{parts.scheme}://{parts.netloc}"
    rp = _robots_cache.get(base)
    if rp is None:
        try:
            resp = requests.get(base + "/robots.txt", headers=HEADERS, timeout=10)
            txt = resp.text if resp.status_code == 200 else ""
        except requests.RequestException:
            txt = ""
        try:  # protego suit la norme : la règle la plus précise gagne ("Allow: /careers" malgré "Disallow: /")
            from protego import Protego
            p = Protego.parse(txt)
            rp = lambda u: p.can_fetch(u, HEADERS["User-Agent"])
        except ImportError:
            std = RobotFileParser()
            std.parse(txt.splitlines())
            rp = lambda u: std.can_fetch(HEADERS["User-Agent"], u)
        _robots_cache[base] = rp
    return rp(url)


_pw = {}  # navigateur Playwright, démarré à la demande et réutilisé


def _browser():
    if "browser" not in _pw:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise RuntimeError("Playwright n'est pas installé")
        _pw["ctx"] = sync_playwright().start()
        _pw["browser"] = _pw["ctx"].chromium.launch()
    return _pw["browser"]


def close_browser():
    if "browser" in _pw:
        _pw["browser"].close()
        _pw["ctx"].stop()
        _pw.clear()


def fetch_rendered(url):
    """Charge la page dans un vrai navigateur (pour les sites 100 % JavaScript)."""
    page = _browser().new_page(extra_http_headers={"Accept-Language": HEADERS["Accept-Language"]},
                               user_agent=HEADERS["User-Agent"])
    try:
        try:
            page.goto(url, wait_until="networkidle", timeout=45000)
        except Exception:
            pass  # certains sites ne "se calment" jamais : on prend ce qui est affiché
        # fait défiler la page pour déclencher le chargement des offres paresseux
        for _ in range(6):
            page.mouse.wheel(0, 4000)
            page.wait_for_timeout(600)
        return page.content()
    finally:
        page.close()


def fetch(url, settings, render_js=False):
    if not allowed_by_robots(url, settings.get("respect_robots_txt", True)):
        raise RuntimeError("accès refusé par le robots.txt du site")
    time.sleep(settings.get("request_delay_seconds", 2))
    if render_js:
        return fetch_rendered(url)
    resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    resp.raise_for_status()
    if "charset" not in resp.headers.get("content-type", "").lower():
        resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text


def scrape_greenhouse(company, profile, settings):
    url = f"https://boards-api.greenhouse.io/v1/boards/{company['token']}/jobs?content=true"
    time.sleep(settings.get("request_delay_seconds", 2))
    resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    resp.raise_for_status()
    return [{
        "title": j.get("title", "").strip(),
        "url": j.get("absolute_url", ""),
        "location": (j.get("location") or {}).get("name", ""),
        "description": clean_text(j.get("content", "")),
    } for j in resp.json().get("jobs", [])]


def scrape_lever(company, profile, settings):
    url = f"https://api.lever.co/v0/postings/{company['token']}?mode=json"
    time.sleep(settings.get("request_delay_seconds", 2))
    resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    resp.raise_for_status()
    return [{
        "title": j.get("text", "").strip(),
        "url": j.get("hostedUrl", ""),
        "location": (j.get("categories") or {}).get("location", "") or "",
        "description": clean_text(j.get("descriptionPlain", "")),
    } for j in resp.json()]


def _jsonld_jobs(soup, base_url):
    jobs = []

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            t = node.get("@type")
            if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                loc = node.get("jobLocation")
                if isinstance(loc, list):
                    loc = loc[0] if loc else {}
                addr = (loc or {}).get("address", {}) if isinstance(loc, dict) else {}
                place = ", ".join(
                    str(addr.get(k)) for k in ("addressLocality", "addressCountry")
                    if isinstance(addr, dict) and addr.get(k)
                )
                jobs.append({
                    "title": clean_text(node.get("title", ""), 300),
                    "url": urljoin(base_url, node.get("url") or base_url),
                    "location": place,
                    "description": clean_text(node.get("description", "")),
                })
            for v in node.values():
                if isinstance(v, (list, dict)):
                    walk(v)

    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            walk(json.loads(tag.string or ""))
        except (ValueError, TypeError):
            continue
    return jobs


# Mots qu'on trouve dans les liens de menu ("Nos offres de stage", "Internships", "Voir toutes les offres"...)
# Un lien composé UNIQUEMENT de ces mots n'est pas une offre mais une rubrique du site.
GENERIC_WORDS = set("""
stage stages stagiaire stagiaires internship internships intern interns trainee trainees praktikum praktika
praktikant praktikanten werkstudent thesis theses placement placements alternance alternances apprentissage
apprenti apprentice apprenticeship apprenticeships vie v i e offre offres offer offers job jobs emploi emplois
career careers carriere carrieres opportunity opportunities poste postes student students etudiant etudiants
graduate graduates jeune jeunes diplome diplomes young programme programmes program programs de des d du la le
les l et en nos vos notre votre toutes tous tout voir our your all see view and for the with us nous rejoindre
rejoignez join recrutement recruitment postuler apply here ici plus more savoir learn about decouvrir discover
search recherche rechercher find trouver annee year summer ete fin d etudes end of studies spontaneous
candidature spontanee application tell me read lire suite details detail click cliquez open current actuelles
position positions vacancy vacancies international projects project now info infos information informations
dual duales studies study studium
""".split())
# Menus de choix de langue ("English (United States)", "Slovencina (Slovensko)", "Deutsch"...)
LANG_NAMES = set("""
english deutsch german francais french espanol spanish italiano italian portugues portuguese nederlands dutch
polski polish cestina czech slovencina slovak slovenscina slovenian magyar hungarian romana romanian svenska
swedish dansk danish norsk norwegian suomi finnish turkce turkish russian chinese japanese korean hrvatski
croatian srpski serbian bulgarian greek latviesu lietuviu eesti catala
""".split())


def is_navigation(text, link, base):
    if link.rstrip("/") == base.rstrip("/"):
        return True
    words = re.findall(r"[a-z0-9]+", norm(text))
    if words and words[0] in LANG_NAMES and len(words) <= 4:
        return True
    return all(w in GENERIC_WORDS or w.isdigit() for w in words)


def card_title(a):
    """Titre de l'offre dans le bloc qui entoure un lien sans texte utile (ex. « Discover more »)."""
    node = a
    for _ in range(5):
        node = node.parent
        if node is None:
            return ""
        h = node.find(["h1", "h2", "h3", "h4", "h5"]) or node.find(class_=re.compile(r"title|titre", re.I))
        if h:
            t = re.sub(r"\s+", " ", h.get_text(" ", strip=True))
            if 6 <= len(t) <= 250:
                return t
    return ""


def scrape_generic(company, profile, settings):
    base = company["url"]
    js = company.get("render") == "js"
    soup = BeautifulSoup(fetch(base, settings, render_js=js), "html.parser")
    results = _jsonld_jobs(soup, base)
    seen = {r["url"] for r in results}
    anchors = soup.select(company["link_selector"]) if company.get("link_selector") else soup.find_all("a", href=True)
    # link_pattern : morceau d'adresse (expression régulière) qui reconnaît les liens d'offres
    pattern = re.compile(company["link_pattern"]) if company.get("link_pattern") else None
    for a in anchors:
        href = a.get("href")
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        link = urljoin(base, href).split("#")[0]
        text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        by_pattern = bool(pattern and pattern.search(link))
        if by_pattern and (len(text) < 6 or is_navigation(text, link, base)):
            text = card_title(a) or text  # lien « En savoir plus » : le titre est à côté, dans la carte
        if link in seen or len(text) < 6 or len(text) > 250:
            continue
        if is_navigation(text, link, base):
            continue
        if pattern and company.get("link_selector") and not by_pattern:
            continue
        if company.get("link_selector") or by_pattern or profile.is_internship(text) or profile.is_internship(link):
            seen.add(link)
            results.append({"title": text, "url": link, "location": "", "description": ""})
        if len(results) >= MAX_OFFERS_PER_COMPANY:
            break
    if company.get("fetch_details"):
        for r in results:
            if r["description"]:
                continue
            try:
                page = BeautifulSoup(fetch(r["url"], settings, render_js=js), "html.parser")
                r["description"] = clean_text(page.get_text(" ", strip=True))
            except Exception:
                pass
    return results


def _workday_post(api, headers, settings, body, tries=4):
    """Workday limite le nombre de requêtes (erreur 429) : on ralentit et on réessaie."""
    for attempt in range(1, tries + 1):
        time.sleep(max(4, settings.get("request_delay_seconds", 2)))
        resp = requests.post(api, headers=headers, timeout=TIMEOUT, json=body)
        if resp.status_code not in (429, 503) or attempt == tries:
            resp.raise_for_status()
            return resp
        try:
            wait = min(90, int(resp.headers.get("Retry-After", "")))
        except ValueError:
            wait = 20 * attempt
        print(f"    Workday : trop de requêtes, nouvel essai dans {wait} s", file=sys.stderr)
        time.sleep(wait)


def _workday_parts(company):
    u = urlparse(company["url"])
    parts = [p for p in u.path.split("/") if p and not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", p)]
    if not parts:
        raise ValueError("adresse Workday incomplète : il manque le nom du site après le domaine")
    tenant = company.get("tenant") or u.netloc.split(".")[0]
    return f"{u.scheme}://{u.netloc}", tenant, parts[0]


def _get_retry(url, headers, settings, tries=3, min_delay=2):
    for attempt in range(1, tries + 1):
        time.sleep(max(min_delay, settings.get("request_delay_seconds", 2)))
        resp = requests.get(url, headers=headers, timeout=TIMEOUT)
        if resp.status_code not in (429, 503) or attempt == tries:
            resp.raise_for_status()
            return resp
        time.sleep(20 * attempt)


def details_workday(company, offer, settings):
    root, tenant, site = _workday_parts(company)
    prefix = f"{root}/{site}"
    if not offer["url"].startswith(prefix):
        return {}
    api = f"{root}/wday/cxs/{tenant}/{site}{offer['url'][len(prefix):]}"
    if not allowed_by_robots(api, settings.get("respect_robots_txt", True)):
        return {}
    headers = {**HEADERS, "Accept": "application/json"}
    info = _get_retry(api, headers, settings, min_delay=4).json().get("jobPostingInfo") or {}
    country = info.get("country")
    return {"description": clean_text(info.get("jobDescription", ""), 1000),
            "location": info.get("location") or "",
            "country": country.get("descriptor", "") if isinstance(country, dict) else ""}


def details_page(company, offer, settings):
    html = fetch(offer["url"], settings, render_js=company.get("render") == "js")
    soup = BeautifulSoup(html, "html.parser")
    jobs = _jsonld_jobs(soup, offer["url"])
    if jobs and jobs[0].get("description"):
        return {"description": jobs[0]["description"][:1000], "location": jobs[0].get("location", "")}
    for tag in soup(["script", "style", "nav", "header", "footer", "noscript", "form"]):
        tag.decompose()
    main_part = soup.find("main") or soup.find("article") or soup.body or soup
    return {"description": clean_text(str(main_part), 1000), "location": ""}


def scrape_workday(company, profile, settings):
    """Sites Workday (xxx.wdN.myworkdayjobs.com) : on interroge leur moteur de recherche public
    avec des mots-clés de stage, au lieu de lire la page (100 % JavaScript)."""
    u = urlparse(company["url"])
    root, tenant, site = _workday_parts(company)
    api = f"{root}/wday/cxs/{tenant}/{site}/jobs"
    if not allowed_by_robots(api, settings.get("respect_robots_txt", True)):
        raise RuntimeError("accès refusé par le robots.txt du site")
    # les filtres choisis sur le site (pays, type de contrat...) sont dans l'adresse : on les reprend
    facets = {k: v for k, v in parse_qs(u.query).items() if k not in ("q", "locale")}
    default_terms = [""] if company.get("all_are_internships") else ["stage", "stagiaire", "internship", "intern", "praktikum"]
    terms = company.get("search_terms") or default_terms
    headers = {**HEADERS, "Accept": "application/json", "Content-Type": "application/json"}
    results, seen = [], set()
    for term in terms:
        offset = 0
        while offset < MAX_OFFERS_PER_COMPANY:
            resp = _workday_post(api, headers, settings,
                                 {"appliedFacets": facets, "limit": 20, "offset": offset, "searchText": term})
            data = resp.json()
            posts = data.get("jobPostings") or []
            for p in posts:
                path = p.get("externalPath") or ""
                link = f"{root}/{site}{path}"
                if not path or link in seen:
                    continue
                seen.add(link)
                results.append({"title": (p.get("title") or "").strip(), "url": link,
                                "location": p.get("locationsText") or "", "description": "", "_path": path})
            offset += 20
            if not posts or offset >= (data.get("total") or 0):
                break
    if company.get("fetch_details"):
        for r in results:
            try:
                time.sleep(settings.get("request_delay_seconds", 2))
                d = requests.get(f"{root}/wday/cxs/{tenant}/{site}{r['_path']}", headers=headers, timeout=TIMEOUT).json()
                r["description"] = clean_text((d.get("jobPostingInfo") or {}).get("jobDescription", ""))
            except Exception:
                pass
    for r in results:
        r.pop("_path", None)
    return results


def scrape_capgemini(company, profile, settings):
    """Moteur de recherche public du site carrières Capgemini (filtre pays et type de contrat)."""
    api = company.get("url") or "https://cg-job-search-microservices.azurewebsites.net/api/job-search"
    if not allowed_by_robots(api, settings.get("respect_robots_txt", True)):
        raise RuntimeError("accès refusé par le robots.txt du site")
    results, page = [], 1
    while len(results) < MAX_OFFERS_PER_COMPANY and page <= 5:
        time.sleep(settings.get("request_delay_seconds", 2))
        resp = requests.get(api, headers=HEADERS, timeout=TIMEOUT, params={
            "page": page, "size": 100, "country_code": company.get("country_code", "fr-fr"),
            "contract_type": company.get("contract_type", "Stage")})
        resp.raise_for_status()
        d = resp.json()
        items = d.get("data") or []
        for j in items:
            if j.get("apply_job_url"):
                results.append({"title": (j.get("title") or "").strip(), "url": j["apply_job_url"],
                                "location": j.get("location") or "", "description": clean_text(j.get("description_stripped", ""), 1000)})
        if not items or page * 100 >= (d.get("total") or 0):
            break
        page += 1
    return results


def scrape_eightfold(company, profile, settings):
    """Sites carrières Eightfold (ex. Forvia : jobs.faurecia.com) : API publique /api/apply/v2/jobs."""
    u = urlparse(company["url"])
    api = f"{u.scheme}://{u.netloc}/api/apply/v2/jobs"
    if not allowed_by_robots(api, settings.get("respect_robots_txt", True)):
        raise RuntimeError("accès refusé par le robots.txt du site")
    domain = company.get("domain") or u.netloc.split(".", 1)[-1]
    results, seen = [], set()
    for term in company.get("search_terms") or ["stage"]:
        start = 0
        while start < MAX_OFFERS_PER_COMPANY:
            time.sleep(settings.get("request_delay_seconds", 2))
            params = {"domain": domain, "query": term, "start": start, "num": 10}
            if company.get("location", "France"):
                params["location"] = company.get("location", "France")
            resp = requests.get(api, headers={**HEADERS, "Accept": "application/json"}, timeout=TIMEOUT, params=params)
            resp.raise_for_status()
            d = resp.json()
            pos = d.get("positions") or []
            for j in pos:
                link = j.get("canonicalPositionUrl") or ""
                if link and link not in seen:
                    seen.add(link)
                    results.append({"title": (j.get("name") or "").strip(), "url": link,
                                    "location": j.get("location") or "", "description": ""})
            start += len(pos)
            if not pos or start >= (d.get("count") or 0):
                break
    return results


def scrape_inbox(company, profile, settings):
    """Offres déposées dans un fichier du dépôt par un autre outil (ex. linkedin.json, écrit par le script
    Gmail qui lit vos alertes emploi LinkedIn). Aucune connexion à LinkedIn."""
    path = company.get("file", "linkedin.json")
    if not os.path.exists(path):
        raise SourceSkipped(f"en attente : le fichier {path} n'existe pas encore (installez le script Gmail, voir le guide)")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [{"title": (o.get("title") or "").strip(), "url": o.get("url", ""), "employer": (o.get("company") or "").strip(),
             "location": o.get("location", ""), "description": o.get("description", "")}
            for o in data.get("offers", []) if o.get("url")]


ADZUNA_API = os.environ.get("ADZUNA_API", "https://api.adzuna.com/v1/api")


def scrape_adzuna(company, profile, settings):
    """Agrégateur Adzuna, via son API officielle (clés gratuites sur developer.adzuna.com).
    Les clés sont lues dans les secrets GitHub ADZUNA_APP_ID et ADZUNA_APP_KEY."""
    app_id, app_key = os.environ.get("ADZUNA_APP_ID"), os.environ.get("ADZUNA_APP_KEY")
    if not app_id or not app_key:
        raise SourceSkipped("non configuré : ajoutez les clés Adzuna dans les secrets GitHub (ADZUNA_APP_ID et ADZUNA_APP_KEY)")
    pages = int(company.get("pages", 1))
    results, seen, errors, ok = [], set(), [], 0
    for country, queries in (company.get("searches") or {}).items():
        for q in queries:
            for page in range(1, pages + 1):
                time.sleep(max(3, settings.get("request_delay_seconds", 2)))  # quota gratuit : rester sous ~20 requêtes/min
                try:
                    params ={"app_id": app_id, "app_key": app_key, "what": q,
                              "results_per_page": 50, "content-type": "application/json"}
                    if company.get("max_days_old"):
                        params["max_days_old"] = company["max_days_old"]
                    resp = requests.get(
                        f"{ADZUNA_API}/jobs/{country}/search/{page}", params=params,
                        headers={"User-Agent": HEADERS["User-Agent"]}, timeout=TIMEOUT)
                    resp.raise_for_status()
                    items = resp.json().get("results") or []
                    ok += 1
                except Exception as e:
                    errors.append(f"{country}/{q}: {str(e).replace(app_key, '***').replace(app_id, '***')[:80]}")
                    break
                for j in items:
                    link = j.get("redirect_url") or ""
                    if not link or link in seen:
                        continue
                    seen.add(link)
                    results.append({
                        "title": clean_text(j.get("title", ""), 300),
                        "url": link,
                        "employer": ((j.get("company") or {}).get("display_name") or "").strip(),
                        "location": (j.get("location") or {}).get("display_name", ""),
                        "description": clean_text(j.get("description", "")),
                    })
                if len(items) < 50:
                    break
    if not ok and errors:
        raise RuntimeError("; ".join(errors[:3]))
    if errors:
        print(f"    Adzuna, recherches en erreur : {'; '.join(errors[:5])}", file=sys.stderr)
    return results


SOURCES = {"generic": scrape_generic, "greenhouse": scrape_greenhouse, "lever": scrape_lever,
           "workday": scrape_workday, "adzuna": scrape_adzuna,
           "capgemini": scrape_capgemini, "eightfold": scrape_eightfold, "inbox": scrape_inbox}


def filter_and_score(raw, profile, trust_internship=False):
    """trust_internship : la page est déjà filtrée sur les stages, on ne réexige pas le mot 'stage'."""
    out = []
    for r in raw:
        if not r.get("title") or not r.get("url"):
            continue
        blob = f"{r['title']} {r.get('description', '')} {r['url']}"
        if (not trust_internship and not profile.is_internship(blob)) or profile.excluded(r["title"]):
            continue
        r["score"] = profile.score(r["title"], r.get("description", ""))
        out.append(r)
    return out


COUNTRIES = [  # (pays affiché, mots ou villes qui le signalent) : comparaison sans accents ni majuscules
    ("France", "france paris lyon marseille toulouse nantes bordeaux lille strasbourg grenoble rennes clermont massy velizy "
               "guyancourt creteil bobigny cergy saclay versailles poissy sochaux montbeliard belchamp magny-cours nevers "
               "le mans rouen colombes gennevilliers meaulte blagnac colomiers marignane merignac istres bourges ile-de-france "
               "saint-nazaire vernon chatellerault villaroche montlucon cernay compiegne roissy elancourt trappes vierzon "
               "mureaux montigny-le-bretonneux saint-quentin-en-yvelines boulogne-billancourt nanterre courbevoie puteaux "
               "issy-les-moulineaux rueil-malmaison suresnes saint-denis saint-ouen ivry vitry orly rungis evry corbeil melun "
               "meudon chatillon palaiseau orsay ulis saint-cyr plaisir mantes aubergenville flins carrieres-sous-poissy "
               "magny-les-hameaux villacoublay argenteuil chatou bezons sartrouville pontoise marne-la-vallee noisy montreuil "
               "bourget tremblay villepinte aulnay bondy saint-herblain angers tours orleans havre caen cherbourg brest lorient "
               "vannes quimper laval limoges poitiers niort rochelle angouleme pau tarbes bayonne biarritz montpellier nimes "
               "perpignan toulon nice cannes sophia antipolis aix-en-provence avignon valence saint-etienne annecy chambery "
               "besancon belfort mulhouse colmar metz nancy reims troyes dijon macon auxerre amiens beauvais creil "
               "valenciennes douai dunkerque calais arras maubeuge chartres dreux evreux alencon chateauroux moulins vichy "
               "rodez albi castres montauban agen perigueux brive figeac villejuif asnieres clichy levallois neuilly"),
    ("Allemagne", "germany deutschland allemagne munich munchen stuttgart berlin hamburg wolfsburg ingolstadt frankfurt "
                  "cologne koln aachen hannover weissach bietigheim friedrichshafen nurnberg nuremberg dusseldorf bremen"),
    ("Royaume-Uni", "united kingdom uk gb royaume-uni england scotland wales london banbury northampton coventry oxford "
                    "silverstone milton keynes leamington brackley woking cambridge derby bristol"),
    ("Italie", "italy italia italie maranello modena bologna torino turin milano milan parma varano borgo panigale"),
    ("Espagne", "spain espana espagne madrid barcelona valladolid valencia sevilla tarragona zaragoza martorell"),
    ("Autriche", "austria osterreich autriche graz steyr wien vienna kapfenberg mattighofen linz"),
    ("Suisse", "switzerland suisse schweiz zurich geneve geneva lausanne bern"),
    ("Belgique", "belgium belgique belgie bruxelles brussels liege antwerpen gent"),
    ("Pays-Bas", "netherlands nederland pays-bas eindhoven amsterdam delft rotterdam helmond"),
    ("Tchéquie", "czech cesko tchequie mlada boleslav praha prague brno"),
    ("Slovaquie", "slovakia slovensko slovaquie bratislava trnava"),
    ("Pologne", "poland polska pologne wroclaw krakow warsaw warszawa lodz katowice"),
    ("Hongrie", "hungary magyarorszag hongrie budapest gyor"),
    ("Roumanie", "romania roumanie iasi timisoara bucharest bucuresti cluj craiova"),
    ("Portugal", "portugal lisboa lisbon porto braga"),
    ("Suède", "sweden sverige suede gothenburg goteborg stockholm"),
    ("États-Unis", "united states usa etats-unis michigan ohio indiana california texas north carolina detroit"),
    ("Canada", "canada ontario quebec montreal toronto"),
    ("Mexique", "mexico mexique queretaro rio bravo san luis potosi monterrey juarez chihuahua puebla toluca celaya guanajuato"),
    ("Brésil", "brazil brasil bresil sao paulo"),
    ("Inde", "india inde chennai pune bangalore bengaluru mumbai delhi hyderabad"),
    ("Chine", "china chine shanghai wuhan beijing shenzhen guangzhou nanjing changshu tianjin"),
    ("Japon", "japan japon tokyo osaka"),
    ("Corée du Sud", "korea coree seoul"),
    ("Maroc", "morocco maroc tanger tangier casablanca rabat kenitra"),
    ("Tunisie", "tunisia tunisie tunis"),
    ("Turquie", "turkey turkiye turquie bursa istanbul"),
]
US_STATES = set("AL AK AZ AR CA CO CT DE FL GA IA ID IL IN KS KY LA MA MD ME MI MN MO MS MT NC ND NE NH NJ NM NV NY OH OK "
                "OR PA RI SC SD TN TX UT VA VT WA WI WV WY".split())
_COUNTRY_RE = [(name, re.compile(r"(?<![a-z])(" + "|".join(re.escape(w) for w in sorted(
    (x.replace("_", " ") for x in words.replace("milton keynes", "milton_keynes").replace("mlada boleslav", "mlada_boleslav")
     .replace("borgo panigale", "borgo_panigale").replace("san luis potosi", "san_luis_potosi").replace("rio bravo", "rio_bravo")
     .replace("sao paulo", "sao_paulo").replace("united kingdom", "united_kingdom").replace("united states", "united_states")
     .replace("north carolina", "north_carolina").replace("le mans", "le_mans").split()), key=len, reverse=True)) + r")(?![a-z])"))
    for name, words in COUNTRIES]


COUNTRY_NAMES = {
    "France": "france", "Allemagne": "germany deutschland allemagne", "Royaume-Uni": "united kingdom uk england scotland wales royaume-uni",
    "Italie": "italy italia italie", "Espagne": "spain espana espagne", "Autriche": "austria osterreich autriche",
    "Suisse": "switzerland suisse schweiz", "Belgique": "belgium belgique belgie", "Pays-Bas": "netherlands nederland pays-bas",
    "Tchéquie": "czech czechia cesko tchequie", "Slovaquie": "slovakia slovensko slovaquie", "Pologne": "poland polska pologne",
    "Hongrie": "hungary hongrie", "Roumanie": "romania roumanie", "Portugal": "portugal", "Suède": "sweden sverige suede",
    "États-Unis": "united states usa etats-unis", "Canada": "canada", "Mexique": "mexico mexique", "Brésil": "brazil brasil bresil",
    "Inde": "india inde", "Chine": "china chine", "Japon": "japan japon", "Corée du Sud": "korea coree",
    "Maroc": "morocco maroc", "Tunisie": "tunisia tunisie", "Turquie": "turkey turkiye turquie",
}
_COUNTRY_NAME_RE = [(name, re.compile(r"(?<![a-z])(" + "|".join(re.escape(w) for w in
                     sorted(words.replace("united kingdom", "united_kingdom").replace("united states", "united_states").split(), key=len, reverse=True)
                     ).replace("_", " ").replace("\\ ", " ") + r")(?![a-z])")) for name, words in COUNTRY_NAMES.items()]


def guess_country(location):
    if not location:
        return ""
    if re.search(r"\((0[1-9]|[1-8]\d|9[0-5]|2[ab])\)", location.lower()):  # "Doubs (25)"
        return "France"
    m = re.search(r",\s*([A-Z]{2})\b", location)
    if m and m.group(1) in US_STATES:
        return "États-Unis"
    t = norm(location)
    for name, rx in _COUNTRY_NAME_RE:  # un nom de pays écrit en toutes lettres passe avant les villes
        if rx.search(t):
            return name
    for name, rx in _COUNTRY_RE:
        if rx.search(t):
            return name
    return ""


def enrich(offers, companies, settings, limit):
    """Ouvre les nouvelles offres pour récupérer leur description (et leur lieu s'il manque)."""
    by_name = {c["name"]: c for c in companies}
    todo = [o for o in offers.values()
            if o["active"] and not o.get("details") and o.get("details_tries", 0) < 2
            and o.get("source", o["company"]) in by_name
            and by_name[o.get("source", o["company"])].get("type", "generic") in ("generic", "workday")]
    todo.sort(key=lambda o: o.get("first_seen", ""), reverse=True)
    done = 0
    for o in todo[:limit]:
        c = by_name[o.get("source", o["company"])]
        o["details_tries"] = o.get("details_tries", 0) + 1
        try:
            info = details_workday(c, o, settings) if c.get("type") == "workday" else details_page(c, o, settings)
        except Exception as e:
            print(f"    détails non lus ({o['company']}) : {str(e)[:80]}", file=sys.stderr)
            continue
        if info.get("description"):
            o["description"], o["details"] = info["description"], True
            done += 1
        if info.get("location") and (not o.get("location") or re.match(r"^\d+\s+\w+$", o["location"])):  # "2 Locations"
            o["location"] = info["location"]
        if info.get("country"):
            o["country_hint"] = info["country"]
    if todo:
        print(f"Détails lus pour {done} offre(s) ({max(0, len(todo) - limit)} en attente pour les prochains passages)")


def site_url():
    """Adresse du site GitHub Pages, déduite du dépôt (ex. pseudo/stage-finder)."""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return ""
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


def notify(fresh):
    """Alerte sur le téléphone via ntfy (application gratuite). Le nom du canal est dans le secret NTFY_TOPIC."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic or not fresh:
        if fresh:
            print(f"{len(fresh)} nouvelle(s) offre(s) pertinente(s), mais pas d'alerte : secret NTFY_TOPIC absent")
        return
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    site = site_url()
    msgs = []
    if len(fresh) <= 3:  # quelques offres : une alerte par offre, qui ouvre directement l'annonce
        for o in fresh:
            where = f"\n{o['location']}" if o.get("location") else ""
            msg = {"title": f"Nouveau stage : {o['company']}"[:120], "message": f"{o['title']}{where}"[:1500],
                   "click": o["url"], "tags": ["briefcase"], "priority": 4 if o["score"] >= 6 else 3}
            if site:
                msg["actions"] = [{"action": "view", "label": "Ouvrir le site", "url": site}]
            msgs.append(msg)
    else:  # beaucoup d'offres d'un coup : une seule alerte récapitulative
        lines = [f"• {o['company']} : {o['title']}" for o in fresh[:10]]
        if len(fresh) > 10:
            lines.append(f"… et {len(fresh) - 10} autre(s)")
        msg = {"title": f"{len(fresh)} nouvelles offres de stage pertinentes", "message": "\n".join(lines)[:3500],
               "tags": ["briefcase"], "priority": 4}
        if site:
            msg["click"] = site
        msgs.append(msg)
    for m in msgs:
        try:
            requests.post(server, json={"topic": topic, **m}, timeout=15).raise_for_status()
        except Exception as e:
            print(f"Alerte non envoyée : {e}", file=sys.stderr)
    print(f"{len(msgs)} alerte(s) envoyée(s) pour {len(fresh)} nouvelle(s) offre(s)")


class SourceSkipped(Exception):
    """Source volontairement ignorée (pas configurée) : ce n'est pas une erreur."""


def offer_id(company, url):
    return hashlib.sha1(f"{company}|{url}".encode()).hexdigest()[:16]


def main(config_path="config.yaml", companies_path="companies.yaml"):
    try:
        settings = load_yaml(config_path)
        all_companies = [c for c in load_yaml(companies_path).get("companies", []) if c.get("enabled", True)]
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (vers la ligne {mark.line + 1})" if mark else ""
        sys.exit(f"ERREUR de mise en forme dans un fichier .yaml{where} : vérifiez les espaces en début de ligne.\n{e}")
    profile = Profile(settings)

    only = [t for t in os.environ.get("ONLY_TYPES", "").split(",") if t.strip()]
    companies = [c for c in all_companies if not only or c.get("type", "generic") in only]
    if only:
        print(f"Passage rapide : seulement les sources de type {', '.join(only)} ({len(companies)})")

    previous, previous_runs = {}, {}
    if os.path.exists(OUTPUT):
        try:
            with open(OUTPUT, encoding="utf-8") as f:
                prev_data = json.load(f)
            previous = {o["id"]: o for o in prev_data.get("offers", [])}
            previous_runs = {r["company"]: r for r in prev_data.get("runs", [])}
        except (ValueError, KeyError):
            previous = {}

    ts = now()
    offers = dict(previous)  # on part de l'existant, on met à jour entreprise par entreprise
    runs = []
    for c in companies:
        name = c["name"]
        try:
            if c.get("type", "generic") not in SOURCES:
                raise ValueError(f"type inconnu : {c.get('type')}")
            raw = SOURCES[c.get("type", "generic")](c, profile, settings)
            found = filter_and_score(raw, profile, trust_internship=bool(c.get("all_are_internships")))
            seen_ids = set()
            for o in found:
                oid = offer_id(name, o["url"])
                seen_ids.add(oid)
                old = previous.get(oid, {})
                offers[oid] = {
                    "id": oid, "source": name, "company": o.get("employer") or name,
                    "title": o["title"], "url": o["url"],
                    "location": o.get("location") or old.get("location", ""),
                    "description": (o.get("description") or old.get("description", ""))[:1000],
                    "details": old.get("details", False) if not o.get("description") else True,
                    "details_tries": old.get("details_tries", 0),
                    "country_hint": old.get("country_hint", ""),
                    "score": o["score"],
                    "first_seen": old.get("first_seen", ts), "last_seen": ts, "active": True,
                }
            # offres disparues de cette source. Pour un agrégateur (Adzuna), une offre peut juste être
            # sortie des premiers résultats : on ne la retire qu'après 14 jours sans la revoir.
            grace = 14 if c.get("type") == "adzuna" else 0
            limit = (datetime.now(timezone.utc) - timedelta(days=grace)).isoformat(timespec="seconds")
            for oid, o in offers.items():
                if o.get("source", o["company"]) == name and oid not in seen_ids and o.get("last_seen", "") <= limit:
                    o["active"] = False
            runs.append({"company": name, "ok": True, "message": f"{len(raw)} annonces lues", "found": len(found), "last_run": ts})
            print(f"OK  {name}: {len(found)} offres de stage sur {len(raw)} annonces")
        except SourceSkipped as e:
            runs.append({"company": name, "ok": True, "skipped": True, "message": str(e), "found": 0, "last_run": ts})
            print(f"--  {name}: {e}")
        except Exception as e:  # une entreprise en échec ne bloque pas les autres (ses anciennes offres sont conservées)
            runs.append({"company": name, "ok": False, "message": str(e)[:300], "found": 0, "last_run": ts})
            print(f"ERR {name}: {e}", file=sys.stderr)

    # offres d'une source retirée ou renommée dans companies.yaml : plus mises à jour, donc marquées retirées
    names = {c["name"] for c in all_companies}
    for o in offers.values():
        if o.get("source", o["company"]) not in names:
            o["active"] = False
    # faux résultats (menus de langue, "Tell me more"...) enregistrés par d'anciennes versions : on les retire
    offers = {k: o for k, o in offers.items() if not is_navigation(o["title"], o["url"], "")}
    by_url, dups = {}, []
    for k, o in sorted(offers.items(), key=lambda kv: (kv[1].get("first_seen", ""), kv[1].get("source", ""))):
        if o["active"] and o["url"] in by_url:
            dups.append(k)
        elif o["active"]:
            by_url[o["url"]] = k
    # offre LinkedIn déjà trouvée sur le site de l'entreprise (même intitulé) : on garde celle du site
    inbox_sources = {c["name"] for c in all_companies if c.get("type") == "inbox"}
    simple = lambda t: re.sub(r"[^a-z0-9]+", " ", norm(t)).strip()
    direct = {(simple(o["company"]).split(" ")[0] if o["company"] else "", simple(o["title"]))
              for o in offers.values() if o["active"] and o.get("source") not in inbox_sources}
    for k, o in offers.items():
        if o["active"] and o.get("source") in inbox_sources and \
                ((simple(o["company"]).split(" ")[0] if o["company"] else ""), simple(o["title"])) in direct:
            dups.append(k)
    for k in set(dups):
        del offers[k]
    # description et lieu des nouvelles offres (quelques dizaines par passage, pour rester rapide et poli)
    enrich(offers, all_companies, settings, 0 if only else int(settings.get("details_per_run", 40)))
    close_browser()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat(timespec="seconds")
    for k in [k for k, o in offers.items() if not o["active"] and o.get("last_seen", "") < cutoff]:
        del offers[k]  # offres retirées depuis plus de 90 jours : on allège le fichier
    for o in offers.values():  # score et pays recalculés pour toutes les offres avec le profil actuel
        o["score"] = profile.score(o["title"], o.get("description", ""))
        o["country"] = guess_country(o.get("location", "")) or guess_country(o.get("country_hint", ""))
    if previous:  # pas d'alerte au tout premier passage (toutes les offres seraient "nouvelles")
        min_score = settings.get("notify_min_score", 3)
        fresh = [o for oid, o in offers.items()
                 if oid not in previous and o["active"] and o["score"] >= min_score]
        notify(sorted(fresh, key=lambda o: -o["score"]))
    data = {
        "updated": ts,
        "offers": sorted(offers.values(), key=lambda o: (not o["active"], -o["score"], o["first_seen"])),
        # état des sources : celles non relues lors d'un passage rapide gardent leur dernier résultat
        "runs": [next((r for r in runs if r["company"] == c["name"]), None) or previous_runs.get(c["name"])
                 for c in all_companies if any(r["company"] == c["name"] for r in runs) or c["name"] in previous_runs],
    }
    with open(OUTPUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"{len(data['offers'])} offres au total écrites dans {OUTPUT}")


if __name__ == "__main__":
    main(*sys.argv[1:3])
