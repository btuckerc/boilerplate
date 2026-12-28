#!/usr/bin/env python3
"""test_router.py ROUTER_BINARY: drives the built front door against a fake engine and a fake swap command."""
import concurrent.futures as cf, http.client, http.server, json, os, pathlib, socket, subprocess, sys, tempfile, threading, time
D = pathlib.Path(tempfile.mkdtemp()); spec = D / "serve.toml"; log = []; aborted = threading.Event()
def port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p
class E(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_GET(self): b = b'{"ok":1}'; self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        r = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); cur = spec.read_text().split('"')[1]
        log.append((r["model"], cur, time.time())); assert self.headers["Connection"] == "close"
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Connection", "close"); self.end_headers()
        try:
            for i in range(r.get("n", 3)): self.wfile.write(f"data: {i} {len(r.get('pad',''))}\n\n".encode()); self.wfile.flush(); time.sleep(r.get("gap", .01))
        except OSError: aborted.set()
        self.close_connection = True
class V(http.server.ThreadingHTTPServer): request_queue_size = 256
bp, rp = port(), port(); srv = V(("127.0.0.1", bp), E); threading.Thread(target=srv.serve_forever, daemon=True).start()
sw = D / "swap"; sw.write_text(f'#!/bin/sh\n[ -e {D}/broken ] && exit 1\necho swap $1 >> {D}/swaps\necho "served_model_name = \\"$1\\"" > {spec}\nsleep 1\n'); sw.chmod(0o755)
spec.write_text('served_model_name = "fast"\n')
(D / "c.json").write_text(json.dumps(dict(listen=rp, backend=bp, spec=str(spec), switch=["/usr/bin/env", str(sw)], quiet_s=1, patience_s=4, wait_s=8, models=[dict(id="smart", context=131072), dict(id="fast", context=262144)])))
P = subprocess.Popen([sys.argv[1], str(D / "c.json")]); time.sleep(.5)
def req(m, path="/v1/chat/completions", method="POST", **kw):
    c = http.client.HTTPConnection("127.0.0.1", rp, timeout=30); c.request(method, path, json.dumps(dict(model=m, **kw)) if method == "POST" else None); r = c.getresponse(); return r.status, r.read().decode()
swaps = lambda: (D / "swaps").read_text().split("\n")[:-1] if (D / "swaps").exists() else []
try:
    s, b = req("", "/v1/models", "GET"); ids = json.loads(b)["data"]; assert s == 200 and [(m["id"], m["loaded"]) for m in ids] == [("smart", False), ("fast", True)], b
    assert req("", "/health", "GET") == (200, '{"ok":1}'); print("ok models list and pass-through")
    assert req("fast")[1].count("data:") == 3 and not swaps(); assert req("nous")[0] == 200 and log[-1][0] == "fast"; print("ok loaded model, and 'nous' means the loaded one")
    assert req("fast", pad="x" * 3_000_000)[1].startswith("data: 0 3000000"); assert req("zzz")[0] == 404; print("ok 3 MB prompt; unknown model refused")
    with cf.ThreadPoolExecutor(40) as ex: assert all(x[1].count("data:") == 5 for x in ex.map(lambda i: req("fast", n=5, gap=.05), range(120))); print("ok 120 requests, 40 at once")
    with cf.ThreadPoolExecutor(4) as ex:
        a = ex.submit(req, "fast", n=20, gap=.1); time.sleep(.3); b = [ex.submit(req, "smart") for _ in range(2)]
        assert a.result()[1].count("data:") == 20 and all(x.result()[0] == 200 for x in b)
    assert swaps() == ["swap smart"] and log[-1][:2] == ("smart", "smart"); print("ok swap waits for the running reply; two waiters share one swap")
    stop = threading.Event(); bad = []
    def busy():
        while not stop.is_set():
            r = req("smart", n=5, gap=.05)
            if r[0] != 200: bad.append(r)
    T = [threading.Thread(target=busy) for _ in range(3)]; [t.start() for t in T]; t0 = time.time(); r = req("fast"); dt = time.time() - t0; time.sleep(.2); stop.set(); [t.join() for t in T]
    assert r[0] == 200 and 3.5 < dt < 8, (r, dt); assert not bad and all(m == c for m, c, _ in log), bad; print(f"ok a swap cannot starve under steady traffic ({dt:.1f} s), and no request met the wrong model")
    now = json.loads(req("", "/v1/models", "GET")[1])["data"]; a, b = [m["id"] for m in sorted(now, key=lambda m: not m["loaded"])]; n0 = len(swaps())
    with cf.ThreadPoolExecutor(4) as ex:  # both models wait when the reply ends: each gets its turn, and "nous" never causes a swap
        w = [ex.submit(req, a, n=60, gap=.1)]; time.sleep(.3); w.append(ex.submit(req, b)); time.sleep(4.3); w += [ex.submit(req, a), ex.submit(req, "nous")]
        assert [x.result()[0] for x in w] == [200] * 4, [x.result() for x in w]
    assert len(swaps()) - n0 <= 2, swaps(); assert all(m == c for m, c, _ in log); print("ok opposing waiters both get served")
    assert req("nous", metadata=dict(model="nous"))[0] == 200 and log[-1][0] != "nous"; r = http.client.HTTPConnection("127.0.0.1", rp, timeout=30); r.request("POST", "/v1/chat/completions", '{"metadata":{"model":"nous"},"model":"nous"}'); assert r.getresponse().status == 200 and log[-1][0] != "nous"; print("ok only the request's own model name is replaced")
    c = socket.create_connection(("127.0.0.1", rp)); body = json.dumps(dict(model=spec.read_text().split('"')[1], n=200, gap=.05)).encode(); c.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(body) + body); c.recv(100); c.close(); assert aborted.wait(3); print("ok a client that leaves stops its reply")
    (D / "broken").write_text(""); other = "smart" if "fast" in spec.read_text() else "fast"; time.sleep(1.2); assert req(other)[0] == 503; (D / "broken").unlink(); assert req(other)[0] == 200; print("ok a failed swap answers 503, and the next try works")
    srv.shutdown(); srv.server_close(); assert req(other)[0] == 503; print("ok 503 while the engine is down")
finally: P.kill()
