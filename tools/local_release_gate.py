"""Conservative evidence for recreating BLD without changing existing data."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing
from typing import Callable

from tools import backup_local_runtime as backup
from tools import local_cost_cutover as desktop


def require(condition: object, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def check_actions() -> None:
    """In the pinned candidate with read-only bind mounts. No init or migration report."""
    from app import config
    from app.database import SCHEMA
    from app.migrations import MIGRATIONS
    from app.product_image_migration import migrate_product_images

    db = config.DB_PATH
    require(db.is_file(), "数据库缺失")
    with db.open("rb") as stream:
        header = stream.read(20)
    require(header[18:20] == b"\x02\x02", "启动需要切换数据库日志模式")
    require(config.PRODUCT_IMAGE_THUMB_DIR.is_dir() and not config.PRODUCT_IMAGE_MIGRATION_MARKER.exists(),
            "图片目录或迁移状态异常")
    with tempfile.TemporaryDirectory() as work:
        copy = Path(work) / "check.sqlite3"
        # Use the same bounded SQLite backup as the offline backup tool. Empty WALs
        # are harmless. Non-empty WALs must be read with their shared memory file.
        backup._snapshot_database(db, copy)
        with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as isolated:
            isolated.execute("PRAGMA query_only=ON")
            applied = {row[0] for row in isolated.execute("SELECT id FROM schema_migrations")}
            require(applied == {key for key, _ in MIGRATIONS}, "数据库待迁移或版本不符")
            isolated.executescript(SCHEMA)  # query_only rejects missing schema objects.
            require(isolated.execute("SELECT 1 FROM users WHERE username=?", (config.DEFAULT_ADMIN_USERNAME,)).fetchone(),
                    "初始化会写入管理员")
        report = migrate_product_images(copy, config.PRODUCT_IMAGE_DIR, config.PRODUCT_IMAGE_THUMB_DIR, apply=False)
        require(report["status"] == "ok" and report["needs_conversion"] == 0, "图片迁移待执行或检查异常")


def image_info(image: str) -> tuple[str, list[str]]:
    data = desktop.command(*desktop.DOCKER, "image", "inspect", "--format",
                           "{{.Id}} {{json .RootFS.Layers}}", image)
    identity, layers = data.split(" ", 1)
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", identity), "镜像标识不明")
    return identity, json.loads(layers)


def image_manifest(image: str) -> dict:
    return json.loads(desktop.command(*desktop.DOCKER, "run", "--rm", "--network", "none",
                                      "--entrypoint", "cat", image, "/app/.quick-baseline.json"))


def running() -> None:
    from tools import quick_runtime as runtime

    require(runtime.selected() == "image" and not runtime.PENDING.exists(), "重建会丢失热更新快照或存在未完成发布")
    runtime.check_workers("image")
    manifest = json.loads((runtime.IMAGE / ".quick-baseline.json").read_text())
    for name, digest in manifest["files"].items():
        require(backup._sha256(runtime.IMAGE / name) == digest, "运行文件与镜像不符")
    print(json.dumps(manifest))


def pin(folder: Path, name: str, image: str, *, readonly: bool = False) -> None:
    service: dict = {"image": image, "pull_policy": "never"}
    if readonly:
        service["volumes"] = [f"./{key}:/app/{key}:ro" for key in backup.RUNTIME_DIRS]
    (folder / name).write_text(json.dumps({"services": {"bld-matcher": service}}))


ROLLBACK = "bld-matcher:local-rollback"


def retain(folder: Path) -> None:
    # Desktop may discard an untagged image immediately when build replaces :local.
    identity = desktop.desktop_identity(stopped=False)
    old = identity[1]
    require(image_info(old)[0] == old, "无法识别原镜像")
    desktop.command(*desktop.DOCKER, "image", "tag", old, ROLLBACK)
    require(image_info(ROLLBACK)[0] == old, "无法保留原镜像")
    (folder / "retained.json").write_text(json.dumps(identity))


def verify_image_scope(active: dict, candidate: dict, compose: str, compose_digest: str,
                       read_fragment: Callable[[str], bytes]) -> None:
    before, after = active["files"], candidate["files"]
    require(active["format"] == candidate["format"] == 1 and
            {"Dockerfile", compose, "app.py", "app/database.py", "app/migrations.py",
             "tools/local_release_gate.py", "tools/quick_runtime.py"} <= before.keys(), "镜像清单不完整")
    require(before[compose] == compose_digest, "部署配置变化")
    changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    for name in changed:
        if name.startswith("static/") and name.endswith(".css"):
            continue
        require(re.fullmatch(r"changes/[a-zA-Z0-9-]+\.json", name) and name in after, "超出可确认的纯样式差异")
        content = read_fragment(name)
        require(hashlib.sha256(content).hexdigest() == after[name] and json.loads(content)["impact"] ==
                {"data": "none", "api": "compatible", "operations": "quick-update"}, "发布影响不明")
    require(not changed or any(p.startswith("changes/") for p in changed), "缺少变更片段")


def verify_nas_images(folder: Path) -> None:
    from tools.quick_runtime import IMAGE

    snapshot = json.loads((folder / "nas-running.json").read_text().splitlines()[-1])
    old = json.loads((folder / "nas-old.json").read_text())
    require(snapshot == old, "群晖运行文件与旧镜像不符")
    previous, candidate = [
        json.loads((folder / f"nas-layers-{name}.json").read_text()) for name in ("old", "new")
    ]
    verify_image_layers(previous, candidate)
    verify_image_scope(old, json.loads((IMAGE / ".quick-baseline.json").read_text()), "docker-compose.yml",
                       (folder / "nas-compose.sha").read_text().strip(),
                       lambda name: (IMAGE / name).read_bytes())


def verify_image_layers(previous: list[str], candidate: list[str]) -> None:
    # The final three Dockerfile layers are source, version and baseline.
    require(isinstance(previous, list) and isinstance(candidate, list) and
            len(previous) > 3 and len(candidate) == len(previous) and previous[:-3] == candidate[:-3],
            "镜像基础层或依赖变化")


def prepare(folder: Path) -> None:
    identity = desktop.desktop_identity(stopped=False)
    require(list(identity) == json.loads((folder / "retained.json").read_text())
            and image_info(ROLLBACK)[0] == identity[1], "构建期间原容器或回退镜像变化")
    old, previous = image_info(identity[1])
    candidate, layers = image_info("bld-matcher:local")
    require(old == identity[1], "旧镜像标识变化")
    verify_image_layers(previous, layers)
    active = json.loads((folder / "running.log").read_text().splitlines()[-1])
    require(active == image_manifest(old), "容器清单与原镜像不符")
    built = image_manifest(candidate)
    verify_image_scope(active, built, "compose.local.yml",
                       backup._sha256(backup.PROJECT_DIR / "compose.local.yml"),
                       lambda name: (backup.PROJECT_DIR / name).read_bytes())
    pin(folder, "check.json", candidate, readonly=True)
    pin(folder, "candidate.json", candidate)
    pin(folder, "previous.json", old)
    (folder / "identity.json").write_text(json.dumps([identity, active["files"]["compose.local.yml"]]))


def stopped_state(folder: Path) -> str:
    identity, compose = json.loads((folder / "identity.json").read_text())
    require(backup._sha256(backup.PROJECT_DIR / "compose.local.yml") == compose, "部署配置变化")
    require(list(desktop.desktop_identity(stopped=True)) == identity and image_info(identity[1])[0] == identity[1],
            "原容器或镜像变化")
    backup.ensure_service_stopped()
    project = backup.PROJECT_DIR
    backup._validate_layout(project)
    return runtime_fingerprint(project, ("compose.local.yml", ".env"))


def runtime_fingerprint(project: Path, hashed_files: tuple[str, ...] = ()) -> str:
    digest = hashlib.sha256()

    def fail(error: OSError) -> None:
        raise error

    for name in hashed_files:
        digest.update(backup._sha256(project / name).encode())
    for name in backup.RUNTIME_DIRS:
        for parent, dirs, files in os.walk(project / name, onerror=fail):
            dirs.sort()
            for entry in ["", *dirs, *sorted(files)]:
                path = Path(parent) / entry
                info = path.lstat()
                require(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode), "运行目录存在链接或特殊文件")
                digest.update(repr((str(path), info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)).encode())
    return digest.hexdigest()


def main(args: list[str]) -> None:
    if args == ["nas-images"]:
        verify_nas_images(Path("/release-evidence"))
    elif args == ["nas-state"]:
        print(runtime_fingerprint(Path("/app")))
    elif args == ["running"]:
        running()
    elif args == ["actions"]:
        check_actions()
    else:
        folder = Path(args[1])
        if args[0] == "retain":
            retain(folder)
        elif args[0] == "prepare":
            prepare(folder)
        elif args[0] == "verify":
            expected = json.loads(folder.read_text())["services"]["bld-matcher"]["image"]
            require(desktop.desktop_identity(stopped=False)[1] == expected, "启动镜像与预期不符")
        elif args[0] == "before":
            (folder / "state").write_text(stopped_state(folder))
        elif args[0] == "after":
            require(stopped_state(folder) == (folder / "state").read_text(), "预检期间运行数据变化，停止发布")
        else:
            raise ValueError("未知检查")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except ValueError as error:
        sys.exit(f"发布预检：{error}")
    except (KeyError, TypeError, AttributeError, IndexError, OSError, sqlite3.Error,
            subprocess.SubprocessError, backup.BackupError) as error:
        sys.exit(f"发布预检证据不完整：{type(error).__name__}")
