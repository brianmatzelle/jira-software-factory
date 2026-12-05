"""sosa.py: the hub's client for the factory's own sosa daemon (<sosa home>/sosad.sock). Stdlib only.

Every VM in the factory is a box this daemon owns. The hub never touches a hypervisor: it asks for a box, starts
it, sends it a turn (an NDJSON stream of facts, delta, tool, done | error), runs a command in it, or deletes it.
"""
import http.client
import json
import os
import socket


class SosaError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class _UnixConn(http.client.HTTPConnection):
    def __init__(self, path, timeout=None):
        super().__init__("sosad", timeout=timeout)
        self.upath = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.upath)


class Daemon:
    def __init__(self, home):
        self.home = os.path.abspath(os.path.expanduser(home))
        self.sock = os.path.join(self.home, "sosad.sock")

    def request(self, method, path, body=None, timeout=30):
        c = _UnixConn(self.sock, timeout)
        data, headers = None, {}
        if body is not None:
            data = json.dumps(body).encode()
            headers = {"Content-Type": "application/json", "Content-Length": str(len(data))}
        try:
            c.request(method, path, body=data, headers=headers)
            return c, c.getresponse()
        except (OSError, http.client.HTTPException) as e:
            c.close()
            raise SosaError(503, f"the sosa daemon isn't answering at {self.sock} ({e})")

    def call(self, method, path, body=None, timeout=30):
        c, r = self.request(method, path, body, timeout)
        try:
            raw = r.read()
        except (OSError, http.client.HTTPException) as e:
            raise SosaError(502, f"the daemon's answer was cut short ({e})")
        finally:
            c.close()
        try:
            d = json.loads(raw) if raw else {}
        except ValueError:
            d = {"error": raw.decode(errors="replace")[:300]}
        if r.status >= 400:
            raise SosaError(r.status, d.get("error") or f"HTTP {r.status}")
        return d

    def stream(self, method, path, body=None, timeout=7200):
        """NDJSON events, one dict each, until the response ends."""
        c, r = self.request(method, path, body, timeout)
        try:
            if r.status >= 400:
                raw = r.read()
                try:
                    msg = json.loads(raw).get("error")
                except ValueError:
                    msg = raw.decode(errors="replace")[:300]
                raise SosaError(r.status, msg or f"HTTP {r.status}")
            buf = b""
            while True:
                try:
                    chunk = r.read1(65536)
                except (OSError, http.client.HTTPException) as e:
                    raise SosaError(502, f"the stream from the daemon broke ({e})")
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        try:
                            yield json.loads(line)
                        except ValueError:
                            pass
            if buf.strip():
                try:
                    yield json.loads(buf)
                except ValueError:
                    pass
        finally:
            c.close()

    # -- the daemon
    def health(self):
        return self.call("GET", "/v1/health", timeout=10)

    def add_stack(self, path):
        return self.call("POST", "/v1/stacks", {"path": path}, timeout=60)

    def images(self):
        return self.call("GET", "/v1/images", timeout=20)

    def bake(self, stack):
        return self.stream("POST", "/v1/images", {"stack": stack}, timeout=4 * 3600)

    # -- boxes
    def boxes(self):
        return self.call("GET", "/v1/boxes", timeout=60)

    def box(self, name):
        try:
            return self.call("GET", f"/v1/boxes/{name}", timeout=60)
        except SosaError as e:
            if e.status in (400, 404) and ("no box" in str(e) or "no such" in str(e) or e.status == 404):
                return None
            raise

    def create(self, name, stack, mem=None, cpus=None, disk=None, idle=0, owner="", start=True):
        body = {"name": name, "stack": stack, "owner": owner, "idle": idle, "start": start, "auth": "relay"}
        for k, v in (("mem", mem), ("cpus", cpus), ("disk", disk)):
            if v:
                body[k] = v
        return self.call("POST", "/v1/boxes", body, timeout=480)

    def start(self, name):
        return self.call("POST", f"/v1/boxes/{name}/start", {}, timeout=480)

    def push(self, name):
        """The stack as it is on the host now (its tools, its settings), into a running box made from an older one."""
        return self.call("POST", f"/v1/boxes/{name}/push", {"stack": True}, timeout=240)

    def stop(self, name):
        return self.call("POST", f"/v1/boxes/{name}/stop", {}, timeout=240)

    def delete(self, name):
        try:
            return self.call("DELETE", f"/v1/boxes/{name}", timeout=240)
        except SosaError as e:
            if e.status in (400, 404):
                return None
            raise

    def turn(self, name, text, who="factory", role="owner", channel="factory", **opts):
        body = {"text": text, "who": who, "role": role, "channel": channel}
        body.update({k: v for k, v in opts.items() if v is not None})
        return self.stream("POST", f"/v1/boxes/{name}/turn", body)

    def cancel(self, name):
        return self.call("POST", f"/v1/boxes/{name}/cancel", {})

    def new(self, name):
        return self.call("POST", f"/v1/boxes/{name}/new", {})

    def exec(self, name, argv, user=None, cwd=None, stdin=None, timeout=120):
        body = {"argv": argv, "timeout": timeout}
        for k, v in (("user", user), ("cwd", cwd), ("stdin", stdin)):
            if v is not None:
                body[k] = v
        return self.call("POST", f"/v1/boxes/{name}/exec", body, timeout=timeout + 30)

    def sh(self, name, script, user=None, cwd=None, stdin=None, timeout=120):
        """A shell script in the box; its stdout, or SosaError with the tail of what it said."""
        r = self.exec(name, ["bash", "-c", script], user=user, cwd=cwd, stdin=stdin, timeout=timeout)
        if r.get("rc") != 0:
            tail = ((r.get("stderr") or "") + (r.get("stdout") or "")).strip()[-600:]
            raise SosaError(500, f"in {name}: rc {r.get('rc')}: {tail}")
        return r.get("stdout") or ""

    def put(self, name, path, text, mode="0644", owner="root"):
        self.sh(name, f'install -D -m {mode} -o {owner} -g {owner} /dev/stdin "$0"'.replace('"$0"', _q(path)), stdin=text)

    def transcript(self, name, n=50):
        return self.call("GET", f"/v1/boxes/{name}/transcript?n={n}", timeout=30).get("turns") or []


def _q(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


q = _q
