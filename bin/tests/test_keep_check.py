"""keep-check: a unit held off on purpose passes while it is off, fails when found on; a plain unit still must be on."""
import importlib.machinery, importlib.util, io, json, os, sys, tempfile, unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "keep-check")
loader = importlib.machinery.SourceFileLoader("keep_check", SCRIPT)
spec = importlib.util.spec_from_loader("keep_check", loader)
keep_check = importlib.util.module_from_spec(spec)
loader.exec_module(keep_check)

PLAIN = {"kind": "unit", "name": "a.timer", "hurts": "someone"}
HELD = {"kind": "unit", "name": "b.timer", "held": "a freeze", "hurts": "someone"}


def read(states, keep, shows=None):
    """Run main() with `systemctl is-active` answered from states and `systemctl show <svc>` from shows
    ({"a.service": "Result=success\\nExecMainStatus=0\\nActiveState=inactive"}); returns (exit code, the JSON it printed)."""
    real_out, real_argv = keep_check.out, sys.argv

    def fake(args, timeout, **kw):
        if 'show' in args:
            return 0, (shows or {}).get(args[args.index('show') + 1], "Result=success\nExecMainStatus=0\nActiveState=inactive") + "\n"
        return 0, states[args[-1]] + "\n"
    keep_check.out = fake
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump({"ssh": {}, "keep": keep}, f)
    sys.argv = ["keep-check", "--json", "--file", f.name]
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            code = keep_check.main()
    finally:
        keep_check.out, sys.argv = real_out, real_argv
        os.unlink(f.name)
    return code, json.loads(buf.getvalue())


class HeldUnit(unittest.TestCase):
    def test_held_and_off_passes_and_is_not_counted_as_up(self):
        code, d = read({"a.timer": "active", "b.timer": "inactive"}, [PLAIN, HELD])
        self.assertEqual((code, d["down"]), (0, []))
        self.assertEqual(d["verdict"], "PASS: 1 of 2 kept things are up, 1 held off on purpose")

    def test_held_and_found_on_fails(self):
        code, d = read({"a.timer": "active", "b.timer": "active"}, [PLAIN, HELD])
        self.assertEqual((code, d["down"]), (1, ["b.timer"]))
        self.assertEqual([i["seen"] for i in d["items"]], ["active", "active while held"])

    def test_plain_unit_off_still_fails(self):
        code, d = read({"a.timer": "inactive", "b.timer": "inactive"}, [PLAIN, HELD])
        self.assertEqual((code, d["down"]), (1, ["a.timer"]))


class TimerService(unittest.TestCase):
    def show(self, result="success", status="0", state="inactive"):
        return {"a.service": "Result=%s\nExecMainStatus=%s\nActiveState=%s" % (result, status, state)}

    def test_active_timer_with_failed_service_is_down_and_names_it(self):
        code, d = read({"a.timer": "active"}, [PLAIN], self.show("exit-code", "1"))
        self.assertEqual((code, d["down"]), (1, ["a.timer"]))
        self.assertIn("a.service failed: Result=exit-code, exit 1", d["items"][0]["seen"])

    def test_nonzero_exit_with_success_result_is_down(self):
        code, d = read({"a.timer": "active"}, [PLAIN], self.show("success", "2"))
        self.assertEqual(code, 1)
        self.assertIn("exit 2", d["items"][0]["seen"])

    def test_service_running_now_is_not_judged(self):
        code, d = read({"a.timer": "active"}, [PLAIN], self.show("exit-code", "1", "activating"))
        self.assertEqual((code, d["down"]), (0, []))

    def test_never_run_or_clean_service_passes(self):
        code, d = read({"a.timer": "active"}, [PLAIN], self.show())
        self.assertEqual((code, d["down"]), (0, []))


def fresh_file(payload):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(payload, f)
    try:
        return keep_check.fresh({"name": f.name, "key": "at", "minutes": 60})
    finally:
        os.unlink(f.name)


class FreshStatus(unittest.TestCase):
    def now(self):
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_fresh_and_exit_zero_passes(self):
        self.assertTrue(fresh_file({"at": self.now(), "exit": 0})[0])
        self.assertTrue(fresh_file({"at": self.now(), "ok": True})[0])

    def test_fresh_but_exit_nonzero_fails_loudly(self):
        ok, seen = fresh_file({"at": self.now(), "exit": 3, "error": "repo locked"})
        self.assertFalse(ok)
        self.assertIn("exit 3", seen)
        self.assertIn("repo locked", seen)

    def test_fresh_but_ok_false_fails(self):
        ok, seen = fresh_file({"at": self.now(), "ok": False})
        self.assertFalse(ok)
        self.assertIn("ok=false", seen)

    def test_old_file_fails_and_offset_timestamp_parses(self):
        self.assertFalse(fresh_file({"at": "2020-01-01T00:00:00+0000", "exit": 0})[0])


FLOOR = {"kind": "floor", "machine": "box", "name": "headroom", "slice": "x.slice", "cpu_wait_pct": 30, "mem_wait_pct": 10,
         "max_slice_mib": 10444, "min_free_gib": 6, "oom_kills": 17, "hurts": "someone"}


def box(cpu=7.85, mem=0.0, used_mib=4736, ooms=17, free_kb=15994896):
    return ("some avg10=8.22 avg60=7.95 avg300=%s total=1\nsome avg10=0.00 avg60=0.00 avg300=%s total=2\n%d\noom_kill %d\n"
            "MemAvailable:   %d kB\n" % (cpu, mem, used_mib * 2 ** 20, ooms, free_kb))


def read_floor(answer, code=0):
    real_out, real_argv = keep_check.out, sys.argv
    keep_check.out = lambda args, timeout, **kw: (code, answer)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump({"ssh": {"box": "box"}, "keep": [FLOOR]}, f)
    sys.argv = ["keep-check", "--json", "--file", f.name]
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            exit_code = keep_check.main()
    finally:
        keep_check.out, sys.argv = real_out, real_argv
        os.unlink(f.name)
    return exit_code, json.loads(buf.getvalue())


class FreshElsewhere(unittest.TestCase):
    def read(self, code, text):
        now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        real, keep_check.out = keep_check.out, lambda args, timeout, **kw: (code, text.replace("NOW", now))
        try:
            return keep_check.fresh({"name": "~/s.json", "machine": "far", "key": "at", "minutes": 60}, {"ssh": {"far": "far-host"}})
        finally:
            keep_check.out = real

    def test_a_status_file_on_another_machine_is_judged_like_a_local_one(self):
        self.assertTrue(self.read(0, '{"at": "NOW", "ok": true}')[0])
        self.assertEqual(self.read(0, '{"at": "NOW", "ok": false, "error": "stopped"}')[0], False)
        self.assertEqual(self.read(0, '{"at": "2020-01-01T00:00:00Z"}')[0], False)

    def test_a_missing_file_is_down_but_a_machine_that_does_not_answer_is_not_judged(self):
        self.assertIs(self.read(1, "cat: s.json: No such file")[0], False)
        self.assertIsNone(self.read(255, "ssh: connect timed out")[0])


class Floor(unittest.TestCase):
    def test_a_calm_box_passes_with_its_numbers(self):
        code, d = read_floor(box())
        self.assertEqual((code, d["down"]), (0, []))
        self.assertEqual(d["items"][0]["seen"], "CPU wait 8%, slice 4736 MiB, 15 GiB free")

    def test_each_line_of_the_floor_fails_on_its_own(self):
        for answer, words in ((box(cpu=31.0), "CPU wait 31%"), (box(mem=12.5), "memory wait 12%"), (box(used_mib=10500), "slice at 10500 MiB"),
                              (box(free_kb=5 * 2 ** 20), "5 GiB free"), (box(ooms=19), "2 new OOM kills")):
            code, d = read_floor(answer)
            self.assertEqual((code, d["down"], d["items"][0]["seen"]), (1, ["headroom"], words))

    def test_a_box_it_cannot_read_is_blocked_not_passed(self):
        for code_in, answer in ((255, "ssh: connect to host box: timed out"), (0, "garbage")):
            code, d = read_floor(answer, code_in)
            self.assertEqual((code, d["blocked"], d["items"][0]["ok"]), (2, ["box"], None))


if __name__ == "__main__":
    unittest.main()
