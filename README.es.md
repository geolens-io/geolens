<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-emblem-dark.svg">
    <img src=".github/assets/geolens-emblem.svg" alt="Logotipo de GeoLens: una lupa sobre un globo terráqueo con marcas de mira" width="96">
  </picture>
</p>

<h1 align="center">GeoLens</h1>

<p align="center">
  <b>Una alternativa de código abierto y autoalojada a ArcGIS Online: un catálogo de datos espaciales con mapas, historias y paneles.</b>
</p>

<p align="center">
  <a href="https://demo.getgeolens.com"><b>Demostración en vivo</b></a> ·
  <a href="#inicio-rápido">Inicio rápido</a> ·
  <a href="https://docs.getgeolens.com">Documentación</a> ·
  <a href="#usa-los-datos-desde-cualquier-lugar">Aplicaciones SIG y código</a> ·
  <a href="https://github.com/geolens-io/geolens/discussions">Debates</a>
</p>

<div align="center">

[English](README.md) · [Español](README.es.md) · [Français](README.fr.md) · [Deutsch](README.de.md) · [简体中文](README.zh.md)

[![Última versión](https://img.shields.io/github/v/release/geolens-io/geolens?style=flat-square&label=versi%C3%B3n)](https://github.com/geolens-io/geolens/releases/latest)
[![Estado de CI](https://img.shields.io/github/actions/workflow/status/geolens-io/geolens/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/geolens-io/geolens/actions/workflows/ci.yml)
[![Licencia: Apache-2.0](https://img.shields.io/badge/licencia-Apache--2.0-2563eb?style=flat-square)](LICENSE)
[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/geolens-io/geolens/badge)](https://securityscorecards.dev/viewer/?uri=github.com/geolens-io/geolens)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/15857/badge)](https://www.bestpractices.dev/projects/15857)

[![AWS Marketplace](https://img.shields.io/badge/AWS_Marketplace-FF9900?style=flat-square)](https://aws.amazon.com/marketplace/pp/prodview-gsitzygpjp2li)
[![Azure Marketplace](https://img.shields.io/badge/Azure_Marketplace-0078D4?style=flat-square)](https://marketplace.microsoft.com/en-us/product/cartoconcepts.geolens)

</div>

<p align="center">
  <a href="https://demo.getgeolens.com/maps">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-manhattan-3d-hero-dark.jpg">
      <img src=".github/assets/geolens-manhattan-3d-hero.jpg" alt="El constructor de mapas de GeoLens con los edificios de Manhattan extruidos a la altura medida de sus tejados y coloreados por época de construcción, junto con la red de metro, la lista de capas y una leyenda" width="100%">
    </picture>
  </a>
  <br>
  <sub>Los edificios de Manhattan a la altura medida de sus tejados, coloreados por época de construcción, con la red de metro. <a href="https://demo.getgeolens.com/maps">Explora los mapas de la demostración</a>.</sub>
</p>

GeoLens está pensado para equipos cuyos datos espaciales están repartidos entre recursos
compartidos de archivos, bases de datos, servicios web y catálogos STAC. Reúne esos datos en un
único catálogo con búsqueda y registra el origen de cada conjunto de datos. Los equipos crean
mapas, historias y paneles en el navegador y los comparten con grupos o con el público. QGIS,
los scripts y los agentes de IA pueden consultar datos vectoriales mediante OGC API Features.
GeoLens se ejecuta en tus propios servidores con Docker Compose y tiene licencia Apache 2.0.

La [demostración](https://demo.getgeolens.com) no requiere instalación ni cuenta; inicia sesión
con Google, GitHub o Microsoft para usar el constructor de mapas. Los datos de la demostración
pueden borrarse en cualquier momento.

## Inicio rápido

Necesitas Git, curl y Docker con el plugin Compose.
Para instalar GeoLens, reserva 8 GB de memoria para Docker. Antes de pasar a producción,
[comprueba la capacidad](RUNBOOK.md#sizing-a-deployment) para tus mapas e importaciones.

```sh
curl -fsSL https://getgeolens.com/install.sh | sh    # clone, generate secrets, start the stack
cd geolens
grep -E '^GEOLENS_ADMIN_(USERNAME|PASSWORD)=' .env    # first sign-in only
```

Abre http://localhost:8080 e inicia sesión con el nombre de usuario que elegiste (`admin` por
defecto). Cambia la contraseña generada cuando se te pida.
[Instalación](#instalación) explica cómo verificar el script, compilar desde el código fuente y
ejecutar en producción.

## Un vistazo más de cerca

<table>
<tr>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-catalog-search-dark.png">
<img src=".github/assets/geolens-catalog-search.png" alt="Búsqueda en el catálogo de GeoLens de 'where storms hit the coast', sin iniciar sesión, con conjuntos de datos de huracanes y costas, con insignias de tipo, fuente y actualidad junto a los filtros" width="100%">
</picture>
<br><sub>Búsqueda por significado: "where storms hit the coast" encuentra trayectorias de huracanes y capas de exposición costera.</sub>
</td>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-arcgis-webmap-dark.jpg">
<img src=".github/assets/geolens-arcgis-webmap.jpg" alt="Un mapa web de ArcGIS Online importado a GeoLens: el constructor de mapas con un mapa de los árboles de las calles de Cambridge, coloreados por tipo de emplazamiento, con los contornos y nombres de los barrios, la lista de capas y una leyenda" width="100%">
</picture>
<br><sub>Un mapa web de ArcGIS Online importado a GeoLens. Se conservaron sus colores, ventanas emergentes, contornos y rangos de zoom.</sub>
</td>
</tr>
<tr>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-story-dark.jpg">
<img src=".github/assets/geolens-story.jpg" alt="Una historia publicada, Where the Atlantic's Major Hurricanes Go: un capítulo con una foto de portada y texto junto a un globo con trayectorias de tormentas coloreadas por categoría Saffir-Simpson, con la leyenda" width="100%">
</picture>
<br><sub>Una historia guía al lector por un mapa capítulo a capítulo.</sub>
</td>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-dashboard-dark.jpg">
<img src=".github/assets/geolens-dashboard.jpg" alt="Un panel de control junto a un mapa de terremotos recientes en torno al Pacífico: la magnitud más alta a la vista, un gráfico de barras de terremotos por semana y una lista de los más fuertes, todo siguiendo la vista del mapa" width="100%">
</picture>
<br><sub>Un panel de control coloca indicadores, gráficos y listas junto al mapa, y estos siguen lo que hay a la vista.</sub>
</td>
</tr>
</table>

## Cómo encaja todo

```mermaid
flowchart LR
    subgraph IN ["Incorpora datos"]
      F["Archivos<br/>GeoPackage · Shapefile · GeoParquet<br/>GeoTIFF · COPC · 3D Tiles"]
      DB["Bases de datos<br/>Tablas PostGIS · SQL Server"]
      SVC["Servicios<br/>ArcGIS · WFS · OGC API Features"]
      ST["Recursos STAC remotos"]
    end
    subgraph GL ["GeoLens"]
      CAT["Catálogo<br/>búsqueda · metadatos · procedencia"]
      MB["Constructor de mapas<br/>estilos · 3D · análisis · historias · paneles · compartir"]
      STD["APIs abiertas<br/>OGC API · STAC · DCAT · teselas"]
    end
    subgraph OUT ["Úsalos donde quieras"]
      WEB["Navegadores e incrustaciones"]
      GIS["QGIS · ArcGIS · CesiumJS"]
      CODE["curl · Python · TypeScript · DuckDB"]
      AG["Agentes de IA mediante MCP"]
    end
    F & DB & SVC & ST --> CAT
    CAT --> MB --> WEB
    CAT --> STD --> GIS & CODE & AG
```

## Un catálogo para datos dispersos

- Sube Shapefile, GeoPackage, GeoJSON, GeoParquet, FlatGeobuf, KML/KMZ, File Geodatabase
  comprimida en zip, CSV, Excel o GeoTIFF (convertido a Cloud-Optimized GeoTIFF). Los 3D Tiles y
  las nubes de puntos COPC se alojan para CesiumJS, QGIS y Potree.
- Sirve in situ las tablas que ya están en la base de datos PostGIS de GeoLens, importa capas WFS,
  ArcGIS y OGC API Features y tablas de SQL Server y actualízalas bajo demanda, o referencia
  recursos STAC remotos sin copiarlos.
- Dibuja conjuntos de datos nuevos en el navegador.
- Encuentra datos con búsqueda aproximada, o por significado una vez configurado un proveedor de
  embeddings. Filtra por tipo, lugar y fecha, agrupa los conjuntos de datos en colecciones, edita
  los metadatos y restaura la versión anterior de un conjunto de datos tras un reemplazo.

### Si vienes de ArcGIS Online

`geolens arcgis inventory` lee una organización de ArcGIS Online o un portal ArcGIS autoalojado e
informa de qué se trasladaría a GeoLens. No cambia nada y no necesita una instancia de GeoLens.
Después, `geolens arcgis migrate` traslada capas, archivos y mapas web a GeoLens con sus
propietarios, carpetas y permisos de uso compartido, y escribe un informe de pérdidas con lo que no
se trasladó. La [guía de la CLI](https://docs.getgeolens.com/guides/cli/#arcgis-migration) lo
explica paso a paso.

## Conoce el origen de cada conjunto de datos

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-provenance-dark.png">
    <img src=".github/assets/geolens-provenance.png" alt="La pestaña Fuente del conjunto de datos USGS Earthquakes: importado del servicio ArcGIS del USGS a una copia propia, con las horas de la última actualización y la última comprobación, el número de entidades y las insignias Correcto, Actualizada y Sin cambios" width="100%">
  </picture>
  <br>
  <sub>Un conjunto de datos importado del servicio de terremotos del USGS.</sub>
</p>

Cada conjunto de datos registra su origen: un archivo subido, una tabla de base de datos, un
servicio, un ítem STAC o un dibujo hecho en el navegador. Los conjuntos de datos importados
registran además cuándo se actualizaron por última vez, y con una frecuencia de actualización
GeoLens los marca como actualizados, pendientes o atrasados. En los servicios y las fuentes STAC, GeoLens también
comprueba que la fuente siga respondiendo y, en los servicios, avisa de los cambios de esquema en
origen antes de que lleguen a tus mapas. Si un servicio desaparece, la copia importada sigue funcionando.

## Crea y comparte mapas

- Capas de puntos, símbolos, mapas de calor, agrupaciones, líneas, flechas, polígonos, extrusión
  3D, ráster y sombreado del relieve, con estilos basados en datos, etiquetas, iconos, patrones,
  filtros y ventanas emergentes. El terreno procede de tus propios modelos de elevación.
- Zona de influencia, centroide, recorte, disolución, unión espacial, selección por ubicación,
  medición e intersección. La mayoría de las operaciones se previsualizan en el mapa, y cada
  resultado se guarda como un conjunto de datos nuevo, desde el constructor o desde la CLI.
- Los mapas narrativos guían al lector por un mapa escena a escena, con texto en Markdown,
  imágenes, botones y separadores. Los paneles de control ponen indicadores, gráficos, filtros y
  notas en Markdown junto a un mapa. Un panel de datos del mapa muestra las filas de cada capa,
  como tabla o como lista.
- Comparte un conjunto de datos, un mapa o una historia con grupos, con todos los usuarios que han
  iniciado sesión o con el público. Los mapas públicos y las historias publicadas muestran su
  título y su imagen al pegarse en Slack, Teams o redes sociales, y los mapas se incrustan en
  otros sitios con tokens privados.
- La interfaz está en inglés, español, francés, alemán y chino simplificado.

## Usa los datos desde cualquier lugar

Busca en el catálogo con OGC API Records y consulta datos vectoriales con OGC API Features. STAC
muestra los rásteres y mosaicos publicados. Puedes probar estos comandos en la demostración sin
cuenta. El segundo requiere `jq`.

```sh
# Search the catalog (OGC API Records)
curl "https://demo.getgeolens.com/api/collections/datasets/items?q=volcanic%20eruptions"

# Read the top match with a CQL2 filter (OGC API Features): eruptions of VEI 6 or larger
ID=$(curl -s "https://demo.getgeolens.com/api/collections/datasets/items?q=volcanic%20eruptions&limit=1" | jq -r '.features[0].id')
curl -G "https://demo.getgeolens.com/api/collections/$ID/items" \
  --data-urlencode "filter=vei >= 6" -d limit=3
```

QGIS añade la misma API como conexión OGC API Features, como muestra la
[guía de QGIS](https://docs.getgeolens.com/guides/api/qgis/). El
[complemento de GeoLens para QGIS](https://github.com/geolens-io/qgis-geolens-plugin) añade
búsqueda en el catálogo, conjuntos de datos privados y ediciones que se sincronizan con GeoLens.

<p align="center">
  <img src=".github/assets/geolens-qgis.png" alt="QGIS 4 con la demostración de GeoLens añadida como conexión OGC API Features: el panel Explorador lista las colecciones de la demostración, y los terremotos recientes, las erupciones volcánicas significativas, los límites de placas y los países de la demostración están cargados como capas en un mapa del mundo" width="100%">
  <br>
  <sub>QGIS leyendo la demostración mediante OGC API Features, sin ningún complemento.</sub>
</p>

En [GeoLibre](https://docs.getgeolens.com/guides/api/geolibre/), busca `volcanic eruptions` en la demostración pública sin iniciar sesión.
En tu propio servidor de GeoLens puedes publicar un proyecto de GeoLibre como mapa.
En [RustGIS](https://rustgis.app/user-guide/sharing/#publishing-to-geolens), publica una capa de entidades desde el panel **To GeoLens** y mapas
completos desde el panel Script, la línea de comandos o Python.

Para probar la [publicación con la versión 2 del manifiesto](https://docs.getgeolens.com/guides/api/publishing-from-desktop-gis/) (versión preliminar), abre
[City Parks](examples/manifests/first-catalog/city-parks.geojson) en cualquiera de las dos aplicaciones y usa una clave de API que permita
subir datos a tu propio servidor. Revisa los avisos sobre estilos o mapas base y publica
la capa como privada. En RustGIS, guarda el proyecto después de **Analyze** y antes de
**Publish**. En GeoLibre, guárdalo después de publicar. Cambia el valor de `category` de un
parque y vuelve a publicar desde el mismo proyecto. El conjunto de datos conserva su URL.

| Estándar | Dónde | Úsalo con |
|---|---|---|
| OGC API Features, con filtrado CQL2 y queryables | `/api/collections/{id}/items` | QGIS, ArcGIS, GDAL/OGR y otros clientes OGC API |
| OGC API Records | `/api/collections/datasets/items` | Búsqueda en el catálogo desde otros portales y herramientas |
| STAC API 1.0 | `/api/stac/` | Clientes STAC como pystac-client y STAC Browser |
| DCAT 3, DCAT-US 3.0 y GeoDCAT-AP como JSON-LD | `/api/datasets/dcat/`, `/api/datasets/dcat-us/3.0/`, `/api/datasets/geodcat-ap/` | Recolección en portales de datos abiertos nacionales y de la UE |
| Teselas vectoriales y teselas ráster COG | `rel="tiles"` · `/api/collections/{id}` | MapLibre, OpenLayers, Leaflet |
| [3D Tiles y COPC](https://docs.getgeolens.com/guides/user/3d-datasets/) | la página de cada conjunto de datos 3D | CesiumJS, QGIS, Potree |

Los datos se exportan como GeoJSON, Shapefile, GeoPackage, CSV, FlatGeobuf, GeoParquet, PMTiles o
Cloud-Optimized GeoTIFF.

La CLI `geolens` publica archivos y aplica manifiestos de catálogo, los SDK de Python y TypeScript
cubren la API, y un servidor MCP permite a los agentes de IA buscar en el
catálogo y, con una clave de API `map_author`, crear mapas y darles estilo. La [referencia de la API](https://docs.getgeolens.com/guides/api/) y las
[guías de los SDK](https://docs.getgeolens.com/guides/sdk/) los documentan, y la
[galería de ejemplos](https://geolens-io.github.io/geolens-examples/) incluye código
ejecutable para MapLibre, deck.gl, Leaflet, OpenLayers, el ArcGIS Maps SDK, QGIS, Rasterio y DuckDB.

## IA opcional

GeoLens puede responder preguntas sobre un conjunto de datos, editar mapas a partir de peticiones
en lenguaje natural, redactar metadatos y buscar en lenguaje natural. Funciona con cualquier
endpoint compatible con OpenAI, incluido un servidor local como Ollama, y con Claude a través de
Anthropic, Microsoft Foundry, Amazon Bedrock o Google Vertex AI. La IA permanece desactivada hasta
que un administrador configura un proveedor, y todos los flujos de trabajo funcionan sin ella.

## Instalación

El [Inicio rápido](#inicio-rápido) tiene el comando de instalación. La
[Guía de instalación](https://docs.getgeolens.com/guides/quickstart/install/) indica las versiones,
la memoria y los puertos que espera. Cada
[versión](https://github.com/geolens-io/geolens/releases) incluye un archivo `SHA256SUMS` para
comprobar `install.sh` antes de ejecutarlo. Para compilar desde el código fuente, clona el
repositorio y ejecuta `bash scripts/install.sh`; la primera compilación tarda 5-10 minutos.

Las versiones más recientes incluyen también `install.sh.intoto.jsonl`, un registro firmado de
procedencia de la compilación, salvo que la firma haya fallado en esa versión. El archivo de sumas
solo puede mostrar que una descarga no se dañó, porque se publica en la misma versión. La
procedencia muestra que `install.sh` salió de la etiqueta de la versión en este repositorio. Para
comprobarla, descarga ambos archivos de la versión y ejecuta la
[CLI de GitHub](https://cli.github.com/):

```bash
gh attestation verify install.sh --repo geolens-io/geolens \
  --bundle install.sh.intoto.jsonl --source-ref refs/tags/vX.Y.Z \
  --signer-workflow geolens-io/geolens/.github/workflows/publish.yml
```

Para producción, consulta la
[guía de despliegue en la nube](https://docs.getgeolens.com/guides/quickstart/cloud-deployment/),
que también indica lo que necesita una base de datos externa. Docker Compose es la vía con soporte
oficial, y [geolens-deployments](https://github.com/geolens-io/geolens-deployments) tiene un chart
de Helm y recetas de Terraform para AWS ECS Fargate y Azure Container Apps, mantenidos por la
comunidad.

La base de datos incluida se copia a diario, y la
[guía de copias de seguridad](https://docs.getgeolens.com/guides/admin/backups/) cubre las copias
externas y las restauraciones. [UPGRADING.md](UPGRADING.md) cubre las actualizaciones y la
reversión, [RUNBOOK.md](RUNBOOK.md) cubre las operaciones, y la
[Referencia de configuración](https://docs.getgeolens.com/guides/quickstart/configuration/) lista
todos los ajustes.

## Tu primer conjunto de datos

Con la [CLI](https://docs.getgeolens.com/guides/cli/) instalada, publica el archivo de ejemplo
desde el directorio de instalación:

```sh
geolens login http://localhost:8080/api               # your admin username and password
geolens publish examples/manifests/first-catalog/city-parks.geojson --name "City Parks"
```

`geolens publish` imprime la URL del nuevo conjunto de datos. Para gestionar un catálogo completo,
describe las fuentes en un manifiesto `geolens.yaml` y ejecuta `geolens apply`;
[`examples/manifests/`](examples/manifests/) tiene plantillas.

Para cargar los mapas y datos de la demostración, [ejecuta el script de
carga](https://docs.getgeolens.com/guides/quickstart/#run-the-demo-seeder) con tu nombre de
usuario y contraseña actuales de administrador. La contraseña de `.env` sirve para la
configuración inicial. El script descarga datos públicos de varios sitios. Consulta los [tamaños
y opciones de descarga](scripts/README.md).

Introduce tus credenciales cuando te las pida el script de la guía. Si usas las opciones
`--username/--password`, la contraseña puede quedar en el historial de comandos o aparecer
en la lista de procesos.

## Privacidad y acceso

- GeoLens no envía telemetría de uso. Una instalación estándar con `docker compose up` no
  hace ninguna llamada saliente desde el servidor. El navegador puede descargar el mapa base
  predeterminado de OpenFreeMap, imágenes externas en ventanas emergentes y recursos para la
  documentación interactiva de la API. En redes aisladas, [revisa las solicitudes del
  navegador, las fuentes remotas y las integraciones](EGRESS.md).
- Puedes consultar las tablas vectoriales en PostGIS y abrir los archivos Cloud Optimized
  GeoTIFF con otras herramientas SIG. Si cambias de sistema, actualiza las URL de los clientes y
  vuelve a configurar los permisos. Consulta [qué puedes
  exportar](https://docs.getgeolens.com/guides/user/portability/).
- El inicio de sesión usa cuentas locales u OAuth 2.0/OIDC (Google, Microsoft, GitHub o un
  proveedor genérico), con roles, grupos, permisos por conjunto de datos, claves de API por usuario y un
  registro de auditoría. El autorregistro está desactivado por defecto.
- Las funciones publicadas en este repositorio seguirán siendo gratuitas.
  [EDITIONS.md](EDITIONS.md) describe el soporte de pago y los complementos opcionales.

## Limitaciones conocidas

- La instalación con soporte oficial, Docker Compose, se ejecuta en un solo host. Para alta
  disponibilidad, ejecuta varias réplicas de la API, el worker, el frontend y Titiler contra un
  PostgreSQL gestionado con conmutación por error automática, con almacenamiento de objetos
  compartido y una única caché Valkey o Redis. Con Azure Blob o almacenamiento local, las réplicas
  de la API y del worker necesitan además un volumen de staging compartido, porque solo S3 guarda
  las subidas en el bucket. El almacenamiento local guarda ahí todos los archivos, así que las
  réplicas de Titiler también lo montan.
  [geolens-deployments](https://github.com/geolens-io/geolens-deployments) tiene un chart de Helm
  mantenido por la comunidad, recetas de Terraform para AWS y Azure, y guías para AWS, Azure, Google
  Cloud y DigitalOcean. GeoLens no agrupa la base de datos en clúster ni lee de réplicas.
- Una organización por instalación.
- La representación del terreno supone que la elevación está en metros; otras unidades verticales
  se representan exageradas.
- La API REST propia de GeoLens puede cambiar entre versiones menores (los endpoints de los
  estándares siguen sus especificaciones). El [CHANGELOG](CHANGELOG.md) lista los cambios de
  contrato. Cuando un cambio rompe a los clientes, la forma anterior sigue funcionando durante el
  plazo más largo entre la próxima versión menor y 90 días, y el CHANGELOG registra la fecha de
  retirada. Esto cubre las rutas y los campos de la API REST, el JSON de mapas y paneles que
  escriben los clientes, y los comandos y las opciones de la CLI; los SDK siguen a la API, y los
  nombres y argumentos de las herramientas MCP no están cubiertos.

## Cómo contribuir

Se agradecen los informes de errores, las correcciones, las traducciones y la documentación.
[CONTRIBUTING](.github/CONTRIBUTING.md) cubre la configuración y las pruebas, y
[ARCHITECTURE](.github/ARCHITECTURE.md) describe el código. Los repositorios del
[complemento de QGIS](https://github.com/geolens-io/qgis-geolens-plugin), de los
[ejemplos](https://github.com/geolens-io/geolens-examples) y de los
[despliegues](https://github.com/geolens-io/geolens-deployments) también aceptan issues y pull
requests. Haz tus preguntas en [GitHub Discussions](https://github.com/geolens-io/geolens/discussions),
informa de los errores en [Issues](https://github.com/geolens-io/geolens/issues) y comunica los
problemas de seguridad de forma privada, como se describe en [SECURITY.md](.github/SECURITY.md).
La [hoja de ruta](https://docs.getgeolens.com/roadmap/) muestra lo planificado.

## Basado en

GeoLens se basa en estos proyectos de código abierto. Gracias a todas las personas que los
mantienen.

- [PostgreSQL](https://www.postgresql.org/) y [PostGIS](https://postgis.net/) guardan el catálogo y todos los
  conjuntos de datos vectoriales, y [pgvector](https://github.com/pgvector/pgvector) almacena los embeddings de la
  búsqueda por significado.
- [GDAL](https://gdal.org/) lee los archivos y servicios que GeoLens importa y escribe los formatos que
  exporta, y [PROJ](https://proj.org/) se encarga de las transformaciones de coordenadas.
- [TiTiler](https://developmentseed.org/titiler/) sirve teselas ráster a partir de Cloud Optimized GeoTIFF.
- [FastAPI](https://fastapi.tiangolo.com/) sirve la API, y [Procrastinate](https://procrastinate.readthedocs.io/) ejecuta las
  tareas en segundo plano con PostgreSQL como cola.
- [MapLibre GL JS](https://maplibre.org/) dibuja los mapas, [deck.gl](https://deck.gl/) y
  [loaders.gl](https://loaders.gl/) muestran 3D Tiles y nubes de puntos, y
  [Terra Draw](https://terradraw.io/) se encarga del dibujo y la edición.
- La aplicación web está escrita en [React](https://react.dev/).

Estos nombres pertenecen a sus propietarios, y mencionarlos no implica que respalden GeoLens;
consulta [TRADEMARKS.md](TRADEMARKS.md#other-projects-names).

## Licencia

GeoLens se distribuye bajo la [Apache License 2.0](LICENSE). El nombre, el logotipo y los
recursos de marca de GeoLens no están cubiertos por esta licencia; consulta
[TRADEMARKS.md](TRADEMARKS.md). La atribución de los datos de muestra está en
[THIRD_PARTY_DATA.md](THIRD_PARTY_DATA.md). La aplicación web sirve los avisos de licencia del
código que incluye en `/third-party-licenses.txt`, y los avisos copyleft de la imagen del
backend están en [backend/licenses](backend/licenses/).

Políticas del proyecto: [ediciones](EDITIONS.md) · [soporte](SUPPORT.md) · [gobernanza](GOVERNANCE.md) · [mantenedores](MAINTAINERS.md) · [seguridad](.github/SECURITY.md) · [proceso de publicación](RELEASE.md) · [salida de red y entornos aislados](EGRESS.md)
