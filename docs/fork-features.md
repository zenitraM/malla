# Malla-Forks mit Mehrwert

Stand: 27. Dezember 2026. Vergleich gegen `zenitraM/malla` `main` (`69c2c00`) und den Branch `timescale-postgres`.

Keiner der geprüften Forks ersetzt den Timescale-/Dual-Backend-Umbau. Die brauchbaren Stücke sind einzelne Patches. Alle genannten Forks sind MIT; Übernahme nur mit Attribution.

## Datenbankstand der Forks

| Fork | Vor / hinter main | Datenbank | Timescale | SQLite-Kopie |
| --- | --- | --- | --- | --- |
| [SirGCMHatoRey/malla](https://github.com/SirGCMHatoRey/malla) | 23 / 2 | SQLite | nein | nein |
| [norman67cz/malla](https://github.com/norman67cz/malla) | 177 / 122 | SQLite oder Postgres, Laufzeit-SQL-Rewrite | nein | ja, generisch |
| [SMLunchen/malla](https://github.com/SMLunchen/malla) | 11 / 83 | SQLite | nein | nein |
| [tnmesh/malla](https://github.com/tnmesh/malla) | 65 / 131 | SQLite | nein | nein |
| [n30nex/malla](https://github.com/n30nex/malla) | 10 / 125 | nur Postgres | nein | nein |
| [RootPathFinder/malla](https://github.com/RootPathFinder/malla) | 628 / 124 | SQLite | nein | nein |

`norman67cz` übersetzt SQLite-SQL zur Laufzeit nach Postgres. `n30nex` hat SQLite entfernt. Dieser Branch behält SQLite als Default, spricht Postgres über eine Dialect-Schicht an und nutzt Timescale für `packet_history`.

## Übernehmenswerte Features

### Zuerst prüfen

**SMLunchen: ungültige GPS-Fixes verwerfen.**  
`is_valid_position` lehnt fehlende Koordinaten, Null Island und Werte außerhalb ±90/±180 ab. Aktuelles Malla filtert auf der Karte nur exakt `0,0`. Nahe-Null-Positionen können weiter als falsche Longest Links erscheinen.

**SMLunchen: `primary_channel` nur aus Broadcast-NODEINFO.**  
Unicast-NODEINFO auf einem Zweitkanal darf den Primärkanal nicht überschreiben. Darauf baut das Dashboard-Widget für Nodes, deren Primärkanal kein Standard-Modem-Preset ist.

**SirGCMHatoRey: Compose-Variablen.**  
`docker-compose.yml` sollte `MALLA_HOME_MARKDOWN` und `MALLA_DATA_RETENTION_HOURS` an die Container weiterreichen. Ohne diese Weitergabe greift Retention per `.env` im Compose-Betrieb nicht.

### Mittlerer Nutzen

**norman67cz: Firmware aus MAP_REPORT.**  
Speichert `firmware_version` und erlaubt Filter wie „älter als 2.6“. Upstream zeigt Firmware in der Node-Karte, Capture speichert sie derzeit nicht.

**norman67cz: mehrere MQTT-Quellen.**  
Ein Capture-Prozess für mehrere Broker, Quellenfilter, Overlap-Analyse, Replay-Dedupe und ein Empfangslimit pro `mesh_packet_id`.

**norman67cz: NeighborInfo auf Karte und Node-Seite.**  
Dekodierte Nachbarn als eigene Kartenebene. Upstream dekodiert NeighborInfo nur in der Paketansicht.

**norman67cz: Erdkrümmung in Line of Sight.**  
Das LOS-Profil rechnet den Erdbauch in Metern ein. Upstream nutzt nur die Haversine-Distanz.

**n30nex: Prometheus `/metrics`.**  
Capture auf Port 9100, Web auf `/metrics`: Pakete, Parse-/Decrypt-Fehler, Consumer-Lag, Query-Dauer.

**n30nex: `ignored_node_ids`.**  
Capture verwirft Pakete ausgewählter Node-IDs, bevor sie in die Datenbank gehen.

### Geringer Nutzen

- SirGCMHatoRey: Spalte First Seen, MQTT-Region auf dem Dashboard, Favicon, Dashboard-Feinschliff
- norman67cz / n30nex: Live-Paketlog bzw. Live-Traffic-Karte
- n30nex: Cache für Longest Links und letzte Telemetrie
- tnmesh: Infrastruktur-Flags, Regionsfilter, Gateway-Filter, Spalte für direkte Verbindungen

## Liegen lassen

- Dual-Backend von `norman67cz` per Laufzeit-Rewrite
- Postgres-only-Umbau von `n30nex` ohne SQLite und ohne Timescale
- BTS-Layer, Wiki und tschechisch/slowakische Übersetzung von `norman67cz`
- Branding und Compose-Kosmetik von `tnmesh`
- Admin-, Battery-, Bot- und Detection-Ausbau von `RootPathFinder`, solange SQLite und unbegrenztes `app.log` bleiben

## Empfohlene Reihenfolge

1. GPS-Validierung und Broadcast-`primary_channel` aus SMLunchen
2. Compose-Weitergabe von Retention und Home-Markdown aus SirGCMHatoRey
3. Firmware aus MAP_REPORT und LOS-Erdkrümmung aus norman67cz
4. `/metrics` und `ignored_node_ids` aus n30nex, falls Betrieb und Monitoring das brauchen
