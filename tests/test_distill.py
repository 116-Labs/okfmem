"""Coverage for the opt-in `okfmem distill` reflection/distillation reporter (#7).

The load-bearing invariants, asserted here:
  (a) zero API calls / zero mandatory deps — the module is pure-stdlib heuristics
      (no network import exists; nothing is called that could reach a model);
  (b) NO page is created or modified — running distill against a store leaves
      every byte under it untouched (test_distill_never_writes_to_store).

Plus the candidate-detection contract: cross-session recurrence floor, dedup
against existing pages, document-frequency (boilerplate) ceiling, role
filtering, bigram-subsumes-unigram, project scoping, and determinism.
"""
import json
import os
import sys

# The plugin lives under plugins/; put it on the path (conftest only adds ROOT).
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "plugins"))

import memory_distill as md  # noqa: E402
from memory_init import encode_root  # noqa: E402  (real inverse of decode_root)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def turn(project, session, text, role="user", harness="agy"):
    # agy harness -> store_project_for uses the basename directly (no fs probe),
    # which keeps the pure-function tests independent of decode_root.
    return {"harness": harness, "project": project, "session_id": session,
            "role": role, "text": text, "tool_name": None}


def slugs(cands):
    return {c["slug"] for c in cands}


# ---------------------------------------------------------------------------
# tokenization / phrase extraction
# ---------------------------------------------------------------------------
def test_tokenize_drops_stopwords_short_and_trailing_punct():
    toks = md._tokenize("The leak gate runs, then check. step.")
    # 'the'/'then' stopwords gone; 'runs'->stopword; trailing dots stripped
    assert "leak" in toks and "gate" in toks
    assert "check" in toks and "step" in toks   # not "check."/"step."
    assert "the" not in toks and "then" not in toks


def test_tokenize_requires_a_letter():
    assert md._tokenize("v1 2026 123 abc") == ["abc"]


def test_slugify_produces_clean_kebab():
    assert md._slugify(("commit", "message")) == "commit-message"
    assert md._slugify(("skill.md",)) == "skill-md"        # dot collapses
    assert md._slugify(("github.com",)) == "github-com"


def test_phrases_bigrams_only_span_adjacent_kept_tokens():
    phrases = set(md._phrases("leak gate but decay scoring"))
    assert ("leak", "gate") in phrases          # adjacent kept tokens
    assert ("decay", "scoring") in phrases
    assert ("gate", "decay") not in phrases     # 'but' (stopword) breaks the run
    assert ("leak",) in phrases and ("scoring",) in phrases


# ---------------------------------------------------------------------------
# collect_candidates: recurrence floor
# ---------------------------------------------------------------------------
def test_recurrence_floor_needs_min_sessions():
    turns = [turn("p", "s1", "widget pipeline design"),
             turn("p", "s2", "widget pipeline design")]  # only 2 sessions
    got = md.collect_candidates(turns, {"p": []}, {}, min_sessions=3)
    assert got == {}  # below floor -> nothing proposed

    turns.append(turn("p", "s3", "widget pipeline design"))
    got = md.collect_candidates(turns, {"p": []}, {}, min_sessions=3)
    assert "widget-pipeline" in slugs(got["p"])


# ---------------------------------------------------------------------------
# dedup against existing pages
# ---------------------------------------------------------------------------
def test_covered_phrase_is_deduped_out():
    turns = [turn("p", f"s{i}", "leak gate scanning") for i in range(3)]
    # an existing page whose token set already covers {leak, gate}
    coverage = {"p": [{"leak", "gate", "scanning"}]}
    got = md.collect_candidates(turns, coverage, {}, min_sessions=3)
    assert "leak-gate" not in slugs(got.get("p", []))
    # but a genuinely novel phrase in the same turns survives
    turns2 = [turn("p", f"s{i}", "leak gate and novel topic") for i in range(3)]
    got2 = md.collect_candidates(turns2, coverage, {}, min_sessions=3)
    assert "novel-topic" in slugs(got2["p"])


# ---------------------------------------------------------------------------
# document-frequency (boilerplate) ceiling
# ---------------------------------------------------------------------------
def test_boilerplate_ceiling_drops_near_ubiquitous_phrases():
    turns = []
    for i in range(10):                      # 10 distinct sessions >= MAX_RATIO_MIN_SESS
        turns.append(turn("p", f"s{i}", "injected boilerplate banner"))
    for i in range(3):                       # a real topic in only 3 of them
        turns.append(turn("p", f"s{i}", "actual design decision"))
    got = md.collect_candidates(turns, {"p": []}, {},
                                min_sessions=3, max_ratio=0.5)
    got_slugs = slugs(got["p"])
    assert "injected-boilerplate" not in got_slugs   # in 10/10 -> boilerplate
    assert "actual-design" in got_slugs              # in 3/10 -> topic


def test_ceiling_inactive_on_small_corpus():
    # below MAX_RATIO_MIN_SESS the floor governs; a phrase in all 3 sessions is
    # NOT dropped as boilerplate (there is no valid band yet).
    turns = [turn("p", f"s{i}", "small corpus topic") for i in range(3)]
    got = md.collect_candidates(turns, {"p": []}, {}, min_sessions=3, max_ratio=0.5)
    assert "small-corpus" in slugs(got["p"])


# ---------------------------------------------------------------------------
# role filtering
# ---------------------------------------------------------------------------
def test_tool_and_thinking_roles_excluded_by_default():
    turns = [turn("p", f"s{i}", "signature noise here", role="tool") for i in range(3)]
    turns += [turn("p", f"s{i}", "inner monologue here", role="thinking") for i in range(3)]
    got = md.collect_candidates(turns, {"p": []}, {}, min_sessions=3)
    assert got == {}  # neither role carries topic prose by default
    # explicitly opting the roles in surfaces them
    got2 = md.collect_candidates(turns, {"p": []}, {}, min_sessions=3,
                                 roles={"tool", "thinking"})
    assert got2 != {}


# ---------------------------------------------------------------------------
# bigram subsumes unigram
# ---------------------------------------------------------------------------
def test_bigram_subsumes_component_unigrams():
    turns = [turn("p", f"s{i}", "decay scoring") for i in range(3)]
    got = md.collect_candidates(turns, {"p": []}, {}, min_sessions=3)
    got_slugs = slugs(got["p"])
    assert "decay-scoring" in got_slugs
    assert "decay" not in got_slugs and "scoring" not in got_slugs


# ---------------------------------------------------------------------------
# project scoping
# ---------------------------------------------------------------------------
def test_unknown_project_excluded_unless_all_projects():
    turns = [turn("newproj", f"s{i}", "greenfield topic") for i in range(3)]
    # newproj is not a coverage key -> excluded by default
    assert md.collect_candidates(turns, {}, {}, min_sessions=3) == {}
    got = md.collect_candidates(turns, {}, {}, min_sessions=3, all_projects=True)
    assert "greenfield-topic" in slugs(got["newproj"])


def test_store_project_for_agy_uses_basename():
    assert md.store_project_for("agy", "myrepo", {}) == "myrepo"


def test_store_project_for_claude_uses_registry_then_basename(tmp_path):
    repo = tmp_path / "demoproj"
    repo.mkdir()
    token = encode_root(str(repo))                 # engine's encoder (POSIX + Windows)
    # registry hit wins
    assert md.store_project_for("claude-code", token,
                                {str(repo): "mapped"}) == "mapped"
    # no registry -> decode_root probes the real dir -> basename
    assert md.store_project_for("claude-code", token, {}) == "demoproj"


def test_store_project_for_colliding_dirs_without_mapping_is_no_project(tmp_path):
    # `a.b` and `a-b` share one Claude dir name; build_registry leaves it unmapped.
    for leaf in ("a.b", "a-b"):
        (tmp_path / leaf).mkdir()
    token = encode_root(str(tmp_path / "a-b"))
    assert md.store_project_for("claude-code", token, {}) is None
    turns = [turn(token, f"s{i}", "alpha beta gamma", harness="claude-code")
             for i in range(4)]
    assert md.collect_candidates(turns, {"a.b": [], "a-b": []}, {},
                                 min_sessions=3, all_projects=True) == {}


def test_claude_turn_with_cwd_keeps_encoded_project_and_maps_to_store(tmp_path):
    repo = tmp_path / "demoproj"
    repo.mkdir()
    token = encode_root(str(repo))
    transcript = tmp_path / "projects" / token / "s1.jsonl"
    transcript.parent.mkdir(parents=True)
    record = {"type": "user", "sessionId": "s1", "cwd": str(repo),
              "message": {"role": "user", "content": "hello there"}}
    transcript.write_text(json.dumps(record) + "\n")
    turns = list(md.claude_code.extract_file(str(transcript)))
    assert [t["project"] for t in turns] == [token]
    assert md.store_project_for("claude-code", turns[0]["project"], {}) == "demoproj"


# ---------------------------------------------------------------------------
# determinism / idempotency
# ---------------------------------------------------------------------------
def test_deterministic_across_runs():
    turns = [turn("p", f"s{i}", "alpha beta gamma decision") for i in range(4)]
    a = md.collect_candidates(list(turns), {"p": []}, {}, min_sessions=3)
    b = md.collect_candidates(list(turns), {"p": []}, {}, min_sessions=3)
    assert a == b


# ---------------------------------------------------------------------------
# load_coverage
# ---------------------------------------------------------------------------
def _write(path, text):
    # newline="\n" pinned: text mode would otherwise translate to CRLF on
    # Windows, so a fixture written here would differ byte-for-byte between the
    # two CI legs.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def test_load_coverage_reads_pages_and_skips_index_files(tmp_path):
    store = str(tmp_path)
    pdir = os.path.join(store, "projects", "demoproj")
    _write(os.path.join(pdir, "leak-gate.md"),
           "---\ntype: project\n---\n\n# The leak gate\n\nbody\n")
    _write(os.path.join(pdir, "MEMORY.md"),
           "# MEMORY\n\n- [Leak gate](leak-gate.md) — payload scoped scanner\n")
    _write(os.path.join(pdir, "STATE.md"), "# state\n")  # must be skipped
    cov = md.load_coverage(store)
    assert "demoproj" in cov
    assert len(cov["demoproj"]) == 1  # only leak-gate.md, not MEMORY/STATE
    page = cov["demoproj"][0]
    assert {"leak", "gate"} <= page          # slug + H1
    assert "scanner" in page                  # from the MEMORY.md hook


# ---------------------------------------------------------------------------
# load_coverage across lane indexes (#57)
# ---------------------------------------------------------------------------
def _lane_store(tmp_path):
    """A store project shaped the way #53's lane routing leaves one: a root
    index that only ROUTES, two lane indexes carrying every real pointer (one
    rich, one bare, one of each syntax), three durable pages, plus the two
    kinds of file that are never pages (STATE.md, a retired ck_ snapshot).

    Every path is composed with os.path.join, so the fixture is identical on
    both CI legs; nothing here asserts a byte count.
    """
    store = str(tmp_path)
    pdir = os.path.join(store, "projects", "demoproj")
    _write(os.path.join(pdir, "MEMORY.md"),
           "# MEMORY — demoproj\n\n"
           "- MEMORY-parser.md — covers the parser lane\n"
           "- MEMORY-tooling.md — covers the tooling lane\n")
    _write(os.path.join(pdir, "MEMORY-parser.md"),
           "# MEMORY — parser lane\n\n"
           "- [Rich pointer page](rich-page.md) — quaternion hook wording\n"
           "- bare-page.md — kaleidoscope hook wording\n")
    _write(os.path.join(pdir, "MEMORY-tooling.md"),
           "# MEMORY — tooling lane\n\n"
           "- [Third page](third-page.md) — obelisk hook wording\n")
    for slug, title in (("rich-page.md", "Rich pointer page"),
                        ("bare-page.md", "Bare pointer page"),
                        ("third-page.md", "Third page")):
        _write(os.path.join(pdir, slug),
               "---\ntype: project\n---\n\n# %s\n\nbody\n" % title)
    _write(os.path.join(pdir, "STATE.md"), "# state\n")
    _write(os.path.join(pdir, "ck_2026-01-02_snap.md"), "# retired snapshot\n")
    return store, pdir


def test_load_coverage_enumerates_pages_via_reindex_not_a_local_rule(tmp_path):
    """A lane index is an index, not a durable page (#57).

    Pre-change the local `_SKIP_PAGE_NAMES` filter knew only the ROOT index, so
    this store yielded 5 page sets rather than 3 — MEMORY-parser.md and
    MEMORY-tooling.md tokenized as if they were pages. That matters because a
    lane index is a dense bag of every hook in its lane, so it makes almost any
    topic in that lane read as already-covered.
    """
    from memory_reindex import page_files
    store, pdir = _lane_store(tmp_path)
    cov = md.load_coverage(store)
    assert len(cov["demoproj"]) == len(page_files(pdir)) == 3
    # A lane index's own token set carries both halves of its slug plus its H1.
    assert not any({"memory", "parser"} <= ps for ps in cov["demoproj"])
    assert not any({"memory", "tooling"} <= ps for ps in cov["demoproj"])
    # Retired ck_ snapshots stay excluded (already true; must not regress).
    assert not any({"retired", "snapshot"} <= ps for ps in cov["demoproj"])


def test_load_coverage_hooks_come_from_lane_indexes_in_both_syntaxes(tmp_path):
    """A page whose pointer lives ONLY in a lane index still gets its hook, in
    either pointer syntax (#57).

    Pre-change `_memory_hooks` read only the root index — which here holds no
    page pointer at all — so all three of these pages got `""` and a
    systematically thinner token set than a root-pointed sibling. The bare form
    was doubly missed: the local regex matched only `](slug.md)`.
    """
    store, _pdir = _lane_store(tmp_path)
    cov = md.load_coverage(store)
    assert any("quaternion" in ps for ps in cov["demoproj"])    # lane, rich
    assert any("kaleidoscope" in ps for ps in cov["demoproj"])  # lane, bare
    assert any("obelisk" in ps for ps in cov["demoproj"])       # second lane


def test_memory_hooks_maps_every_index_pointer_to_its_line(tmp_path):
    """`_memory_hooks` keys off the pointer TARGET across every MEMORY*.md,
    via the shared `memory_reindex.parse_pointers` (#54) rather than a second
    local regex — so both syntaxes resolve and the hook is the whole line."""
    _store, pdir = _lane_store(tmp_path)
    hooks = md._memory_hooks(pdir)
    assert "quaternion" in hooks["rich-page.md"]
    assert "kaleidoscope" in hooks["bare-page.md"]
    assert "obelisk" in hooks["third-page.md"]
    # A routing row is a pointer too, so the lane indexes are keyed; they are
    # simply never looked up, because page_files() never yields them.
    assert "covers the parser lane" in hooks["MEMORY-parser.md"]


def test_memory_hooks_empty_when_no_index(tmp_path):
    pdir = os.path.join(str(tmp_path), "projects", "bare")
    _write(os.path.join(pdir, "page.md"), "# page\n")
    assert md._memory_hooks(pdir) == {}


# ---------------------------------------------------------------------------
# THE gate invariant: distill never writes to the store
# ---------------------------------------------------------------------------
def _snapshot(root):
    snap = {}
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            p = os.path.join(dirpath, fn)
            with open(p, "rb") as f:
                snap[p] = f.read()
    return snap


def test_distill_never_writes_to_store(tmp_path, monkeypatch, capsys):
    # Real store with an existing page + MEMORY.md.
    store = tmp_path / "store"
    pdir = store / "projects" / "demoproj"
    pdir.mkdir(parents=True)
    _write(str(pdir / "known.md"),
           "---\ntype: project\n---\n\n# Known thing\n\nbody\n")
    _write(str(pdir / "MEMORY.md"), "# MEMORY\n\n- [Known](known.md) — hook\n")

    # A Claude transcript whose project encodes to demoproj, with a recurring
    # topic across 3 sessions that has no page yet.
    repo = tmp_path / "demoproj"
    repo.mkdir()
    # Encode exactly as Claude Code does — via the engine's encode_root, the
    # real inverse of decode_root (which distill uses to map the token back).
    # A hand-rolled str.replace("/", "-") is wrong on Windows: str(WindowsPath)
    # uses "\" and keeps the drive colon, so the token stays an absolute path
    # and `croot / token` collapses to `repo` itself (FileExistsError).
    token = encode_root(str(repo))
    croot = tmp_path / "claude"
    proj_dir = croot / token
    proj_dir.mkdir(parents=True)
    import json
    for i in range(3):
        lines = []
        for _ in range(2):
            lines.append(json.dumps({
                "type": "user", "sessionId": f"sess{i}", "timestamp": "2026-07-23",
                "message": {"role": "user",
                            "content": "we keep hitting the widget pipeline problem"},
            }))
        _write(str(proj_dir / f"sess{i}.jsonl"), "\n".join(lines) + "\n")

    codex_root = tmp_path / "codex"
    codex_root.mkdir()

    before = _snapshot(str(store))

    # Every source root is explicit: a defaulted one reads the machine's real
    # transcripts (#217: the real ~/.codex made this test take 75 s).
    argv = ["distill", "--store", str(store), "--claude-root", str(croot),
            "--codex-root", str(codex_root),
            "--agy-path", str(tmp_path / "nope.jsonl"), "--min-sessions", "3"]
    monkeypatch.setattr(sys, "argv", ["okfmem distill"] + argv)
    md.main()
    out = capsys.readouterr().out

    # the recurring, uncovered topic is proposed ...
    assert "widget-pipeline" in out
    # ... report says it wrote nothing ...
    assert "writes nothing" in out
    # ... and the store is byte-for-byte unchanged: no page created or modified.
    assert _snapshot(str(store)) == before


def test_module_has_no_network_imports():
    # Invariant (a): the default path cannot make an API call. Assert the source
    # imports nothing that could reach the network / a model.
    src = open(md.__file__, encoding="utf-8").read()
    for banned in ("import requests", "import http", "import urllib",
                   "import socket", "anthropic", "openai"):
        assert banned not in src, f"unexpected network-capable import: {banned}"


def test_load_registry_map_includes_local_registry(tmp_path):
    store = tmp_path / "store"
    (store / ".okfmem").mkdir(parents=True)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (store / "registry.json").write_text(json.dumps({"version": 1, "map": {}}), encoding="utf-8")
    (store / ".okfmem" / "registry.local.json").write_text(
        json.dumps({"map": {str(checkout): "canonical-project"}}), encoding="utf-8"
    )
    reg_map = md._load_registry_map(str(store))
    assert md.store_project_for("claude-code", encode_root(str(checkout)), reg_map) == "canonical-project"
