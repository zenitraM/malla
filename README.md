# Malla

Malla (_Mesh_, in Spanish) is an ([AI-built](./AI.md)) tool that logs Meshtastic packets from an MQTT broker into a SQLite database and exposes a web UI to get some interesting data insights from them.

## Running Instances
Check out some instances with running data from community MQTT servers:
- meshtastic.es (Spain): https://malla.meshtastic.es
- malla.ctmesh.org (Connecticut): https://malla.ctmesh.org
- meshmap.pro (Taiwan): https://meshmap.pro
- malla.motaba.net (Bulgaria): https://malla.motaba.net

## Features

### 🚀 Key Highlights

• **End-to-end capture** – Logs every packet from your Meshtastic MQTT broker straight into an optimised SQLite database.

• **Live dashboard** – Real-time counters for total / active nodes, packet rate, signal quality bars and network-health indicators (auto-refresh).

• **Packet browser** – Lightning-fast table with powerful filtering (time range, node, port, RSSI/SNR, type), pagination and one-click CSV export.

• **Node explorer** – Detailed hardware, role, battery and signal info for every node – searchable picker plus online/offline badges.

• **Node reach** – Per-node report of how far its packets get: audience per packet, adaptive quartile thresholds, gateway breakdown with hop depth, likely relays, a reach map and time-of-day trends.

• **Traceroutes** – Historical list view to inspect packet paths across the mesh network.

• **Map view** – Leaflet map with live node locations, RF-link overlays and role colour-coding.

• **Network graph** – Force-directed graph visualising multi-hop links and RF distances between nodes / gateways.

• **Toolbox** – Hop-analysis tables, gateway-compare matrix and "longest links" explorer for deep dives.

• **Analytics charts** – 7-day trends, RSSI distribution, top talkers, hop distribution and more (Plotly powered).

• **Single-source config** – One `config.yaml` (or `MALLA_*` env-vars) drives both the capture tool and the web UI.

• **One-command launch** – `malla-capture` and `malla-web` wrapper scripts get you up and running in seconds.

<!-- screenshots:start -->
![dashboard](.screenshots/dashboard.jpg)
![nodes](.screenshots/nodes.jpg)
![reach](.screenshots/reach.jpg)
![packets](.screenshots/packets.jpg)
![chat](.screenshots/chat.jpg)
![traceroutes](.screenshots/traceroutes.jpg)
![map](.screenshots/map.jpg)
![traceroute_graph](.screenshots/traceroute_graph.jpg)
![traceroute_graph_packet](.screenshots/traceroute_graph_packet.gif)
![hop_analysis](.screenshots/hop_analysis.jpg)
![gateway_compare](.screenshots/gateway_compare.jpg)
![longest_links](.screenshots/longest_links.jpg)
![line_of_sight](.screenshots/line_of_sight.jpg)
<!-- screenshots:end -->

## Prerequisites

- Python 3.13+
- Access to a Meshtastic MQTT broker
- Modern web browser with JavaScript enabled

## Installation

### Using Docker (Recommended)

The easiest way to run Malla is using Docker. Pre-built images are available from GitHub Container Registry:

1. **Copy the environment configuration:**
   ```bash
   cp env.example .env
   ```

2. **Edit the configuration:**
   ```bash
   $EDITOR .env  # Set your MQTT broker address and other settings
   ```

3. **Start the services:**
   ```bash
   docker-compose up -d
   ```

4. **View logs:**
   ```bash
   docker-compose logs -f
   ```

5. **Access the web UI:**
   - Open http://localhost:5008 in your browser

**PostgreSQL / TimescaleDB (optional):**
SQLite remains the default. To run capture and web against PostgreSQL 18 with TimescaleDB 2.32.3:

```bash
# .env
MALLA_DATABASE_BACKEND=postgres
MALLA_DATABASE_URL=postgresql://malla:malla@timescaledb:5432/malla

docker-compose --profile timescale up -d
```

`malla-capture` creates the schema on first start. Existing SQLite files are left unchanged.

To copy a stopped SQLite database into PostgreSQL:

```bash
malla-migrate-to-postgres --sqlite meshtastic_history.db --url postgresql://malla:malla@127.0.0.1:5432/malla
# inspect only:
malla-migrate-to-postgres --sqlite meshtastic_history.db --dry-run
```

The copy keeps packet ids, converts SQLite 0/1 flags to booleans, and writes `observed_at` from `timestamp` so Timescale can place each row in the right chunk. Non-numeric `mesh_packet_id` values are hashed to a stable integer and logged. If the destination already holds packets, pass `--replace` to truncate Malla tables first.

**Optional decoded history tables:**
`packet_history` stays the raw archive and the durable queue for optional decoded tables. An instance can additionally store receptions, telemetry, positions, traceroutes and MapReports. Each table has its own enable flag, TTL and node filter (`*_node_ids` allowlist or `*_name_regex`). Empty filters keep every node. Default decode is an async worker (`derived_decode_mode=background`). `live` and `both` remain available. After a migration or after turning a flag on, run `malla-backfill-derived`. Once a derived table holds rows, the UI reads that table for the matching views (location history and historical map windows from `position_fix`, telemetry charts from `telemetry_reading`, traceroute routes from `traceroute_hop`, reception/signal views from `packet_reception`, firmware from `map_report`). Empty derived tables keep the SQLite `packet_history` fallback. Official `/2/map/` reports are documented in [docs/map-report.md](docs/map-report.md).

**For development with local code changes:**
```bash
# Edit docker-compose.yml to uncomment the 'build: .' lines
# Then build and run:
docker-compose up --build -d
```

**Manual Docker run (advanced):**
```bash
# Run the capture service
docker run -d \
  --name malla-capture \
  -v malla_data:/app/data \
  -e MALLA_MQTT_BROKER_ADDRESS=your.mqtt.broker.address \
  ghcr.io/zenitram/malla:latest \
  /app/.venv/bin/malla-capture

# Run the web UI
docker run -d \
  --name malla-web \
  -p 5008:5008 \
  -v malla_data:/app/data \
  ghcr.io/zenitram/malla:latest
```

### Using uv

You can also install and run Malla directly using [uv](https://docs.astral.sh/uv/):
1. **Clone or download** the project files to your preferred directory
   ```bash
   git clone https://github.com/zenitraM/malla.git
   cd malla
   ```

2. **Install uv** if you don't have it installed yet:
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

3. **Create a configuration file** by copying the sample file:
   ```bash
   cp config.sample.yaml config.yaml
   $EDITOR config.yaml  # tweak values as desired
   ```

4. **Start it** with `uv run` in the project directory, which should pull the required dependencies.
   ```bash
   # Start the web UI
   uv run malla-web

   # Start the MQTT capture tool
   uv run malla-capture
   ```

### Using Nix
The project also comes with a Nix flake and a devshell - if you have Nix installed or run NixOS it will set up
`uv` for you together with the exact system dependencies that run on CI (Playwright, etc.):

```bash
nix develop --command uv run malla-web
nix develop --command uv run malla-capture
```

## Quick Start

The system consists of two components that work together:

### 1. MQTT Data Capture

This tool connects to your Meshtastic MQTT broker and captures all mesh packets to a SQLite database. You will need to configure the MQTT broker address in the `config.yaml` file (or set the `MALLA_MQTT_BROKER_ADDRESS` environment variable) before starting it. See [Configuration Options](#configuration-options) for the entire set of settings.

```yaml
mqtt_broker_address: "your.mqtt.broker.address"
```

You can use this tool with your own MQTT broker that you've got your own nodes connected to, or with a public broker if you've got permission to do so.

**Start the capture tool:**
```bash
uv run malla-capture
```

### 2. Web UI

The web interface for browsing and analyzing the captured data.

**Start the web UI:**
```bash
uv run malla-web
```

**Access the web interface:**
- Local: http://localhost:5008

## Running Both Tools Together

For a complete monitoring setup, run both tools simultaneously:

**Terminal 1 - Data Capture:**
```bash
export MALLA_MQTT_BROKER_ADDRESS="127.0.0.1"  # Replace with your broker
./malla-capture
```

**Terminal 2 - Web UI:**
```bash
./malla-web
```

Both tools use the same SQLite database concurrently using thread-safe connections.

## Database Schema and Migrations

`malla-capture` owns the SQLite schema. On startup it applies every pending
migration from `malla.migrations` and records progress in the `malla_meta` table.
Each migration is tagged with the phase in which it may run:

| Phase | What it does | When it runs |
| --- | --- | --- |
| `schema` | tables and columns (cheap DDL) | before the daemon connects, so the ingest path can always write |
| `blocking` | write-locking DDL (index builds) | after connecting; incoming packets queue in memory and are replayed when the migration finishes, so none are lost |
| `derived` | data work over stored rows (backfills, bounded `ANALYZE`) | in the background while packets are ingested |

The web UI never runs the schema/blocking phases on a populated database; on
boot it runs only the cheap DERIVED planner-stats bootstrap (creating
`malla_meta`/`sqlite_stat1` on a fresh DB), checks which required tables are
present, and serves an actionable 503 with bootstrap instructions while any
are missing. **Start `malla-capture` once (or run `malla-migrate`) before
expecting the web UI to serve data**: schema, indexes and the derived rollups
are created there, and against a partially-migrated database the web UI's
preflight reports exactly what is absent.

Migrations can be inspected or applied without starting MQTT:

```bash
uv run malla-migrate --list                             # applied vs pending
uv run malla-migrate --dry-run                          # what would run
uv run malla-migrate --phase derived                    # a single phase
uv run malla-migrate --forget primary_channel_backfill   # force one to run again
```

Every migration is idempotent: a crash between the work and writing its progress
marker simply repeats the migration on the next start.

## Docker Configuration

When using Docker, configuration is handled through environment variables defined in your `.env` file:

### Production Deployment with Gunicorn

For production deployments, Malla supports running with Gunicorn, a production-ready WSGI server that provides better performance and stability than Flask's development server.

**Option 1: Using environment variable (recommended)**
```bash
# In your .env file:
MALLA_WEB_COMMAND=/app/.venv/bin/malla-web-gunicorn
```

**Option 2: Using the production override file**
```bash
docker-compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

**Option 3: Direct script execution**
```bash
# For local development with uv:
uv run malla-web-gunicorn

# Or using the executable script:
./malla-web-gunicorn
```

The Gunicorn configuration automatically:
- Uses multiple worker processes based on CPU cores
- Enables proper logging and monitoring
- Configures appropriate timeouts and connection limits
- Provides better concurrent request handling

**Benefits of Gunicorn over Flask dev server:**
- Production-ready with proper process management
- Better performance under load
- Automatic worker process recycling
- Proper signal handling for graceful shutdowns
- Enhanced logging and monitoring capabilities

### Environment File Setup
1. **Copy the example:**
   ```bash
   cp env.example .env
   ```

2. **Configure your settings:**
   ```bash
   # Required: Set your MQTT broker address
   MALLA_MQTT_BROKER_ADDRESS=your.mqtt.broker.address

   # Optional: Customize other settings
   MALLA_NAME=My Malla Instance
   MALLA_WEB_PORT=5008
   MALLA_SECRET_KEY=your-production-secret-key
   ```

### Key Configuration Options
- `MALLA_MQTT_BROKER_ADDRESS`: Your MQTT broker IP/hostname (**required**)
- `MALLA_MQTT_PORT`: MQTT broker port (default: 1883)
- `MALLA_MQTT_USERNAME`/`MALLA_MQTT_PASSWORD`: MQTT authentication (optional)
- `MALLA_WEB_PORT`: Port to expose the web UI (default: 5008)
- `MALLA_NAME`: Display name in the web interface

### Data Persistence
Data is automatically stored in a Docker volume (`malla_data`) and persists across container restarts. No manual volume setup is required when using `docker-compose`.

## Configuration Options

### YAML configuration file *(recommended)*

Malla will automatically look for a file named `config.yaml` in the **current
working directory** when it starts.  You can point to an alternative file by
setting the `MALLA_CONFIG_FILE` environment variable.

If the file is not found, all built-in defaults are used (see
`config.sample.yaml`).

Copy the sample file and customise it:

```bash
cp config.sample.yaml config.yaml
$EDITOR config.yaml  # tweak values as required
```

The file is **git-ignored** so you will never accidentally commit secrets such
as your `secret_key`.

The following keys are recognised:

| YAML key        | Type   | Default                                  | Description                                   | Env-var override |
| --------------- | ------ | ---------------------------------------- | --------------------------------------------- | ---------------- |
| `name`          | str    | `"Malla"`                                | Display name shown in the navigation bar.     | `MALLA_NAME` |
| `home_markdown` | str    | `""`                                     | Markdown rendered on the dashboard homepage.  | `MALLA_HOME_MARKDOWN` |
| `secret_key`    | str    | `"dev-secret-key-change-in-production"` | Flask session secret key (change in prod!). (currently unused)   | `MALLA_SECRET_KEY` |
| `database_file` | str    | `"meshtastic_history.db"`                | SQLite database file location.                | `MALLA_DATABASE_FILE` |
| `host`          | str    | `"0.0.0.0"`                              | Interface to bind the web server to.          | `MALLA_HOST` |
| `port`          | int    | `5008`                                   | TCP port for the web server.                  | `MALLA_PORT` |
| `debug`         | bool   | `false`                                  | Run Flask in debug mode (unsafe for prod!).   | `MALLA_DEBUG` |
| `log_level`     | str    | `"INFO"`                                 | Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL). Packet contents are logged at DEBUG. | `MALLA_LOG_LEVEL` |
| `log_file`      | str    | `""`                                     | Optional rotating log file. Empty logs to stdout only. When set, the file rotates at 10 MiB and keeps 5 backups. | `MALLA_LOG_FILE` |
| `mqtt_broker_address` | str | `"127.0.0.1"`                      | MQTT broker hostname or IP address.           | `MALLA_MQTT_BROKER_ADDRESS` |
| `mqtt_port`     | int    | `1883`                                   | MQTT broker port.                              | `MALLA_MQTT_PORT` |
| `mqtt_username` | str    | `""`                                     | MQTT broker username (optional).               | `MALLA_MQTT_USERNAME` |
| `mqtt_password` | str    | `""`                                     | MQTT broker password (optional).               | `MALLA_MQTT_PASSWORD` |
| `mqtt_topic_prefix` | str | `"msh"`                                 | MQTT topic prefix for Meshtastic messages.    | `MALLA_MQTT_TOPIC_PREFIX` |
| `mqtt_topic_suffix` | str | `"/+/+/+/#"`                           | MQTT topic suffix pattern.                     | `MALLA_MQTT_TOPIC_SUFFIX` |
| `mqtt_client_id`    | str | `""`                                     | MQTT client ID. Leave empty for a randomly generated ID (recommended). | `MALLA_MQTT_CLIENT_ID` |
| `default_channel_key` | str | `"1PG7OiApB1nwvP+rz05pAQ=="`         | Default channel key(s) for decryption (base64). Supports comma-separated list of keys - each will be tried in order until successful. | `MALLA_DEFAULT_CHANNEL_KEY` |
| `data_retention_hours` | int | `0`                                     | Number of hours after which to delete old data (0 = never delete). Automatically cleans up packet_history and node_info records older than specified hours. | `MALLA_DATA_RETENTION_HOURS` |
| `store_packet_reception` | bool | `false` | Store decoded gateway receptions without payload blobs. | `MALLA_STORE_PACKET_RECEPTION` |
| `store_telemetry` | bool | `false` | Store every decoded telemetry field. | `MALLA_STORE_TELEMETRY` |
| `store_position` | bool | `false` | Store every decoded position, including opted-in MapReport locations. | `MALLA_STORE_POSITION` |
| `store_traceroute` | bool | `false` | Store decoded traceroute hops. | `MALLA_STORE_TRACEROUTE` |
| `store_map_report` | bool | `false` | Store decoded `/2/map/` MapReports, including firmware. | `MALLA_STORE_MAP_REPORT` |
| `derived_decode_mode` | str | `"background"` | `background` (worker), `live` or `both`. | `MALLA_DERIVED_DECODE_MODE` |
| `derived_backfill_batch` | int | `2000` | packet_history rows decoded per worker chunk (clamped to 50–5000). | `MALLA_DERIVED_BACKFILL_BATCH` |
| `trusted_proxy_ips` | str | `null`                              | Comma-separated IPs of trusted reverse proxies. Malla only trusts the configured client-IP header from these exact peers. When running via Gunicorn, these same IPs are passed to `forwarded_allow_ips` so only those peers can forward headers. | `MALLA_TRUSTED_PROXY_IPS` |
| `trusted_proxy_client_ip_header` | str | `"X-Forwarded-For"`         | Header used to derive the real client IP from a trusted proxy. Recommended for Anubis: `X-Real-IP`. | `MALLA_TRUSTED_PROXY_CLIENT_IP_HEADER` |
| `otlp_endpoint` | str    | `null`                              | OpenTelemetry endpoint for sending traces (e.g. `http://localhost:4317`). | `MALLA_OTLP_ENDPOINT` |
| `gunicorn_workers` | int | `null` | Number of Gunicorn worker processes. `null` means auto-detect based on CPU cores. | `MALLA_GUNICORN_WORKERS` |
| `gunicorn_threads` | int | `1` | Number of threads per Gunicorn worker. Increase this for better concurrency, especially on I/O bound tasks. | `MALLA_GUNICORN_THREADS` |

Environment variables **always override** values coming from YAML file.

When `trusted_proxy_ips` is set, Malla rewrites `REMOTE_ADDR` from
`trusted_proxy_client_ip_header`, but only when the immediate peer is one of
those trusted proxy IPs. This is the recommended setup for Anubis using
`X-Real-IP`. `ProxyFix` is still used for forwarded protocol handling. If you
run via `malla-web-gunicorn`, the same exact IPs are also passed to Gunicorn's
`forwarded_allow_ips` so forwarded headers are only accepted from those peers.
When not using Gunicorn, no additional server-level proxy trust is opened.

### Data Cleanup

Malla includes an automatic data cleanup feature to help manage database size over time. When enabled, it will:

1. Delete packet_history records older than the specified number of hours
2. Delete node_info records for nodes that haven't been seen recently and have no packets in the packet_history table
3. Repeat the cleanup process every hour in the background

To enable data cleanup, set the `data_retention_hours` configuration parameter to a positive value:

```yaml
# Keep data for 7 days (168 hours)
data_retention_hours: 168
```

Or via environment variable:
```bash
export MALLA_DATA_RETENTION_HOURS=168
```

Set to `0` (default) to disable cleanup completely.

## Embedding the Map

The map view can be embedded in other websites or used in a narrower width by collapsing the sidebar by default. This is particularly useful when you want to showcase your mesh network on your website or integrate it into other pages.

### URL Parameter

Add `?sidebar-collapsed=true` or `?sidebar-collapsed=1` to the map URL to collapse the sidebar by default:

```
https://your-malla-instance.com/map?sidebar-collapsed=true
```

The sidebar can still be expanded by users clicking the toggle button, giving them access to filters, statistics, and controls when needed.

### Embedding Example

```html
<iframe 
    src="https://your-malla-instance.com/map?sidebar-collapsed=true" 
    width="100%" 
    height="600" 
    frameborder="0"
    style="border: 0;">
</iframe>
```

This approach maximizes the visible map area while keeping full functionality accessible through the expandable sidebar.

## Internal API

The web UI talks to the backend over a versioned internal JSON API under `/api/v1`. It is undocumented by design and is not a public or stable contract; it exists to serve the UI and evolves with it. A machine-readable OpenAPI schema is served at [`/api/v1/openapi.json`](http://localhost:5008/api/v1/openapi.json) for internal tooling.

## Contributing

Feel free to submit issues, feature requests, or pull requests to improve Malla!

## License

This project is licensed under the [MIT](LICENSE) license.
