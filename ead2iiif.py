#!/usr/bin/env python3
"""ead2iiif - EAD van opendata.archieven.nl omzetten naar een IIIF Presentation 3 Collectie.

Downloadt de EAD van een dataset op opendata.archieven.nl, verzamelt alle IIIF-manifesten
(daoloc met xlink:role="IIIFService") en schrijft ze als hiërarchische IIIF Collectie
(JSON-LD) die de EAD-boom volgt. Bestandsnaam: {ISIL}_{EAD-id}.jsonld

Gebruik:
  python3 ead2iiif.py "https://opendata.archieven.nl/nl/datasets/dataset?guid=..." -o out/
  python3 ead2iiif.py "https://opendata.archieven.nl/download/184/EAD/..." -o out/
  python3 ead2iiif.py URL --thumbnails --workers 4
  python3 ead2iiif.py URL -publish            # kopieert naar HOST:DIRECTORY uit .env
"""

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, urlparse

import requests
from lxml import etree, html as lxml_html

EAD_NS = "urn:isbn:1-931666-22-9"
XLINK_NS = "http://www.w3.org/1999/xlink"
NS = {"e": EAD_NS, "x": XLINK_NS}
IIIF_CONTEXT = "http://iiif.io/api/presentation/3/context.json"
DEFAULT_BASE_URL = "https://www.openarchieven.nl/iiif-collecties/"
USER_AGENT = "ead2iiif/1.0 (+https://www.openarchieven.nl/)"
TIMEOUT = 120

LANG_MAP = {"dut": "nl", "nld": "nl", "eng": "en", "ger": "de", "deu": "de",
            "fre": "fr", "fra": "fr", "lat": "la", "spa": "es", "ita": "it"}

COMPONENT_RE = re.compile(r"^c(0[1-9]|1[0-2])?$")
GUID_RE = re.compile(r"[0-9A-Fa-f]{32}")


def log(msg):
    print(msg, file=sys.stderr)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def make_session():
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def looks_like_xml(resp):
    """True als de response XML is (op basis van Content-Type of de eerste bytes)."""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "xml" in ctype and "html" not in ctype:
        return True
    head = resp.content[:2048].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        return False
    return head.startswith(b"<?xml") or b"<ead" in head or b"<opendata" in head


def opendata_context(url):
    """Leidt datasetpagina en organisatie-URL af uit een opendata.archieven.nl-downloadlink."""
    parsed = urlparse(url)
    m = re.search(r"/download/(\d+)/EAD/([0-9A-Fa-f]{32})", parsed.path)
    if not m or not parsed.netloc.endswith("archieven.nl"):
        return None, None
    base = f"{parsed.scheme}://{parsed.netloc}"
    return f"{base}/dataset/{m.group(2)}", f"{base}/organisatie/{m.group(1)}"


def find_download_in_page(url, content):
    """Zoekt in een datasetpagina de EAD-download. Geeft (download_url, pagina, organisatie)."""
    doc = lxml_html.fromstring(content)
    for script in doc.xpath('//script[@type="application/ld+json"]'):
        try:
            data = json.loads(script.text_content())
        except (ValueError, TypeError):
            continue
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict) or item.get("@type") != "Dataset":
                continue
            dists = item.get("distribution") or []
            if isinstance(dists, dict):
                dists = [dists]
            for d in dists:
                if d.get("contentUrl") and "xml" in (d.get("encodingFormat") or "xml"):
                    page = item.get("mainEntityOfPage") or item.get("@id") or url
                    org = (item.get("publisher") or {}).get("@id")
                    return d["contentUrl"], page, org

    # Fallback: link naar een EAD-download in de HTML
    for href in doc.xpath("//a/@href"):
        if "/download/" in href and "/EAD/" in href:
            return requests.compat.urljoin(url, href), url, None

    parsed = urlparse(url)
    guid = (parse_qs(parsed.query).get("guid") or [None])[0]
    if not guid:
        m = GUID_RE.search(parsed.path)
        guid = m.group(0) if m else None
    raise SystemExit(f"Geen EAD-download gevonden op {url}"
                     + (f" (guid {guid})" if guid else ""))


OPENDATA_BASE = "https://opendata.archieven.nl"
PROXY_ORG_RE = re.compile(r"//proxy\.archieven\.nl/(?:iiif/)?(\d+)/")


def derive_source(ead):
    """Leidt de opendata-herkomst af uit de EAD zelf (voor lokale bestanden).

    De GUID van de dataset is die in de handle van het archief (archdesc/did/unitid[@type="handle"]),
    het organisatienummer staat in de proxy-links (proxy.archieven.nl/iiif/{org}/...).
    Geeft (download_url, datasetpagina, organisatie_url) of (None, None, None).
    """
    handle = first_text(ead, 'e:archdesc/e:did/e:unitid[@type="handle"]')
    m = GUID_RE.search(handle or "")
    if not m:
        return None, None, None
    orgs = set()
    for href in ead.xpath("//e:daoloc/@x:href | //e:dao/@x:href", namespaces=NS):
        mo = PROXY_ORG_RE.search(href)
        if mo:
            orgs.add(mo.group(1))
    if len(orgs) != 1:
        return None, None, None
    download = f"{OPENDATA_BASE}/download/{orgs.pop()}/EAD/{m.group(0).upper()}"
    page, org = opendata_context(download)
    return download, page, org


def resolve_source_url(session, url):
    """--source-url (datasetpagina of download-URL) -> (download_url, datasetpagina, organisatie_url)."""
    page, org = opendata_context(url)
    if page:
        return url, page, org
    resp = session.get(url, timeout=TIMEOUT)
    resp.raise_for_status()
    download, page, org = find_download_in_page(resp.url, resp.content)
    page2, org2 = opendata_context(download)
    return download, page or page2, org or org2


def local_source(session, ead, source_url=None):
    """Herkomst voor een lokaal EAD-bestand: --source-url heeft voorrang, anders afleiden uit de EAD."""
    if source_url:
        src = resolve_source_url(session, source_url)
        log(f"Herkomst (--source-url): {src[0]}")
        return src
    src = derive_source(ead)
    if src[0]:
        log(f"Herkomst afgeleid uit de EAD: {src[0]}")
    else:
        log("Herkomst niet af te leiden uit de EAD; geef de bron op met --source-url")
    return src


def fetch_source(session, url):
    """Haalt de EAD op via een directe XML-URL of via een datasetpagina.

    Geeft (raw_xml, download_url, dataset_page, organisatie_url) terug.
    """
    log(f"Ophalen: {url}")
    resp = session.get(url, timeout=TIMEOUT)
    resp.raise_for_status()
    if looks_like_xml(resp):
        # De oorspronkelijke (permanente) URL bewaren, niet die na redirects
        page, org = opendata_context(url)
        if page is None:
            page, org = opendata_context(resp.url)
        return resp.content, url, page, org

    download_url, page, org = find_download_in_page(resp.url, resp.content)
    log(f"EAD downloaden: {download_url}")
    resp = session.get(download_url, timeout=TIMEOUT)
    resp.raise_for_status()
    if not looks_like_xml(resp):
        raise SystemExit(f"De download {download_url} is geen XML "
                         f"(Content-Type: {resp.headers.get('Content-Type')})")
    page2, org2 = opendata_context(download_url)
    return resp.content, download_url, page or page2, org or org2


# ---------------------------------------------------------------------------
# EAD helpers
# ---------------------------------------------------------------------------

def text(el):
    if el is None:
        return ""
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def first(el, xpath):
    res = el.xpath(xpath, namespaces=NS)
    return res[0] if res else None


def first_text(el, xpath):
    node = first(el, xpath)
    if node is None:
        return ""
    if isinstance(node, str):
        return node.strip()
    return text(node)


def local(el):
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def sanitize(s):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", s.strip())
    return s.strip("-.") or "onbekend"


def nav_date(normal):
    """'1340/1813' of '1340-06-07' -> ISO xsd:dateTime van de begindatum."""
    if not normal:
        return None
    start = normal.split("/")[0].strip()
    m = re.match(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", start)
    if not m:
        return None
    y, mo, d = m.group(1), m.group(2) or "01", m.group(3) or "01"
    return f"{y}-{mo}-{d}T00:00:00Z"


class Builder:
    def __init__(self, ead, collection_id, lang, sub_base):
        self.ead = ead
        self.collection_id = collection_id
        self.lang = lang
        self.sub_base = sub_base   # URL-prefix voor sub-collecties, bijv. .../NL-RtSA_1-01/
        self.docs = {}             # bestandsnaam -> volledige sub-collectie (eigen JSON-LD-bestand)
        self.manifests = []        # alle manifest-referenties (voor thumbnails)
        self.n_collections = 0
        self.include_all = False
        self.skipped = 0           # IIIF-links zonder scans (overgeslagen)
        self.seen_ids = set()

    def lm(self, value):
        return {self.lang: [value]}

    def unique_fragment(self, base):
        frag = sanitize(base)
        candidate, i = frag, 2
        while candidate in self.seen_ids:
            candidate = f"{frag}-{i}"
            i += 1
        self.seen_ids.add(candidate)
        return candidate

    def manifest_ref(self, c, did, iiif_url):
        invnr = first_text(did, 'e:unitid[not(@type) and not(@audience="internal")]')
        title = first_text(did, "e:unittitle") or first_text(c, "e:daogrp/e:daodesc") or iiif_url
        label = f"{invnr}. {title}" if invnr else title
        ref = {"id": iiif_url, "type": "Manifest", "label": self.lm(label)}
        nd = nav_date(first_text(did, "e:unitdate/@normal"))
        if nd:
            ref["navDate"] = nd
        home = first_text(c, 'e:daogrp/e:daoloc[@x:label="reference"]/@x:href')
        if home:
            ref["homepage"] = [{"id": home, "type": "Text", "label": self.lm(title),
                                "format": "text/html"}]
        self.manifests.append(ref)
        return ref

    def iiif_links(self, c):
        """IIIF-manifest-URL's van component c.

        archieven.nl geeft ook IIIF-links voor bestanddelen zonder scans; die manifesten zijn leeg.
        Alleen een daogrp met een viewerlink (daoloc xlink:label="reference") heeft echt scans.
        Zonder --all worden de andere overgeslagen.
        """
        links = []
        for grp in c.xpath("e:daogrp", namespaces=NS):
            urls = grp.xpath('e:daoloc[@x:role="IIIFService"]/@x:href', namespaces=NS)
            if not urls:
                continue
            if self.include_all or grp.xpath('e:daoloc[@x:label="reference"]', namespaces=NS):
                links.extend(urls)
            else:
                self.skipped += len(urls)
        links.extend(c.xpath('e:dao[@x:role="IIIFService"]/@x:href', namespaces=NS))
        return links

    def component(self, c):
        """Geeft een lijst IIIF-items terug voor component c (leeg als er geen manifesten zijn)."""
        did = first(c, "e:did")
        if did is None:
            did = etree.Element(f"{{{EAD_NS}}}did")
        own = [self.manifest_ref(c, did, u) for u in self.iiif_links(c)]
        children = []
        for child in c:
            if COMPONENT_RE.match(local(child)):
                children.extend(self.component(child))
        if not children:
            return own
        # Component met kinderen -> geneste collectie
        title = first_text(did, "e:unittitle") or first_text(did, "e:unitid") or "Zonder titel"
        date = first_text(did, "e:unitdate")
        label = f"{title}, {date}" if date and date not in title else title
        frag = self.unique_fragment(did.get("id") or c.get("id")
                                    or first_text(did, 'e:unitid[@type="guid"]') or title)
        # Elke sub-collectie wordt een eigen, ophaalbaar bestand; de ouder krijgt alleen een referentie.
        ref = {"id": f"{self.sub_base}{frag}.jsonld", "type": "Collection", "label": self.lm(label)}
        nd = nav_date(first_text(did, "e:unitdate/@normal"))
        if nd:
            ref["navDate"] = nd
        items = own + children
        doc = {"@context": IIIF_CONTEXT, **ref, "items": items}
        self.link_children(items, ref)
        self.docs[f"{frag}.jsonld"] = doc
        self.n_collections += 1
        return [ref]

    def link_children(self, items, parent_ref):
        """Zet partOf in de bestanden van sub-collecties, zodat viewers terug kunnen navigeren."""
        for item in items:
            if item["type"] == "Collection":
                doc = self.docs[item["id"][len(self.sub_base):]]
                doc["partOf"] = [{"id": parent_ref["id"], "type": "Collection",
                                  "label": parent_ref["label"]}]

    def top_items(self):
        archdesc = first(self.ead, "e:archdesc")
        items = []
        if archdesc is None:
            return items
        did = first(archdesc, "e:did")
        if did is not None:
            items.extend(self.manifest_ref(archdesc, did, u) for u in self.iiif_links(archdesc))
        dsc = first(archdesc, "e:dsc")
        if dsc is not None:
            for child in dsc:
                if COMPONENT_RE.match(local(child)):
                    items.extend(self.component(child))
        return items


def find_ead(root):
    if local(root) == "ead":
        return root
    ead = first(root, "//e:ead")
    if ead is None:
        raise SystemExit("Geen <ead>-element (namespace urn:isbn:1-931666-22-9) gevonden in de download.")
    return ead


def identification(ead):
    eadid = first(ead, "e:eadheader/e:eadid")
    isil = eadid.get("mainagencycode") if eadid is not None else None
    if not isil:
        isil = first_text(ead, "e:archdesc/e:did/e:unitid/@repositorycode")
    ident = text(eadid) if eadid is not None else ""
    if not ident:
        ident = first_text(ead, 'e:archdesc/e:did/e:unitid[not(@type)]')
    return isil or "ONBEKEND", ident or "onbekend"


# ---------------------------------------------------------------------------
# Thumbnails (optioneel)
# ---------------------------------------------------------------------------

def thumbnail_from_manifest(m):
    if m.get("thumbnail"):
        return m["thumbnail"]
    for canvas in m.get("items") or []:
        if canvas.get("thumbnail"):
            return canvas["thumbnail"]
        for page in canvas.get("items") or []:
            for anno in page.get("items") or []:
                body = anno.get("body") or {}
                if isinstance(body, list):
                    body = body[0] if body else {}
                services = body.get("service") or []
                if isinstance(services, dict):
                    services = [services]
                for svc in services:
                    sid = svc.get("id") or svc.get("@id")
                    if sid:
                        return [{"id": f"{sid.rstrip('/')}/full/200,/0/default.jpg",
                                 "type": "Image", "format": "image/jpeg",
                                 "service": [svc]}]
                if body.get("id"):
                    return [{"id": body["id"], "type": "Image",
                             "format": body.get("format", "image/jpeg")}]
        break
    return None


def add_thumbnails(refs, outdir, workers, limit=None):
    cache_dir = os.path.join(outdir, ".cache")
    os.makedirs(cache_dir, exist_ok=True)
    session = make_session()
    todo = refs[:limit] if limit else refs

    def fetch(ref):
        url = ref["id"]
        path = os.path.join(cache_dir, hashlib.sha1(url.encode()).hexdigest() + ".json")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return ref, json.load(f)
        r = session.get(url, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return ref, data

    ok = fail = empty = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(fetch, r) for r in todo]
        for i, fut in enumerate(as_completed(futures), 1):
            try:
                ref, data = fut.result()
                thumb = thumbnail_from_manifest(data)
                if thumb:
                    ref["thumbnail"] = thumb
                    ok += 1
                elif not data.get("items"):
                    empty += 1
            except Exception as exc:  # noqa: BLE001 - doorgaan bij fouten
                fail += 1
                log(f"  ! manifest ophalen mislukt: {exc}")
            if i % 250 == 0 or i == len(todo):
                log(f"  thumbnails: {i}/{len(todo)}")
    log(f"Thumbnails toegevoegd: {ok}, manifesten zonder scans: {empty}, mislukt: {fail}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def build_collection(ead, collection_id, sub_base, dataset_page, download_url, org_url=None,
                     include_all=False):
    lang = LANG_MAP.get(first_text(ead, "e:eadheader/e:profiledesc/e:langusage/e:language/@langcode"),
                        "none")
    b = Builder(ead, collection_id, lang, sub_base)
    b.include_all = include_all
    isil, ident = identification(ead)

    title = (first_text(ead, "e:eadheader/e:filedesc/e:titlestmt/e:titleproper")
             or first_text(ead, "e:archdesc/e:did/e:unittitle") or ident)
    did = first(ead, "e:archdesc/e:did")
    summary = ""
    date = author = handle = ""
    if did is not None:
        summary = (first_text(did, 'e:note[@label="Beschrijving"]')
                   or first_text(did, "e:abstract"))
        date = first_text(did, "e:unitdate")
        handle = first_text(did, 'e:unitid[@type="handle"]')
    author = first_text(ead, "e:eadheader/e:filedesc/e:titlestmt/e:author")
    publisher = (first_text(ead, "e:eadheader/e:filedesc/e:publicationstmt/e:publisher")
                 or first_text(ead, "e:archdesc/e:did/e:repository"))
    rights = first_text(ead, "e:eadheader/e:filedesc/e:publicationstmt//e:extref/@href")

    items = b.top_items()

    coll = {"@context": IIIF_CONTEXT, "id": collection_id, "type": "Collection",
            "label": b.lm(title)}
    if summary:
        coll["summary"] = b.lm(summary)
    md = []

    def add_md(k, v):
        if v:
            md.append({"label": {"nl": [k]}, "value": b.lm(str(v))})

    add_md("Archief (ISIL)", isil)
    add_md("Toegangscode", ident)
    add_md("Datering", date)
    add_md("Auteur", author)
    add_md("Uitgever", publisher)
    add_md("Aantal manifesten", len(b.manifests))
    add_md("Handle", handle)
    if md:
        coll["metadata"] = md
    if publisher:
        coll["requiredStatement"] = {"label": {"nl": ["Bron"]}, "value": b.lm(publisher)}
    if rights and rights.startswith("http"):
        # IIIF verwacht de canonieke URL zonder taalsuffix
        coll["rights"] = re.sub(r"/deed\.[a-z-]+$", "/", rights.replace("https://", "http://", 1))
    if publisher:
        coll["provider"] = [{"id": org_url or f"https://www.archieven.nl/#{sanitize(isil)}",
                             "type": "Agent",
                             "label": b.lm(publisher)}]
    homepage = dataset_page or handle
    if homepage:
        coll["homepage"] = [{"id": homepage, "type": "Text", "label": b.lm(title),
                             "format": "text/html"}]
    if download_url:
        coll["seeAlso"] = [{"id": download_url, "type": "Dataset", "label": {"none": ["EAD"]},
                            "format": "text/xml", "profile": EAD_NS}]
    coll["items"] = items
    b.link_children(items, coll)
    # Gedeelde gegevens ook in elke sub-collectie, zodat die op zichzelf staan
    for doc in b.docs.values():
        for key in ("requiredStatement", "rights", "provider"):
            if key in coll:
                doc[key] = coll[key]
        items_ = doc.pop("items")
        doc["items"] = items_
    return coll, b


# ---------------------------------------------------------------------------
# Publiceren (-publish)
# ---------------------------------------------------------------------------

def load_env(path):
    """Leest een eenvoudig .env-bestand (KEY=waarde, # commentaar, optionele quotes)."""
    env = {}
    if not os.path.isfile(path):
        return env
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            env[key] = value
    return env


def publish_config(env_path):
    env = load_env(env_path)
    cfg = {k: os.environ.get(f"EAD2IIIF_{k}", env.get(k, "")) for k in ("HOST", "USER", "PASS", "DIRECTORY")}
    missing = [k for k in ("HOST", "DIRECTORY") if not cfg[k]]
    if missing:
        raise SystemExit(f"-publish: {', '.join(missing)} ontbreekt in {env_path}")
    return cfg


def publish(local_path, local_subdir, cfg):
    """Kopieert het hoofdbestand en de map met sub-collecties naar HOST:DIRECTORY.

    Met PASS via SFTP (paramiko), anders via scp/ssh met SSH-sleutel. Alles wordt eerst onder een
    tijdelijke naam geüpload en daarna in één keer omgewisseld.
    """
    name = os.path.basename(local_path)
    sub = os.path.basename(local_subdir.rstrip("/"))
    if not sub or sub in (".", ".."):
        raise SystemExit("-publish: ongeldige naam voor de sub-collectiemap")
    rdir = cfg["DIRECTORY"].rstrip("/") or "/"
    remote, tmp_remote = f"{rdir}/{name}", f"{rdir}/.{name}.uploading"
    rsub, tmp_rsub, old_rsub = f"{rdir}/{sub}", f"{rdir}/.{sub}.uploading", f"{rdir}/.{sub}.old"
    target = f"{cfg['USER']}@{cfg['HOST']}" if cfg["USER"] else cfg["HOST"]
    files = sorted(os.listdir(local_subdir))
    log(f"Publiceren naar {target}:{remote} (+ {len(files)} bestanden in {rsub}/)")

    if cfg["PASS"]:
        try:
            import paramiko
        except ImportError:
            raise SystemExit("-publish met PASS vereist de Python-module paramiko (pip install paramiko)")
        client = paramiko.SSHClient()
        client.load_system_host_keys()
        client.set_missing_host_key_policy(paramiko.RejectPolicy())

        def rmtree(sftp, path):
            try:
                entries = sftp.listdir(path)
            except FileNotFoundError:
                return
            for e in entries:
                sftp.remove(f"{path}/{e}")
            sftp.rmdir(path)

        try:
            client.connect(cfg["HOST"], username=cfg["USER"] or None, password=cfg["PASS"],
                           look_for_keys=False, allow_agent=False, timeout=30)
            sftp = client.open_sftp()
            path = ""
            for part in rdir.strip("/").split("/"):
                path += "/" + part
                try:
                    sftp.stat(path)
                except FileNotFoundError:
                    sftp.mkdir(path)
            rmtree(sftp, tmp_rsub)
            sftp.mkdir(tmp_rsub, 0o755)
            for i, fn in enumerate(files, 1):
                sftp.put(os.path.join(local_subdir, fn), f"{tmp_rsub}/{fn}")
                sftp.chmod(f"{tmp_rsub}/{fn}", 0o644)
                if i % 200 == 0:
                    log(f"  {i}/{len(files)}")
            sftp.put(local_path, tmp_remote)
            sftp.chmod(tmp_remote, 0o644)
            rmtree(sftp, old_rsub)
            try:
                sftp.rename(rsub, old_rsub)
            except IOError:
                pass
            sftp.rename(tmp_rsub, rsub)
            sftp.posix_rename(tmp_remote, remote)
            rmtree(sftp, old_rsub)
            sftp.close()
        except paramiko.SSHException as exc:
            raise SystemExit(f"-publish mislukt: {exc} (staat {cfg['HOST']} in ~/.ssh/known_hosts?)")
        finally:
            client.close()
    else:
        q = shlex.quote
        ssh_opts = ["-o", "BatchMode=yes"]
        subprocess.run(["ssh", *ssh_opts, target,
                        f"mkdir -p -- {q(rdir)} && rm -rf -- {q(tmp_rsub)}"], check=True)
        subprocess.run(["scp", "-q", "-r", *ssh_opts, local_subdir, f"{target}:{q(tmp_rsub)}"],
                       check=True)
        subprocess.run(["scp", "-q", *ssh_opts, local_path, f"{target}:{q(tmp_remote)}"], check=True)
        subprocess.run(["ssh", *ssh_opts, target,
                        f"set -e; chmod 755 {q(tmp_rsub)}; chmod 644 {q(tmp_rsub)}/* {q(tmp_remote)}; "
                        f"rm -rf -- {q(old_rsub)}; "
                        f"if [ -d {q(rsub)} ]; then mv -- {q(rsub)} {q(old_rsub)}; fi; "
                        f"mv -- {q(tmp_rsub)} {q(rsub)}; mv -f -- {q(tmp_remote)} {q(remote)}; "
                        f"rm -rf -- {q(old_rsub)}"], check=True)
    log("Gepubliceerd.")


def main():
    ap = argparse.ArgumentParser(description="EAD (opendata.archieven.nl) -> IIIF v3 Collectie (JSON-LD)")
    ap.add_argument("url", help="datasetpagina-URL, directe EAD XML-URL of lokaal EAD-bestand")
    ap.add_argument("-o", "--outdir", default=".", help="uitvoermap (standaard: huidige map)")
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL,
                    help=f"basis-URL waar de collectie gepubliceerd wordt (standaard {DEFAULT_BASE_URL})")
    ap.add_argument("--thumbnails", action="store_true",
                    help="manifesten ophalen en een thumbnail per manifest toevoegen")
    ap.add_argument("--workers", type=int, default=4, help="parallelle requests voor --thumbnails")
    ap.add_argument("--limit", type=int, default=None,
                    help="maximaal aantal manifesten ophalen bij --thumbnails (voor tests)")
    ap.add_argument("--keep-ead", action="store_true", help="de gedownloade EAD ook bewaren")
    ap.add_argument("--all", action="store_true",
                    help="ook IIIF-links zonder viewerlink opnemen (bij archieven.nl zijn dat lege manifesten)")
    ap.add_argument("-publish", "--publish", action="store_true",
                    help="het JSON-LD-bestand kopiëren naar HOST:DIRECTORY uit .env (USER/PASS optioneel)")
    ap.add_argument("--source-url", default=None,
                    help="bij een lokaal EAD-bestand: oorspronkelijke datasetpagina- of download-URL "
                         "(standaard afgeleid uit de EAD)")
    ap.add_argument("--env", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
                    help="pad naar het .env-bestand (standaard naast het script)")
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    cfg = publish_config(args.env) if args.publish else None  # vooraf controleren
    session = make_session()

    is_local = os.path.isfile(args.url)
    if is_local:
        with open(args.url, "rb") as f:
            raw = f.read()
        log(f"EAD lezen uit bestand {args.url}")
    else:
        raw, download_url, dataset_page, org_url = fetch_source(session, args.url)

    parser = etree.XMLParser(huge_tree=True, remove_blank_text=True, resolve_entities=False,
                             no_network=True)
    root = etree.fromstring(raw, parser)
    ead = find_ead(root)
    if is_local:
        download_url, dataset_page, org_url = local_source(session, ead, args.source_url)
    elif args.source_url:
        log("--source-url wordt genegeerd: de bron is al een URL")
    isil, ident = identification(ead)
    base_name = f"{sanitize(isil)}_{sanitize(ident)}"
    filename = f"{base_name}.jsonld"
    base_url = args.base_url if args.base_url.endswith("/") else args.base_url + "/"
    collection_id = base_url + filename
    sub_base = f"{base_url}{base_name}/"

    if args.keep_ead:
        ead_path = os.path.join(args.outdir, f"{base_name}.ead.xml")
        with open(ead_path, "wb") as f:
            f.write(raw)
        log(f"EAD bewaard: {ead_path}")

    coll, b = build_collection(ead, collection_id, sub_base, dataset_page, download_url, org_url,
                               include_all=args.all)
    log(f"{isil} / {ident}: {len(b.manifests)} manifesten in {b.n_collections} sub-collecties")
    if b.skipped:
        log(f"Overgeslagen: {b.skipped} IIIF-links zonder scans (geen viewerlink in de EAD; --all om ze op te nemen)")

    if args.thumbnails and b.manifests:
        add_thumbnails(b.manifests, args.outdir, args.workers, args.limit)

    out_path = os.path.join(args.outdir, filename)
    sub_dir = os.path.join(args.outdir, base_name)
    os.makedirs(sub_dir, exist_ok=True)
    for old in os.listdir(sub_dir):          # verouderde sub-collecties opruimen
        if old.endswith(".jsonld"):
            os.remove(os.path.join(sub_dir, old))
    for fn, doc in b.docs.items():
        with open(os.path.join(sub_dir, fn), "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.write("\n")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(coll, f, ensure_ascii=False, indent=2)
        f.write("\n")
    log(f"Sub-collecties: {sub_dir}/ ({len(b.docs)} bestanden)")
    if cfg:
        try:
            publish(out_path, sub_dir, cfg)
        except subprocess.CalledProcessError as exc:
            raise SystemExit(f"-publish mislukt (exitcode {exc.returncode}): {' '.join(exc.cmd[:2])} ...")
        log(f"URL: {collection_id}")
    print(out_path)


if __name__ == "__main__":
    main()
