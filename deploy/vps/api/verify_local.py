"""Local deployment validation of the API container (run on the Docker host with root, against the running `api` service).
Needs: .api-test.token (plaintext test bearer) and .api-test.env (API_TOKEN_SHA256, API_DB_PASSWORD) in the project directory,
a temporary login role created for the test (same grants as plugins_api), the service started through compose.api.yaml with
API_DB_USER pointing at that role. Prints PASS/FAIL per check, never secrets. Remove the role, files and container afterwards."""
import http.client, json, os, re, socket, subprocess, sys, time
TOKEN = open(os.path.join(os.environ.get("PROJECT_DIR", "/opt/obsidian-index"), ".api-test.token")).read().strip()
ENV = dict(l.split("=", 1) for l in open(os.path.join(os.environ.get("PROJECT_DIR", "/opt/obsidian-index"), ".api-test.env")).read().split("\n") if "=" in l)
PW, DIGEST = ENV["API_DB_PASSWORD"], ENV["API_TOKEN_SHA256"]
B = "/obsidian-plugins/v1"
res = []
def chk(name, ok, info=""):
    res.append(bool(ok)); print(("PASS " if ok else "FAIL ") + name + ((" | " + str(info)) if info != "" else ""))
def req(method, path, token=TOKEN, headers=None, body=None, raw_headers=None):
    c = http.client.HTTPConnection("127.0.0.1", 8787, timeout=30)
    h = dict(headers or {})
    if token: h["Authorization"] = "Bearer " + token
    c.request(method, path, body=body, headers=h)
    r = c.getresponse(); data = r.read(); c.close()
    hd = {k.lower(): v for k, v in r.getheaders()}
    try: j = json.loads(data)
    except Exception: j = None
    return r.status, j, hd, data
def sh(cmd, inp=None):
    return subprocess.run(cmd, input=inp, capture_output=True, text=True, timeout=120)
CT = "obsidian-index-api-1"
# ---------- healthcheck
st = sh(["docker", "inspect", "-f", "{{.State.Health.Status}} fails={{.State.Health.FailingStreak}} restarts={{.RestartCount}}", CT]).stdout.strip()
chk("healthcheck status", st.startswith("healthy"), st)
s, j, hd, _ = req("GET", "/healthz", token=None); chk("/healthz open, trivial body", s == 200 and j == {"ok": True}, j)
s, j, hd, _ = req("GET", "/healthz?x=" + "a" * 100, token=None); chk("/healthz ignores query", s == 200)
s, j, hd, _ = req("GET", "/healthz/", token=None); chk("/healthz/ not special (needs auth)", s == 401)
hc = sh(["docker", "exec", CT, "python", "-I", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=3).status == 200 else 1)"])
chk("healthcheck command exit 0 from inside", hc.returncode == 0)
bad = sh(["docker", "exec", CT, "python", "-I", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9/healthz', timeout=3).status == 200 else 1)"])
chk("healthcheck command fails when service unreachable", bad.returncode != 0)
# ---------- auth
for name, hv in (("none", None), ("wrong", "Bearer " + "0" * 48), ("empty", "Bearer "), ("basic", "Basic abc"), ("lowercase scheme", "bearer " + TOKEN), ("raw token", TOKEN), ("token with suffix", "Bearer " + TOKEN + "x"), ("long", "Bearer " + "a" * 5000)):
    h = {"Authorization": hv} if hv is not None else {}
    c = http.client.HTTPConnection("127.0.0.1", 8787, timeout=10)
    try:
        c.request("GET", B + "/status", headers=h); r = c.getresponse(); r.read(); s = r.status
    except Exception as e: s = type(e).__name__
    chk("auth rejected: " + name, s in (401, 431), s)
s, j, hd, _ = req("GET", B + "/status"); chk("auth accepted", s == 200 and j["plugins"]["total"] > 11000, (s, j and j["plugins"]))
s, j, hd, _ = req("GET", "/other", token=None); chk("unknown path unauthenticated -> 401 (no route disclosure)", s == 401)
s, j, hd, _ = req("GET", B + "/nope"); chk("unknown route authenticated -> 404", s == 404)
t0 = time.time(); [req("GET", B + "/status", token="x" * 40) for _ in range(5)]; chk("repeated bad tokens still served quickly", time.time() - t0 < 5, round(time.time() - t0, 2))
# ---------- methods
for m in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"):
    s1 = req(m, B + "/status")[0]; s2 = req(m, B + "/status", token=None)[0]
    chk("method " + m, s1 == 405 and s2 == 405, (s1, s2))
for m in ("TRACE", "CONNECT", "PROPFIND", "BREW"):
    c = http.client.HTTPConnection("127.0.0.1", 8787, timeout=10)
    try:
        c.request(m, B + "/status", headers={"Authorization": "Bearer " + TOKEN}); r = c.getresponse(); b = r.read(); s = r.status; cc = r.getheader("cache-control")
    except Exception as e: s, cc = type(e).__name__, None
    chk("method " + m + " not 2xx, JSON no-store", isinstance(s, int) and s in (405, 501) and cc == "no-store", (s, "cc=" + str(cc)))
# ---------- bounded input
chk("URL > 4096", req("GET", B + "/status?q=" + "a" * 5000)[0] == 414)
chk("q > 500 chars", req("GET", B + "/discover?q=" + "a" * 501)[0] == 400)
chk("21+ query fields -> 400", req("GET", B + "/discover?" + "&".join("p%d=1" % i for i in range(30)) + "&q=x")[0] == 400)
s, j, _, _ = req("GET", B + "/discover?q=quick+capture&k=99999"); chk("k clamped to 25", s == 200 and len(j["results"]) <= 25, len(j["results"]))
s, j, _, _ = req("GET", B + "/enumerate?plugin=quickadd&scope=all&limit=999999"); chk("limit clamped to 500", s == 200 and len(j["items"]) <= 500, len(j["items"]))
chk("repeated parameter", req("GET", B + "/discover?q=a&q=b")[0] == 400)
chk("non-numeric k", req("GET", B + "/discover?q=a&k=abc")[0] == 400)
chk("negative k", req("GET", B + "/discover?q=a&k=-1")[0] == 400)
chk("null byte", req("GET", B + "/discover?q=a%00b")[0] == 400)
chk("bad cursor", req("GET", B + "/enumerate?plugin=quickadd&cursor=1;2")[0] == 400)
chk("bad scope", req("GET", B + "/enumerate?plugin=quickadd&scope=../../etc")[0] == 400)
chk("21 files in scope", req("GET", B + "/enumerate?plugin=quickadd&scope=" + "files:" + "%0A".join("f%d" % i for i in range(21)))[0] == 400)
chk("path traversal in path param harmless", req("GET", B + "/section?plugin=quickadd&path=../../etc/passwd")[0] == 404)
chk("encoded slash route", req("GET", B + "%2Fstatus")[0] in (404, 401))
s, j, _, _ = req("GET", B + "/search?plugin=quickadd&q=%27%3B+drop+table+chunks%3B--"); chk("SQL-looking input harmless", s == 200)
chk("request body rejected", req("GET", B + "/status", headers={"Content-Length": "4"}, body=b"abcd")[0] == 400)
c = socket.create_connection(("127.0.0.1", 8787), timeout=10)
c.sendall(("GET %s/status HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n" % (B, TOKEN)).encode())
d = c.recv(200).decode("latin1"); c.close(); chk("chunked body rejected", " 400 " in d.split("\r\n")[0], d.split("\r\n")[0])
c = socket.create_connection(("127.0.0.1", 8787), timeout=10)
try:
    c.sendall(b"GET /" + b"a" * 70000 + b" HTTP/1.1\r\n\r\n"); d = c.recv(100).decode("latin1")
except Exception as e: d = "reset " + type(e).__name__
c.close()
chk("65k request line rejected (4xx or reset, never 2xx)", " 414 " in d.split("\r\n")[0] or " 400 " in d.split("\r\n")[0] or d.startswith("reset") or d == "", d.split("\r\n")[0])
c = socket.create_connection(("127.0.0.1", 8787), timeout=10); c.sendall(b"GET " + B.encode() + b"/status HTTP/1.1\r\n" + b"".join(b"X-%d: y\r\n" % i for i in range(200)) + b"\r\n"); d = c.recv(100).decode("latin1"); c.close()
chk("200 headers rejected/401", d.split("\r\n")[0][9:12] in ("431", "400", "401"), d.split("\r\n")[0])
t0 = time.time(); c = socket.create_connection(("127.0.0.1", 8787), timeout=40); c.sendall(b"GET /obso"); 
try: d = c.recv(100)
except Exception as e: d = b"timeout"
c.close(); chk("stalled client dropped within ~20 s", time.time() - t0 < 25 and d in (b"", b"timeout") or time.time() - t0 < 25, round(time.time() - t0, 1))
s, j, _, _ = req("GET", B + "/status"); chk("service still healthy after abuse", s == 200)
# ---------- cache headers
for name, args in (("200 data", ("GET", B + "/status")), ("200 search", ("GET", B + "/search?plugin=quickadd&q=macro")), ("401", ("GET", B + "/status", None)), ("404", ("GET", B + "/nope")), ("405", ("POST", B + "/status")),
                   ("400", ("GET", B + "/discover?q=a&k=x")), ("414", ("GET", B + "/status?q=" + "a" * 5000)), ("healthz", ("GET", "/healthz", None))):
    kw = {"token": args[2]} if len(args) > 2 else {}
    s, j, hd, _ = req(args[0], args[1], **kw)
    chk("no-store: " + name, hd.get("cache-control") == "no-store" and "etag" not in hd and "last-modified" not in hd and "expires" not in hd, (s, hd.get("cache-control")))
s, j, hd, _ = req("GET", B + "/status"); chk("response hygiene headers", hd.get("x-content-type-options") == "nosniff" and "server" not in {k for k in hd if "python" in hd[k].lower()} and hd.get("content-type", "").startswith("application/json"), {k: hd[k] for k in ("server", "content-type") if k in hd})
# ---------- logs
time.sleep(1)
logs = sh(["docker", "logs", CT]).stdout + sh(["docker", "logs", CT]).stderr
req("GET", B + "/search?plugin=quickadd&q=" + TOKEN[:20] + "&secret=" + PW[:12])
logs = sh(["docker", "logs", CT]); logs = logs.stdout + logs.stderr
chk("logs: no token/password/digest/header names", not any(x in logs for x in (TOKEN, PW, DIGEST, "Bearer", "Authorization", TOKEN[:20], PW[:12])), "%d lines" % len(logs.splitlines()))
print("log sample:", " / ".join(sorted(set(re.sub(r"\d+", "N", l) for l in logs.splitlines()))[:8]))
dblogs = sh(["docker", "logs", "obsidian-index-db-1", "--since", "30m"]); dl = dblogs.stdout + dblogs.stderr
chk("db logs (30 min): no api password", PW not in dl)
# ---------- database login and permissions (real login with the container's own environment)
probe = r'''
import os, sys, psycopg
def conn(**kw):
    a = dict(host=os.environ["PGHOST"], dbname=os.environ["PGDATABASE"], user=os.environ["API_DB_USER"], password=os.environ["API_DB_PASSWORD"], autocommit=True, connect_timeout=5); a.update(kw)
    return psycopg.connect(**a)
RO = "-c default_transaction_read_only=on"
def chk(n, ok, i=""): print(("PASS " if ok else "FAIL ") + n + ((" | " + str(i)) if i != "" else ""))
c = conn(); r = c.execute("select current_user, session_user, inet_client_addr() is not null, ssl_is_used from pg_stat_ssl where pid = pg_backend_pid()").fetchone() if False else c.execute("select current_user, session_user").fetchone()
chk("real login as dedicated test role", r == (os.environ["API_DB_USER"], os.environ["API_DB_USER"]), r)
r = c.execute("select rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolconnlimit from pg_roles where rolname = current_user").fetchone()
chk("role attributes minimal", r[:5] == (False, False, False, False, False), r)
chk("memberships only plugins_reader", [x[0] for x in c.execute("select g.rolname from pg_auth_members m join pg_roles g on g.oid = m.roleid join pg_roles u on u.oid = m.member where u.rolname = current_user").fetchall()] == ["plugins_reader"])
priv = c.execute("select table_name, string_agg(distinct privilege_type, ',') from information_schema.table_privileges where grantee in (current_user, 'plugins_reader', 'PUBLIC') and table_schema = 'public' group by 1 order by 1").fetchall()
chk("only SELECT on every table/view", all(p == "SELECT" for _, p in priv) and len(priv) >= 10, dict(priv))
chk("no CREATE on schema public", not c.execute("select has_schema_privilege(current_user, 'public', 'CREATE')").fetchone()[0])
chk("can read data", c.execute("select count(*) from plugins").fetchone()[0] > 11000)
for sql in ("create table zz(a int)", "insert into plugins(id,content_hash,seq) values ('zz','x',0)", "update plugins set delisted = true", "delete from chunks", "truncate chunks", "drop table chunks", "create role zz", "select pg_read_file('/etc/passwd')", "select * from pg_authid limit 1", "copy plugins to program 'id'", "set role plugins_admin", "create extension if not exists plpython3u", "select lo_import('/etc/passwd')"):
    try:
        c.execute(sql); chk("blocked (read-only session): " + sql[:38], False)
    except Exception as e:
        chk("blocked (read-only session): " + sql[:38], True, type(e).__name__)
c.close()
RO = "-c default_transaction_read_only=on"
c = conn(options=RO)
for sql in ("alter role current_user password 'zz'", "create temp table zz(a int)"):
    try:
        c.execute(sql); chk("blocked (server-style read-only session): " + sql[:30], False)
    except Exception as e:
        chk("blocked (server-style read-only session): " + sql[:30], type(e).__name__ == "ReadOnlySqlTransaction", type(e).__name__)
c.close()
c = conn(); c.execute("begin"); c.execute("set transaction read write")
for sql in ("insert into plugins(id,content_hash,seq) values ('zz','x',0)", "update plugins set delisted = true", "delete from chunks", "truncate chunks", "drop table chunks", "create table zz(a int)", "alter table plugins add column zz int", "select pg_read_file('/etc/passwd')", "select * from pg_authid limit 1", "set role plugins_admin"):
    c.execute("rollback"); c.execute("begin"); c.execute("set transaction read write")
    try:
        c.execute(sql); chk("blocked by privileges even in forced read-write txn: " + sql[:34], False)
    except Exception as e:
        chk("blocked by privileges even in forced read-write txn: " + sql[:34], type(e).__name__ == "InsufficientPrivilege", type(e).__name__)
c.close()
c = conn(); before = c.execute("select count(*) from information_schema.table_privileges where grantee = 'PUBLIC'").fetchone()[0]
c.execute("grant all on plugins to public"); c.execute("grant all on all tables in schema public to plugins_api_test")
after = c.execute("select count(*) from information_schema.table_privileges where grantee = 'PUBLIC'").fetchone()[0]
chk("GRANT by the API role changes nothing", before == after, (before, after))
c.execute("select count(*) from plugins"); chk("still SELECT-only after GRANT attempts", not c.execute("select has_table_privilege(current_user, 'plugins', 'INSERT') or has_table_privilege(current_user, 'plugins', 'UPDATE') or has_table_privilege(current_user, 'plugins', 'DELETE')").fetchone()[0])
c.close()
try:
    conn(password="wrong-password"); chk("wrong password rejected", False)
except Exception as e: chk("wrong password rejected", True, type(e).__name__)
try:
    conn(user="plugins_admin", password=os.environ["API_DB_PASSWORD"]); chk("admin login with the API password rejected", False)
except Exception as e: chk("admin login with the API password rejected", True, type(e).__name__)
try:
    conn(user="plugins_api"); chk("plugins_api (no password) cannot log in over the network", False)
except Exception as e: chk("plugins_api (no password) cannot log in over the network", True, type(e).__name__)
conns = [conn() for _ in range(5)]
try:
    conn(); chk("connection limit enforced (5)", False)
except Exception as e: chk("connection limit enforced (5)", "too many" in str(e).lower() or type(e).__name__ == "OperationalError", type(e).__name__)
[x.close() for x in conns]
c = conn(options="-c statement_timeout=500")
try:
    c.execute("select pg_sleep(3)"); chk("statement_timeout honoured", False)
except Exception as e: chk("statement_timeout honoured", type(e).__name__ == "QueryCanceled", type(e).__name__)
c = conn()
from psycopg import sql as _s
for label, q in (("self password change (set to its current value)", _s.SQL("alter role current_user password {}").format(_s.Literal(os.environ["API_DB_PASSWORD"]))), ("temp table", _s.SQL("create temp table zz(a int)"))):
    try: c.execute(q); print("INFO allowed with a read-write session: " + label)
    except Exception as e: print("INFO blocked: " + label, type(e).__name__)
c.close()
'''
r = sh(["docker", "exec", "-i", CT, "python", "-I", "-"], probe)
print(r.stdout.strip()); 
if r.returncode or r.stderr.strip(): print("probe stderr:", r.stderr.strip()[-600:])
res += [l.startswith("PASS") for l in r.stdout.splitlines() if l.startswith(("PASS", "FAIL"))]
# was the server's own session really that role? check the live activity during a request
import threading
seen = []
def poll():
    for _ in range(40):
        o = sh(["docker", "exec", "obsidian-index-db-1", "psql", "-U", "plugins_admin", "-d", "plugins", "-Atc", "select usename, count(*) from pg_stat_activity where usename like 'plugins_api%' group by 1"]).stdout.strip()
        if o: seen.append(o)
        time.sleep(0.05)
th = threading.Thread(target=poll); th.start()
for _ in range(30): req("GET", B + "/enumerate?plugin=quickadd&scope=all&limit=500")
th.join(); chk("server sessions seen in pg_stat_activity as the test role", any(x.startswith("plugins_api_test") for x in seen), seen[:1])
chk("server never used another login", all(l.startswith("plugins_api_test") for x in seen for l in x.splitlines()), sorted(set(seen))[:3])
# ---------- container security
ins = json.loads(sh(["docker", "inspect", CT]).stdout)[0]; hc = ins["HostConfig"]; cfg = ins["Config"]
chk("read-only rootfs", hc["ReadonlyRootfs"] is True)
chk("cap_drop ALL, no cap_add", hc["CapDrop"] == ["ALL"] and not hc["CapAdd"], (hc["CapDrop"], hc["CapAdd"]))
chk("no-new-privileges", "no-new-privileges:true" in hc["SecurityOpt"], hc["SecurityOpt"])
chk("not privileged, no host pid/net/ipc", not hc["Privileged"] and hc["PidMode"] == "" and hc["NetworkMode"] != "host" and hc["IpcMode"] in ("private", ""), (hc["PidMode"], hc["NetworkMode"], hc["IpcMode"]))
chk("memory 256 MB, cpus 0.5, pids 64", hc["Memory"] == 268435456 and hc["NanoCpus"] == 500000000 and hc["PidsLimit"] == 64, (hc["Memory"], hc["NanoCpus"], hc["PidsLimit"]))
chk("runs as non-root user", cfg["User"] == "docsapi" , cfg["User"])
chk("no bind mounts / volumes", not ins["Mounts"], ins["Mounts"])
chk("no devices, no extra hosts", not hc.get("Devices") and not hc.get("ExtraHosts"))
chk("port published on loopback only", hc["PortBindings"] == {"8787/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8787"}]}, hc["PortBindings"])
chk("only the project network", list(ins["NetworkSettings"]["Networks"]) == ["obsidian-index_default"], list(ins["NetworkSettings"]["Networks"]))
chk("log rotation configured", hc["LogConfig"]["Config"].get("max-size") == "10m")
inside = r'''
import os
s = open("/proc/self/status").read()
f = {l.split(":")[0]: l.split(":")[1].strip() for l in s.splitlines() if ":" in l}
print("uid", os.getuid(), "gid", os.getgid(), "CapEff", f["CapEff"], "CapBnd", f["CapBnd"], "NoNewPrivs", f["NoNewPrivs"], "Seccomp", f["Seccomp"])
for p in ("/app/x", "/etc/x", "/usr/x", "/proc/sys/kernel/hostname"):
    try: open(p, "w").write("x"); print("WRITABLE", p)
    except Exception as e: print("not writable", p, type(e).__name__)
try: open("/tmp/ok", "w").write("x"); print("tmp writable")
except Exception as e: print("tmp NOT writable", type(e).__name__)
import socket
for h, p in (("169.254.169.254", 80), ("db", 5432), ("host.docker.internal", 22)):
    try: socket.create_connection((h, p), timeout=3).close(); print("reach", h, p, "yes")
    except Exception as e: print("reach", h, p, "no", type(e).__name__)
print("env names", sorted(k for k in os.environ if k.startswith(("API_", "PG", "BIND", "PORT"))))
'''
o = sh(["docker", "exec", "-i", CT, "python", "-I", "-"], inside).stdout.strip(); print(o)
chk("inside: uid 10002, CapEff 0, NoNewPrivs 1, seccomp filter", re.search(r"uid 10002 .*CapEff 0000000000000000 CapBnd 0000000000000000 NoNewPrivs 1 Seccomp 2", o) is not None)
chk("inside: rootfs not writable, /tmp writable", "WRITABLE" not in o and "tmp writable" in o)
chk("inside: IMDS unreachable", "reach 169.254.169.254 80 no" in o)
ss = sh(["ss", "-ltnH"]).stdout; chk("host listens on 127.0.0.1:8787 only", re.search(r"127\.0\.0\.1:8787\b", ss) and not re.search(r"(0\.0\.0\.0|\*|\[::\]):8787\b", ss))
ips = [i for i in sh(["hostname", "-I"]).stdout.split() if ":" not in i and not i.startswith(("127.", "172.17.", "172.18.", "172.19.", "172.2", "10.0.0.1"))]
bad = []
for ip in ips[:3]:
    try: socket.create_connection((ip, 8787), timeout=3).close(); bad.append(ip)
    except Exception: pass
chk("not reachable on the host's other addresses", not bad, ("tested %d addresses" % len(ips[:3]), "reachable: %s" % bad if bad else "none"))
chk("db port not published", json.loads(sh(["docker", "inspect", "obsidian-index-db-1"]).stdout)[0]["HostConfig"]["PortBindings"] in ({}, None))
print("RESULT", "ALL PASS" if all(res) else "FAILURES %d" % res.count(False), len(res), "checks")