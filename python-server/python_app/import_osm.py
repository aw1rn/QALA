"""Астана нысандарын OpenStreetMap-тан жүктеу (демо-деректерді нақты деректерге ауыстыру).

    python python_app/import_osm.py            # Overpass API-ден жүктеп, data/qala.db-ге жазу
    python python_app/import_osm.py file.json  # алдын ала сақталған Overpass JSON-нан

Мектептер, балабақшалар, емханалар, дәріханалар, саябақтар және ХҚКО жаңартылады.
Әкімші қолмен қосқан нысандар өзгермейді.
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import qala_system as qs  # noqa: E402
import server  # noqa: E402


def main() -> None:
    server.bootstrap()
    if len(sys.argv) > 1:
        data = json.loads(Path(sys.argv[1]).read_text("utf-8"))
    else:
        print("Overpass API-ден жүктелуде (1–2 минут)…")
        data = qs.fetch_overpass()
    objects = qs.parse_overpass(data)
    db = qs.SystemDB(server.DB_PATH, threading.Lock())
    conn = db.connect()
    try:
        counts = qs.import_osm_objects(conn, objects)
    finally:
        conn.close()
    print(f"Жүктелді: {len(objects)} нысан → {counts}")


if __name__ == "__main__":
    main()
