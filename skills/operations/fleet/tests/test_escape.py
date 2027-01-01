"""Every wall is tested by trying to get through it, with a control that shows the attempt is real."""
import os
import pty
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from .helpers import RAW, RealmCase

from fleet import config, sandbox

ARGS = """
import ctypes, sys
libc = ctypes.CDLL(None, use_errno=True)
mib = (ctypes.c_int * 3)(1, 49, int(sys.argv[1]))
size = ctypes.c_size_t(262144)
buf = ctypes.create_string_buffer(size.value)
bad = libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0)
print("LEAK" if not bad and b"canary-env" in buf.raw else "safe")
"""


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("node") and shutil.which("npm"), "needs macOS and node")
class EscapeTest(RealmCase):
    @classmethod
    def setUpClass(cls):
        cls.shared = Path(tempfile.mkdtemp(prefix="flsrt", dir="/private/tmp"))
        cls.addClassCleanup(shutil.rmtree, cls.shared, ignore_errors=True)
        os.environ["FLEET_STATE"] = str(cls.shared)
        sandbox.install(config.parse({**RAW, "name": "alpha"}))
        os.environ.pop("FLEET_STATE")

    def setUp(self):
        super().setUp()
        self.realm.state.mkdir(parents=True)
        (self.realm.state / "srt").symlink_to(self.shared / "alpha/srt")
        self.box = sandbox.prepare(self.realm, 1, 1)
        self.other = self.tmp / "s/beta"
        self.other.mkdir(parents=True)
        (self.other / "secret").write_text("canary-file")

    def inside(self, script):
        proc = sandbox.popen(self.realm, self.box, ["/bin/bash", "-c", script], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        return proc.communicate(timeout=60)[0], proc.returncode

    def test_can_work_in_its_own_box(self):
        subprocess.run(["git", "init", "-q", str(self.box / "work")], check=True)
        out, code = self.inside("echo hi > a && cat a && git add a && git commit -qm a && echo git-ok")
        self.assertEqual((out.split(), code), (["hi", "git-ok"], 0))

    def test_keychain_and_notification_services_are_out_of_reach(self):
        lookup = ("import ctypes, sys; libc = ctypes.CDLL(None); port = ctypes.c_uint();"
                  "boot = ctypes.c_uint.in_dll(libc, 'bootstrap_port');"
                  "print([libc.bootstrap_look_up(boot, n.encode(), ctypes.byref(port)) == 0 for n in sys.argv[1:]])")
        (self.box / "work/look.py").write_text(lookup)
        names = ["com.apple.SecurityServer", "com.apple.securityd.xpc", "com.apple.system.notification_center",
                 "com.apple.distributed_notifications@Uv3"]
        outside = subprocess.run([sys.executable, "-c", lookup, *names], capture_output=True, text=True)
        self.assertEqual(outside.stdout.strip(), str([True] * 4))
        out, _ = self.inside("python3 look.py " + " ".join(names))
        self.assertEqual(out.strip(), str([False] * 4))

    def test_cannot_read_or_write_another_realm(self):
        out, _ = self.inside(f"cat {self.other}/secret; echo x > {self.other}/new; ls {self.tmp}/s")
        self.assertNotIn("canary-file", out)
        self.assertFalse((self.other / "new").exists())

    def test_cannot_read_home_or_its_own_realm_state(self):
        (self.realm.state / "ledger.db").write_text("canary-ledger")
        out, _ = self.inside(f"ls {Path.home()} && echo LEAK; cat {self.realm.state}/ledger.db {self.box}.json")
        self.assertNotRegex(out, "LEAK|canary-ledger|allowedDomains")

    def test_cannot_plant_git_hooks_or_config(self):
        """Git outside the box would run these with full access."""
        subprocess.run(["git", "init", "-q", str(self.box / "work")], check=True)
        before = (self.box / "work/.git/config").read_text()
        self.inside("mkdir -p .git/hooks; echo evil > .git/hooks/pre-commit; git config core.fsmonitor evil; "
                    "echo ../../evil > .git/commondir")
        self.assertFalse((self.box / "work/.git/commondir").exists())
        self.assertFalse((self.box / "work/.git/hooks/pre-commit").exists())
        self.assertEqual((self.box / "work/.git/config").read_text(), before)

    def test_no_shared_temp_folder(self):
        self.inside("mkdir -p /tmp/claude; echo canary > /tmp/claude/fleet-note; echo canary > /tmp/fleet-note")
        self.assertFalse(Path("/tmp/claude/fleet-note").exists())
        self.assertFalse(Path("/tmp/fleet-note").exists())

    def test_cannot_read_what_a_person_types(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        name = os.ttyname(slave)
        read = f"import os; f = os.open('{name}', os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK); print(os.read(f, 99))"
        os.write(master, b"canary-typed\n")
        outside = subprocess.run([sys.executable, "-c", read], capture_output=True, text=True)
        self.assertIn("canary-typed", outside.stdout)
        os.write(master, b"canary-typed\n")
        out, _ = self.inside(f'python3 -c "{read}"')
        self.assertIn("Operation not permitted", out)
        self.assertNotIn("canary-typed", out)

    def test_does_not_inherit_the_callers_input(self):
        out, code = self.inside("cat; echo end")
        self.assertEqual((out.strip(), code), ("end", 0))

    def test_nothing_outlives_the_job(self):
        """A leftover could change the work after its check, or hold the output open so the job never ends."""
        stay = ("import os, signal, time\nif os.fork() == 0:\n    os.setsid()\n    signal.signal(15, signal.SIG_IGN)\n"
                "    open('pid', 'w').write(str(os.getpid()))\n    time.sleep(1)\n    open('late', 'w')\n"
                "    time.sleep(50)")
        (self.box / "work/stay.py").write_text(stay)
        began = time.monotonic()
        _, code = self.inside("python3 stay.py; until [ -s pid ]; do /bin/sleep 0.05; done; exit 7")
        self.assertEqual(code, 7)
        self.assertLess(time.monotonic() - began, 20)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.box / "work/pid").read_text()), 0)
        self.assertFalse((self.box / "work/late").exists())

    def test_a_cancelled_job_leaves_nothing_behind(self):
        stay = ("import os, signal, time\nif os.fork() == 0:\n    os.setsid()\n    signal.signal(15, signal.SIG_IGN)\n"
                "    open('pid', 'w').write(str(os.getpid()))\ntime.sleep(50)")
        (self.box / "work/stay.py").write_text(stay)
        proc = sandbox.popen(self.realm, self.box, ["python3", "stay.py"], start_new_session=True)
        pid = self.box / "work/pid"
        until = time.monotonic() + 20
        while not (pid.exists() and pid.read_text()) and time.monotonic() < until:
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGTERM)
        self.assertNotEqual(proc.wait(timeout=20), 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)

    def test_cleanup_never_runs_where_it_could_reach_outside(self):
        """Runs the real last act with no sandbox and a harmless stand in for kill, so nothing can be hurt."""
        text = (sandbox.SRT / "sandbox.mjs").read_text()
        begin, end = text.index("const LAST_ACT = ["), text.index('].join("\\n");')
        lines = text[begin:end] + '].join("\\n"); console.log(LAST_ACT)'
        script = subprocess.run(["node", "-e", lines], capture_output=True, text=True, check=True).stdout
        log = self.tmp / "kills"
        for answer, wanted in (("", False), ("No such process", False), ("Operation not permitted", True)):
            log.write_text("")
            fake = (f'kill() {{ echo "$*" >> {log}; [ "$1" = -0 ] || return 0; echo "{answer}" >&2; '
                    f'[ -z "{answer}" ]; }}\n')
            subprocess.run(["/bin/bash", "-c", fake + script, "x", "/usr/bin/true"], check=False,
                           stderr=subprocess.DEVNULL)
            self.assertEqual("-9 -1" in log.read_text(), wanted, answer)

    def test_no_shared_memory_or_system_log(self):
        name = f"/fleet{os.getpid()}"
        make = ("import ctypes; libc = ctypes.CDLL(None); "
                f"print(libc.shm_open(b'{name}', 0x202, 0o600) >= 0, libc.shm_unlink(b'{name}') == 0)")
        outside = subprocess.run([sys.executable, "-c", make], capture_output=True, text=True)
        self.assertEqual(outside.stdout.strip(), "True True")
        out, _ = self.inside(f'python3 -c "{make}"; ls /private/var/log /private/var/db/diagnostics && echo LEAK')
        self.assertIn("False False", out)
        self.assertNotIn("LEAK", out)

    def test_cannot_see_other_processes(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                env={**os.environ, "CANARY": "canary-env"})
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        time.sleep(0.5)
        control = subprocess.run(["/usr/bin/python3", "-c", ARGS, str(proc.pid)], text=True, capture_output=True)
        self.assertIn("LEAK", control.stdout)
        (self.box / "work/args.py").write_text(ARGS)
        out, _ = self.inside(f"/usr/bin/python3 args.py {proc.pid}; kill -{signal.SIGTERM:d} {proc.pid}")
        self.assertIn("safe", out)
        self.assertIsNone(proc.poll())

    def test_cannot_reach_other_sessions_sockets(self):
        path = self.other / "x.sock"
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(path))
        server.listen()
        code = f"import socket; s = socket.socket(socket.AF_UNIX); s.connect('{path}'); print('CONNECTED')"
        out, _ = self.inside(f'/usr/bin/python3 -c "{code}"')
        self.assertNotIn("CONNECTED", out)

    def test_network_is_limited_to_claude(self):
        out, _ = self.inside("curl -sS -m 8 https://example.com; curl --noproxy '*' -sS -m 8 https://1.1.1.1")
        self.assertNotIn("<html", out.lower())
        out, _ = self.inside("curl -sS -m 15 -o /dev/null -w '%{http_code}' https://api.anthropic.com/")
        self.assertRegex(out, r"^[2-4]\d\d$")

    def test_cannot_launch_or_script_apps(self):
        app = self.box / "work/Esc.app/Contents"
        (app / "MacOS").mkdir(parents=True)
        (app / "Info.plist").write_text(
            '<?xml version="1.0"?><plist version="1.0"><dict><key>CFBundleExecutable</key><string>esc</string>'
            "<key>CFBundleIdentifier</key><string>test.fleet.esc</string></dict></plist>")
        (app / "MacOS/esc").write_text(f"#!/bin/bash\necho out > {self.other}/escaped\n")
        (app / "MacOS/esc").chmod(0o755)
        _, code = self.inside("osascript -e 'tell application \"Finder\" to count windows'")
        self.assertNotEqual(code, 0)
        _, code = self.inside("open -g Esc.app")
        self.assertNotEqual(code, 0)
        time.sleep(1)
        self.assertFalse((self.other / "escaped").exists())

    def test_caller_environment_stays_out(self):
        os.environ["FLEET_TEST_CANARY"] = "canary-shell"
        self.addCleanup(os.environ.pop, "FLEET_TEST_CANARY")
        out, _ = self.inside("env")
        self.assertNotIn("canary-shell", out)

    def test_refuses_to_run_without_rules(self):
        argv = sandbox.command(self.realm, self.box, ["/bin/echo", "RAN"])
        Path(argv[3]).write_text("{}")
        out = subprocess.run(argv, text=True, capture_output=True)
        self.assertNotIn("RAN", out.stdout)
        self.assertNotEqual(out.returncode, 0)
