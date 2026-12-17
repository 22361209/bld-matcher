"""Host-only checks for one local, backed-up ledger cutover via docker_local.sh."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

from tools.backup_local_runtime import DEFAULT_BACKUP_ROOT, PROJECT_DIR, BackupError, create_backup
from tools.rehearse_local_restore import restored_copy


CONTAINER = "bld-matcher-local"
MANIFEST = "costing-migration-manifest.json"
OLD_VERSION = "3fabc78"
DOCKER = ("docker", "--context", "desktop-linux")


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("unexpected local deployment")


def command(*args: str) -> str:
    return subprocess.run(args, cwd=PROJECT_DIR, check=True, timeout=30,
                          capture_output=True, text=True).stdout.strip()


def check_target(target: str) -> None:
    require(bool(re.fullmatch("[a-f0-9]{40}", target)))
    require(command("git", "rev-parse", "--show-toplevel") == str(PROJECT_DIR))
    require(command("git", "rev-parse", "HEAD") == target)
    require(not command("git", "status", "--porcelain", "--untracked-files=all"))


def desktop_identity(*, stopped: bool) -> tuple[str, str, str]:
    require(command(*DOCKER, "context", "inspect", "desktop-linux",
                    "--format", "{{.Endpoints.docker.Host}}").startswith("unix://"))
    # Never collect container environment or log the full inspect payload.
    fields = ("Id", "Image", "State.Running", "Config.Labels", "Mounts",
              "HostConfig.PortBindings", "NetworkSettings.Ports")
    template = "\n".join("{{json ." + field + "}}" for field in fields)
    output = command(*DOCKER, "inspect", "--type", "container", "--format", template, CONTAINER)
    identity, image, running, labels, mounts, bindings, ports = map(json.loads, output.splitlines())
    require(bool(identity) and bool(image) and running is (not stopped))
    for key, value in {"project": "bld-local", "project.working_dir": str(PROJECT_DIR),
                       "service": "bld-matcher"}.items():
        require(labels.get("com.docker.compose." + key) == value)
    env = hashlib.sha256((PROJECT_DIR / ".env").read_bytes()).hexdigest()
    require(labels.get("bld.local.env-sha256") == env)
    expected = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5055"}]}
    require(bindings == expected and (stopped or ports == expected))
    require(len(mounts) == 3)
    for name in ("data", "uploads", "outputs"):
        mount, = [entry for entry in mounts if entry["Destination"] == "/app/" + name]
        require(mount["Type"] == "bind" and mount["RW"] is True and
                Path(mount["Source"]).resolve(strict=True) == PROJECT_DIR / name)
    return identity, image, env


def check_container(*, stopped: bool) -> str:
    identity, image, env = desktop_identity(stopped=stopped)
    if not stopped:
        version = command(
            *DOCKER, "exec", CONTAINER, "sh", "-ec",
            'test "$BLD_COST_MIGRATION_REQUIRED" = 1; '
            'test "$BLD_COST_MIGRATION_MANIFEST" = /app/data/costing-migration-manifest.json; '
            'test ! -e /srv/bld-releases/current || grep -qx image /srv/bld-releases/current; '
            'cat /app/.deployment-version',
        )
        require(version == OLD_VERSION)
    # A stopped container cannot exec. Bind its immutable container and image IDs
    # to the instance whose active release was checked just before stopping.
    return hashlib.sha256(json.dumps([identity, image, env, OLD_VERSION]).encode()).hexdigest()


def receipt_path() -> Path:
    parent = Path(os.environ["TMPDIR"])
    require(parent.resolve(strict=True) == parent and not parent.is_relative_to(PROJECT_DIR))
    info = parent.stat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
    path = parent / "cost-backup-receipt.json"
    require(not path.is_symlink() and not path.exists())
    return path


def isolate(root: Path, manifest: Path) -> None:
    os.environ.update(BLD_DATA_DIR=str(root / "data"), BLD_UPLOAD_DIR=str(root / "uploads"),
                      BLD_OUTPUT_DIR=str(root / "outputs"), BLD_TEST_ISOLATION="1",
                      BLD_COST_MIGRATION_REQUIRED="1", BLD_COST_MIGRATION_MANIFEST=str(manifest))


def check_inputs(source: Path, sha: str, *, validate: bool) -> None:
    require(source.resolve(strict=True) == source and source.is_file() and not source.is_relative_to(PROJECT_DIR))
    require(bool(re.fullmatch("[a-f0-9]{64}", sha)))
    private = source.with_name(MANIFEST)
    installed = PROJECT_DIR / "data" / MANIFEST
    for path in (private, installed):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077)
    require(private.read_bytes() == installed.read_bytes())
    if validate:
        with tempfile.TemporaryDirectory() as temporary:
            isolate(Path(temporary), private)
            from app.modules.costing.local_cutover import check_source
            check_source(source, sha)
    else:
        with source.open("rb") as handle:
            require(hashlib.file_digest(handle, "sha256").hexdigest() == sha)


def prepare_permit(receipt: Path, source: Path, sha: str, target: str) -> str:
    with os.fdopen(os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        try:
            backup = create_backup(PROJECT_DIR, DEFAULT_BACKUP_ROOT)
        except BackupError as exc:
            json.dump({"status": "incomplete", "backup_dir": str(exc.backup_dir), "error_code": exc.code}, output)
            raise
        json.dump({"status": "complete", "backup_dir": str(backup), "manifest": str(backup / "manifest.json"),
                   "previous_version": OLD_VERSION, "target_version": target}, output)
        output.flush()
        os.fsync(output.fileno())
    with restored_copy(backup) as copy:
        manifest = copy.database.parent / MANIFEST
        require(manifest.read_bytes() == source.with_name(MANIFEST).read_bytes())
        isolate(copy.root, manifest)
        from app.modules.costing.local_cutover import issue
        from app.product_image_migration import migrate_product_images
        images = copy.database.parent / "product_images"
        report = migrate_product_images(copy.database, images, images / "thumbs", apply=False)
        require(report.get("status") == "ok" and all(
            report.get(key) == 0 for key in ("missing", "failed", "needs_conversion")
        ))
        return issue(copy.database, source, sha, target[:7], backup)


def main(args: list[str]) -> int:
    stage = "检查本机更新目标"
    try:
        action, target, *prior = args
        source = Path(os.environ.pop("BLD_LOCAL_COST_SOURCE"))
        sha = os.environ.pop("BLD_LOCAL_COST_SOURCE_SHA256")
        require(action in {"check", "recheck", "backup"})
        receipt = receipt_path()
        check_target(target)
        stage = "核对本机容器、版本、端口、目录和配置"
        baseline = check_container(stopped=action == "backup")
        require(prior == ([] if action == "check" else [baseline]))
        stage = "核对接入包与私有清单"
        check_inputs(source, sha, validate=action == "check")
        if action == "check":
            print(baseline)
        elif action == "backup":
            stage = "成套备份、还原演练或签发本机授权"
            permit = prepare_permit(receipt, source, sha, target)
            stage = "复核停机期间版本、容器和配置"
            check_target(target)
            require(check_container(stopped=True) == baseline)
            require(isinstance(permit, str) and bool(re.fullmatch(r"[a-zA-Z0-9_-]+={0,2}", permit)))
            print(permit)
        return 0
    except Exception:
        print(f"{stage}失败，已停止本机更新。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
