"""Reproduce the project's country subset of OurAirports (public domain)."""
import csv
import io
from pathlib import Path
from urllib.request import urlopen

REVISION = "f40eed21eb19af61b02a06d3b210300ab044ace8"
URL = f"https://raw.githubusercontent.com/davidmegginson/ourairports-data/{REVISION}/airports.csv"
FIELDS = ("iata_code", "ident", "name", "municipality", "iso_country", "type", "scheduled_service")
TARGET = Path(__file__).resolve().parents[1] / "config" / "airports.csv"

if __name__ == "__main__":
    with urlopen(URL, timeout=30) as response:
        rows = csv.DictReader(io.TextIOWrapper(response, encoding="utf-8"))
        selected = [
            {key: row[key] for key in FIELDS}
            for row in rows
            if row["iso_country"] in {"CN", "HK", "DE"} and row["iata_code"]
        ]
    with TARGET.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(sorted(selected, key=lambda row: (row["iso_country"], row["iata_code"])))
