# MapReport und `/map/`-Topics

Stand: 27. Dezember 2026. Gemessen auf dem Analyse-Host an SQLite `meshtastic_history.db` und am Timescale-Kopiebestand.

## Offizielles Format

Meshtastic veröffentlicht Map Reports unverschlüsselt auf `{root}/2/map/`. Die Payload ist ein `ServiceEnvelope` mit `MeshPacket.portnum = MAP_REPORT_APP` (73). Der Payload darin ist `meshtastic.MapReport` aus `mqtt_pb2`, nicht aus `mesh_pb2`.

Felder: long/short name, role, hw_model, firmware_version, region, modem_preset, has_default_channel, latitude_i, longitude_i, altitude, position_precision, num_online_local_nodes, has_opted_report_location.

## Bisherige Lücke

Capture überspringt nur Topics mit `/json/`. `/2/map/` wurde als `ServiceEnvelope` gelesen und in `packet_history` gespeichert. Der Handler hat den Report nur geloggt. `node_info`, `node_latest_position` und die Karte lasen nur `NODEINFO_APP` und `POSITION_APP`.

Die Paketdetailseite konnte `MapReport` über `mqtt_pb2` anzeigen.

## Messwerte vom Analyse-Host

Timescale-Kopie, Topics mit `/map`:

| Topic-Form | Zeilen | parse ok | Port 73 |
| --- | ---: | ---: | ---: |
| `…/2/map/` | 22 572 | 22 207 | 22 207 |
| `…/2/map/` plus Suffix oder Extra-Segment | 7 917 | 146 | 146 |
| verdoppelt `…/2/map/2/map/…` | 6 852 | 2 284 | 2 284 |

Letzte 50 000 SQLite-Zeilen: 1 987 erfolgreiche Reports auf `public/msh/EU_868/2/map/`.

Payload-Stichprobe:

| Topic | Bytes | Kopf | Bedeutung |
| --- | ---: | --- | --- |
| `public/msh/EU_868/2/map/` | 111 | `0a56…` | Protobuf-`ServiceEnvelope` |
| `public/msh/EU_868/2/map/2/map/` | 98 | `0a4b…` | dasselbe Protobuf, Topic verdoppelt |
| `public/msh/EU_868/2/map/!5f131014` | 217 | `7b22` = `{"` | JSON, kein Envelope |
| `public/msh/EU_868/2/map/acltest-8q99vf` | 20 | `7b22` = `{"` | JSON-Probe |

## Verschachtelte Topics und Multi-Broker

Mehrere Broker bzw. Prefixe liegen parallel vor: `public/`, `lma/`, `aperture/`, blankes `msh/`. Das sind eigene, wohlgeformte Topics.

Die kaputt verschachtelten Pfade sind ein anderes Muster: derselbe Meshtastic-Pfad wird an sich selbst gehängt, zwei- und dreifach, immer vom Gateway `!bd4fa62c`:

- `public/msh/EU_868/2/e/MediumFast/msh/EU_868/2/e/MediumFast/!bd4fa62c`
- `public/msh/EU_868/2/e/MediumFast/…` dreifach
- analog `…/2/map/2/map/`

Das entsteht, wenn ein Republisher den bereits vollständigen Topic als Rest hinter einen Root setzt. Mehrere Broker allein erzeugen doppelte Empfänge auf demselben Topic, keine verdoppelten Pfadsegmente.

## Umbau mit den optionalen Hypertables

Wenn die Instanz `store_map_report` einschaltet, liest der Async-Worker jede dekodierte `MAP_REPORT_APP`-Zeile aus `packet_history` und schreibt sie nach `map_report`. Dieselbe Node-Filterregel gilt wie bei den anderen Ableitungen: Allowlist auf Node-Id oder Regex, geprüft einzeln gegen hex_id, long_name und short_name. Nach einer Migration oder nach dem Einschalten des Flags füllt `malla-backfill-derived` den Bestand.

Zusätzlich, unabhängig von den Ableitungs-Flags:

- Capture übernimmt long/short name, Hardware und Rolle aus dem MapReport nach `node_info`.
- Die Karte, Node-Reach und Traceroute lesen `node_latest_position`. Der Rollup nimmt jetzt auch Port 73, sofern `has_opted_report_location` gesetzt ist und Koordinaten vorhanden sind.
- Historische Kartenfenster und die Standortshistorie eines Knotens lesen dieselben beiden Ports, solange `position_fix` noch leer ist.

Wenn die Hypertables aktiv sind:

- Wenn `store_position` an ist und `has_opted_report_location` gesetzt ist, landet die gemeldete Position in `position_fix` mit `source = map_report`.
- Sobald `position_fix` Zeilen hat, lesen Standortshistorie, historische Kartenfenster und die Positionsstatistik diese Tabelle, inklusive der opt-in MapReport-Fixes.
- Firmware bleibt in `map_report.firmware_version` und erscheint in den Knotendetails, sobald `map_report` Zeilen hat.
- JSON-Topics unter `/map/<suffix>` bleiben Parse-Fehler in `packet_history` und erzeugen keine `map_report`-Zeile.

`packet_history` bleibt das Roharchiv. Die neuen Tabellen sind per Flag aus, bis die Instanz sie einschaltet.
