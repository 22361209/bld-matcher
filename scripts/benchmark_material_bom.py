"""Measure BOM data preparation on a deterministic, disposable dataset."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import statistics
import tempfile
from pathlib import Path
from time import perf_counter

from app.database import connect
from app.modules.materials.bom_common import ASSEMBLY, PLATE, STAMP, link_id
from app.modules.materials.bom_query import MaterialBOM


def _seed(db: sqlite3.Connection, assemblies: int) -> None:
    timestamp = "2026-01-01 00:00:00"
    sheets = [f"SPHC/3×{300 + i}×1200" for i in range(20)]
    children = [f"KA-{i:05d}" for i in range(assemblies * 2)]
    parents = [f"W-{i:05d}" for i in range(assemblies)]
    db.executemany("""INSERT INTO bom_parts(code,kind,name,grade,thickness,width,length,updated_at)
                      VALUES (?,?,'板料','SPHC',3,?,1200,?)""",
                   [(s, PLATE, 300 + i, timestamp) for i, s in enumerate(sheets)])
    db.executemany("""INSERT INTO bom_parts(code,kind,name,plate,pieces,updated_at)
                      VALUES (?,?,'主板',?,4,?)""",
                   [(c, STAMP, sheets[i % len(sheets)], timestamp) for i, c in enumerate(children)])
    db.executemany("INSERT INTO bom_parts(code,kind,name,updated_at) VALUES (?,?,'总成',?)",
                   [(p, ASSEMBLY, timestamp) for p in parents])
    pairs = [(p, children[(2 * i + j) % len(children)]) for i, p in enumerate(parents) for j in range(6)]
    db.executemany("""INSERT INTO material_items(sync_id,model,code,pieces,thickness,width,length,created_at,updated_at)
                      VALUES (?,?,?,4,3,?,1200,?,?)""",
                   [(f"src-{i}", p, c, 300 + int(c[3:]) % len(sheets), timestamp, timestamp)
                    for i, (p, c) in enumerate(pairs)])
    db.executemany("INSERT INTO bom_links VALUES (?,?,?,2,?,?,?)",
                   [(link_id(p, c), p, c, int(i % 9 != 0), f"src-{i}", timestamp)
                    for i, (p, c) in enumerate(pairs)])
    db.commit()


def benchmark(assemblies: int, rounds: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="bld-bom-benchmark-") as folder, connect(Path(folder) / "test.db") as db:
        _seed(db, assemblies)
        measurements = {}
        for view in ("tree", "library"):
            times = []
            first_digest = None
            for iteration in range(rounds + 1):
                start = perf_counter()
                graph = MaterialBOM(db)
                result = graph.page("", "active", 1, view, "")
                revisions = ([graph.delete_revision(p["code"]) for p in result["groups"] if p["deletable"]]
                             if view == "library" else [])
                elapsed = (perf_counter() - start) * 1000
                payload = [result["total"], result["groups"], result["column_filter_options"], revisions]
                digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
                if not iteration:
                    first_digest = digest
                else:
                    if digest != first_digest:
                        raise RuntimeError("The BOM changed during measurement.")
                    times.append(elapsed)
            measurements[view] = {"median_ms": round(statistics.median(times), 3), "sha256": first_digest}
    return {"assemblies": assemblies, "parts": assemblies * 3 + 20, "links": assemblies * 6,
            "rounds": rounds, "measurements": measurements}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assemblies", type=int, default=600)
    parser.add_argument("--rounds", type=int, default=9)
    args = parser.parse_args()
    if args.assemblies < 3 or args.rounds < 1:
        parser.error("Use at least 3 assemblies and 1 round.")
    print(json.dumps(benchmark(args.assemblies, args.rounds), indent=2))
