"""Small synchronous MCP client for scripts. Use separate connections for parallel trials."""
import json
import os
import shlex
import subprocess

class Client:
    def __init__(self, command=None):
        self.proc = subprocess.Popen(command or shlex.split(os.environ.get("BUNSHIN_CLIENT", "bunshin-client")),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.seq = 0
        self.request("initialize", {"protocolVersion":"2025-06-18","capabilities":{},
                                    "clientInfo":{"name":"bunshin-driver","version":"1"}})
        self.send({"jsonrpc":"2.0","method":"notifications/initialized"})

    def send(self, frame):
        self.proc.stdin.write(json.dumps(frame) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params):
        self.seq += 1
        self.send({"jsonrpc":"2.0","id":self.seq,"method":method,"params":params})
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("worker closed the MCP connection")
        result = json.loads(line)
        if result.get("id") != self.seq or "error" in result:
            raise RuntimeError(str(result))
        return result["result"]

    def call(self, name, **args):
        result = self.request("tools/call", {"name":name,"arguments":args})
        text = result["content"][0]["text"]
        if result.get("isError"):
            raise RuntimeError(text)
        return json.loads(text)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Call a Bunshin MCP tool")
    parser.add_argument("tool")
    parser.add_argument("arguments", nargs="?", default="{}")
    args=parser.parse_args()
    with Client() as c:
        print(json.dumps(c.call(args.tool, **json.loads(args.arguments)), indent=2))
