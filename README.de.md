<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-emblem-dark.svg">
    <img src=".github/assets/geolens-emblem.svg" alt="GeoLens-Logo: eine Lupe über einem Globus mit Fadenkreuzmarkierungen" width="96">
  </picture>
</p>

<h1 align="center">GeoLens</h1>

<p align="center">
  <b>Eine quelloffene, selbst gehostete Alternative zu ArcGIS Online: ein Geodatenkatalog mit Karten, Storys und Dashboards.</b>
</p>

<p align="center">
  <a href="https://demo.getgeolens.com"><b>Live-Demo</b></a> ·
  <a href="#schnellstart">Schnellstart</a> ·
  <a href="https://docs.getgeolens.com">Dokumentation</a> ·
  <a href="#daten-von-überall-nutzen">GIS-Anwendungen und Code</a> ·
  <a href="https://github.com/geolens-io/geolens/discussions">Discussions</a>
</p>

<div align="center">

[English](README.md) · [Español](README.es.md) · [Français](README.fr.md) · [Deutsch](README.de.md) · [简体中文](README.zh.md)

[![Neueste Version](https://img.shields.io/github/v/release/geolens-io/geolens?style=flat-square&label=Version)](https://github.com/geolens-io/geolens/releases/latest)
[![CI-Status](https://img.shields.io/github/actions/workflow/status/geolens-io/geolens/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/geolens-io/geolens/actions/workflows/ci.yml)
[![Lizenz: Apache-2.0](https://img.shields.io/badge/Lizenz-Apache--2.0-2563eb?style=flat-square)](LICENSE)
[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/geolens-io/geolens/badge)](https://securityscorecards.dev/viewer/?uri=github.com/geolens-io/geolens)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/15857/badge)](https://www.bestpractices.dev/projects/15857)

[![AWS Marketplace](https://img.shields.io/badge/AWS_Marketplace-FF9900?style=flat-square)](https://aws.amazon.com/marketplace/pp/prodview-gsitzygpjp2li)
[![Azure Marketplace](https://img.shields.io/badge/Azure_Marketplace-0078D4?style=flat-square)](https://marketplace.microsoft.com/en-us/product/cartoconcepts.geolens)

</div>

<p align="center">
  <a href="https://demo.getgeolens.com/maps">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-manhattan-3d-hero-dark.jpg">
      <img src=".github/assets/geolens-manhattan-3d-hero.jpg" alt="Der GeoLens-Karteneditor zeigt Manhattans Gebäude, bis zu ihren vermessenen Dachhöhen extrudiert und nach Bauzeit eingefärbt, dazu das U-Bahn-Netz, die Ebenenliste und eine Legende" width="100%">
    </picture>
  </a>
  <br>
  <sub>Manhattans Gebäude in ihren vermessenen Dachhöhen, nach Bauzeit eingefärbt, mit dem U-Bahn-Netz. <a href="https://demo.getgeolens.com/maps">Die Karten der Demo ansehen</a>.</sub>
</p>

GeoLens ist für Teams gedacht, deren Geodaten über Dateifreigaben, Datenbanken, Webdienste und
STAC-Kataloge verstreut sind. Es führt diese Daten in einem durchsuchbaren Katalog zusammen und
hält fest, woher jeder Datensatz stammt. Teams erstellen Karten, Storys und Dashboards im Browser
und teilen sie mit Gruppen oder der Öffentlichkeit. QGIS, Skripte und KI-Agenten können
Vektordaten über OGC API Features abrufen. GeoLens läuft mit Docker Compose auf Ihren eigenen
Servern und steht unter der Apache-2.0-Lizenz.

Die [Demo](https://demo.getgeolens.com) braucht weder Installation noch Konto; für den Karteneditor
melden Sie sich mit Google, GitHub oder Microsoft an. Demodaten können jederzeit gelöscht werden.

## Schnellstart

Sie brauchen Git, curl und Docker mit dem Compose-Plugin.
Für die Installation braucht Docker 8 GB Arbeitsspeicher. Prüfen Sie vor dem Produktivbetrieb
[die Kapazität](RUNBOOK.md#sizing-a-deployment) für Ihre Karten und Importe.

```sh
curl -fsSL https://getgeolens.com/install.sh | sh    # clone, generate secrets, start the stack
cd geolens
grep -E '^GEOLENS_ADMIN_(USERNAME|PASSWORD)=' .env    # first sign-in only
```

Öffnen Sie http://localhost:8080 und melden Sie sich mit Ihrem gewählten Benutzernamen an
(Standard: `admin`). Ändern Sie das generierte Passwort, wenn Sie dazu aufgefordert werden.
[Installation](#installation) erklärt, wie Sie das Skript prüfen, aus dem Quellcode bauen und in
der Produktion betreiben.

## Genauer hingeschaut

<table>
<tr>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-catalog-search-dark.png">
<img src=".github/assets/geolens-catalog-search.png" alt="GeoLens-Katalogsuche nach „where storms hit the coast“, ohne Anmeldung, mit Hurrikan- und Küstendatensätzen sowie Typ-, Quellen- und Aktualitätsmarkierungen neben den Datensatzfiltern" width="100%">
</picture>
<br><sub>Suche nach Bedeutung: „where storms hit the coast“ findet Hurrikanbahnen und Ebenen zur Küstenexposition.</sub>
</td>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-arcgis-webmap-dark.jpg">
<img src=".github/assets/geolens-arcgis-webmap.jpg" alt="Der Karteneditor mit einer Karte der Straßenbäume von Cambridge, aus einer ArcGIS-Online-Webkarte importiert: Bäume nach Standorttyp eingefärbt, Umrisse und Namen der Stadtviertel, Ebenenliste und Legende" width="100%">
</picture>
<br><sub>Eine ArcGIS-Online-Webkarte, in GeoLens importiert. Farben, Popups, Umrisse und Zoombereiche wurden übernommen.</sub>
</td>
</tr>
<tr>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-story-dark.jpg">
<img src=".github/assets/geolens-story.jpg" alt="Eine veröffentlichte Story, Where the Atlantic's Major Hurricanes Go: ein Kapitel mit Titelfoto und Text neben einem Globus mit Sturmbahnen, nach Saffir-Simpson-Kategorie eingefärbt, mit Legende" width="100%">
</picture>
<br><sub>Eine Story führt Leser Kapitel für Kapitel durch eine Karte.</sub>
</td>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-dashboard-dark.jpg">
<img src=".github/assets/geolens-dashboard.jpg" alt="Ein Dashboard neben einer Karte der jüngsten Erdbeben rund um den Pazifik: die stärkste Magnitude im Kartenausschnitt, ein Balkendiagramm der Erdbeben pro Woche und eine Liste der stärksten Beben, alles folgt dem Kartenausschnitt" width="100%">
</picture>
<br><sub>Ein Dashboard stellt Kennzahlen, Diagramme und Listen neben die Karte, und sie folgen dem Kartenausschnitt.</sub>
</td>
</tr>
</table>

## So greift alles ineinander

```mermaid
flowchart LR
    subgraph IN ["Daten einbringen"]
      F["Dateien<br/>GeoPackage · Shapefile · GeoParquet<br/>GeoTIFF · COPC · 3D Tiles"]
      DB["Datenbanken<br/>PostGIS-Tabellen · SQL Server"]
      SVC["Dienste<br/>ArcGIS · WFS · OGC API Features"]
      ST["Entfernte STAC-Assets"]
    end
    subgraph GL ["GeoLens"]
      CAT["Katalog<br/>Suche · Metadaten · Herkunft"]
      MB["Karteneditor<br/>Stile · 3D · Analyse · Storys · Dashboards · Teilen"]
      STD["Offene APIs<br/>OGC API · STAC · DCAT · Kacheln"]
    end
    subgraph OUT ["Überall nutzen"]
      WEB["Browser und Einbettungen"]
      GIS["QGIS · ArcGIS · CesiumJS"]
      CODE["curl · Python · TypeScript · DuckDB"]
      AG["KI-Agenten über MCP"]
    end
    F & DB & SVC & ST --> CAT
    CAT --> MB --> WEB
    CAT --> STD --> GIS & CODE & AG
```

## Ein Katalog für verstreute Daten

- Laden Sie Shapefile, GeoPackage, GeoJSON, GeoParquet, FlatGeobuf, KML/KMZ, gezippte File
  Geodatabase, CSV, Excel oder GeoTIFF hoch (wird in Cloud-Optimized GeoTIFF umgewandelt).
  3D Tiles und COPC-Punktwolken werden für CesiumJS, QGIS und Potree bereitgestellt.
- Stellen Sie Tabellen, die bereits in der PostGIS-Datenbank von GeoLens liegen, direkt bereit,
  importieren Sie WFS-, ArcGIS- und OGC-API-Features-Layer sowie SQL-Server-Tabellen und
  aktualisieren Sie sie bei Bedarf, oder referenzieren Sie entfernte STAC-Assets, ohne sie zu kopieren.
- Zeichnen Sie neue Datensätze im Browser.
- Finden Sie Daten mit der unscharfen Suche, oder nach Bedeutung, sobald ein Embedding-Anbieter
  konfiguriert ist. Filtern Sie nach Typ, Ort und Zeit, fassen Sie Datensätze zu Collections
  zusammen, bearbeiten Sie Metadaten und stellen Sie nach einem Austausch die vorherige Version eines Datensatzes wieder her.

### Umstieg von ArcGIS Online

`geolens arcgis inventory` liest eine ArcGIS-Online-Organisation oder ein selbst gehostetes
ArcGIS-Portal und meldet, was sich nach GeoLens übernehmen lässt. Es ändert nichts und braucht keine
GeoLens-Instanz. `geolens arcgis migrate` übernimmt danach Layer, Dateien und Webkarten mit ihren
Eigentümern, Ordnern und Freigaben in GeoLens und schreibt einen Verlustbericht darüber, was nicht
übernommen wurde. Die [CLI-Anleitung](https://docs.getgeolens.com/guides/cli/#arcgis-migration)
führt Schritt für Schritt durch den Ablauf.

## Wissen, woher jeder Datensatz stammt

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-provenance-dark.png">
    <img src=".github/assets/geolens-provenance.png" alt="Der Reiter „Quelle“ des Datensatzes USGS Earthquakes: aus dem USGS-ArcGIS-Dienst in eine eigene Kopie importiert, mit den Zeiten der letzten Aktualisierung und Prüfung, der Feature-Anzahl und den Markierungen Verfügbar, Aktuell und Keine Änderung" width="100%">
  </picture>
  <br>
  <sub>Ein aus dem USGS-Erdbebendienst importierter Datensatz.</sub>
</p>

Jeder Datensatz hält fest, woher er stammt: eine hochgeladene Datei, eine Datenbanktabelle, ein
Dienst, ein STAC-Element oder eine Zeichnung im Browser. Importierte Datensätze halten außerdem
fest, wann sie zuletzt aktualisiert wurden, und mit einem Aktualisierungsrhythmus markiert GeoLens
sie als aktuell, fällig oder überfällig. Bei Diensten und STAC-Quellen prüft GeoLens
außerdem, ob die Quelle noch antwortet, und meldet bei Diensten Schemaänderungen auf der
Quellseite, bevor sie Ihre Karten erreichen. Verschwindet ein Dienst, funktioniert die importierte Kopie weiter.

## Karten erstellen und teilen

- Punkt-, Symbol-, Heatmap-, Cluster-, Linien-, Pfeil-, Flächen-, 3D-Extrusions-, Raster- und
  Schummerungsebenen mit datengesteuerten Stilen, Beschriftungen, Symbolen, Mustern, Filtern und
  Popups. Das Gelände stammt aus Ihren eigenen Höhenmodellen.
- Puffer, Zentroid, Zuschneiden, Auflösen, räumliche Verknüpfung, Auswahl nach Lage, Messen und
  Verschneiden. Die meisten Operationen zeigen eine Vorschau auf der Karte, und jedes Ergebnis wird
  als neuer Datensatz gespeichert, im Editor oder über die CLI.
- Story-Karten führen Leser Szene für Szene durch eine Karte, mit Markdown-Text, Bildern,
  Schaltflächen und Trennlinien. Dashboards stellen Kennzahlen, Diagramme, Filter und
  Markdown-Notizen neben eine Karte. Ein Kartendaten-Bereich zeigt die Zeilen jeder Ebene, als
  Tabelle oder als Liste.
- Geben Sie einen Datensatz, eine Karte oder eine Story für Gruppen, für alle angemeldeten Nutzer
  oder für die Öffentlichkeit frei. Öffentliche Karten und veröffentlichte Storys zeigen Titel und
  Bild, wenn ihre Links in Slack, Teams oder soziale Netzwerke eingefügt werden, und Karten lassen
  sich mit privaten Tokens in andere Websites einbetten.
- Die Oberfläche gibt es auf Englisch, Spanisch, Französisch, Deutsch und in vereinfachtem
  Chinesisch.

## Daten von überall nutzen

Durchsuchen Sie den Katalog über OGC API Records und fragen Sie Vektordaten über OGC API
Features ab. STAC listet veröffentlichte Raster und Mosaike auf. Die folgenden Befehle können
Sie ohne Konto an der Demo ausprobieren. Der zweite benötigt `jq`.

```sh
# Search the catalog (OGC API Records)
curl "https://demo.getgeolens.com/api/collections/datasets/items?q=volcanic%20eruptions"

# Read the top match with a CQL2 filter (OGC API Features): eruptions of VEI 6 or larger
ID=$(curl -s "https://demo.getgeolens.com/api/collections/datasets/items?q=volcanic%20eruptions&limit=1" | jq -r '.features[0].id')
curl -G "https://demo.getgeolens.com/api/collections/$ID/items" \
  --data-urlencode "filter=vei >= 6" -d limit=3
```

QGIS bindet dieselbe API als OGC-API-Features-Verbindung ein, wie die
[QGIS-Anleitung](https://docs.getgeolens.com/guides/api/qgis/) zeigt. Das
[GeoLens-Plugin für QGIS](https://github.com/geolens-io/qgis-geolens-plugin) ergänzt die
Katalogsuche, private Datensätze und Änderungen, die zu GeoLens zurücksynchronisiert werden.

<p align="center">
  <img src=".github/assets/geolens-qgis.png" alt="QGIS 4 mit der GeoLens-Demo als OGC-API-Features-Verbindung: Das Browser-Bedienfeld listet die Collections der Demo, und aktuelle Erdbeben, bedeutende Vulkanausbrüche, Plattengrenzen und Länder aus der Demo sind als Ebenen auf einer Weltkarte geladen" width="100%">
  <br>
  <sub>QGIS liest die Demo über OGC API Features, ohne Plugin.</sub>
</p>

Suchen Sie in [GeoLibre](https://docs.getgeolens.com/guides/api/geolibre/) ohne Anmeldung in der öffentlichen Demo nach `volcanic eruptions`.
Auf Ihrem eigenen GeoLens-Server können Sie ein GeoLibre-Projekt als Karte veröffentlichen.
In [RustGIS](https://rustgis.app/user-guide/sharing/#publishing-to-geolens) veröffentlichen Sie einen einzelnen Vektorlayer über **To GeoLens** und ganze
Karten über den Bereich Script, die Kommandozeile oder Python.

Um die [Veröffentlichung mit Manifest v2](https://docs.getgeolens.com/guides/api/publishing-from-desktop-gis/) (Vorschau) auszuprobieren, öffnen Sie
[City Parks](examples/manifests/first-catalog/city-parks.geojson) in einer der beiden Anwendungen. Verwenden Sie einen API-Schlüssel,
der das Hochladen auf Ihren eigenen Server erlaubt. Prüfen Sie die Warnungen zu Stilen
und Hintergrundkarten und veröffentlichen Sie den Layer privat. Speichern Sie das Projekt
in RustGIS nach **Analyze** und vor **Publish**, in GeoLibre nach der Veröffentlichung.
Ändern Sie bei einem Park den Wert von `category` und veröffentlichen Sie den Layer erneut
aus demselben Projekt. Die URL des Datensatzes bleibt gleich.

| Standard | Wo | Nutzbar mit |
|---|---|---|
| OGC API Features, mit CQL2-Filterung und Queryables | `/api/collections/{id}/items` | QGIS, ArcGIS, GDAL/OGR und andere OGC-API-Clients |
| OGC API Records | `/api/collections/datasets/items` | Katalogsuche aus anderen Portalen und Werkzeugen |
| STAC API 1.0 | `/api/stac/` | STAC-Clients wie pystac-client und STAC Browser |
| DCAT 3, DCAT-US 3.0 und GeoDCAT-AP als JSON-LD | `/api/datasets/dcat/`, `/api/datasets/dcat-us/3.0/`, `/api/datasets/geodcat-ap/` | Harvesting in nationale und EU-Open-Data-Portale |
| Vektorkacheln und COG-Rasterkacheln | `rel="tiles"` · `/api/collections/{id}` | MapLibre, OpenLayers, Leaflet |
| [3D Tiles und COPC](https://docs.getgeolens.com/guides/user/3d-datasets/) | die Seite jedes 3D-Datensatzes | CesiumJS, QGIS, Potree |

Daten lassen sich als GeoJSON, Shapefile, GeoPackage, CSV, FlatGeobuf, GeoParquet, PMTiles oder
Cloud-Optimized GeoTIFF exportieren.

Die `geolens`-CLI veröffentlicht Dateien und wendet Katalogmanifeste an, Python- und
TypeScript-SDKs decken die API ab, und ein MCP-Server lässt KI-Agenten den Katalog
durchsuchen und mit einem API-Schlüssel `map_author` Karten erstellen und gestalten.
[API-Referenz](https://docs.getgeolens.com/guides/api/) und
[SDK-Anleitungen](https://docs.getgeolens.com/guides/sdk/) dokumentieren sie, und die
[Beispielgalerie](https://geolens-io.github.io/geolens-examples/) enthält lauffähigen Code für
MapLibre, deck.gl, Leaflet, OpenLayers, das ArcGIS Maps SDK, QGIS, Rasterio und DuckDB.

## Optionale KI

GeoLens kann Fragen zu einem Datensatz beantworten, Karten anhand von Anfragen in normaler Sprache
bearbeiten, Metadaten entwerfen und in natürlicher Sprache suchen. Es funktioniert mit jedem
OpenAI-kompatiblen Endpunkt, auch mit einem lokalen Server wie Ollama, und mit Claude über
Anthropic, Microsoft Foundry, Amazon Bedrock oder Google Vertex AI. KI bleibt ausgeschaltet, bis
ein Administrator einen Anbieter konfiguriert, und jeder Arbeitsablauf funktioniert auch ohne.

## Installation

Der [Schnellstart](#schnellstart) enthält den Installationsbefehl. Die
[Installationsanleitung](https://docs.getgeolens.com/guides/quickstart/install/) nennt die
erwarteten Versionen, den Arbeitsspeicher und die Ports. Jedes
[Release](https://github.com/geolens-io/geolens/releases) enthält eine Datei `SHA256SUMS`, mit der
Sie `install.sh` vor der Ausführung prüfen können. Um stattdessen aus dem Quellcode zu bauen,
klonen Sie das Repository und führen `bash scripts/install.sh` aus; der erste Build dauert
5-10 Minuten.

Neuere Releases enthalten außerdem `install.sh.intoto.jsonl`, einen signierten Herkunftsnachweis
des Builds, sofern das Signieren für dieses Release nicht fehlgeschlagen ist. Die Prüfsummendatei
kann nur zeigen, dass ein Download nicht beschädigt wurde, weil sie im selben Release liegt. Der
Herkunftsnachweis zeigt, dass `install.sh` aus dem Release-Tag in diesem Repository stammt. Um ihn
zu prüfen, laden Sie beide Dateien aus dem Release herunter und führen die
[GitHub CLI](https://cli.github.com/) aus:

```bash
gh attestation verify install.sh --repo geolens-io/geolens \
  --bundle install.sh.intoto.jsonl --source-ref refs/tags/vX.Y.Z \
  --signer-workflow geolens-io/geolens/.github/workflows/publish.yml
```

Für die Produktion lesen Sie die
[Anleitung zur Cloud-Bereitstellung](https://docs.getgeolens.com/guides/quickstart/cloud-deployment/),
die auch nennt, was eine externe Datenbank braucht. Docker Compose ist der unterstützte Weg, und
[geolens-deployments](https://github.com/geolens-io/geolens-deployments) enthält ein von der
Community gepflegtes Helm-Chart und Terraform-Rezepte für AWS ECS Fargate und Azure Container Apps.

Die mitgelieferte Datenbank wird täglich gesichert, und die
[Backup-Anleitung](https://docs.getgeolens.com/guides/admin/backups/) behandelt externe Kopien und
Wiederherstellung. [UPGRADING.md](UPGRADING.md) behandelt Upgrades und Rollback,
[RUNBOOK.md](RUNBOOK.md) den Betrieb, und die
[Konfigurationsreferenz](https://docs.getgeolens.com/guides/quickstart/configuration/) listet jede
Einstellung auf.

## Ihr erster Datensatz

Ist die [CLI](https://docs.getgeolens.com/guides/cli/) installiert, veröffentlichen Sie die
Beispieldatei aus dem Installationsverzeichnis:

```sh
geolens login http://localhost:8080/api               # your admin username and password
geolens publish examples/manifests/first-catalog/city-parks.geojson --name "City Parks"
```

`geolens publish` gibt die URL des neuen Datensatzes aus. Um einen ganzen Katalog zu verwalten,
beschreiben Sie die Quellen in einem Manifest `geolens.yaml` und führen `geolens apply` aus;
[`examples/manifests/`](examples/manifests/) enthält Vorlagen.

Um die Karten und Datensätze der Demo zu laden, [führen Sie das Skript für die Demodaten
aus](https://docs.getgeolens.com/guides/quickstart/#run-the-demo-seeder). Verwenden Sie den
aktuellen Benutzernamen und das aktuelle Passwort Ihres Administratorkontos. Das Passwort in
`.env` dient der Ersteinrichtung. Das Skript lädt öffentliche Daten von mehreren Websites
herunter. Siehe [Downloadgrößen und Optionen](scripts/README.md).

Geben Sie die Zugangsdaten ein, wenn die Anleitung dazu auffordert. Bei Verwendung der
Optionen `--username/--password` kann das Passwort im Shell-Verlauf oder in der Prozessliste
erscheinen.

## Datenschutz und Zugriff

- GeoLens sendet keine Nutzungsdaten zur Telemetrie. Eine Standardinstallation mit
  `docker compose up` stellt serverseitig keine ausgehenden Verbindungen her. Der Browser
  kann die Standardbasiskarte von OpenFreeMap, externe Bilder in Popups und Inhalte für die
  interaktive API-Dokumentation abrufen. Prüfen Sie für isolierte Netze die
  [Browseranfragen, externen Datenquellen und Integrationen](EGRESS.md).
- Sie können Vektortabellen direkt in PostGIS lesen und gespeicherte Cloud Optimized GeoTIFFs in
  anderen GIS-Programmen öffnen. Bei einem Systemwechsel müssen Sie die URLs in den Clients
  anpassen und die Zugriffsregeln neu einrichten. Siehe
  [Exportmöglichkeiten](https://docs.getgeolens.com/guides/user/portability/).
- Die Anmeldung erfolgt über lokale Konten oder OAuth 2.0/OIDC (Google, Microsoft, GitHub oder ein
  generischer Anbieter), mit Rollen, Gruppen, Berechtigungen je Datensatz, API-Schlüsseln je Benutzer und
  einem Audit-Log. Die Selbstregistrierung ist standardmäßig deaktiviert.
- Hier veröffentlichte Funktionen bleiben frei.
  [EDITIONS.md](EDITIONS.md) beschreibt den optionalen bezahlten Support und die
  Erweiterungen.

## Bekannte Einschränkungen

- Die unterstützte Installation mit Docker Compose läuft auf einem Host. Für Hochverfügbarkeit
  betreiben Sie mehrere Replikate von API, Worker, Frontend und Titiler an einer verwalteten
  PostgreSQL-Datenbank mit automatischem Failover, mit gemeinsamem Objektspeicher und einem
  gemeinsamen Valkey- oder Redis-Cache. Mit Azure Blob oder lokalem Speicher brauchen die API- und
  Worker-Replikate zusätzlich ein gemeinsames Staging-Volume, denn nur S3 hält Uploads im Bucket.
  Lokaler Speicher legt alle Dateien dort ab, daher binden auch die Titiler-Replikate es ein.
  [geolens-deployments](https://github.com/geolens-io/geolens-deployments) enthält ein von der
  Community gepflegtes Helm-Chart, Terraform-Rezepte für AWS und Azure sowie Anleitungen für AWS,
  Azure, Google Cloud und DigitalOcean. GeoLens selbst clustert die Datenbank nicht und liest nicht
  von Replikaten.
- Eine Organisation pro Bereitstellung.
- Die Geländedarstellung setzt Höhenwerte in Metern voraus; andere vertikale Einheiten erscheinen
  überhöht.
- Die eigene REST-API von GeoLens kann sich zwischen Minor-Versionen ändern (die Standard-Endpunkte
  folgen ihren Spezifikationen). Der [CHANGELOG](CHANGELOG.md) listet Vertragsänderungen auf. Wenn eine
  Änderung Aufrufer bricht, bleibt die alte Form für den längeren der beiden Zeiträume
  funktionsfähig, bis zur nächsten Minor-Version oder 90 Tage, und der CHANGELOG nennt das Datum
  der Entfernung. Das betrifft REST-Routen und -Felder, das Karten- und Dashboard-JSON, das Clients
  schreiben, sowie CLI-Befehle und -Optionen; die SDKs folgen der API, Namen und Argumente der
  MCP-Tools sind nicht erfasst.

## Mitwirken

Fehlerberichte, Korrekturen, Übersetzungen und Dokumentation sind willkommen.
[CONTRIBUTING](.github/CONTRIBUTING.md) behandelt Einrichtung und Tests, und
[ARCHITECTURE](.github/ARCHITECTURE.md) zeigt den Code. Auch die Repositories für das
[QGIS-Plugin](https://github.com/geolens-io/qgis-geolens-plugin),
[Beispiele](https://github.com/geolens-io/geolens-examples) und
[Bereitstellungen](https://github.com/geolens-io/geolens-deployments) nehmen Issues und Pull
Requests an. Stellen Sie Fragen in den
[GitHub Discussions](https://github.com/geolens-io/geolens/discussions), melden Sie Fehler in den
[Issues](https://github.com/geolens-io/geolens/issues) und Sicherheitsprobleme privat, wie in
[SECURITY.md](.github/SECURITY.md) beschrieben. Die
[Roadmap](https://docs.getgeolens.com/roadmap/) zeigt, was geplant ist.

## Aufgebaut auf

GeoLens baut auf diesen Open-Source-Projekten auf. Danke an alle, die sie pflegen.

- [PostgreSQL](https://www.postgresql.org/) und [PostGIS](https://postgis.net/) halten den Katalog und alle
  Vektordatensätze, und [pgvector](https://github.com/pgvector/pgvector) speichert die Embeddings für die Suche
  nach Bedeutung.
- [GDAL](https://gdal.org/) liest die Dateien und Dienste, die GeoLens importiert, und schreibt die
  Formate, die es exportiert; [PROJ](https://proj.org/) übernimmt die Koordinatentransformationen.
- [TiTiler](https://developmentseed.org/titiler/) liefert Rasterkacheln aus Cloud Optimized GeoTIFFs.
- [FastAPI](https://fastapi.tiangolo.com/) stellt die API bereit, und [Procrastinate](https://procrastinate.readthedocs.io/) führt
  Hintergrundjobs mit PostgreSQL als Warteschlange aus.
- [MapLibre GL JS](https://maplibre.org/) zeichnet die Karten, [deck.gl](https://deck.gl/) und
  [loaders.gl](https://loaders.gl/) stellen 3D Tiles und Punktwolken dar, und
  [Terra Draw](https://terradraw.io/) übernimmt Zeichnen und Bearbeiten.
- Die Web-App ist in [React](https://react.dev/) geschrieben.

Die Namen gehören ihren Inhabern, und ihre Nennung bedeutet nicht, dass sie GeoLens empfehlen;
siehe [TRADEMARKS.md](TRADEMARKS.md#other-projects-names).

## Lizenz

GeoLens steht unter der [Apache License 2.0](LICENSE). Name, Logo und Markenmaterialien von
GeoLens fallen nicht unter diese Lizenz; siehe [TRADEMARKS.md](TRADEMARKS.md). Quellenangaben zu
Beispieldaten stehen in [THIRD_PARTY_DATA.md](THIRD_PARTY_DATA.md). Die Web-App liefert die
Lizenzhinweise für den mitgelieferten Code unter `/third-party-licenses.txt` aus, und die
Copyleft-Hinweise des Backend-Images stehen in [backend/licenses](backend/licenses/).

Projektrichtlinien: [Editionen](EDITIONS.md) · [Support](SUPPORT.md) · [Governance](GOVERNANCE.md) · [Maintainer](MAINTAINERS.md) · [Sicherheit](.github/SECURITY.md) · [Release-Prozess](RELEASE.md) · [ausgehender Datenverkehr &amp; Air-Gap](EGRESS.md)
