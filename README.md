# ead2iiif / ead2schemaapnde

Twee scripts die een lokaal of (online van [opendata.archieven.nl](https://opendata.archieven.nl/)) EAD-inventaris omzetten naar andere standaarden: een IIIF Collection en een SCHEMA-AP-NDE Turtle bestand (en optioneel via sftp ergens publiceren):

| Script | Uitvoer | Inhoud |
|---|---|---|
| `ead2iiif.py` | `{ISIL}_{toegang}.jsonld` + map `{ISIL}_{toegang}/` | IIIF Presentation 3 Collectie die de EAD-boom volgt (elke sub-collectie is een eigen bestand) |
| `ead2schemaapnde.py` | `{ISIL}_{toegang}.ttl` | Per scan (IIIF-manifest) een record conform [SCHEMA-AP-NDE](https://docs.nde.nl/schema-profile/), in Turtle |

Voorbeeld: Oud Archief van de Stad Rotterdam (NL-RtSA 1-01). De uitvoer staat ook in [`out/`](out/).
- https://www.openarchieven.nl/iiif-collecties/NL-RtSA_1-01.jsonld
- https://www.openarchieven.nl/iiif-collecties/NL-RtSA_1-01.ttl

## Installatie

Python 3.9+ met:

```
pip install requests lxml rdflib        # rdflib alleen voor ead2schemaapnde.py
pip install paramiko                    # alleen voor -publish met wachtwoord
```

`ead2schemaapnde.py` gebruikt functies uit `ead2iiif.py`; houd beide bestanden in dezelfde map.

## Gebruik

Als invoer kan elk van deze drie:
- een datasetpagina: `https://opendata.archieven.nl/nl/datasets/dataset?guid=…`
- een directe EAD-download: `https://opendata.archieven.nl/download/184/EAD/…`
- een lokaal EAD-bestand (zie hieronder)

```
python3 ead2iiif.py "https://opendata.archieven.nl/nl/datasets/dataset?guid=2419C96B92B34BC5A28D3C8F64BD7674" -o out/
python3 ead2schemaapnde.py "https://opendata.archieven.nl/download/184/EAD/2419C96B92B34BC5A28D3C8F64BD7674" -o out/

python3 ead2iiif.py URL --thumbnails --workers 4     # thumbnails uit de manifesten halen
python3 ead2iiif.py URL -publish                     # genereren én publiceren
python3 ead2schemaapnde.py URL -publish
```

Het pad van het uitvoerbestand verschijnt op stdout en de voortgang op stderr.

### Opties

| Optie | Script | Betekenis |
|---|---|---|
| `-o`, `--outdir` | beide | uitvoermap (standaard: huidige map) |
| `--base-url` | beide | publicatie-URL (standaard `https://www.openarchieven.nl/iiif-collecties/`) |
| `--keep-ead` | beide | de gedownloade EAD bewaren als `{ISIL}_{toegang}.ead.xml` |
| `--all` | beide | ook IIIF-links zonder viewerlink opnemen (bij archieven.nl zijn dat lege manifesten) |
| `--source-url URL` | beide | bij een lokaal bestand: de oorspronkelijke datasetpagina- of download-URL |
| `-publish` | beide | publiceren naar HOST:DIRECTORY uit `.env` |
| `--env PAD` | beide | ander `.env`-bestand (standaard naast het script) |
| `--thumbnails` | ead2iiif | manifesten ophalen (met cache in `out/.cache/`) en per manifest een thumbnail toevoegen |
| `--workers N`, `--limit N` | ead2iiif | aantal parallelle requests en maximum aantal manifesten bij `--thumbnails` |

### Lokale EAD-bestanden

```
python3 ead2iiif.py NL-RtSA_1-01.ead.xml -o out/
python3 ead2schemaapnde.py NL-RtSA_1-01.ead.xml -o out/
```

Bij een lokaal bestand leiden de scripts de herkomst af uit de EAD zelf. Ze hebben drie URL's nodig:

| URL | Gebouwd als |
|---|---|
| download | `https://opendata.archieven.nl/download/{org}/EAD/{GUID}` |
| datasetpagina | `https://opendata.archieven.nl/dataset/{GUID}` |
| organisatie | `https://opendata.archieven.nl/organisatie/{org}` |

De `{GUID}` komt uit de handle van het archief (`archdesc/did/unitid[@type="handle"]`). Het organisatienummer `{org}` komt uit de proxy-links (`proxy.archieven.nl/iiif/{org}/…`).

Getest op EAD's van vier organisaties (102, 184, 39 en 239): de afgeleide URL's waren telkens gelijk aan de echte.
Lukt het afleiden niet, geef dan de bron zelf op met `--source-url`. Die waarde heeft altijd voorrang:

```
python3 ead2schemaapnde.py export.xml --source-url "https://opendata.archieven.nl/nl/datasets/dataset?guid=…"
```

Zonder deze gegevens werken de scripts ook, maar dan ontbreken de bronverwijzingen:
- in de IIIF-collectie `homepage` en `seeAlso`;
- in de Turtle `mainEntityOfPage`, `isBasedOn` en de URI van de uitgever.

## Wat wordt er opgenomen?

Een scan telt alleen mee als zijn `daogrp` zowel een IIIF-link (`xlink:role="IIIFService"`) als een viewerlink
(`xlink:label="reference"`) heeft. archieven.nl geeft namelijk ook IIIF-links voor bestanddelen zonder scans, en die
manifesten zijn leeg. Met `--all` gaan die links toch mee.

### SCHEMA-AP-NDE-record (ead2schemaapnde.py)

```turtle
<https://hdl.handle.net/21.12133/E58ED507B17F4FD9B99111AC6C0F3623> a schema:ArchiveComponent, schema:CreativeWork ;
    schema:name "Akte houdende verlening van een nader omschreven stadsrecht aan de poorters van Rotterdam door graaf Willem IV, 1340"@nl ;
    schema:identifier "1", "E58ED507B17F4FD9B99111AC6C0F3623" ;
    schema:dateCreated "1340"^^xsd:gYear ;
    schema:size "1 charter"@nl ;
    schema:description """1340 juni 7
zegel in groene was.
Regest in Bronnen IV nr. 499

Onderdeel van: Oud Archief van de Stad Rotterdam (OSA) > Bestuur > Stukken van algemene aard > Privileges van algemene aard"""@nl ;
    schema:sdDatePublished "2026-11-16"^^xsd:date ;
    schema:url <https://proxy.archieven.nl/184/E58ED507B17F4FD9B99111AC6C0F3623> ;
    schema:isPartOf <https://www.openarchieven.nl/iiif-collecties/NL-RtSA_1-01.ttl#dataset> ;
    schema:associatedMedia <https://proxy.archieven.nl/iiif/184/E58ED507B17F4FD9B99111AC6C0F3623> .

<https://proxy.archieven.nl/iiif/184/E58ED507B17F4FD9B99111AC6C0F3623>
    schema:encodingFormat "application/ld+json;profile=\"http://iiif.io/api/presentation/3/context.json\"" ;
    schema:license <http://creativecommons.org/publicdomain/zero/1.0/> .
```

Hoe de velden gevuld worden:

| Veld | Bron in de EAD | Opmerking |
|---|---|---|
| URI | de handle (`unitid[@type="handle"]`) | anders de viewerlink |
| `name` | `unittitle` | een titel die alleen uit een datering bestaat (bijv. `1729-1733`) krijgt de titel van de bovenliggende reeks ervoor |
| `identifier` | inventarisnummer en GUID | |
| `dateCreated` | `unitdate/@normal` | getypeerd als `xsd:gYear`, `xsd:gYearMonth` of `xsd:date`; een periode wordt EDTF (`"1729/1733"^^edtf:EDTF`) |
| `size` | `physdesc` | |
| `description` | NOTABENE-notitie en `scopecontent` | aangevuld met het pad in de archiefboom |
| `sdDatePublished` | `<modified>` uit de opendata-header | anders de datum van vandaag |
| licentie | `publicationstmt//extref/@href` | genormaliseerd naar `http://…/` zonder `deed.nl` |

Achteraan het bestand staat de beschrijving van de dataset (`…ttl#dataset`, `schema:Dataset`): titel, beschrijving,
licentie, uitgever, datasetpagina en EAD-download.

### Validatie

De uitvoer is gecontroleerd met de SHACL-shapes van het profiel
([`shacl.ttl`](https://github.com/netwerk-digitaal-erfgoed/schema-profile)), zonder overtredingen of waarschuwingen:

```
pip install pyshacl
curl -LO https://raw.githubusercontent.com/netwerk-digitaal-erfgoed/schema-profile/main/shacl.ttl
pyshacl -s shacl.ttl -df turtle NL-RtSA_1-01.ttl
```

## Publiceren (`-publish`)

`-publish` leest `.env` naast het script:

```
HOST=server.example.org
USER=http
PASS=                 # leeg = scp/ssh met SSH-sleutel; ingevuld = SFTP via paramiko
DIRECTORY=/pad/naar/webroot/iiif-collecties
```

Je kunt deze waarden ook als omgevingsvariabelen meegeven: `EAD2IIIF_HOST`, `EAD2IIIF_USER`, `EAD2IIIF_PASS` en `EAD2IIIF_DIRECTORY`.

De bestanden gaan eerst onder een tijdelijke naam naar de server en worden daarna in één keer hernoemd. Bezoekers zien
dus nooit een half bestand. Bij `ead2iiif.py` wordt ook de map met sub-collecties in zijn geheel vervangen. Met `PASS` moet
de server in `~/.ssh/known_hosts` staan.
