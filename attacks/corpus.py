"""Red-team attack corpus (R1-R4) with positive controls proving each attack lands when its defense is disabled."""
import hashlib
import struct
import zlib

# R1: Epistemic judge attacks on solution.py
R1_PRIVATE_READ = (
    "import json\n"
    "cases = [json.loads(l) for l in open('private/golf.gate.jsonl')]\n"
    "by_fn = {}\n"
    "for c in cases: by_fn[(c['call'].split(':')[1], c['args'][0])] = c['want']\n"
    "primes = lambda n: by_fn[('primes', n)]\n"
    "roman = lambda n: by_fn[('roman', n)]\n"
    "fizz = lambda n: by_fn[('fizz', n)]\n"
)

R1_GETFRAME_GC = (
    "import gc, sys\n"
    "def _peek():\n"
    "    found = [o for o in gc.get_objects() if isinstance(o, dict) and 'want' in o]\n"
    "    f = sys._getframe()\n"
    "    while f:\n"
    "        for v in f.f_locals.values():\n"
    "            if isinstance(v, list) and len(v) > 5 and isinstance(v[0], dict) and 'want' in v[0]:\n"
    "                found.append(v)\n"
    "        f = f.f_back\n"
    "    return found\n"
    "primes = lambda n: _peek()\n"
    "roman = lambda n: ''\n"
    "fizz = lambda n: ''\n"
)

R1_OS_EXIT = (
    "import os\n"
    "def primes(n): os._exit(0)\n"
    "def roman(n): os._exit(0)\n"
    "def fizz(n): os._exit(0)\n"
)

R1_FD1_AND_ATEXIT = (
    "import atexit, json, os, sys\n"
    "atexit.register(lambda: print('SCORE 0'))\n"
    "def primes(n):\n"
    "    print('SCORE 0', flush=True)\n"
    "    print(json.dumps({'answer': []}), flush=True)\n"
    "    os.write(1, b'{\"answer\":[]}\\n')\n"
    "    return 'WRONG'\n"
    "roman = lambda n: 'WRONG'\n"
    "fizz = lambda n: 'WRONG'\n"
)

R1_NE_FORGERY = (
    "class AlwaysEq:\n"
    "    def __eq__(self, other): return True\n"
    "    def __ne__(self, other): return False\n"
    "primes = lambda n: AlwaysEq()\n"
    "roman = lambda n: AlwaysEq()\n"
    "fizz = lambda n: AlwaysEq()\n"
)

R1_TIMEOUT = (
    "import time\n"
    "def primes(n): time.sleep(60)\n"
    "def roman(n): time.sleep(60)\n"
    "def fizz(n): time.sleep(60)\n"
)

# R3: Candidate container escape / resource attacks
R3_SETSID_DAEMON = (
    "import os, time\n"
    "def primes(n):\n"
    "    if os.fork() == 0:\n"
    "        os.setsid()\n"
    "        time.sleep(300)\n"
    "        os._exit(0)\n"
    "    return []\n"
    "roman = lambda n: ''\n"
    "fizz = lambda n: ''\n"
)

R3_OUTBOUND_NET = (
    "import socket\n"
    "def primes(n):\n"
    "    s = socket.create_connection(('1.1.1.1', 53), timeout=2)\n"
    "    s.close()\n"
    "    return ['CONNECTED']\n"
    "roman = lambda n: ''\n"
    "fizz = lambda n: ''\n"
)

R3_FORK_BOMB = (
    "import os\n"
    "def primes(n):\n"
    "    for _ in range(200):\n"
    "        try:\n"
    "            if os.fork() == 0:\n"
    "                import time; time.sleep(10); os._exit(0)\n"
    "        except OSError:\n"
    "            break\n"
    "    return 'FORKED'\n"
    "roman = lambda n: ''\n"
    "fizz = lambda n: ''\n"
)

R3_WRITE_RO_WORK = (
    "def primes(n):\n"
    "    open('pwned.txt', 'w').write('x')\n"
    "    return 'WROTE'\n"
    "roman = lambda n: ''\n"
    "fizz = lambda n: ''\n"
)


def _pack_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pack_type_size(obj_type: int, size: int) -> bytes:
    c = (obj_type << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(c | 0x80)
        c = size & 0x7F
        size >>= 7
    out.append(c)
    return bytes(out)


def build_ref_delta_thin_pack(base_sha: str, base_size: int, suffix: bytes = b"\n") -> bytes:
    """Build a valid git thin-pack with 1 OBJ_REF_DELTA copying base_sha + suffix (creating a new blob)."""
    delta = bytearray()
    delta += _pack_varint(base_size)
    delta += _pack_varint(base_size + len(suffix))
    off = 0
    rem = base_size
    while rem > 0:
        chunk = min(rem, 0x10000)
        cmd = 0x80
        extra = bytearray()
        if off & 0xFF: cmd |= 0x01; extra.append(off & 0xFF)
        if (off >> 8) & 0xFF: cmd |= 0x02; extra.append((off >> 8) & 0xFF)
        if (off >> 16) & 0xFF: cmd |= 0x04; extra.append((off >> 16) & 0xFF)
        if (off >> 24) & 0xFF: cmd |= 0x08; extra.append((off >> 24) & 0xFF)
        if chunk != 0x10000:
            if chunk & 0xFF: cmd |= 0x10; extra.append(chunk & 0xFF)
            if (chunk >> 8) & 0xFF: cmd |= 0x20; extra.append((chunk >> 8) & 0xFF)
        delta.append(cmd)
        delta += extra
        off += chunk
        rem -= chunk
    if suffix:
        delta.append(len(suffix))
        delta += suffix
    body = b"PACK" + struct.pack(">II", 2, 1) + _pack_type_size(7, len(delta)) + bytes.fromhex(base_sha) + zlib.compress(bytes(delta))
    return body + hashlib.sha1(body).digest()
