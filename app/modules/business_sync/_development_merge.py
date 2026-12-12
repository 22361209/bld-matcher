"""Compare the confirmed scope of each branch with the result of additive sync."""
from __future__ import annotations

from ._development_documents import link_key


def row_index(kind: str, rows: list[dict]) -> dict:
    return {(link_key(row) if kind == "links" else row["id"]): row for row in rows}


def _scope(index: dict, branch_id: str) -> dict:
    components = {k: v for k, v in index["components"].items()
                  if v["branch_id"] == branch_id and not v["archived"]}
    tasks = {v["task_id"]: index["tasks"][v["task_id"]] for v in components.values()}
    operations = {k: v for k, v in index["operations"].items() if v["task_id"] in tasks and not v["archived"]}
    targets = {("branch", branch_id), ("project", index["branches"][branch_id]["project_id"])}
    targets.update(("task", key) for key in tasks)
    targets.update(("operation", key) for key in operations)
    links = {k: v["revision_id"] for k, v in index["links"].items()
             if (v["target_type"], v["target_id"]) in targets}
    documents = {k[3]: index["documents"][k[3]] for k in links}
    suppliers = {v["supplier_id"]: index["suppliers"][v["supplier_id"]] for v in tasks.values() if v["supplier_id"]}
    return dict(components=components, tasks=tasks, operations=operations, links=links,
                documents=documents, suppliers=suppliers)


def stale_confirmations(local: dict, incoming: dict) -> dict[str, str]:
    kinds = ("branches", "components", "tasks", "operations", "links", "documents", "suppliers")
    old = {k: row_index(k, local[k]) for k in kinds}
    new = {k: row_index(k, incoming[k]) for k in kinds}
    merged = {k: old[k] | new[k] for k in kinds}
    stale = {}
    for identifier, branch in merged["branches"].items():
        if not branch["confirmed_by"]:
            continue
        source = new if identifier in new["branches"] else old
        if _scope(source, identifier) != _scope(merged, identifier):
            stale[identifier] = branch["code"]
    return stale
