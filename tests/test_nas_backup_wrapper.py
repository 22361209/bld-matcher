"""Exercise privileged command boundaries using shell functions, never Docker/sudo."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(os.name == "nt", "Installed wrapper runs on the Linux NAS")
class NasBackupWrapperTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # macOS exposes the temporary root through /var -> /private/var.
        self.root = Path(temporary.name).resolve()
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        for name in ("data", "uploads", "outputs"):
            (self.checkout / name).mkdir()
        (self.checkout / ".env").write_text("fixture")
        (self.checkout / "docker-compose.yml").write_bytes((ROOT / "docker-compose.yml").read_bytes())
        self.backups = self.root / "backups"
        self.backups.mkdir()
        self.helper = self.root / "backup.py"
        self.helper.write_text("fixture")
        self.log = self.root / "calls"
        self.lock = self.root / "lock"
        wrapper = (ROOT / "tools/nas/rebuild-bld-matcher").read_text()
        functions, main = wrapper.split('[ "$(id -u)" = 0 ]', 1)
        self.script = functions + f"""
CHECKOUT={shlex.quote(str(self.checkout))}
BACKUPS={shlex.quote(str(self.backups))}
HELPER={shlex.quote(str(self.helper))}
id() {{ echo 0; }}
old_image=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
new_image=sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
current_file={shlex.quote(str(self.root / "image"))}
log={shlex.quote(str(self.log))}
state_calls={shlex.quote(str(self.root / "state_calls"))}
file_digest() {{ echo fixture-digest; }}
docker_local() {{
    printf '%s\n' "$*" >> "$log"
    case "$1" in
        inspect)
            case "$5" in
                '{{{{.Id}}}}') echo container-id ;;
                '{{{{.Image}}}}')
                    if [ -f "$current_file" ]; then cat "$current_file"
                    elif [ "${{PROOF:-}}" = 1 ]; then echo "$old_image"
                    else echo sha256:fixture; fi ;;
                '{{{{.State.Running}}}}')
                    if grep -q '^stop container-id$' "$log"; then echo false; else echo true; fi ;;
                '{{{{json .HostConfig.PortBindings}}}}') echo '{{"8000/tcp":[{{"HostIp":"","HostPort":"5055"}}]}}' ;;
                '{{{{index .Config.Labels "com.docker.compose.project"}}}}') echo bld-matcher ;;
                '{{{{json .Config.Cmd}}}}'*) echo '["python","/app/tools/quick_runtime.py","start"]|null|/app||unless-stopped' ;;
                '{{{{len .Mounts}}}}'*)
                    [ "${{PROOF:-}}" = 1 ] || return 1
                    printf '3\n'
                    for name in data uploads outputs; do
                        echo "bind|$CHECKOUT/$name|/app/$name|true"
                    done ;;
                '{{{{range .Mounts}}}}'*) echo "$CHECKOUT/data/product_images" ;;
                *) echo "$CHECKOUT|${{SERVICE:-bld-matcher}}" ;;
            esac ;;
        image)
            if [ "$2" = inspect ]; then
                case "$5" in
                    bld-matcher:nas-rollback) echo "$old_image" ;;
                    bld-matcher:nas-candidate) echo "$new_image" ;;
                    *) echo '[]' ;;
                esac
            fi ;;
        exec)
            if [ "$4" = -c ]; then echo environment
            elif [ "${{CASE:-}}" = overlay ] && ! grep -q "^compose up" "$log"; then return 1
            else echo manifest; fi ;;
        ps) if [ "${{CASE:-}}" = writer ]; then echo writer-id; fi ;;
        stop) [ "${{FAIL:-}}" != stop ] ;;
        run)
            case "$*" in *nas-images) [ "${{CASE:-}}" != incompatible ] || return 1;; esac
            [ "${{FAIL:-}}" != run ] && {{ [ "${{FAIL:-}}" != backup ] || [ "$4" != host ]; }} ;;
    esac
}}
compose_local() {{ echo "compose $*" >> "$log"; }}
compose_pin() {{
    echo "pin $*" >> "$log"
    case "$2" in
        build) [ "${{CASE:-}}" != buildfail ] ;;
        up)
            if [ "$1" = candidate ]; then
                echo "$new_image" > "$current_file"
                [ "${{CASE:-}}" != rollback ]
            else
                echo "$old_image" > "$current_file"
            fi ;;
        run)
            case "$*" in
                *nas-state)
                    if [ -e "$state_calls" ] && [ "${{CASE:-}}" = race ]; then echo mutated; else echo stable; fi
                    touch "$state_calls" ;;
                *actions) [ "${{CASE:-}}" != migration ] ;;
                *) if [ "${{CASE:-}}" = environment ]; then echo changed; else echo environment; fi ;;
            esac ;;
    esac
}}
[ "$(id -u)" = 0 ]""" + main.replace("lock=/var/run/quick-bld-matcher.lock", f"lock={shlex.quote(str(self.lock))}")

    def run_wrapper(self, *args, **env):
        return subprocess.run(["sh", "-s", "--", *args], input=self.script, text=True,
                              capture_output=True, env={**os.environ, **env}, check=False)

    def calls(self):
        return self.log.read_text() if self.log.exists() else ""

    def test_backup_stops_exact_container_and_mounts_only_fixed_runtime_paths(self):
        result = self.run_wrapper("backup")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertLess(calls.index("run --rm --network none"), calls.index("stop container-id"))
        self.assertLess(calls.index("stop container-id"), calls.index("run --rm --network host"))
        for name in ("data", "uploads", "outputs", ".env"):
            self.assertIn(f"src={self.checkout}/{name},dst=/runtime/{name},readonly", calls)
        self.assertIn(f"src={self.helper},dst=/opt/bld-backup/backup_local_runtime.py,readonly", calls)
        self.assertIn("--entrypoint python sha256:fixture /opt/bld-backup/backup_local_runtime.py", calls)
        self.assertIn("--cap-drop ALL --cap-add DAC_READ_SEARCH", calls)
        self.assertNotIn(f"src={self.checkout},", calls)
        self.assertFalse(any(line.startswith("compose ") for line in calls.splitlines()))
        self.assertFalse(self.lock.exists())

    def test_backup_refuses_wrong_container_symlinks_and_concurrent_release(self):
        self.assertNotEqual(self.run_wrapper("backup", SERVICE="other").returncode, 0)
        self.assertNotIn("stop ", self.calls())
        self.lock.mkdir()
        self.assertNotEqual(self.run_wrapper("backup").returncode, 0)
        self.lock.rmdir()
        self.helper.unlink()
        self.helper.symlink_to(self.root / "outside")
        self.assertNotEqual(self.run_wrapper("backup").returncode, 0)
        self.assertNotIn("stop ", self.calls())

    def test_failures_do_not_rebuild_or_leave_lock_and_extra_arguments_are_rejected(self):
        self.assertNotEqual(self.run_wrapper("backup", FAIL="run").returncode, 0)
        self.assertNotIn("stop container-id", self.calls())
        for failure in ("stop", "backup"):
            result = self.run_wrapper("backup", FAIL=failure)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(any(line.startswith("compose ") for line in self.calls().splitlines()))
            self.assertFalse(self.lock.exists())
        for args in ((), ("backup", "anything"), ("stop",), ("unknown",)):
            self.assertNotEqual(self.run_wrapper(*args).returncode, 0)
        self.assertEqual(self.run_wrapper("status").returncode, 0)
        self.assertEqual(self.run_wrapper("rebuild").returncode, 0)
        self.assertIn("compose up -d --build", self.calls())
        self.assertLess(self.calls().index("run --rm --network host"), self.calls().index("compose up -d --build"))

    def test_proven_code_only_rebuild_skips_backup_and_migration(self):
        result = self.run_wrapper("rebuild", PROOF="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + self.calls())
        calls = self.calls()
        self.assertIn("local_release_gate actions", calls)
        self.assertIn("pin candidate up -d --no-build --no-deps --force-recreate bld-matcher", calls)
        self.assertNotIn("run --rm --network host", calls)
        self.assertNotIn("compose up -d --build", calls)

    def test_rebuild_falls_back_to_backup_for_migration_or_uncertain_proof(self):
        for scenario in ("migration", "environment", "incompatible", "overlay"):
            with self.subTest(scenario=scenario):
                self.log.unlink(missing_ok=True)
                result = self.run_wrapper("rebuild", PROOF="1", CASE=scenario)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr + self.calls())
                self.assertLess(self.calls().index("run --rm --network host"), self.calls().index("compose up -d --build"))
                self.assertNotIn("pin candidate up", self.calls())

    def test_changed_data_or_another_writer_stops_without_recreate_or_migration(self):
        for scenario in ("race", "writer"):
            with self.subTest(scenario=scenario):
                self.log.unlink(missing_ok=True)
                result = self.run_wrapper("rebuild", PROOF="1", CASE=scenario)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr + self.calls())
                self.assertNotIn("run --rm --network host", self.calls())
                self.assertNotIn("pin candidate up", self.calls())
                self.assertNotIn("compose up", self.calls())

    def test_rebuild_rolls_back_exact_image_on_startup_failure(self):
        result = self.run_wrapper("rebuild", PROOF="1", CASE="rollback")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr + self.calls())
        self.assertIn("previous image restored", result.stderr)
        self.assertLess(self.calls().index("pin candidate up"), self.calls().index("pin previous up"))
        self.assertNotIn("run --rm --network host", self.calls())
