#!/usr/bin/env python3
"""Copy a Malla SQLite database into PostgreSQL/TimescaleDB.

    python scripts/migrate_sqlite_to_postgres.py --sqlite meshtastic_history.db --url postgresql://malla:malla@127.0.0.1:5432/malla
    python scripts/migrate_sqlite_to_postgres.py --sqlite meshtastic_history.db --dry-run
"""

from malla.database.sqlite_to_postgres import main

if __name__ == "__main__":
    raise SystemExit(main())
