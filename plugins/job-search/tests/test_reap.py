"""browser.mjs reap / droptab на настоящем headless Chromium: свой временный профиль и порт, рабочий 9333 не участвует."""
import json, os, shutil, socket, subprocess, tempfile, time, unittest, urllib.request
from pathlib import Path

S = Path(__file__).resolve().parents[1] / "skills/job-apply/scripts"
POPUP = "data:text/html,<title>first</title><a href='about:blank' target='_blank' rel='opener'>open</a>"


@unittest.skipUnless(shutil.which("node") and (S / "node_modules/playwright").exists(), "нет node/playwright")
class Reap(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.b("start", "--headless")

    def tearDown(self):
        if self.up():
            self.b("stop")
            time.sleep(1)
        shutil.rmtree(self.home, ignore_errors=True)

    def b(self, *args, run="", **env):
        e = {k: v for k, v in os.environ.items() if not k.startswith("JOB_APPLY_") and not k.lower().endswith("_proxy")}
        e.update(JOB_APPLY_HOME=str(self.home), JOB_APPLY_PORT=str(self.port), **env)
        if run:
            e["JOB_APPLY_RUN"] = run
        p = subprocess.run(["node", str(S / "browser.mjs"), *args], capture_output=True, text=True, env=e, timeout=90)
        return (p.stdout + p.stderr).strip()

    def pages(self):
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{self.port}/json/list", timeout=5) as r:
            return [t for t in json.load(r) if t["type"] == "page"]

    def up(self):
        try:
            return bool(self.pages()) or True
        except OSError:
            return False

    def age(self, name, minutes):
        t = time.time() - minutes * 60
        os.utime(self.home / name, (t, t))

    def test_idle(self):
        self.assertIn("KEEP: простой", self.b("reap"))
        self.age("browser.used", 90)
        self.assertIn("DRY", self.b("reap", "--dry"))
        self.assertTrue(self.up())
        self.assertIn("OK: погашен", self.b("reap"))
        self.assertFalse(self.up())
        self.assertIn("не запущен", self.b("reap"))
        self.assertIn("OK: браузер", self.b("start", "--headless"))       # следующий start поднимает снова

    def test_live_run(self):
        (self.home / "runs").mkdir()
        (self.home / "runs/r1").write_text(f"{os.getpid()}\nтест\n")
        self.age("browser.used", 90)
        self.assertIn("идёт прогон r1", self.b("reap"))
        self.age("runs/r1", 7 * 60)                                       # старый файл с чужим живым pid — не прогон
        self.assertIn("OK: погашен", self.b("reap"))

    def test_client_connected(self):
        self.age("browser.used", 90)
        with socket.create_connection(("127.0.0.1", self.port)):
            self.assertIn("подключён клиент", self.b("reap"))
        self.assertTrue(self.up())

    def test_paused_form(self):
        self.b("goto", "data:text/html,form", run="p1")
        self.age("browser.used", 90)
        self.assertIn("форма на паузе: p1", self.b("reap"))
        self.age("tabs/p1", 25 * 60)
        self.assertIn("OK: погашен", self.b("reap"))
        self.assertEqual(list((self.home / "tabs").iterdir()), [])

    def test_droptab_after_popup(self):
        before = len(self.pages())
        self.b("goto", POPUP, run="p2")
        self.b("snap", run="p2")
        self.assertIn("OK", self.b("click", "e1", run="p2"))
        self.assertEqual(len(self.pages()), before + 2)                   # своя вкладка + попап
        self.assertEqual(len((self.home / "tabs/p2").read_text().split()), 2)
        self.b("droptab", run="p2")
        self.assertEqual(len(self.pages()), before)


if __name__ == "__main__":
    unittest.main()
