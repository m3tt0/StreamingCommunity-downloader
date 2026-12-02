"""The start page follows a domain the panel recovers after the page loaded.

Measured on a real run: the first visitor's page read the dead domain, the
server's recovery (started by that very GET /api/domain) adopted the new one two
seconds later, and the page kept the empty start page it had drawn — and
remembered — until a reload. These run the real functions from app.js and
page-search.js under node, with the DOM and the API stubbed.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def _extract(path: Path, names: list[str]) -> str:
    text = path.read_text(encoding="utf-8")
    out = []
    for name in names:
        m = re.search(rf"^(async )?function {name}\(.*?^}}", text, re.S | re.M)
        assert m, f"{name} not found in {path.name}"
        out.append(m.group(0))
    return "\n".join(out)


def _const(path: Path, name: str) -> str:
    m = re.search(rf"^(const|let) {name} = .*?;$", path.read_text(encoding="utf-8"), re.M)
    assert m, f"{name} not found in {path.name}"
    return m.group(0)


def _node(script: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


DOM_STUB = """
const _els = {};
function _el(id) {
  return _els[id] || (_els[id] = {id, style: {display: ''}, value: '', innerHTML: '',
                                  className: '', textContent: '', title: ''});
}
const document = {getElementById: _el};
"""

SEARCH_FUNCS = ["_setStartPageVisible", "showStartPage", "homeDomainChanged"]


def _search_page_script(body: str) -> str:
    page = STATIC / "page-search.js"
    return (
        DOM_STUB
        + "let currentSource = 'streamingcommunity'; let currentDomain = 'sc.example';\n"
        + "let _homeAbort = null; const _homeCache = {};\n"
        + "async function ensureDomain() {}\n"
        + "function _setMoreVisible() {}\n"
        + "function _shelfSkeletons() { return ''; }\n"
        + "let rendered = 0; function renderShelves() { rendered++; }\n"
        + _extract(page, SEARCH_FUNCS) + "\n"
        + "(async () => {" + body + "})();"
    )


def test_an_empty_start_page_is_not_remembered():
    out = _node(_search_page_script("""
        let answers = [{shelves: []}, {shelves: [{title: 'Di tendenza', items: [1]}]}];
        let calls = 0;
        globalThis.api = {get: async () => { calls++; return answers.shift(); }};
        await showStartPage();
        const cachedAfterEmpty = 'streamingcommunity' in _homeCache;
        await showStartPage();
        process.stdout.write(JSON.stringify({calls, cachedAfterEmpty,
                                             cached: _homeCache.streamingcommunity}));
    """))
    assert out["cachedAfterEmpty"] is False
    assert out["calls"] == 2, "the second visit must ask again, not reuse the empty one"
    assert out["cached"] == [{"title": "Di tendenza", "items": [1]}]


def test_a_domain_change_redraws_the_start_page_from_the_new_host():
    out = _node(_search_page_script("""
        let calls = 0;
        globalThis.api = {get: async () => { calls++; return {shelves: [{title: 't' + calls}]}; }};
        await showStartPage();
        homeDomainChanged();
        await new Promise(r => setTimeout(r, 0));
        process.stdout.write(JSON.stringify({calls, cached: _homeCache.streamingcommunity}));
    """))
    assert out["calls"] == 2
    assert out["cached"] == [{"title": "t2"}]


def test_a_domain_change_leaves_a_search_in_progress_alone():
    out = _node(_search_page_script("""
        let calls = 0;
        globalThis.api = {get: async () => { calls++; return {shelves: [{title: 't'}]}; }};
        await showStartPage();
        _el('search-input').value = 'matrix';
        homeDomainChanged();
        await new Promise(r => setTimeout(r, 0));
        process.stdout.write(JSON.stringify({calls, cachedLeft: 'streamingcommunity' in _homeCache}));
    """))
    assert out["calls"] == 1, "results on screen must not be replaced by the start page"
    assert out["cachedLeft"] is False, "the old host's shelves are dropped all the same"


def test_a_dead_domain_is_checked_again_until_the_panel_recovers_it():
    app = STATIC / "app.js"
    script = (
        DOM_STUB
        + "let currentDomain = '', currentVersion = '';\n"
        + "let homeChanged = 0, settingsOpened = 0, candidates = 0, delays = [];\n"
        + "function homeDomainChanged() { homeChanged++; }\n"
        + "function openSettings() { settingsOpened++; }\n"
        + "function parseHash() { return null; }\n"
        + "function loadDomainCandidate() { candidates++; }\n"
        + "const _timers = [];\n"
        + "globalThis.setTimeout = (fn, ms) => { delays.push(ms); _timers.push(fn); return 1; };\n"
        + "const answers = [\n"
        + "  {domain: 'sc.dead', valid: false, version: null},\n"
        + "  {domain: 'sc.dead', valid: false, version: null},\n"
        + "  {domain: 'sc.alive', valid: true, version: 'v2'},\n"
        + "];\n"
        + "const api = {get: async () => answers.shift()};\n"
        + _const(app, "_DOMAIN_RECHECK_DELAYS") + "\n"
        + _const(app, "_domainRecheckTries") + "\n"
        + _const(app, "_domainRecheckTimer") + "\n"
        + _extract(app, ["_scheduleDomainRecheck", "loadDomainStatus"]) + "\n"
        + """(async () => {
            _el('domain-input').value = 'sc.dead';
            await loadDomainStatus();
            while (_timers.length) await _timers.shift()();
            process.stdout.write(JSON.stringify({
              currentDomain, currentVersion, homeChanged, settingsOpened, candidates, delays,
              badge: _el('domain-badge').textContent, field: _el('domain-input').value}));
        })();"""
    )
    out = _node(script)
    assert out["currentDomain"] == "sc.alive" and out["currentVersion"] == "v2"
    assert out["homeChanged"] == 1
    assert out["settingsOpened"] == 1, "a recheck must not pull the visitor back to Settings"
    assert out["delays"] == [3000, 6000], "checks stop once the domain answers"
    assert out["candidates"] == 2
    assert out["badge"] == "sc.alive"
    assert out["field"] == "sc.alive"
