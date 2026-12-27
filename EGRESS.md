# Egress & air-gap reference

This is a factual reference for what GeoLens reaches out to over the network, and
how to run it with no outbound internet access.

## Default posture

A stock `docker compose up` install makes **no server-side outbound calls**.
GeoLens ships no usage telemetry. Until an admin replaces the default basemap
list (Admin Settings > Map), the browser fetches the basemap style, tiles and
label glyphs from `tiles.openfreemap.org`. A vector basemap's style names the
glyph host for every label on the map; on blank and raster basemaps, labels use
fonts bundled with the frontend and need no outbound call. See the Air-gap
checklist below to close that off. Maps use a local blank background while
settings load, when the saved provider is missing or disabled, or when its
style fails to load. A popup image whose URL is in the data is
fetched by the viewer's browser; see the Feature popup images row.

When GDAL reads an upload from local staging, its HTTP client uses a proxy
that refuses every connection. GDAL cannot fetch a GeoJSON CRS link or a GML
schema include embedded in the file. The API and worker proxy settings do
not change this. Transfers to object storage and browser requests for images
have separate destinations listed below.

## Egress matrix

| Feature | Env var(s) | Destination | Required? | Air-gap note |
| --- | --- | --- | --- | --- |
| AI chat / descriptions | `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENAI_BASE_URL` | LLM provider API (Anthropic / OpenAI-compatible) | Optional | Point `OPENAI_BASE_URL` at an in-network LLM (e.g. a self-hosted Ollama at `http://host.docker.internal:11434/v1`), or leave AI unconfigured. |
| Claude on a cloud platform | `ANTHROPIC_PLATFORM`, `ANTHROPIC_BASE_URL`, the `ANTHROPIC_FOUNDRY_*`, `ANTHROPIC_BEDROCK_*` or `CLOUD_ML_REGION` / `ANTHROPIC_VERTEX_PROJECT_ID` settings | A gateway, `<resource>.services.ai.azure.com`, `bedrock-runtime.<region>.amazonaws.com`, or Vertex AI (`aiplatform.googleapis.com` and Google OAuth for tokens) | Optional | Point `ANTHROPIC_BASE_URL` at an in-network gateway, or reach the cloud platform through a private endpoint. |
| Embeddings / semantic search | `EMBEDDING_BASE_URL`, `EMBEDDING_MODEL`, `OPENAI_API_KEY` | Embedding endpoint | Optional | Point at an in-network embedding server, or leave unset to disable semantic search. Falls back to `OPENAI_BASE_URL` when empty. |
| SSO login | OAuth/OIDC client credentials (Google / Microsoft / GitHub / generic, configured in admin settings) | Identity provider (`github.com` and `api.github.com` for public GitHub) | Optional | Use an in-network IdP, or use built-in password auth. |
| Basemaps | Admin Settings > Map basemap list (add provider keys for Mapbox / Stadia / MapTiler, or replace the defaults) | Tile CDN and basemap label glyphs (`tiles.openfreemap.org` by default) | Default-on | Ship offline / self-hosted basemap tiles and remove the OpenFreeMap/OpenStreetMap presets; a self-hosted vector style must also serve its own glyphs. Blank and raster basemaps label with the bundled fonts. Raster rendered from your own COGs needs no external basemap tiles. |
| CDN tile delivery | `CDN_BASE_URL` | CDN origin | Optional | Leave unset to serve tiles directly from the app. |
| Remote datasets / COGs / STAC | Per-dataset source URL (set when you register a remote source) | Wherever you register | User-driven | The API and worker fetch registered remote sources. Clients following STAC assets published by reference reach the original host directly. Uploads use the configured storage provider. Titiler reads remote rasters through the API and needs egress only to your object storage. The import page's STAC search also has the editor's browser load each result's thumbnail from the host the catalog names, only after the editor connects to that catalog and searches; the request carries no referrer and no GeoLens credentials, but the host sees the editor's IP address. If Titiler's traffic goes through a forward proxy, put the `REMOTE_RASTER_RELAY_BASE_URL` host in its `NO_PROXY`: the API refuses relay reads a proxy forwarded. |
| ArcGIS sign-in | None; a user signs in while adding an ArcGIS source | The portal the user names: `GET <portal>/sharing/rest/info` to find its token service, then one `generateToken` POST to that service (the portal host, a subdomain of it, or `*.arcgis.com`) | User-driven | Sent only when someone uses the ArcGIS sign-in form. The API makes both requests and refuses portals on private addresses, so the form can't reach an in-network portal. The password and token are not stored. |
| ArcGIS CLI browser sign-in | `--client-id` or `GEOLENS_ARCGIS_CLIENT_ID` on `geolens arcgis inventory` and `migrate` | The operator's browser opens `<portal>/sharing/rest/oauth2/authorize`, and the portal may send it on to the organization's identity provider (SAML or OpenID Connect); the CLI POSTs to `<portal>/sharing/rest/oauth2/token` to exchange the code and to renew the token. The browser returns to a listener on `127.0.0.1` | User-driven | Runs only on the operator's machine, and only when a client ID is given. The portal is the one `--portal-url` or the plan names, the same host the CLI already reads. Without a client ID the CLI signs in with a token or `generateToken` and opens no browser. |
| Database import | `DATABASE_SOURCES` | Each SQL Server the operator lists there, over TDS on the port given (1433 by default) | Optional | Empty by default, so GeoLens connects to no database but its own. The API and worker connect only to the servers listed; users pick a connection by name and never type a server. TDS isn't HTTP, so these connections bypass the service egress proxy and the SSRF address checks: the operator's list is the boundary. |
| Object storage (local) | `STORAGE_PROVIDER=local` | Server reads local files. Browser uses the GeoLens origin. | Default | Use this to avoid a separate storage host. |
| Object storage (S3 or MinIO) | `STORAGE_PROVIDER=s3`, `S3_ENDPOINT`, `S3_PUBLIC_ENDPOINT` | Server uses `S3_ENDPOINT` or the AWS endpoint for the region. Browser uploads and clients following published STAC thumbnails or authorized data links can reach the signing host even with `S3_PRESIGNED_DOWNLOADS=false`. Enabling that setting also redirects COG downloads. Signing uses `S3_PUBLIC_ENDPOINT` when set and otherwise the storage endpoint. | Optional | Set both endpoints to internal addresses. Include the bucket subdomain for virtual-hosted access, or use `S3_ADDRESSING_STYLE=path` with MinIO. |
| Object storage (Azure Blob) | `STORAGE_PROVIDER=azure`, `AZURE_STORAGE_CONNECTION_STRING` or `AZURE_STORAGE_ACCOUNT_URL` and account key | Server uses the Blob endpoint in the connection string or the account URL. Browser transfers go through GeoLens. The Azure provider supplies no presigned upload or download URLs. | Optional | Use an internal Blob endpoint and verify private DNS from the services that read storage, including raster readers. |
| EC2 instance profile (instance metadata) | `AWS_USE_INSTANCE_PROFILE=true` (when `STORAGE_PROVIDER=s3` or `BACKUP_S3_ENABLED=true`) | The instance metadata service at `169.254.169.254` | Optional | Off by default, and it does not enable or require IMDSv2 by itself: a failed token request can fall back to IMDSv1, whose plain GET returns the role's credentials, unless the instance sets `--http-tokens required`. The address is link-local, so the request never leaves the instance's link and needs no internet route: it works inside an air-gapped VPC, where only that instance's own metadata service answers. A container on EC2 also needs an IMDS hop limit of 2 and `--http-tokens required` (`aws ec2 modify-instance-metadata-options --instance-id <id> --http-put-response-hop-limit 2 --http-tokens required`). If `HTTP_PROXY` is set, add `169.254.169.254` to `NO_PROXY` so the SDK does not route the metadata request through the proxy. |
| Backup offsite upload | `BACKUP_S3_ENABLED` plus the shared `S3_ENDPOINT` / `S3_BUCKET` and either `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` or the optional `AWS_USE_INSTANCE_PROFILE=true` | S3-compatible endpoint | Optional | Default `false`; backups stay on the local `backup_data` volume with no egress. When staging has no files to keep, the service reads offsite staging archives to distinguish previous uploads from temporary files. With `AWS_USE_INSTANCE_PROFILE=true` and both S3_ keys unset, uploads and retention read the same instance role as object storage, through the metadata row above. For an offsite copy without internet, point `S3_ENDPOINT` at an in-network MinIO. |
| Email notifications (admin alerts) | `NOTIFICATIONS_ENABLED`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_ADDRESS`, plus at least one `NOTIFY_ON_*` event switch | SMTP server | Optional | Off by default: event alerts need `NOTIFICATIONS_ENABLED=true` and a `NOTIFY_ON_*` switch (all default off); the admin test-send needs only the toggle plus channel config. Use an in-network mail relay, or leave unset. |
| Verification emails (self-serve signup) | `SMTP_HOST` (plus the other `SMTP_*` vars) | SMTP server | Optional | Two triggers: registration sends when the admin "email verification required" setting is on and `SMTP_HOST` is set; the resend-verification endpoint sends for any unverified account whenever `SMTP_HOST` is set, without checking that setting. `NOTIFICATIONS_ENABLED` gates neither. Leave `SMTP_HOST` unset to keep all SMTP egress off. |
| Edge analytics script | `CSP_SCRIPT_SRC_EXTRA` | Script host the edge injects (Cloudflare Web Analytics: `https://static.cloudflareinsights.com`, which serves a versioned beacon path) | Optional | Empty by default, so the page policy allows no third-party script. Set it only when a Cloudflare-proxied deployment has Web Analytics on. |
| API reference pages | `ENVIRONMENT` (when unset, `LOG_JSON` decides) | The browser of anyone who opens `/api/docs` loads a script and a stylesheet from `cdn.jsdelivr.net` and an icon from `fastapi.tiangolo.com`. `/api/redoc` loads its script and icon from the same hosts, fonts from `fonts.googleapis.com` and `fonts.gstatic.com`, and a logo from `cdn.redoc.ly`. The server never contacts them | User-driven | Both pages are on by default. The browser contacts these hosts only when someone opens a reference page. Outside production, the OGC landing page links to Swagger UI at `/api/docs`. Set `ENVIRONMENT=production` to turn both pages off. That also marks the sign-in session cookie Secure, so serve GeoLens over HTTPS. Without internet the pages stay empty. `/api/openapi.json` still answers. |
| Reader theme logo | None; a registered branding extension returns `reader_theme.logo_url` | The https host the operator chooses for the logo; each reader's browser requests it on story and dashboard pages | Optional | Off without a branding extension. The request is the image fetch only, sent with no referrer and no GeoLens credentials or page data. Return no logo, or serve it from the app's own origin, to keep it in-network. |
| Story embeds and videos | None; Admin Settings > Network lists the approved hosts (`story_frame_hosts`, empty by default) | Each approved host, loaded by the reader's browser in a sandboxed iframe on story pages, sending this site's origin (no path) as the referrer; the server never fetches these addresses | Optional | Empty by default, so no story can frame another site and the page policy admits no other frame host. A framed page makes its own requests, for its scripts, images and video, which the sandbox and this site's policy do not limit, so approve only pages whose own requests you accept. |
| Feature popup images | None; the dataset's attribute values | The https host named in the value: when a popup shows a property whose value is an image URL, the viewer's browser loads it directly and the server never fetches it | User-driven | Loads only when someone opens a popup on a feature carrying such a value, and only for https hosts. The `popup_media_loading` setting (General tab) decides when: by default (`auto`) the viewer clicks a button naming the host first on public share links, embeds and when signed out, and signed-in people in the app load at once; `ask` always waits for the click and `always` never does. An image on GeoLens's own origin loads without a click, except `/api/` paths, which can redirect elsewhere and ask like other hosts, and a setting that can't be read, including after a failed refresh, counts as `ask`. The request carries no referrer and no GeoLens credentials, but the host sees the viewer's IP address. A video URL on another host is shown as a link only. The dataset's publisher controls the URLs, and an uploaded file can carry them. To keep it in-network, use image URLs on your network or restrict what viewers' browsers can reach. |
| Webhook notifications | `NOTIFICATIONS_ENABLED`, `NOTIFICATION_WEBHOOK_URL`, `NOTIFICATION_WEBHOOK_SECRET`, plus at least one `NOTIFY_ON_*` event switch | Webhook receiver (Slack / Teams / custom) | Optional | Off by default: event alerts need `NOTIFICATIONS_ENABLED=true` and a `NOTIFY_ON_*` switch (all default off); the admin test-send needs only the toggle plus channel config. Point at an in-network receiver, or leave unset. |

## Air-gap checklist

- Leave the AI, embedding, SSO, notification (`SMTP_*`, `NOTIFICATION_WEBHOOK_URL`), and `CDN_BASE_URL` vars unset.
- Keep `BACKUP_S3_ENABLED=false` (the default); backups then never leave the local `backup_data` volume.
- Prefer `STORAGE_PROVIDER=local`. For MinIO, set `S3_ENDPOINT` to the internal
  service and `S3_PUBLIC_ENDPOINT` to an internal origin reachable by browsers.
  With `S3_PRESIGNED_DOWNLOADS=false`, the COG download route streams through
  GeoLens. Direct uploads, published STAC thumbnails and authorized data links
  still use the signing host. Check it from each client network. For Azure,
  verify the configured Blob endpoint resolves privately from the services.
- Register only local datasets (uploaded files); skip remote COG/STAC sources.
- Leave the story embed and video host list (Admin Settings > Network) empty, or list only hosts on your network.
- Keep image URLs in dataset attribute values on your network, or restrict what viewers' browsers can reach; a popup loads them in the browser, even for an uploaded file.
- Replace the default basemap list (Admin Settings > Map) with self-hosted tiles; the OpenFreeMap/OpenStreetMap presets are enabled out of the box. A self-hosted vector style must name glyphs on your network; blank and raster basemaps use the bundled label fonts.
- Set `ENVIRONMENT=production` to turn off `/api/docs` and `/api/redoc`, whose scripts load from a public CDN.
- Set `GEOLENS_REPO_URL` to an internal Git mirror when running the installer
  or upgrading. The scripts then use the mirror's stable tags and skip
  the release lookup at `github.com/geolens-io/geolens/releases/latest`.
- Mirror the images in a private registry, including the base image for the
  database build.

Enforce the network boundary on both servers and clients. Record destination
hosts at both boundaries while uploading, downloading and opening a map with
a popup. Follow a published STAC thumbnail and an authorized data link too.
Check for unexpected public addresses, including redirects. Keep signed URL
queries and credentials out of these records.
