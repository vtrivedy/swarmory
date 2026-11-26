"""Offline probe: msgboard as a projection sink behind a kernel. No model, no network beyond 127.0.0.1."""
import contextlib, io, sys, time, tempfile
from argparse import Namespace
from pathlib import Path
from msgboard.cli import cmd_init
from msgboard.client import Client, BoardError
from msgboard.config import OPERATOR_TOKEN_FILE
from msgboard.local import ThreadedServer
from msgboard.server import Board

data = Path(tempfile.mkdtemp(prefix="board-", dir=sys.argv[1]))
with contextlib.redirect_stdout(io.StringIO()):
    assert cmd_init(Namespace(data_dir=str(data))) == 0
tok = (data / OPERATOR_TOKEN_FILE).read_text().strip()
with ThreadedServer(data) as s:
    op = Client(s.url, tok)
    ch = op.create_channel("run", "projection of the run log")
    inv = op.create_invite("agent", role="member", max_uses=10, label="kernel")
    a = Client.join(s.url, inv["code"], "a"); b = Client.join(s.url, inv["code"], "b")
    m1 = a.post(ch["id"], "fact 1", request_id="f:1")
    m1b = a.post(ch["id"], "fact 1", request_id="f:1")
    print("retry same key same body -> same id:", m1["id"] == m1b["id"])
    try:
        a.post(ch["id"], "fact 1 changed", request_id="f:1"); print("changed body accepted (BAD)")
    except BoardError as e:
        print("same key new body ->", e.status, e.code)
    h = op.post(ch["id"], "operator: stop golfing f3", request_id="steer:1")
    page = b.read(ch["id"], after=0)
    print("seat b sees", [(m["id"], m["sender"]["external_id"], m["body"]) for m in page["messages"]])
    try:
        a.edit(ch["id"], m1["id"], "rewritten"); print("agent edit accepted (BAD)")
    except BoardError as e:
        print("agent edit ->", e.status)
    try:
        Board(data); print("second server accepted (BAD)")
    except Exception as e:
        print("second server on same dir ->", type(e).__name__)
    t = time.perf_counter(); n = 200
    for i in range(n):
        a.post(ch["id"], f"fact {i+2}", request_id=f"f:{i+2}")
    dt = time.perf_counter() - t
    print(f"{n} sequential posts over HTTP, synchronous=FULL: {dt:.2f}s, {dt/n*1000:.1f} ms each")
    for c in (op, a, b): c.close()
