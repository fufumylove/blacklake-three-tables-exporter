"""Build a read-only lookup from an explicitly downloaded DB-IP City Lite CSV.gz.

Data: https://db-ip.com/db/download/ip-to-city-lite (CC BY 4.0).
The report must retain its DB-IP attribution. No visitor data enters this database.
"""
from __future__ import annotations
import argparse
import csv
import gzip
import hashlib
import ipaddress
import json
import os
import sqlite3
from pathlib import Path


def build(source: Path, destination: Path, *, expected_sha1: str, release: str) -> dict:
    if destination.exists():
        raise ValueError('Destination exists; build a new version before switching.')
    checksum = hashlib.sha1()
    with gzip.open(source, 'rb') as stream:
        while chunk := stream.read(1024 * 1024):
            checksum.update(chunk)
    digest = checksum.hexdigest()
    if digest != expected_sha1:
        raise ValueError('Downloaded database checksum does not match the provider.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix('.building')
    if temporary.exists():
        raise ValueError('Unfinished build exists; inspect it before retrying.')
    count = 0
    try:
        with sqlite3.connect(temporary) as db:
            db.execute('PRAGMA journal_mode=OFF')
            db.execute('PRAGMA synchronous=OFF')
            db.execute('CREATE TABLE ranges (family INTEGER NOT NULL, start BLOB NOT NULL, end BLOB NOT NULL, country TEXT NOT NULL, region TEXT NOT NULL, city TEXT NOT NULL, PRIMARY KEY(family,start)) WITHOUT ROWID')
            previous = {}
            batch = []
            with gzip.open(source, 'rt', encoding='utf-8', newline='') as stream:
                for row in csv.reader(stream):
                    if len(row) != 8:
                        raise ValueError('Unexpected provider CSV shape')
                    first, last = ipaddress.ip_address(row[0]), ipaddress.ip_address(row[1])
                    if first.version != last.version or int(first) > int(last) or int(first) <= previous.get(first.version, -1):
                        raise ValueError('Unordered or overlapping IP range')
                    if len(row[3]) != 2 or any(len(value) > 160 for value in row[4:6]):
                        raise ValueError('Invalid place field')
                    previous[first.version] = int(last)
                    batch.append((first.version, first.packed, last.packed, row[3], row[4], row[5]))
                    count += 1
                    if len(batch) == 10000:
                        db.executemany('INSERT INTO ranges VALUES (?,?,?,?,?,?)', batch)
                        batch.clear()
                db.executemany('INSERT INTO ranges VALUES (?,?,?,?,?,?)', batch)
            meta = dict(provider='DB-IP City Lite', release=release, license='CC BY 4.0',
                        url='https://db-ip.com', source_sha1=digest, records=count)
            db.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.executemany('INSERT INTO metadata VALUES (?,?)', [(key,str(value)) for key,value in meta.items()])
            db.commit()
            if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('Database integrity failed')
        os.replace(temporary, destination)
        return meta
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--sha1', required=True)
    parser.add_argument('--release', required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.source, args.destination, expected_sha1=args.sha1, release=args.release)))
