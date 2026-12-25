"""Two claims that cover one path must clash. proofs/claims-core holds that rule in Rattle, proved for every pair of
patterns; here leases.py and the proved program answer the same questions. The proof runs with siso-ecosystem's packages/formal/prove-core.sh."""
import hashlib
import itertools
import os
from pathlib import Path
import platform
import random
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from control_plane.leases import patterns_clash  # noqa: E402

# sha256 of the proved program's answers. Where it runs (Linux x64) it is asked again; elsewhere the code is held to this.
PROVED = "2eff417aed038faec3fedceeeea7ce868e4e4a8c4fb7592f56acc001fd32de7f"
# prove-core.sh puts programs with a planted mistake here: this file must then be red.
PROGRAM = os.environ.get("PROGRAM") or (
    ROOT / "proofs/claims-core/claims-linux-x64" if (sys.platform, platform.machine()) == ("linux", "x86_64") else None)


def asked():
    short = ["".join(t) for n in range(4) for t in itertools.product("ab/*?", repeat=n)]
    yield from itertools.product(short, repeat=2)  # every pair of patterns of up to three characters
    draw = random.Random(24)
    for _ in range(4000):
        yield tuple("".join(draw.choice("ab/*?") for _ in range(draw.randrange(4, 13))) for _ in range(2))


class ClaimsProof(unittest.TestCase):
    def test_the_code_answers_as_the_proved_program(self):
        pairs = list(asked())
        code = bytes(patterns_clash(a, b) for a, b in pairs)
        if PROGRAM:
            questions = b"".join(bytes([len(p)]) + p.encode() for pair in pairs for p in pair)
            r = subprocess.run([str(PROGRAM)], input=questions, capture_output=True, timeout=20, check=True)
            self.assertEqual(len(r.stdout), len(pairs))
            wrong = [(pair, bool(y)) for pair, x, y in zip(pairs, code, r.stdout) if x != y]
            self.assertEqual(wrong[:5], [], f"{len(wrong)} of {len(pairs)}: the pair, and the proved answer")
        self.assertEqual(hashlib.sha256(code).hexdigest(), PROVED)


if __name__ == "__main__":
    unittest.main()
