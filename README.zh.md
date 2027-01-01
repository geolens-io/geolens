<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-emblem-dark.svg">
    <img src=".github/assets/geolens-emblem.svg" alt="GeoLens 标志：地球仪上方的放大镜，带十字准线刻度" width="96">
  </picture>
</p>

<h1 align="center">GeoLens</h1>

<p align="center">
  <b>开源、自托管的 ArcGIS Online 替代方案：一个带有地图、故事和仪表板的空间数据目录。</b>
</p>

<p align="center">
  <a href="https://demo.getgeolens.com"><b>在线演示</b></a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="https://docs.getgeolens.com">文档</a> ·
  <a href="#在任何地方使用数据">GIS 应用和代码</a> ·
  <a href="https://github.com/geolens-io/geolens/discussions">讨论区</a>
</p>

<div align="center">

[English](README.md) · [Español](README.es.md) · [Français](README.fr.md) · [Deutsch](README.de.md) · [简体中文](README.zh.md)

[![最新版本](https://img.shields.io/github/v/release/geolens-io/geolens?style=flat-square&label=%E7%89%88%E6%9C%AC)](https://github.com/geolens-io/geolens/releases/latest)
[![CI 状态](https://img.shields.io/github/actions/workflow/status/geolens-io/geolens/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/geolens-io/geolens/actions/workflows/ci.yml)
[![许可证：Apache-2.0](https://img.shields.io/badge/%E8%AE%B8%E5%8F%AF%E8%AF%81-Apache--2.0-2563eb?style=flat-square)](LICENSE)
[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/geolens-io/geolens/badge)](https://securityscorecards.dev/viewer/?uri=github.com/geolens-io/geolens)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/15857/badge)](https://www.bestpractices.dev/projects/15857)

[![AWS Marketplace](https://img.shields.io/badge/AWS_Marketplace-FF9900?style=flat-square)](https://aws.amazon.com/marketplace/pp/prodview-gsitzygpjp2li)
[![Azure Marketplace](https://img.shields.io/badge/Azure_Marketplace-0078D4?style=flat-square)](https://marketplace.microsoft.com/en-us/product/cartoconcepts.geolens)

</div>

<p align="center">
  <a href="https://demo.getgeolens.com/maps">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-manhattan-3d-hero-dark.jpg">
      <img src=".github/assets/geolens-manhattan-3d-hero.jpg" alt="GeoLens 地图构建器：曼哈顿的建筑按实测屋顶高度挤出，并按建造年代着色，旁边是地铁网络、图层列表和图例" width="100%">
    </picture>
  </a>
  <br>
  <sub>曼哈顿的建筑按实测屋顶高度挤出，按建造年代着色，并叠加地铁网络。<a href="https://demo.getgeolens.com/maps">浏览演示中的地图</a>。</sub>
</p>

GeoLens 面向空间数据分散在文件共享、数据库、网络服务和 STAC 目录中的团队。它把这些数据放进一个可搜索的目录，并记录每个数据集的来源。团队在浏览器中构建地图、故事和仪表板，并与用户组或公众共享。QGIS、脚本和 AI 代理可通过 OGC API Features 查询矢量数据。GeoLens 通过 Docker Compose 在您自己的服务器上运行，采用 Apache 2.0 许可。

[演示](https://demo.getgeolens.com)无需安装或账号；使用 Google、GitHub 或 Microsoft 登录即可体验地图构建器。演示数据可能随时被清除。

## 快速开始

需要 Git、curl 和带 Compose 插件的 Docker。
安装时请为 Docker 预留 8 GB 内存。投入生产前，请根据地图和导入任务[核算所需资源](RUNBOOK.md#sizing-a-deployment)。

```sh
curl -fsSL https://getgeolens.com/install.sh | sh    # clone, generate secrets, start the stack
cd geolens
grep -E '^GEOLENS_ADMIN_(USERNAME|PASSWORD)=' .env    # first sign-in only
```

打开 http://localhost:8080，使用您设置的用户名（默认为 `admin`）登录，按提示更改自动生成的密码。[安装](#安装)介绍如何校验脚本、从源码构建和在生产环境中运行。

## 界面一览

<table>
<tr>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-catalog-search-dark.png">
<img src=".github/assets/geolens-catalog-search.png" alt="GeoLens 目录搜索“where storms hit the coast”（未登录），列出飓风和沿海数据集，带类型、数据源和时效徽章，旁边是数据集筛选器" width="100%">
</picture>
<br><sub>按含义搜索：“where storms hit the coast”能找到飓风路径和沿海暴露图层。</sub>
</td>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-arcgis-webmap-dark.jpg">
<img src=".github/assets/geolens-arcgis-webmap.jpg" alt="地图构建器中从 ArcGIS Online Web 地图导入的剑桥市行道树地图：树木按立地类型着色，带邻里轮廓和名称、图层列表和图例" width="100%">
</picture>
<br><sub>导入 GeoLens 的 ArcGIS Online Web 地图。它的颜色、弹出窗口、轮廓和缩放范围都保留了下来。</sub>
</td>
</tr>
<tr>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-story-dark.jpg">
<img src=".github/assets/geolens-story.jpg" alt="已发布的故事 Where the Atlantic's Major Hurricanes Go：一个章节，封面照片和文字位于风暴路径地球仪旁，路径按 Saffir-Simpson 等级着色，并带图例" width="100%">
</picture>
<br><sub>故事带读者逐章浏览地图。</sub>
</td>
<td width="50%" valign="top">
<picture>
<source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-dashboard-dark.jpg">
<img src=".github/assets/geolens-dashboard.jpg" alt="环太平洋近期地震地图旁的仪表板：当前视图内的最大震级、每周地震数量的柱状图以及最强地震的列表，全部随地图视图更新" width="100%">
</picture>
<br><sub>仪表板把指标、图表和列表放在地图旁边，并随地图视图更新。</sub>
</td>
</tr>
</table>

## 整体结构

```mermaid
flowchart LR
    subgraph IN ["导入数据"]
      F["文件<br/>GeoPackage · Shapefile · GeoParquet<br/>GeoTIFF · COPC · 3D Tiles"]
      DB["数据库<br/>PostGIS 表 · SQL Server"]
      SVC["服务<br/>ArcGIS · WFS · OGC API Features"]
      ST["远程 STAC 资产"]
    end
    subgraph GL ["GeoLens"]
      CAT["目录<br/>搜索 · 元数据 · 来源"]
      MB["地图构建器<br/>样式 · 3D · 分析 · 故事 · 仪表板 · 共享"]
      STD["开放 API<br/>OGC API · STAC · DCAT · 瓦片"]
    end
    subgraph OUT ["随处使用"]
      WEB["浏览器和嵌入"]
      GIS["QGIS · ArcGIS · CesiumJS"]
      CODE["curl · Python · TypeScript · DuckDB"]
      AG["通过 MCP 接入的 AI 代理"]
    end
    F & DB & SVC & ST --> CAT
    CAT --> MB --> WEB
    CAT --> STD --> GIS & CODE & AG
```

## 一个目录，汇集分散的数据

- 上传 Shapefile、GeoPackage、GeoJSON、GeoParquet、FlatGeobuf、KML/KMZ、zip 压缩的 File Geodatabase、CSV、Excel 或 GeoTIFF（会转换为云优化 GeoTIFF）。3D Tiles 和 COPC 点云会托管起来，供 CesiumJS、QGIS 和 Potree 使用。
- 原位提供 GeoLens 自身 PostGIS 数据库中已有的表，按需导入并刷新 WFS、ArcGIS 和 OGC API Features 图层以及 SQL Server 表，或引用远程 STAC 资产而不复制。
- 在浏览器中绘制新数据集。
- 通过模糊搜索查找数据，配置嵌入提供方后也可按含义搜索。可按类型、地点和时间筛选，把数据集归入集合，编辑元数据，并在数据集被替换后恢复其上一个版本。

### 从 ArcGIS Online 迁移

`geolens arcgis inventory` 读取 ArcGIS Online 组织或自托管的 ArcGIS 门户，报告哪些内容可以迁移到 GeoLens。它不会更改任何内容，也不需要 GeoLens 实例。随后 `geolens arcgis migrate` 会把图层、文件和 Web 地图连同所有者、文件夹和共享设置迁入 GeoLens，并生成一份损失报告，列出未能迁移的内容。[CLI 指南](https://docs.getgeolens.com/guides/cli/#arcgis-migration)有详细步骤。

## 了解每个数据集的来源

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/geolens-provenance-dark.png">
    <img src=".github/assets/geolens-provenance.png" alt="USGS Earthquakes 数据集的“数据源”标签页：从 USGS ArcGIS 服务导入为自有副本，显示上次刷新和上次检查时间、要素数量，以及“健康”“时效正常”和“无漂移”徽章" width="100%">
  </picture>
  <br>
  <sub>从 USGS 地震服务导入的数据集。</sub>
</p>

每个数据集都会记录它的来源：上传的文件、数据库表、服务、STAC 条目，或在浏览器中绘制的数据。导入的数据集还会记录上次刷新的时间，设定更新节奏后，GeoLens 会把它们标记为时效正常、待刷新或已逾期。对于服务和 STAC 数据源，GeoLens 还会检查数据源是否仍能响应；对于服务，它还会在上游字段结构的变化影响您的地图之前发出提示。如果某个服务下线，已导入的副本仍可继续使用。

## 构建和共享地图

- 点、符号、热力图、聚类、线、箭头、面、3D 挤出、栅格和山体阴影图层，支持数据驱动样式、标注、图标、图案、筛选器和弹出窗口。地形来自您自己的高程模型。
- 缓冲区、质心、裁剪、融合、空间连接、按位置选择、测量和相交。大多数操作可在地图上预览，每个结果都保存为新数据集，可在构建器或 CLI 中完成。
- 故事地图带读者逐个场景浏览地图，支持 Markdown 文本、图片、按钮和分隔线。仪表板把指标、图表、筛选器和 Markdown 注释放在地图旁边。地图数据面板以表格或列表显示每个图层的行。
- 可将数据集、地图或故事共享给用户组、所有已登录用户或公众。公开地图和已发布的故事链接粘贴到 Slack、Teams 或社交媒体帖子中时，会显示标题和图片；地图可通过私有令牌嵌入其他网站。
- 界面支持英语、西班牙语、法语、德语和简体中文。

## 在任何地方使用数据

通过 OGC API Records 搜索目录，通过 OGC API Features 查询矢量数据。STAC 列出已发布的栅格和镶嵌数据集。您可以在演示站点上试用以下命令，无需账号。第二条命令需要 `jq`。

```sh
# Search the catalog (OGC API Records)
curl "https://demo.getgeolens.com/api/collections/datasets/items?q=volcanic%20eruptions"

# Read the top match with a CQL2 filter (OGC API Features): eruptions of VEI 6 or larger
ID=$(curl -s "https://demo.getgeolens.com/api/collections/datasets/items?q=volcanic%20eruptions&limit=1" | jq -r '.features[0].id')
curl -G "https://demo.getgeolens.com/api/collections/$ID/items" \
  --data-urlencode "filter=vei >= 6" -d limit=3
```

QGIS 可以把同一个 API 添加为 OGC API Features 连接，做法见 [QGIS 指南](https://docs.getgeolens.com/guides/api/qgis/)。[GeoLens QGIS 插件](https://github.com/geolens-io/qgis-geolens-plugin)还增加了目录搜索、私有数据集访问，以及同步回 GeoLens 的编辑。

<p align="center">
  <img src=".github/assets/geolens-qgis.png" alt="QGIS 4 中以 OGC API Features 连接添加了 GeoLens 演示：浏览器面板列出演示的集合，近期地震、重大火山喷发、板块边界和国家数据作为图层加载到世界地图上" width="100%">
  <br>
  <sub>QGIS 通过 OGC API Features 读取演示，无需插件。</sub>
</p>

在 [GeoLibre](https://docs.getgeolens.com/guides/api/geolibre/) 中，无需登录即可在公开演示站点搜索 `volcanic eruptions`。在自己的 GeoLens 服务器上，可以将 GeoLibre 项目发布为地图。[RustGIS](https://rustgis.app/user-guide/sharing/#publishing-to-geolens) 的 **To GeoLens** 面板可以发布单个要素图层。要发布整张地图，请使用 Script 面板、命令行或 Python。

要试用[发布清单 v2](https://docs.getgeolens.com/guides/api/publishing-from-desktop-gis/)（预览版），请在任一应用中打开 [City Parks](examples/manifests/first-catalog/city-parks.geojson)，并使用有权向自己的服务器上传数据的 API 密钥。查看有关样式或底图的警告，以私有方式发布图层。在 RustGIS 中，请在 **Analyze** 之后、**Publish** 之前保存项目。在 GeoLibre 中，请在发布后保存项目。修改一个公园的 `category` 值，然后从同一项目再次发布。数据集的网址保持不变。

| 标准 | 位置 | 适用于 |
|---|---|---|
| 支持 CQL2 过滤和 queryables 的 OGC API Features | `/api/collections/{id}/items` | QGIS、ArcGIS、GDAL/OGR 及其他 OGC API 客户端 |
| OGC API Records | `/api/collections/datasets/items` | 从其他门户和工具搜索目录 |
| STAC API 1.0 | `/api/stac/` | pystac-client 和 STAC Browser 等 STAC 客户端 |
| JSON-LD 格式的 DCAT 3、DCAT-US 3.0 和 GeoDCAT-AP | `/api/datasets/dcat/`, `/api/datasets/dcat-us/3.0/`, `/api/datasets/geodcat-ap/` | 汇入国家和欧盟开放数据门户 |
| 矢量瓦片和 COG 栅格瓦片 | `rel="tiles"` · `/api/collections/{id}` | MapLibre、OpenLayers、Leaflet |
| [3D Tiles 和 COPC](https://docs.getgeolens.com/guides/user/3d-datasets/) | 每个 3D 数据集的页面 | CesiumJS、QGIS、Potree |

数据可导出为 GeoJSON、Shapefile、GeoPackage、CSV、FlatGeobuf、GeoParquet、PMTiles 或云优化 GeoTIFF。

`geolens` CLI 可发布文件并应用目录清单，Python 和 TypeScript SDK 覆盖整个 API，MCP 服务器让 AI 代理搜索目录，并在使用 `map_author` API 密钥时创建地图并设置样式。[API 参考](https://docs.getgeolens.com/guides/api/)和 [SDK 指南](https://docs.getgeolens.com/guides/sdk/)有详细说明，[示例库](https://geolens-io.github.io/geolens-examples/)提供可运行的代码，涵盖 MapLibre、deck.gl、Leaflet、OpenLayers、ArcGIS Maps SDK、QGIS、Rasterio 和 DuckDB。

## 可选的 AI

GeoLens 可以回答关于数据集的问题，根据自然语言请求编辑地图，起草元数据，并支持自然语言搜索。它可以使用任何 OpenAI 兼容端点（包括 Ollama 这样的本地服务器），也可以通过 Anthropic、Microsoft Foundry、Amazon Bedrock 或 Google Vertex AI 使用 Claude。在管理员配置提供方之前 AI 保持关闭，没有它，所有工作流依然可用。

## 安装

[快速开始](#快速开始)中有安装命令。[安装指南](https://docs.getgeolens.com/guides/quickstart/install/)列出了所需的版本、内存和端口。每个[发布版本](https://github.com/geolens-io/geolens/releases)都附带 `SHA256SUMS` 文件，可在运行前用来校验 `install.sh`。如需改为从源码构建，请克隆仓库并运行 `bash scripts/install.sh`；首次构建需要 5-10 分钟。

较新的发布版本还附带 `install.sh.intoto.jsonl`，这是一份经过签名的构建来源证明；如果某个版本签名失败，则不会附带该文件。校验和文件与安装脚本在同一个发布版本中，因此只能说明下载没有损坏。来源证明则说明 `install.sh` 出自本仓库的发布标签。要验证它，请从发布版本下载这两个文件，然后运行 [GitHub CLI](https://cli.github.com/)：

```bash
gh attestation verify install.sh --repo geolens-io/geolens \
  --bundle install.sh.intoto.jsonl --source-ref refs/tags/vX.Y.Z \
  --signer-workflow geolens-io/geolens/.github/workflows/publish.yml
```

生产环境请阅读[云部署指南](https://docs.getgeolens.com/guides/quickstart/cloud-deployment/)，其中也列出了外部数据库的要求。Docker Compose 是受支持的方式，[geolens-deployments](https://github.com/geolens-io/geolens-deployments) 提供社区维护的 Helm chart，以及适用于 AWS ECS Fargate 和 Azure Container Apps 的 Terraform 方案。

内置数据库每日备份，[备份指南](https://docs.getgeolens.com/guides/admin/backups/)涵盖异地复制和恢复。升级和回滚见 [UPGRADING.md](UPGRADING.md)，运维见 [RUNBOOK.md](RUNBOOK.md)，每一项设置见[配置参考](https://docs.getgeolens.com/guides/quickstart/configuration/)。

## 您的第一个数据集

安装 [CLI](https://docs.getgeolens.com/guides/cli/) 后，在安装目录中发布示例文件：

```sh
geolens login http://localhost:8080/api               # your admin username and password
geolens publish examples/manifests/first-catalog/city-parks.geojson --name "City Parks"
```

`geolens publish` 会打印新数据集的 URL。要管理整个目录，可以在 `geolens.yaml` 清单中描述各个数据源，然后运行 `geolens apply`；[`examples/manifests/`](examples/manifests/) 提供了模板。

如需加载演示地图和数据集，请使用管理员账号当前的用户名和密码[运行演示数据加载脚本](https://docs.getgeolens.com/guides/quickstart/#run-the-demo-seeder)。`.env` 中的密码用于初始设置。脚本会从多个站点下载公开数据，详见[下载大小和选项](scripts/README.md)。

请按指南中的提示输入登录凭据。使用 `--username/--password` 参数传递凭据时，密码可能会出现在命令历史记录或进程列表中。

## 隐私与访问

- GeoLens 不发送产品使用情况遥测数据。默认的 `docker compose up` 安装不会从服务器端发起任何出站调用。浏览器可能从 OpenFreeMap 下载默认底图，也可能加载弹窗中的外部图片和交互式 API 文档所需的外部资源。在隔离网络中部署时，请[检查浏览器请求、远程数据源和集成服务](EGRESS.md)。
- 您可以直接在 PostGIS 中读取矢量表，也可以用其他 GIS 工具打开已存储的云优化 GeoTIFF 文件。迁移到其他系统时，需更新客户端中的 URL 并重新配置访问规则。详见[可导出的内容](https://docs.getgeolens.com/guides/user/portability/)。
- 登录使用本地账号或 OAuth 2.0/OIDC（Google、Microsoft、GitHub 或通用提供方），并提供角色、用户组、逐数据集权限、按用户的 API 密钥和审计日志。自助注册默认关闭。
- 在此仓库中发布的功能会一直免费。[EDITIONS.md](EDITIONS.md) 介绍了可选的付费支持和附加组件。

## 已知限制

- 受支持的安装方式 Docker Compose 运行在单台主机上。如需高可用，请为 API、worker、前端和 Titiler 各运行多个副本，连接支持自动故障转移的托管 PostgreSQL，并配置共享的对象存储和同一个 Valkey 或 Redis 缓存。使用 Azure Blob 或本地存储时，API 和 worker 副本还需要一个共享的暂存卷，因为只有 S3 会把上传文件保存在存储桶中。本地存储把所有文件都放在这个卷上，因此 Titiler 副本也要挂载它。[geolens-deployments](https://github.com/geolens-io/geolens-deployments) 提供社区维护的 Helm chart、适用于 AWS 和 Azure 的 Terraform 方案，以及 AWS、Azure、Google Cloud 和 DigitalOcean 的部署指南。GeoLens 本身不做数据库集群，也不从只读副本读取数据。
- 每个部署对应一个组织。
- 地形渲染假定高程单位为米；其他垂直单位会被夸大渲染。
- GeoLens 自身的 REST API 在小版本之间可能变化（标准端点遵循各自的规范）。[CHANGELOG](CHANGELOG.md) 列出了契约变更。当变更会破坏调用方时，旧形式会继续可用，期限取下一个小版本和 90 天中较晚的一个，CHANGELOG 会记录移除日期。这涵盖 REST 路由和字段、客户端写入的地图和仪表板 JSON，以及 CLI 命令和标志；SDK 跟随 API，MCP 工具的名称和参数不在此列。

## 参与贡献

欢迎提交缺陷报告、修复、翻译和文档。[CONTRIBUTING](.github/CONTRIBUTING.md) 涵盖环境搭建和测试，[ARCHITECTURE](.github/ARCHITECTURE.md) 描绘了代码结构。[QGIS 插件](https://github.com/geolens-io/qgis-geolens-plugin)、[示例](https://github.com/geolens-io/geolens-examples)和[部署](https://github.com/geolens-io/geolens-deployments)仓库同样接受 issue 和 pull request。问题请发到 [GitHub Discussions](https://github.com/geolens-io/geolens/discussions)，缺陷请提交到 [Issues](https://github.com/geolens-io/geolens/issues)，安全问题请按 [SECURITY.md](.github/SECURITY.md) 中的说明私下报告。[路线图](https://docs.getgeolens.com/roadmap/)展示了计划中的工作。

## 基于开源项目构建

GeoLens 构建在以下开源项目之上，感谢所有维护者。

- [PostgreSQL](https://www.postgresql.org/) 和 [PostGIS](https://postgis.net/) 存储目录和所有矢量数据集，[pgvector](https://github.com/pgvector/pgvector) 存储按含义搜索所用的嵌入向量。
- [GDAL](https://gdal.org/) 读取 GeoLens 导入的文件和服务，并写出导出的格式；[PROJ](https://proj.org/) 负责坐标转换。
- [TiTiler](https://developmentseed.org/titiler/) 基于云优化 GeoTIFF 提供栅格瓦片。
- [FastAPI](https://fastapi.tiangolo.com/) 提供 API，[Procrastinate](https://procrastinate.readthedocs.io/) 以 PostgreSQL 作为队列运行后台任务。
- [MapLibre GL JS](https://maplibre.org/) 绘制地图，[deck.gl](https://deck.gl/) 和 [loaders.gl](https://loaders.gl/) 渲染 3D Tiles 和点云，[Terra Draw](https://terradraw.io/) 负责绘制与编辑。
- Web 应用用 [React](https://react.dev/) 编写。

这些名称归各自所有者所有，列出它们并不表示它们为 GeoLens 背书，参见 [TRADEMARKS.md](TRADEMARKS.md#other-projects-names)。

## 许可证

GeoLens 采用 [Apache License 2.0](LICENSE) 许可。GeoLens 的名称、标志和品牌资产不在此许可范围内，参见 [TRADEMARKS.md](TRADEMARKS.md)。示例数据的署名见 [THIRD_PARTY_DATA.md](THIRD_PARTY_DATA.md)。Web 应用在 `/third-party-licenses.txt` 提供其打包代码的许可声明，后端镜像的 copyleft 声明见 [backend/licenses](backend/licenses/)。

项目政策：[版本](EDITIONS.md) · [支持](SUPPORT.md) · [治理](GOVERNANCE.md) · [维护者](MAINTAINERS.md) · [安全](.github/SECURITY.md) · [发布流程](RELEASE.md) · [出站连接与隔离网络](EGRESS.md)
