"""okfmem mcp (#147): stdio + Access-gated HTTP MCP server over the store.
Synthetic stores, a local bare remote, and a stubbed get-identity — no network."""

import base64
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import ROOT
from plugins import memory_mcp as mm

TEAM, AUD, NOW = "acme", "aud-123", 1_000_000.0


def page(d, slug, labels=(), typ="feedback", body="watch the pool\n", desc="d"):
    fm = [f"name: {slug}", f"description: {desc}", f"type: {typ}"]
    if labels:
        fm.append(f"labels: [{', '.join(labels)}]")
    (d / f"{slug}.md").write_text(
        "---\n" + "\n".join(fm) + "\n---\n\n" + body, encoding="utf-8"
    )


@pytest.fixture
def store(tmp_path):
    (tmp_path / "pages").mkdir()
    page(tmp_path / "pages", "gaal-a", ["repo:gaal"], body="watch watch\n")
    page(tmp_path / "pages", "hive-b", ["repo:hive"])
    page(tmp_path / "pages", "me-c", ["repo:gaal"], typ="user")
    (tmp_path / "views" / "gaal").mkdir(parents=True)
    (tmp_path / "views" / "gaal" / "MEMORY.md").write_text("# gaal index\n")
    (tmp_path / "views" / "hive").mkdir(parents=True)
    (tmp_path / "views" / "hive" / "MEMORY.md").write_text("# hive index\n")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "gaal.md").write_text("gaal state\n")
    return str(tmp_path)


def call(store, scope, name, args, caller="local"):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": name, "arguments": args}}
    r = mm.handle_message(store, scope, msg, caller)["result"]
    return r["isError"], r["content"][0]["text"]


def remote(labels=("repo:gaal",), user=False):
    return mm.Scope(labels, allow_user=user)


def test_stdio_find_matches_cli_order(store):
    stdin = io.StringIO("\n".join(json.dumps(m) for m in [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "find", "arguments": {"terms": ["watch"]}}},
        {"jsonrpc": "2.0", "id": 4, "method": "nope"},
    ]) + "\n")
    out = io.StringIO()
    mm.serve_stdio(store, stdin, out)
    resps = [json.loads(x) for x in out.getvalue().splitlines()]
    assert [r["id"] for r in resps] == [1, 2, 3, 4]
    assert resps[0]["result"]["capabilities"] == {"tools": {}}
    assert {t["name"] for t in resps[1]["result"]["tools"]} == set(mm.TOOLS)
    got = json.loads(resps[2]["result"]["content"][0]["text"])
    cli = subprocess.run(
        [sys.executable, os.path.join(ROOT, "okfmem"), "find", "watch", "--json",
         "--store", store], capture_output=True, text=True, timeout=60)
    assert cli.returncode == 0, cli.stderr
    assert [r["path"] for r in got] == [r["path"] for r in json.loads(cli.stdout)]
    assert len(got) == 3
    assert resps[3]["error"]["code"] == -32601


def test_propose_page_schema_requires_repo():
    assert mm.TOOLS["propose_page"][3] == ["name", "text", "repo"]


def test_initialize_answers_a_supported_protocol_version():
    def init(version):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": version}}
        return mm.handle_message("", mm.LOCAL, msg)["result"]["protocolVersion"]
    assert init("2025-11-25") == "2025-11-25"
    assert init("2024-11-05") == "2024-11-05"
    assert init("1999-01-01") == mm.PROTOCOL_VERSIONS[0]
    assert mm.PROTOCOL_VERSIONS[0] == "2025-11-25"


def test_initialize_never_answers_a_stateless_revision():
    msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
           "params": {"protocolVersion": "2026-07-28"}}
    assert mm.handle_message("", mm.LOCAL, msg)["result"]["protocolVersion"] == "2025-11-25"


def modern(method, version="2026-07-28", **params):
    meta = {mm.META_VERSION: version, mm.META_CAPS: {}}
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": meta}}


def test_server_discover_names_2026_07_28_first_and_the_tools_capability():
    r = mm.handle_message("", mm.LOCAL, modern("server/discover"))["result"]
    assert r["resultType"] == "complete"
    assert r["supportedVersions"] == ["2026-07-28", *mm.PROTOCOL_VERSIONS]
    assert r["capabilities"] == {"tools": {}}
    assert r["_meta"][mm.META_SERVER] == {"name": "okfmem", "version": "1"}
    assert r["ttlMs"] > 0 and r["cacheScope"] == "private"


def test_stateless_tools_list_and_call_are_complete_results(store):
    lst = mm.handle_message(store, mm.LOCAL, modern("tools/list"))["result"]
    assert lst["resultType"] == "complete" and lst["cacheScope"] == "private"
    assert {t["name"] for t in lst["tools"]} == set(mm.TOOLS) and lst["ttlMs"] > 0
    msg = modern("tools/call", name="find", arguments={"terms": ["watch"]})
    r = mm.handle_message(store, mm.LOCAL, msg)["result"]
    assert r["resultType"] == "complete" and r["isError"] is False
    assert len(json.loads(r["content"][0]["text"])) == 3
    assert r["_meta"][mm.META_SERVER]["name"] == "okfmem"


def test_stateless_request_without_meta_or_with_unknown_version_is_refused():
    def error(msg):
        return mm.handle_message("", mm.LOCAL, msg)["error"]
    bare = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}}
    assert error(bare)["code"] == -32602
    no_caps = modern("tools/list")
    del no_caps["params"]["_meta"][mm.META_CAPS]
    assert error(no_caps)["code"] == -32602
    e = error(modern("tools/list", version="2099-01-01"))
    assert e["code"] == -32022
    assert e["data"] == {"supported": list(mm.SUPPORTED_VERSIONS), "requested": "2099-01-01"}
    assert error(modern("ping"))["code"] == -32601
    assert error(modern("nope"))["code"] == -32601


def test_stdio_serves_both_eras_in_one_process(store):
    stdin = io.StringIO("\n".join(json.dumps(m) for m in [
        modern("server/discover"),
        {"jsonrpc": "2.0", "id": 2, "method": "initialize",
         "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
    ]) + "\n")
    out = io.StringIO()
    mm.serve_stdio(store, stdin, out)
    discover, init, tools = [json.loads(x)["result"] for x in out.getvalue().splitlines()]
    assert discover["supportedVersions"][0] == "2026-07-28"
    assert init["protocolVersion"] == "2025-11-25"
    assert "resultType" not in tools and {t["name"] for t in tools["tools"]} == set(mm.TOOLS)


def test_tool_crash_is_an_internal_error_and_stdio_keeps_serving(store, monkeypatch):
    def boom(*a):
        raise RuntimeError("disk on fire")
    monkeypatch.setitem(mm.TOOLS, "find", (boom, "", {}, []))
    stdin = io.StringIO("\n".join(json.dumps(m) for m in [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "find", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]) + "\n")
    out = io.StringIO()
    mm.serve_stdio(store, stdin, out)
    first, second = [json.loads(x) for x in out.getvalue().splitlines()]
    assert first["error"] == {"code": -32603, "message": "internal error"}
    assert second == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_malformed_messages_get_errors_not_a_crash(store):
    stdin = io.StringIO("\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": ["find"], "arguments": {}}}),
        "[" * 100_000,
        "not json",
        json.dumps({"jsonrpc": "2.0", "id": 4, "method": "ping"}),
    ]) + "\n")
    out = io.StringIO()
    mm.serve_stdio(store, stdin, out)
    codes = [json.loads(x).get("error", {}).get("code") for x in out.getvalue().splitlines()]
    assert codes == [-32602, -32700, -32700, None]


def test_stdio_has_no_read_scope(store):
    err, text = call(store, mm.LOCAL, "read_page", {"slug": "me-c"})
    assert not err and "type: user" in text


def test_remote_find_and_read_hide_out_of_scope_pages(store):
    scope = remote()
    _, text = call(store, scope, "find", {"terms": ["watch"]})
    assert [r["slug"] for r in json.loads(text)] == ["gaal-a"]
    hidden = call(store, scope, "read_page", {"slug": "hive-b"})
    missing = call(store, scope, "read_page", {"slug": "nothing"})
    assert hidden[0] and hidden[1].replace("hive-b", "X") == missing[1].replace("nothing", "X")
    assert call(store, scope, "read_page", {"slug": "me-c"})[0]
    assert not call(store, remote(user=True), "read_page", {"slug": "me-c"})[0]
    assert not call(store, remote(("*",)), "read_page", {"slug": "hive-b"})[0]


def test_remote_user_type_is_hidden_whatever_its_case_or_quoting(store, tmp_path):
    pages = tmp_path / "pages"
    page(pages, "me-d", ["repo:gaal"], typ='"User"')
    for scope in (remote(), remote(("*",))):
        assert call(store, scope, "read_page", {"slug": "me-d"})[0]
        _, text = call(store, scope, "find", {"terms": ["watch"]})
        assert "me-d" not in [r["slug"] for r in json.loads(text)]


def test_mcp_find_returns_related_pages_and_honours_related_zero(store, tmp_path):
    page(tmp_path / "pages", "gaal-a", ["repo:gaal"], body="watch [x](gaal-x.md)\n")
    page(tmp_path / "pages", "gaal-x", ["repo:gaal"], body="nothing\n")
    _, text = call(store, mm.LOCAL, "find", {"terms": ["watch"], "repo": "gaal"})
    rel = [r for r in json.loads(text) if r["match"] == "link"]
    assert [(r["slug"], r["via"]) for r in rel] == [("gaal-x", ["gaal-a"])]
    _, text = call(store, mm.LOCAL, "find", {"terms": ["watch"], "related": 0})
    assert all(r["match"] == "terms" for r in json.loads(text))
    assert call(store, mm.LOCAL, "find", {"terms": ["watch"], "related": -1})[0]


def test_scoped_find_never_shows_a_hidden_page_or_slug_in_via(store, tmp_path):
    page(tmp_path / "pages", "gaal-a", ["repo:gaal"], body="watch [h](hive-b.md) [g](gaal-x.md)\n")
    page(tmp_path / "pages", "gaal-x", ["repo:gaal"], body="nothing\n")
    page(tmp_path / "pages", "hive-b", ["repo:hive"], body="watch [x](gaal-x.md)\n")
    _, text = call(store, remote(), "find", {"terms": ["watch"]})
    res = json.loads(text)
    assert [(r["slug"], r.get("via")) for r in res] == [("gaal-a", None), ("gaal-x", ["gaal-a"])]


def test_star_allows_every_label_but_not_an_unlabelled_page(store, tmp_path):
    page(tmp_path / "pages", "bare-e")
    assert call(store, remote(("*",)), "read_page", {"slug": "bare-e"})[0]
    assert not call(store, mm.LOCAL, "read_page", {"slug": "bare-e"})[0]


def test_read_page_never_serves_the_reserved_index_names(store, tmp_path):
    (tmp_path / "pages" / "MEMORY.md").write_text("---\nname: m\ndescription: d\n"
                                                  "type: feedback\n---\n")
    for slug in ("MEMORY", "memory"):
        assert call(store, mm.LOCAL, "read_page", {"slug": slug})[0]


def test_read_page_rejects_path_traversal(store):
    assert call(store, mm.LOCAL, "read_page", {"slug": "../views/gaal/MEMORY"})[0]


def test_remote_index_state_scope(store):
    scope = remote()
    assert not call(store, scope, "read_index", {"repo": "gaal"})[0]
    assert not call(store, scope, "read_state", {"repo": "gaal"})[0]
    assert call(store, scope, "read_index", {"repo": "hive"})[0]
    assert call(store, scope, "read_state", {"repo": "hive"})[0]
    assert call(store, scope, "read_index", {"repo": "../x"})[0]


def test_remote_read_index_drops_pointers_to_hidden_pages(store, tmp_path):
    page(tmp_path / "pages", "acme-f", ["org:acme"], desc="org secret")
    view = ("# MEMORY — gaal\n\n## gaal\n\n"
            "- [gaal-a](pages/gaal-a.md) — d\n"
            "- [me-c](pages/me-c.md) — who I am\n\n"
            "## acme\n\n- [acme-f](pages/acme-f.md) — org secret\n\n"
            "## Stack\n\n- [Stack Memory](MEMORY-lane-stack.md) — covers py\n")
    (tmp_path / "views" / "gaal" / "MEMORY.md").write_text(view, encoding="utf-8")

    def index(scope):
        err, text = call(store, scope, "read_index", {"repo": "gaal"})
        assert not err
        return json.loads(text)["text"]

    assert index(mm.LOCAL) == view
    text = index(remote())
    assert "pages/gaal-a.md" in text
    for leak in ("me-c", "who I am", "acme", "org secret", "Stack"):
        assert leak not in text
    assert "who I am" in index(remote(user=True))
    assert "org secret" in index(remote(("repo:gaal", "org:acme")))


# ---------------------------------------------------------------------------
# propose_page
# ---------------------------------------------------------------------------
def git(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture
def gstore(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git binary not available")
    origin = str(tmp_path / "origin.git")
    git(str(tmp_path), "init", "--bare", "-q", origin)
    st = str(tmp_path / "store")
    git(str(tmp_path), "clone", "-q", origin, st)
    for k, v in (("user.email", "t@e.st"), ("user.name", "t"), ("commit.gpgsign", "false")):
        git(st, "config", k, v)
    os.makedirs(os.path.join(st, "pages"))
    os.makedirs(os.path.join(st, "projects", "gaal"))
    page(__import__("pathlib").Path(st, "pages"), "gaal-a", ["repo:gaal"])
    git(st, "add", "-A")
    git(st, "commit", "-qm", "seed")
    git(st, "push", "-q", "-u", "origin", "HEAD")
    return {"store": st, "origin": origin}


GOOD = "---\nname: New\ndescription: d\ntype: feedback\n---\n\nbody\n"


def test_propose_page_creates_inbox_ref_and_leaves_store(gstore):
    st = gstore["store"]
    head = git(st, "rev-parse", "HEAD")
    err, text = call(st, remote(), "propose_page",
                     {"name": "new-page.md", "text": GOOD, "repo": "gaal"}, "me@example.com")
    assert not err
    ref = json.loads(text)["ref"]
    assert ref.startswith("refs/okfmem/inbox/")
    meta = json.loads(git(gstore["origin"], "show", f"{ref}:meta.json"))
    assert meta["source"] == "mcp" and meta["ref"] == "me@example.com"
    assert git(st, "rev-parse", "HEAD") == head
    assert git(st, "status", "--porcelain") == ""
    assert os.listdir(os.path.join(st, "pages")) == ["gaal-a.md"]


def test_propose_page_stdio_caller_is_local(gstore):
    err, text = call(gstore["store"], mm.LOCAL, "propose_page",
                     {"name": "new-page.md", "text": GOOD, "repo": "gaal"})
    assert not err
    ref = json.loads(text)["ref"]
    assert json.loads(git(gstore["origin"], "show", f"{ref}:meta.json"))["ref"] == "local"


def refusal(st, scope, args):
    err, text = call(st, scope, "propose_page", args)
    assert err
    body = json.loads(text)
    assert body["error"] == "page refused"
    for p in body["problems"]:
        assert set(p) == {"field", "rule", "message"}
    return body["problems"]


def no_inbox_refs(gstore):
    assert git(gstore["origin"], "for-each-ref", "refs/okfmem") == ""


def test_propose_page_lists_every_problem_at_once(gstore):
    bad = "---\nname: X\ntype: gossip\n---\n\nbody\n"
    problems = refusal(gstore["store"], remote(),
                       {"name": "MEMORY.md", "text": bad, "repo": "gaal"})
    assert {(p["field"], p["rule"]) for p in problems} == {
        ("name", "invalid-name"),
        ("frontmatter.description", "missing"),
        ("frontmatter.type", "type-not-allowed"),
    }
    no_inbox_refs(gstore)


def test_propose_page_one_problem_per_missing_field(gstore):
    problems = refusal(gstore["store"], remote(),
                       {"name": "x.md", "text": "---\nname: X\n---\n\nb\n", "repo": "gaal"})
    assert sorted(p["field"] for p in problems) == [
        "frontmatter.description", "frontmatter.type"]


def test_propose_page_without_frontmatter_is_one_text_problem(gstore):
    problems = refusal(gstore["store"], remote(),
                       {"name": "x.md", "text": "plain\n", "repo": "gaal"})
    assert [(p["field"], p["rule"]) for p in problems] == [("text", "no-frontmatter")]


def test_propose_page_unknown_or_missing_repo_before_any_ref(gstore):
    st = gstore["store"]
    scope = mm.Scope(["*"])
    unknown = refusal(st, scope, {"name": "x.md", "text": GOOD, "repo": "nowhere"})
    assert [(p["field"], p["rule"]) for p in unknown] == [("repo", "unknown-repo")]
    missing = refusal(st, mm.LOCAL, {"name": "x.md", "text": GOOD})
    assert [(p["field"], p["rule"]) for p in missing] == [("repo", "missing")]
    no_inbox_refs(gstore)


def test_propose_page_oversize_is_a_problem(gstore):
    big = GOOD + "x" * 200_000
    problems = refusal(gstore["store"], remote(), {"name": "x.md", "text": big, "repo": "gaal"})
    assert [(p["field"], p["rule"]) for p in problems] == [("text", "too-large")]


def test_propose_page_leak_names_label_not_text(gstore):
    secret = "ghp_" + "a1B2" * 9
    problems = refusal(gstore["store"], remote(),
                       {"name": "x.md", "text": GOOD + secret + "\n", "repo": "gaal"})
    assert [(p["field"], p["rule"]) for p in problems] == [("text", "leak")]
    assert "GitHub token" in problems[0]["message"]
    assert secret not in json.dumps(problems)
    no_inbox_refs(gstore)


def test_propose_page_hidden_repo_gets_plain_scope_answer(gstore):
    bad = "---\nname: X\n---\n"
    err, text = call(gstore["store"], remote(), "propose_page",
                     {"name": "MEMORY.md", "text": bad, "repo": "hive"})
    assert err and text == "repo is not allowed: hive"


def test_propose_page_rejections(gstore):
    st = gstore["store"]
    for args in (
        {"name": "MEMORY.md", "text": GOOD, "repo": "gaal"},
        {"name": "../x.md", "text": GOOD, "repo": "gaal"},
        {"name": "x.md", "text": "no frontmatter\n", "repo": "gaal"},
        {"name": "x.md", "text": GOOD, "repo": "hive"},
        {"name": "x.md", "text": GOOD},
    ):
        assert call(st, remote(), "propose_page", args)[0], args
    assert git(gstore["origin"], "for-each-ref", "refs/okfmem") == ""


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------
def jwt(aud=AUD, iss=f"https://{TEAM}.cloudflareaccess.com", exp=NOW + 600):
    def enc(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'none'})}.{enc({'aud': [aud], 'iss': iss, 'exp': exp})}.sig"


class Fetch:
    def __init__(self, result=(200, {"email": "me@example.com"})):
        self.result, self.calls = result, 0

    def __call__(self, team, token):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def access(fetch):
    return mm.Access(TEAM, AUD, ["Me@Example.com"], fetch=fetch, clock=lambda: NOW)


def test_access_accepts_and_caches_until_exp():
    f = Fetch()
    a, tok = access(f), jwt()
    assert a.check(tok) == (200, "me@example.com")
    assert a.check(tok) == (200, "me@example.com")
    assert f.calls == 1
    a.clock = lambda: NOW + 601
    assert a.check(tok)[0] == 401


@pytest.mark.parametrize("tok", [
    None, "", "garbage", jwt(aud="other"), jwt(iss="https://evil.cloudflareaccess.com"),
    jwt(exp=NOW - 1),
])
def test_access_claim_failures_are_401_even_when_identity_is_200(tok):
    f = Fetch()
    assert access(f).check(tok) == (401, None)
    assert f.calls == 0


def test_access_email_outside_allowlist_is_403_and_not_cached():
    f = Fetch((200, {"email": "x@example.com"}))
    a = access(f)
    assert a.check(jwt()) == (403, None)
    assert a.check(jwt()) == (403, None)
    assert f.calls == 2


@pytest.mark.parametrize("res", [
    (403, None),
    (200, None),
    (200, {}),
    (200, {"email": ""}),
    (200, {"email": "   "}),
    (200, {"email": None}),
])
def test_access_rejected_or_missing_email_is_401(res):
    assert access(Fetch(res)).check(jwt()) == (401, None)


def test_access_unreachable_is_503_and_not_cached():
    f = Fetch(mm.AccessUnavailable("down"))
    a = access(f)
    assert a.check(jwt()) == (503, None)
    assert a.check(jwt()) == (503, None)
    assert f.calls == 2
    assert access(Fetch((502, None))).check(jwt()) == (503, None)


@pytest.mark.parametrize("exc", [TimeoutError("slow"), IncompleteRead(b"")])
def test_fetch_identity_timeout_or_broken_reply_becomes_unavailable(monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(mm._identity_opener, "open", boom)
    with pytest.raises(mm.AccessUnavailable):
        mm.fetch_identity(TEAM, "t")


def test_fetch_identity_does_not_follow_a_redirect():
    sent = []

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            sent.append(self.headers.get("Cookie"))
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/get-identity"
    req = urllib.request.Request(url, headers={"Cookie": "CF_Authorization=t"})
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            mm._identity_opener.open(req, timeout=10)
    finally:
        srv.shutdown()
        srv.server_close()
    assert e.value.code == 302
    assert sent == ["CF_Authorization=t"]
    assert access(Fetch((302, None))).check(jwt()) == (401, None)


def test_access_refuses_a_token_outside_the_jwt_alphabet():
    f = Fetch()
    assert access(f).check(jwt() + "; other=1") == (401, None)
    assert f.calls == 0


@pytest.fixture
def http(store):
    f = Fetch()
    srv = mm.make_http_server(store, remote(), access(f), "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f, f"http://127.0.0.1:{srv.server_address[1]}/mcp"
    srv.shutdown()
    srv.server_close()


def post(url, body, token=None, extra=None):
    headers = {"Content-Type": "application/json", **(extra or {})}
    if token:
        headers["Cf-Access-Jwt-Assertion"] = token
    req = urllib.request.Request(url, json.dumps(body).encode(), headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


FIND = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "find", "arguments": {"terms": ["watch"]}}}


def test_http_without_or_with_bad_token_is_401_and_runs_no_tool(http, monkeypatch):
    f, url = http
    ran = []
    monkeypatch.setitem(mm.TOOLS, "find", (lambda *a: ran.append(1), "", {}, []))
    assert post(url, FIND)[0] == 401
    assert post(url, FIND, "garbage")[0] == 401
    assert post(url, FIND, jwt(exp=NOW - 1))[0] == 401
    f.result = (401, None)
    assert post(url, FIND, jwt())[0] == 401
    f.result = (200, {})
    assert post(url, FIND, jwt())[0] == 401
    assert ran == []


def test_http_email_outside_allowlist_is_403_and_runs_no_tool(http, monkeypatch):
    f, url = http
    ran = []
    monkeypatch.setitem(mm.TOOLS, "find", (lambda *a: ran.append(1), "", {}, []))
    f.result = (200, {"email": "other@example.com"})
    code, body = post(url, FIND, jwt())
    assert code == 403
    data = json.loads(body)
    assert data["error"] and data["error"] != "access check unavailable"
    assert ran == []


def test_http_valid_token_serves_scoped_find(http):
    _, url = http
    code, body = post(url, FIND, jwt())
    assert code == 200
    text = json.loads(body)["result"]["content"][0]["text"]
    assert [r["slug"] for r in json.loads(text)] == ["gaal-a"]


def test_http_unreachable_or_5xx_is_503(http):
    f, url = http
    f.result = mm.AccessUnavailable("down")
    code, body = post(url, FIND, jwt())
    assert code == 503 and json.loads(body) == {"error": "access check unavailable"}
    f.result = (502, None)
    code, body = post(url, FIND, jwt())
    assert code == 503 and json.loads(body) == {"error": "access check unavailable"}


def test_http_notification_is_202_and_get_and_delete_are_405(http):
    _, url = http
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert post(url, note, jwt())[0] == 202
    for method in ("GET", "DELETE"):
        req = urllib.request.Request(url, method=method)
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)
        assert e.value.code == 405
        assert e.value.headers.get("Allow") == "POST"


def test_http_get_and_delete_off_mcp_are_404_without_allow(http):
    _, url = http
    base = url[: -len("/mcp")]
    for path in ("/mcp/", "/missing"):
        assert post(base + path, FIND, jwt())[0] == 404
        for method in ("GET", "DELETE"):
            req = urllib.request.Request(base + path, method=method)
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=10)
            assert e.value.code == 404
            assert e.value.headers.get("Allow") is None


def stateless_headers(method, name=None, version="2026-07-28"):
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if name is not None:
        headers["Mcp-Name"] = name
    return headers


MODERN_FIND = modern("tools/call", name="find", arguments={"terms": ["watch"]})


def test_http_stateless_request_with_matching_headers_is_served(http):
    _, url = http
    code, body = post(url, modern("server/discover"), jwt(), stateless_headers("server/discover"))
    assert code == 200 and json.loads(body)["result"]["supportedVersions"][0] == "2026-07-28"
    encoded = "=?base64?" + base64.b64encode(b"find").decode() + "?="
    for name in ("find", encoded):
        code, body = post(url, MODERN_FIND, jwt(), stateless_headers("tools/call", name))
        assert code == 200
        text = json.loads(body)["result"]["content"][0]["text"]
        assert [r["slug"] for r in json.loads(text)] == ["gaal-a"]
    legacy = {"MCP-Protocol-Version": "2025-11-25"}
    assert post(url, FIND, jwt(), legacy)[0] == 200


@pytest.mark.parametrize("headers", [
    {},
    {"MCP-Protocol-Version": "2026-07-28", "Mcp-Name": "find"},
    {"MCP-Protocol-Version": "2025-11-25", "Mcp-Method": "tools/call", "Mcp-Name": "find"},
    {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list", "Mcp-Name": "find"},
    {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call"},
    {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "read_page"},
])
def test_http_stateless_header_mismatch_is_400_and_runs_no_tool(http, monkeypatch, headers):
    _, url = http
    ran = []
    monkeypatch.setitem(mm.TOOLS, "find", (lambda *a: ran.append(1), "", {}, []))
    code, body = post(url, MODERN_FIND, jwt(), headers)
    assert code == 400 and json.loads(body)["error"]["code"] == -32020
    assert ran == []


@pytest.mark.parametrize("meta_version", ["2025-11-25", None])
def test_http_stateless_header_cannot_ride_past_an_older_meta_version(http, monkeypatch, meta_version):
    _, url = http
    ran = []
    monkeypatch.setitem(mm.TOOLS, "find", (lambda *a: ran.append(1), "", {}, []))
    msg = modern("tools/call", version=meta_version, name="find", arguments={"terms": ["watch"]})
    headers = {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list"}
    code, body = post(url, msg, jwt(), headers)
    assert code == 400 and ran == []
    if meta_version is not None:
        assert json.loads(body)["error"]["code"] == -32020


def test_http_stateless_bad_version_or_meta_is_400_and_unknown_method_is_404(http):
    _, url = http
    old = stateless_headers("tools/list", version="2099-01-01")
    code, body = post(url, modern("tools/list", version="2099-01-01"), jwt(), old)
    assert code == 400 and json.loads(body)["error"]["code"] == -32022
    bare = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    code, body = post(url, bare, jwt(), stateless_headers("tools/list"))
    assert code == 400 and json.loads(body)["error"]["code"] == -32602
    code, body = post(url, modern("ping"), jwt(), stateless_headers("ping"))
    assert code == 404 and json.loads(body)["error"]["code"] == -32601


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
BASE = ["mcp", "serve", "--http", "127.0.0.1:0", "--access-team", TEAM,
        "--access-aud", AUD, "--allow-email", "me@example.com", "--read-label", "*"]


def without(flag):
    out, i = [], 0
    while i < len(BASE):
        if BASE[i] == flag:
            i += 2
            continue
        out.append(BASE[i])
        i += 1
    return out


@pytest.mark.parametrize("flag", ["--read-label", "--access-team", "--access-aud", "--allow-email"])
def test_http_refuses_to_start_naming_missing_flag(store, capsys, flag):
    assert mm.main(without(flag) + ["--store", store]) == 2
    assert flag in capsys.readouterr().err.splitlines()[0]


@pytest.mark.parametrize("flag", ["--read-label", "--allow-email"])
def test_missing_flag_is_named_before_a_missing_store(tmp_path, capsys, flag):
    assert mm.main(without(flag) + ["--store", str(tmp_path / "none")]) == 2
    assert flag in capsys.readouterr().err.splitlines()[0]


def test_blank_or_invalid_read_label_refuses_to_start(store, capsys):
    argv = without("--read-label") + ["--store", store]
    assert mm.main(argv + ["--read-label", " "]) == 2
    assert "--read-label" in capsys.readouterr().err.splitlines()[0]
    assert mm.main(argv + ["--read-label", "repo:bad label"]) == 2
    assert "--read-label" in capsys.readouterr().err.splitlines()[0]


def test_http_refuses_non_loopback_without_bind_any(store, capsys):
    argv = [a.replace("127.0.0.1:0", "0.0.0.0:0") for a in BASE] + ["--store", store]
    assert mm.main(argv) == 2
    assert "--bind-any" in capsys.readouterr().err.splitlines()[0]


def _ipv6_loopback_works():
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


IPV6 = pytest.mark.skipif(not _ipv6_loopback_works(), reason="no IPv6 loopback on this host")


@IPV6
def test_cli_starts_on_ipv6_loopback(store, capsys, monkeypatch):
    served = []
    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever",
                        lambda self, *a, **k: served.append(self.server_address))
    argv = [a.replace("127.0.0.1:0", "[::1]:0") for a in BASE] + ["--store", store]
    assert mm.main(argv) == 0
    assert served and served[0][0] == "::1"
    assert "listening on [::1]:" in capsys.readouterr().err


@IPV6
def test_http_serves_on_ipv6_loopback(store):
    srv = mm.make_http_server(store, remote(), access(Fetch()), "::1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://[::1]:{srv.server_address[1]}/mcp"
        assert post(url, FIND, jwt())[0] == 200
    finally:
        srv.shutdown()
        srv.server_close()


def test_needs_exactly_one_transport(store, capsys):
    assert mm.main(["mcp", "serve", "--store", store]) == 2


def test_imports_stdlib_only():
    import ast
    tree = ast.parse(open(mm.__file__, encoding="utf-8").read())
    local = {"memory_find", "memory_inbox", "memory_frontmatter"}
    for node in ast.walk(tree):
        names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                 else [node.module] if isinstance(node, ast.ImportFrom) else [])
        for n in names:
            top = n.split(".")[0]
            assert top in sys.stdlib_module_names or top in local, n


def test_dispatcher_registers_mcp_and_core_is_unchanged(store):
    run = [sys.executable, os.path.join(ROOT, "okfmem")]
    r = subprocess.run(run + ["mcp", "serve", "--stdio", "--store", store],
                       input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n",
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and json.loads(r.stdout)["id"] == 1
    r = subprocess.run(run + ["bogus"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "unknown command" in r.stderr
