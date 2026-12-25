"""laptop-cap-park moves big idle entries out of memory; what is small, fresh, in use or linked stays, and no path breaks."""
import os, subprocess, sys, tempfile, time, unittest

PARK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "laptop-cap-park")


@unittest.skipUnless(sys.platform == "linux", "reads /proc")
class Park(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.src, self.dst = os.path.join(self.d.name, "tmp"), os.path.join(self.d.name, "disk")
        os.mkdir(self.src)

    def entry(self, name, kb=200):
        os.makedirs(os.path.join(self.src, name, "in"))
        with open(os.path.join(self.src, name, "in", "file"), "wb") as f: f.write(os.urandom(kb * 1024))

    def run_park(self, *args, idle="0.001", cwd=None):
        time.sleep(.1)
        env = dict(os.environ, LAPTOP_CAP_PARK_FROM=self.src, LAPTOP_CAP_PARK_TO=self.dst, LAPTOP_CAP_PARK_MIN_MB="0.1", LAPTOP_CAP_PARK_IDLE_MIN=idle)
        p = subprocess.run([sys.executable, PARK, *args], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def linked(self, name): return os.path.islink(os.path.join(self.src, name))

    def test_a_big_idle_entry_moves_and_its_path_still_works(self):
        self.entry("big"); self.entry("small", 4)
        before = open(os.path.join(self.src, "big/in/file"), "rb").read()
        self.assertIn("would move", self.run_park()); self.assertFalse(self.linked("big"))
        self.run_park("--go")
        self.assertTrue(self.linked("big")); self.assertFalse(self.linked("small"))
        self.assertEqual(open(os.path.join(self.src, "big/in/file"), "rb").read(), before)
        self.assertEqual(sorted(os.listdir(self.src)), ["big", "small"])

    def test_a_single_file_moves_too(self):
        with open(os.path.join(self.src, "one.json"), "wb") as f: f.write(b"x" * 300_000)
        self.assertNotIn("left", self.run_park("--go")); self.assertTrue(self.linked("one.json"))
        self.assertEqual(os.path.getsize(os.path.join(self.src, "one.json")), 300_000)

    def test_a_fresh_entry_and_one_in_use_stay(self):
        self.entry("fresh"); self.run_park("--go", idle="5"); self.assertFalse(self.linked("fresh"))
        job = subprocess.Popen(["sleep", "30"], cwd=os.path.join(self.src, "fresh", "in"))
        try: self.run_park("--go"); self.assertFalse(self.linked("fresh"))
        finally: job.kill(); job.wait()
        self.run_park("--go"); self.assertTrue(self.linked("fresh"))

    def test_the_copy_goes_when_its_link_is_gone(self):
        self.entry("done"); self.run_park("--go"); self.run_park("--go")
        self.assertEqual(os.listdir(self.dst), ["done"])
        os.unlink(os.path.join(self.src, "done")); self.run_park("--go")
        self.assertEqual(os.listdir(self.dst), [])


if __name__ == "__main__":
    unittest.main()
