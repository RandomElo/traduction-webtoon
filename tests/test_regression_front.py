"""Caractérisation du front `app.js` : syntaxe (node --check) et fonctions pures, dans un DOM bidon."""

import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parent.parent / "src/traduction_webtoon/web/app.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="node absent")

# Charge app.js avec un DOM minimal, puis exécute le script du test dans le même contexte.
HARNESS = r"""
const vm = require("vm"), fs = require("fs"), assert = require("assert");
class Node {
  constructor(tag) { this.tag = tag; this.attrs = {}; this.children = []; this.style = {}; this.dataset = {};
    this.classList = {add() {}, remove() {}, toggle() {}}; }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k]; }
  append(...c) { this.children.push(...c); c.forEach(x => { if (x instanceof Node) x.parentNode = this; }); }
  replaceChildren(...c) { this.children = []; this.append(...c); }
  addEventListener() {}
  toggleAttribute() {}
}
const byId = {};
const sent = [];
const context = {
  Node, assert, sent, console,
  document: {createElement: t => new Node(t), getElementById: id => byId[id] ||= new Node("div"),
    body: new Node("body"), querySelectorAll: () => []},
  location: {hash: "#/"}, performance: {now: () => context.clock}, clock: 0,
  addEventListener() {}, scrollTo() {}, setInterval() {}, setTimeout() {}, clearTimeout() {}, clearInterval() {},
  fetch: async (path, options) => { sent.push([path, options]);
    return {ok: true, json: async () => ({series: [], settings: {}, activity: {last: 0, events: []}})}; },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
vm.runInContext(fs.readFileSync(0, "utf8"), context);
"""


def run(script: str) -> None:
    done = subprocess.run([NODE, "-e", HARNESS, str(APP_JS)], input=script, text=True,
                          capture_output=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr[-2000:]


def test_syntax():
    done = subprocess.run([NODE, "--check", str(APP_JS)], check=False, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_no_html_injection_sinks():
    js = APP_JS.read_text("utf-8")
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in js


def test_h_builds_nodes_with_text_children():
    run("""
    const n = h("a", {href: "#x", onclick: assert, hidden: false, title: null, disabled: true},
      "<b>", [null, false, ["y"]]);
    assert.strictEqual(JSON.stringify(n.attrs), '{"href":"#x","disabled":""}');
    assert.strictEqual(n.onclick, assert);
    assert.strictEqual(n.children.join("|"), "<b>|y");
    """)


def test_formatting_helpers():
    run("""
    assert.strictEqual(fmtEta(null), "");
    assert.strictEqual(fmtEta(59), "moins d'1 min");
    assert.strictEqual(fmtEta(720), "12 min");
    assert.strictEqual(fmtEta(3900), "1 h 05 min");
    assert.strictEqual(seconds(89), "89 s");
    assert.strictEqual(seconds(150), "3 min");
    assert.strictEqual(plural(1, "page"), "1 page");
    assert.strictEqual(plural(2, "page"), "2 pages");
    assert.strictEqual(shorten("abcdef", 4), "abc…");
    assert.strictEqual(rate(1.5), "1,5");
    """)


def test_eta_is_smoothed():
    run("""
    assert.strictEqual(smoothEta("a", 100), 100);
    clock = 10000;
    assert.strictEqual(smoothEta("a", 200), 92);  // monte doucement
    clock = 15000;
    assert.strictEqual(smoothEta("a", 37), 37);  // redescend
    assert.strictEqual(smoothEta("b", 500), 500);
    assert.strictEqual(smoothEta("b", null), null);
    """)


def test_trial_rules_mirror_the_worker():
    run("""
    const c = (status, essai) => ({status, essai, title: status});
    state.settings = {trial: true, trial_chapter: 0};
    let s = {chapters: [c("done"), c("pending")]};
    assert.strictEqual(trialChapter(s), s.chapters[1]);
    assert.strictEqual(busy(s), true);
    assert.strictEqual(trialChapter({chapters: [c("done", true), c("pending")]}), null);
    state.settings.trial_chapter = 2;
    s = {chapters: [c("pending"), c("removed")]};
    assert.strictEqual(trialChapter(s), null);
    assert.strictEqual(trialLeft(s), true);
    assert.strictEqual(busy({paused: true, chapters: [c("running")]}), false);
    state.settings.trial = false;
    assert.strictEqual(busy({chapters: [c("trial")]}), false);
    """)


def test_chapter_lines():
    run("""
    const line = (c, series = {chapters: [c]}) => chapterLine(series, c);
    state = {series: [], settings: {trial: false}, work: null};
    const c = (status, more) => ({status, title: "1", done: 0, pages: 4, ...more});
    assert.strictEqual(line(c("done")).join("|"), "Traduit|done");
    assert.strictEqual(line(c("removed"))[1], "off");
    assert.strictEqual(line(c("failed"))[0], "Échec : cause inconnue");
    assert.strictEqual(line(c("running", {done: 2}))[0], "En cours : page 2/4");
    assert.strictEqual(line(c("pending"))[0], "En attente");
    assert.strictEqual(line(c("trial"))[0], "En attente : sera traduit en entier");
    const p = c("pending");
    assert.strictEqual(line(p, {paused: true, chapters: [p]})[0], "En pause");
    state.settings = {trial: true, page_speed_s: 30};
    const a = c("pending", {title: "1"}), b = c("pending", {title: "2"});
    const s = {chapters: [a, b]};
    assert.strictEqual(line(a, s)[0], "Essai : en attente · ~ 2 min");
    assert.strictEqual(line(b, s)[0], "En attente : après l'essai");
    """)


def test_current_activity_line():
    run("""
    state = {series: [], settings: {}};
    assert.strictEqual(currentLine().text, "Rien en cours");
    state.progress = {host: "a.test", text: "lecture", stage: "x"};
    assert.strictEqual(currentLine().text, "a.test · lecture");
    state.work = {chapter: "Ch 1", pages: 10, page: 3, done: 2, text: "OCR", state: "running"};
    let line = currentLine();
    assert.strictEqual(line.text, "Ch 1 · page 3/10 · OCR");
    assert.strictEqual(line.pct, 20);
    assert.strictEqual(line.mode, "run");
    state.captcha = "u";
    assert.strictEqual(currentLine().mode, "alarm");
    """)


def test_activity_history_is_capped_and_reset_on_restart():
    run("""
    takeActivity({last: 60, events: Array.from({length: 60}, (_, i) => ({n: i}))});
    assert.strictEqual(act.events.length, 50);
    assert.strictEqual(act.events[0].n, 59);
    takeActivity({last: 1, events: [{n: "neuf"}]});
    assert.strictEqual(act.events.length, 1);
    takeActivity(null);
    """)


def test_api_sends_the_custom_header_on_post():
    run("""
    sent.length = 0;
    api("/api/settings", {trial: false}); api("/api/state");
    assert.strictEqual(sent[0][1].headers["X-Traduction-Webtoon"], "1");
    assert.strictEqual(sent[0][1].method, "POST");
    assert.strictEqual(sent[1][1].method, undefined);
    """)


def test_nothing_is_polled_while_the_tab_is_hidden():
    run("""
    sent.length = 0;
    const tick = visible(refresh);
    document.hidden = true; tick();
    assert.strictEqual(sent.length, 0);
    document.hidden = false; tick();
    assert.strictEqual(sent.length, 1);
    """)
