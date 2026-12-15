import json, sys, http.server, threading
SCRIPT = json.load(open(sys.argv[2]))
LOG = open(sys.argv[3], "a")
idx = {"i": 0}
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        self._send(200, {"data":[{"id":"mock"}]})
    def do_POST(self):
        n = int(self.headers.get("Content-Length","0")); body = json.loads(self.rfile.read(n) or b"{}")
        msgs = body.get("messages", [])
        LOG.write(json.dumps({"i": idx["i"], "n_msgs": len(msgs), "last": (msgs[-1]["content"] if msgs else "")[:1500] if isinstance(msgs[-1].get("content") if msgs else "", str) else str(msgs[-1])[:1500], "sys": (msgs[0]["content"][:300] if msgs and isinstance(msgs[0].get("content"),str) else ""), "keys": sorted(body.keys())}, ensure_ascii=False)+"\n"); LOG.flush()
        i = idx["i"]; idx["i"] += 1
        content = SCRIPT[i] if i < len(SCRIPT) else json.dumps({"action":"finish","params":{"summary":"out of script"}})
        if not isinstance(content, str): content = json.dumps(content, ensure_ascii=False)
        self._send(200, {"id":f"r{i}","object":"chat.completion","model":"mock","choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":content}}],"usage":{"prompt_tokens":10,"completion_tokens":5}})
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
