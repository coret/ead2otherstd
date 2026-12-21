#!/usr/bin/env python3
"""ead2schemaapnde - EAD van opendata.archieven.nl omzetten naar SCHEMA-AP-NDE (Turtle).

Maakt per scan (= per IIIF-manifest, dus per inventarisnummer met scans) een record conform
SCHEMA-AP-NDE (https://docs.nde.nl/schema-profile/): een schema:CreativeWork/ArchiveComponent met de
handle als URI en het IIIF-manifest als schema:associatedMedia. Alle records verwijzen met
schema:isPartOf naar een schema:Dataset-beschrijving in hetzelfde bestand.
Bestandsnaam: {ISIL}_{EAD-id}.ttl (zelfde basisnaam als ead2iiif.py).

Gebruik:
  python3 ead2schemaapnde.py "https://opendata.archieven.nl/nl/datasets/dataset?guid=..." -o out/
  python3 ead2schemaapnde.py NL-RtSA_1-01.ead.xml -o out/
  python3 ead2schemaapnde.py URL -publish      # kopieert naar HOST:DIRECTORY uit .env
"""

import argparse
import datetime
import html
import os
import re
import shlex
import subprocess
import sys

from lxml import etree
from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.namespace import RDF, XSD

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ead2iiif import (COMPONENT_RE, DEFAULT_BASE_URL, LANG_MAP, NS, fetch_source,  # noqa: E402
                      find_ead, first, first_text, identification, local, local_source, log,
                      make_session, publish_config, sanitize, text)

SDO = Namespace("https://schema.org/")
EDTF = URIRef("http://id.loc.gov/datatypes/edtf/EDTF")
IIIF_FORMAT = 'application/ld+json;profile="http://iiif.io/api/presentation/3/context.json"'


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def canonical_license(url):
    """CC-URL zoals SCHEMA-AP-NDE/IIIF die verwacht: http://, zonder taalsuffix (deed.nl)."""
    if not url or not url.startswith("http"):
        return None
    url = re.sub(r"/deed\.[a-z-]+$", "/", url.strip())
    if re.match(r"https?://(creativecommons|rightsstatements)\.org/", url):
        url = url.replace("https://", "http://", 1)
    return url


def date_literal(normal):
    """unitdate/@normal -> getypeerde literal (gYear, gYearMonth, date of EDTF voor intervallen)."""
    normal = (normal or "").strip()
    if not normal:
        return None
    if re.fullmatch(r"-?\d{4}", normal):
        return Literal(normal, datatype=XSD.gYear)
    if re.fullmatch(r"-?\d{4}-\d{2}", normal):
        return Literal(normal, datatype=XSD.gYearMonth)
    if re.fullmatch(r"-?\d{4}-\d{2}-\d{2}", normal):
        return Literal(normal, datatype=XSD.date)
    if re.fullmatch(r"[-\dX?~%]+(/[-\dX?~%.]*)?", normal):
        return Literal(normal, datatype=EDTF)
    return None


MONTHS = ("januari februari maart april mei juni juli augustus september oktober november december "
          "jan feb mrt apr jun jul aug sep sept okt nov dec ca circa sic en tot")
DATE_ONLY_RE = re.compile(r"^(?:[\d\s.,;:()\[\]/?-]|\b(?:%s)\b)*$" % MONTHS.replace(" ", "|"), re.I)


def is_date_only(title):
    """True als een titel alleen uit een datering bestaat (bijv. '1729-1733' of '1698 september 28-1705')."""
    return bool(title) and bool(DATE_ONLY_RE.match(title))


def plain_text(el):
    """Tekst van een element; HTML-fragmenten (bijv. CDATA met <br/>) worden platte tekst."""
    if el is None:
        return ""
    raw = "".join(el.itertext())
    raw = re.sub(r"<br\s*/?>", "\n", raw, flags=re.I)
    raw = html.unescape(re.sub(r"<[^>]+>", "", raw))
    lines = (re.sub(r"\s+", " ", line).strip() for line in raw.split("\n"))
    return "\n".join(line.strip(" ;") for line in lines if line.strip(" ;"))


# ---------------------------------------------------------------------------
# Opbouw van de graaf
# ---------------------------------------------------------------------------

class RecordBuilder:
    def __init__(self, graph, dataset, lang, license_uri, published, fonds_title, include_all=False):
        self.g = graph
        self.dataset = dataset
        self.lang = lang
        self.license = license_uri
        self.published = published
        self.fonds_title = fonds_title
        self.include_all = include_all
        self.n_records = 0
        self.skipped = 0
        self.no_uri = 0
        self.seen = set()

    def lit(self, value):
        return Literal(value, lang=self.lang)

    def scans(self, c):
        """(manifest-URL, viewer-URL) voor elke daogrp met scans (zoals Builder.iiif_links)."""
        out = []
        for grp in c.xpath("e:daogrp", namespaces=NS):
            urls = grp.xpath('e:daoloc[@x:role="IIIFService"]/@x:href', namespaces=NS)
            if not urls:
                continue
            viewer = first_text(grp, 'e:daoloc[@x:label="reference"]/@x:href')
            if viewer or self.include_all:
                out.extend((u, viewer) for u in urls)
            else:
                self.skipped += len(urls)
        out.extend((u, "") for u in c.xpath('e:dao[@x:role="IIIFService"]/@x:href', namespaces=NS))
        return out

    def record(self, c, did, manifest, viewer, path):
        g = self.g
        handle = first_text(did, 'e:unitid[@type="handle"]')
        guid = first_text(did, 'e:unitid[@type="guid"]')
        uri = handle or viewer
        if not uri:
            self.no_uri += 1
            return
        if uri in self.seen:        # meerdere manifesten bij één beschrijving: eigen fragment
            uri = f"{uri}#{sanitize(manifest.rsplit('/', 1)[-1])}"
        self.seen.add(uri)
        rec = URIRef(uri)

        invnr = first_text(did, 'e:unitid[not(@type) and not(@audience="internal")]')
        title = (first_text(did, "e:unittitle") or first_text(c, "e:daogrp/e:daodesc")
                 or (f"Inventarisnummer {invnr}" if invnr else "Zonder titel"))
        if is_date_only(title) and path:      # bijv. '1729-1733': titel van de reeks ervoor zetten
            title = f"{path[-1]}: {title}"

        g.add((rec, RDF.type, SDO.CreativeWork))
        g.add((rec, RDF.type, SDO.ArchiveComponent))
        g.add((rec, SDO.name, self.lit(title)))
        if invnr:
            g.add((rec, SDO.identifier, Literal(invnr)))
        if guid:
            g.add((rec, SDO.identifier, Literal(guid)))
        g.add((rec, SDO.sdDatePublished, self.published))
        dc = date_literal(first_text(did, "e:unitdate/@normal"))
        if dc is not None:
            g.add((rec, SDO.dateCreated, dc))
        size = first_text(did, "e:physdesc")
        if size:
            g.add((rec, SDO.size, self.lit(size)))

        parts = [plain_text(p) for p in c.xpath('e:scopecontent | e:odd[@type="NOTABENE"]',
                                                namespaces=NS)]
        context = " > ".join([self.fonds_title] + path) if self.fonds_title else " > ".join(path)
        if context:
            parts.append(f"Onderdeel van: {context}")
        description = "\n\n".join(p for p in parts if p)
        if description:
            g.add((rec, SDO.description, self.lit(description)))

        if viewer and viewer != uri:
            g.add((rec, SDO.url, URIRef(viewer)))
        g.add((rec, SDO.isPartOf, self.dataset))

        m = URIRef(manifest)
        g.add((rec, SDO.associatedMedia, m))
        g.add((m, SDO.encodingFormat, Literal(IIIF_FORMAT)))
        if self.license:
            g.add((m, SDO.license, URIRef(self.license)))
        self.n_records += 1

    def walk(self, c, path):
        did = first(c, "e:did")
        if did is None:
            did = etree.Element(f"{{{NS['e']}}}did")
        for manifest, viewer in self.scans(c):
            self.record(c, did, manifest, viewer, path)
        title = first_text(did, "e:unittitle") or first_text(did, 'e:unitid[not(@type)]')
        child_path = path + [title] if title else path
        for child in c:
            if COMPONENT_RE.match(local(child)):
                self.walk(child, child_path)

    def run(self, ead):
        archdesc = first(ead, "e:archdesc")
        if archdesc is None:
            return
        did = first(archdesc, "e:did")
        if did is not None:
            for manifest, viewer in self.scans(archdesc):
                self.record(archdesc, did, manifest, viewer, [])
        dsc = first(archdesc, "e:dsc")
        if dsc is not None:
            for child in dsc:
                if COMPONENT_RE.match(local(child)):
                    self.walk(child, [])


def published_date(root):
    """Datum van laatste wijziging uit de opendata-header, anders vandaag (xsd:date)."""
    modified = ""
    if root is not None and local(root) == "opendata":
        modified = (root.findtext("header/modified") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", modified):
        modified = datetime.date.today().isoformat()
    return Literal(modified, datatype=XSD.date)


def build_graph(root, ead, dataset_uri, dataset_page, download_url, org_url, include_all=False):
    lang = LANG_MAP.get(first_text(ead, "e:eadheader/e:profiledesc/e:langusage/e:language/@langcode"),
                        "und")
    isil, ident = identification(ead)
    title = (first_text(ead, "e:eadheader/e:filedesc/e:titlestmt/e:titleproper")
             or first_text(ead, "e:archdesc/e:did/e:unittitle") or ident)
    did = first(ead, "e:archdesc/e:did")
    summary = date = ""
    if did is not None:
        summary = (first_text(did, 'e:note[@label="Beschrijving"]')
                   or first_text(did, "e:abstract"))
        date = first_text(did, "e:unitdate")
    publisher = (first_text(ead, "e:eadheader/e:filedesc/e:publicationstmt/e:publisher")
                 or first_text(ead, "e:archdesc/e:did/e:repository"))
    license_uri = canonical_license(
        first_text(ead, "e:eadheader/e:filedesc/e:publicationstmt//e:extref/@href"))
    published = published_date(root)

    g = Graph()
    g.bind("schema", SDO)
    g.bind("xsd", XSD)
    g.bind("edtf", "http://id.loc.gov/datatypes/edtf/")

    ds = URIRef(dataset_uri)
    g.add((ds, RDF.type, SDO.Dataset))
    g.add((ds, SDO.name, Literal(title, lang=lang)))
    descr = summary or (f"{title}, {date}" if date else "")
    if descr:
        g.add((ds, SDO.description, Literal(descr, lang=lang)))
    g.add((ds, SDO.identifier, Literal(f"{isil} {ident}")))
    if license_uri:
        g.add((ds, SDO.license, URIRef(license_uri)))
    if publisher:
        org = URIRef(org_url) if org_url else BNode()
        g.add((org, RDF.type, SDO.Organization))
        g.add((org, SDO.name, Literal(publisher, lang=lang)))
        g.add((ds, SDO.publisher, org))
        g.add((ds, SDO.creator, org))
    if dataset_page:
        g.add((ds, SDO.mainEntityOfPage, URIRef(dataset_page)))
    if download_url:
        g.add((ds, SDO.isBasedOn, URIRef(download_url)))
    g.add((ds, SDO.dateModified, published))
    if lang != "und":
        g.add((ds, SDO.inLanguage, Literal(lang)))

    rb = RecordBuilder(g, ds, lang, license_uri, published, title, include_all)
    rb.run(ead)
    return g, rb, isil, ident


# ---------------------------------------------------------------------------
# Publiceren (-publish)
# ---------------------------------------------------------------------------

def publish_file(local_path, cfg):
    """Kopieert één bestand naar HOST:DIRECTORY (eerst tijdelijke naam, dan atomair hernoemen)."""
    name = os.path.basename(local_path)
    rdir = cfg["DIRECTORY"].rstrip("/") or "/"
    remote, tmp_remote = f"{rdir}/{name}", f"{rdir}/.{name}.uploading"
    target = f"{cfg['USER']}@{cfg['HOST']}" if cfg["USER"] else cfg["HOST"]
    log(f"Publiceren naar {target}:{remote}")

    if cfg["PASS"]:
        try:
            import paramiko
        except ImportError:
            raise SystemExit("-publish met PASS vereist de Python-module paramiko (pip install paramiko)")
        client = paramiko.SSHClient()
        client.load_system_host_keys()
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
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
            sftp.put(local_path, tmp_remote)
            sftp.chmod(tmp_remote, 0o644)
            sftp.posix_rename(tmp_remote, remote)
            sftp.close()
        except paramiko.SSHException as exc:
            raise SystemExit(f"-publish mislukt: {exc} (staat {cfg['HOST']} in ~/.ssh/known_hosts?)")
        finally:
            client.close()
    else:
        q = shlex.quote
        ssh_opts = ["-o", "BatchMode=yes"]
        subprocess.run(["ssh", *ssh_opts, target, f"mkdir -p -- {q(rdir)}"], check=True)
        subprocess.run(["scp", "-q", *ssh_opts, local_path, f"{target}:{q(tmp_remote)}"], check=True)
        subprocess.run(["ssh", *ssh_opts, target,
                        f"chmod 644 {q(tmp_remote)} && mv -f -- {q(tmp_remote)} {q(remote)}"],
                       check=True)
    log("Gepubliceerd.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="EAD (opendata.archieven.nl) -> SCHEMA-AP-NDE (Turtle)")
    ap.add_argument("url", help="datasetpagina-URL, directe EAD XML-URL of lokaal EAD-bestand")
    ap.add_argument("-o", "--outdir", default=".", help="uitvoermap (standaard: huidige map)")
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL,
                    help=f"basis-URL waar het bestand gepubliceerd wordt (standaard {DEFAULT_BASE_URL})")
    ap.add_argument("--keep-ead", action="store_true", help="de gedownloade EAD ook bewaren")
    ap.add_argument("--all", action="store_true",
                    help="ook IIIF-links zonder viewerlink opnemen (bij archieven.nl zijn dat lege manifesten)")
    ap.add_argument("-publish", "--publish", action="store_true",
                    help="het Turtle-bestand kopiëren naar HOST:DIRECTORY uit .env (USER/PASS optioneel)")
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
    filename = f"{base_name}.ttl"
    base_url = args.base_url if args.base_url.endswith("/") else args.base_url + "/"
    file_url = base_url + filename

    if args.keep_ead:
        ead_path = os.path.join(args.outdir, f"{base_name}.ead.xml")
        with open(ead_path, "wb") as f:
            f.write(raw)
        log(f"EAD bewaard: {ead_path}")

    g, rb, isil, ident = build_graph(root, ead, f"{file_url}#dataset", dataset_page, download_url,
                                     org_url, include_all=args.all)
    log(f"{isil} / {ident}: {rb.n_records} records ({len(g)} triples)")
    if rb.skipped:
        log(f"Overgeslagen: {rb.skipped} IIIF-links zonder scans (geen viewerlink; --all om ze op te nemen)")
    if rb.no_uri:
        log(f"Overgeslagen: {rb.no_uri} scans zonder handle of viewerlink (geen persistente URI)")

    out_path = os.path.join(args.outdir, filename)
    tmp_path = out_path + ".tmp"
    g.serialize(destination=tmp_path, format="turtle", encoding="utf-8")
    os.replace(tmp_path, out_path)
    if cfg:
        try:
            publish_file(out_path, cfg)
        except subprocess.CalledProcessError as exc:
            raise SystemExit(f"-publish mislukt (exitcode {exc.returncode}): {' '.join(exc.cmd[:2])} ...")
        log(f"URL: {file_url}")
    print(out_path)


if __name__ == "__main__":
    main()
