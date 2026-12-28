"use strict";
const $ = id => document.getElementById(id);
const view = $("view");
let state = {series: [], settings: {}};
let painted = "";
let loaded = false;

// Les titres viennent de sites web : toujours du texte, jamais du HTML.
function h(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key.startsWith("on")) node[key] = value;
    else if (value === true) node.setAttribute(key, "");
    else if (value !== false && value != null) node.setAttribute(key, value);
  }
  node.append(...children.flat(Infinity).filter(c => c != null && c !== false));
  return node;
}

async function api(path, body) {
  const options = body ? {method: "POST", body: JSON.stringify(body),
    headers: {"X-Mangafr": "1", "Content-Type": "application/json"}} : {};
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || response.status);
  return data;
}

let toastTimer;
function toast(message) {
  $("toast").textContent = message;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $("toast").hidden = true, 6000);
}
const fail = error => toast(error.message);

const doneCount = s => s.chapters.filter(c => c.status === "done").length;
const plural = (n, word) => `${n} ${word}${n > 1 ? "s" : ""}`;
const busy = s => !s.paused && s.chapters.some(c => ["pending", "running"].includes(c.status));

function cover(series) {
  const box = h("div", {class: "cover"});
  const done = series.chapters.reduce((n, c) => n + c.done, 0);
  if (done) box.append(h("img", {src: `/cover/${series.id}`, alt: "", loading: "lazy"}));
  if (series.paused) box.append(h("span", {class: "stamp"}, "En pause"));
  else if (busy(series)) box.append(h("span", {class: "stamp"}, "En cours"));
  return box;
}

function meter(series) {
  const bar = h("i");
  bar.style.width = `${100 * doneCount(series) / Math.max(series.chapters.length, 1)}%`;
  return h("div", {class: "meter"}, bar);
}

function libraryView() {
  const list = state.series;
  return [
    h("div", {class: "head"}, h("h1", {}, "Biblio\u00adthèque"),
      h("p", {class: "label"}, plural(list.length, "série"))),
    list.length ? h("div", {class: "shelf"}, list.map(s =>
      h("a", {class: "book", href: `#/s/${s.id}`}, cover(s), h("h3", {}, s.title), meter(s),
        h("p", {class: "label"}, `${doneCount(s)} / ${plural(s.chapters.length, "chapitre")}`))))
    : h("div", {class: "empty"},
        h("p", {}, "Rien sur l'étagère. Collez le lien d'une série libre de droits : " +
          "ses chapitres arriveront ici, traduits."),
        h("a", {class: "btn red", href: "#/add"}, "Ajouter une série")),
  ];
}

const STATES = {pending: "En attente", running: "En cours", done: "Prêt", failed: "Échec"};

function seriesView(id) {
  const series = state.series.find(s => s.id === id);
  if (!series) return [h("p", {}, "Série introuvable.")];
  const act = action => api(`/api/series/${id}/${action}`, {}).then(refresh, fail);
  return [
    h("div", {class: "head"}, h("h1", {}, series.title),
      h("p", {class: "label"}, `${doneCount(series)} / ${series.chapters.length} traduits`)),
    series.error && h("p", {class: "alert"}, series.error),
    h("div", {class: "series"},
      h("aside", {}, cover(series), h("div", {}, meter(series), h("div", {class: "actions"},
        h("button", {class: "btn", onclick: () => act(series.paused ? "resume" : "pause")},
          series.paused ? "Reprendre" : "Pause"),
        series.chapters.some(c => c.status === "failed") &&
          h("button", {class: "quiet", onclick: () => act("resume")}, "Réessayer les échecs"),
        h("button", {class: "quiet", onclick: () => confirm(`Supprimer « ${series.title} » ?`) &&
          api(`/api/series/${id}/delete`, {}).then(() => { location.hash = "#/"; refresh(); })},
          "Supprimer")))),
      h("ol", {class: "toc"}, series.chapters.map((c, i) =>
        h("li", {class: c.done ? "" : "off"},
          h("span", {class: "num"}, String(i + 1).padStart(2, "0")),
          h("div", {},
            h("a", {class: "title", href: c.done ? `#/r/${id}/${c.id}` : null}, c.title),
            c.error && h("small", {}, c.error)),
          h("span", {class: `state ${c.status}`}, c.status === "running"
            ? `Page ${c.done} / ${c.pages || "?"}` : STATES[c.status]))))),
  ];
}

function addView() {
  let preview = null;
  const url = h("input", {class: "big", type: "url", required: true,
    placeholder: "https://…", id: "url"});
  const select = (id, options) => h("select", {id},
    options.map(([value, text]) => h("option", {value}, text)));
  const lang = select("lang", [["en", "Anglais"], ["ja", "Japonais"], ["ko", "Coréen"]]);
  const translator = select("translator", [["auto", "Automatique"],
    ["ollama", "Ollama — libre, sur ce PC"], ["local", "Hors ligne — libre, inclus"],
    ["claude", "Claude"], ["google", "Google (gratuit, limité)"]]);
  const chapterSel = h("input", {class: "text", placeholder: "ex. .episodes a"});
  const imageSel = h("input", {class: "text", placeholder: "ex. #reader img"});
  const browser = h("input", {type: "checkbox"});
  const licence = h("input", {type: "checkbox", id: "confirm"});
  const results = h("section", {hidden: true});
  const search = h("button", {class: "btn", id: "search"}, "Chercher les chapitres");

  const form = h("form", {onsubmit: async event => {
    event.preventDefault();
    search.disabled = true;
    search.textContent = "Lecture du site…";
    results.hidden = true;
    try {
      preview = await api("/api/preview",
        {url: url.value, selector: chapterSel.value, browser: browser.checked});
      preview.url = url.value;
      const boxes = preview.chapters.map(c => h("input", {type: "checkbox", checked: true}));
      const start = h("button", {class: "btn red", id: "start", type: "button", onclick: async () => {
        try {
          const added = await api("/api/series", {url: preview.url, title: preview.title,
            chapters: preview.chapters.filter((_, i) => boxes[i].checked),
            lang: lang.value, translator: translator.value, image_selector: imageSel.value,
            browser: browser.checked, confirm: licence.checked});
          await refresh();
          location.hash = `#/s/${added.id}`;
        } catch (error) { fail(error); }
      }}, "Traduire");
      results.replaceChildren(
        h("p", {class: "label"}, plural(preview.chapters.length, "chapitre") + " trouvé" +
          (preview.chapters.length > 1 ? "s" : "")),
        h("h2", {}, preview.title),
        h("div", {class: "picks"}, preview.chapters.map((c, i) =>
          h("label", {class: "check"}, boxes[i], c.title))),
        h("div", {class: "actions", style: "margin-bottom:18px"},
          h("button", {class: "quiet", type: "button",
            onclick: () => boxes.forEach(b => b.checked = true)}, "Tout cocher"),
          h("button", {class: "quiet", type: "button",
            onclick: () => boxes.forEach(b => b.checked = false)}, "Tout décocher")),
        h("label", {class: "check field"}, licence,
          "Je confirme que la licence de cette œuvre autorise sa traduction."),
        start);
      results.hidden = false;
    } catch (error) { fail(error); }
    search.disabled = false;
    search.textContent = "Chercher les chapitres";
  }},
    h("label", {class: "field"}, h("span", {class: "label"}, "Lien de la série ou d'un chapitre"), url),
    h("div", {class: "pair"},
      h("label", {class: "field"}, h("span", {class: "label"}, "Langue d'origine"), lang),
      h("label", {class: "field"}, h("span", {class: "label"}, "Traducteur"), translator)),
    h("details", {}, h("summary", {}, "Si la détection se trompe"),
      h("label", {class: "field"}, h("span", {class: "label"}, "Liens des chapitres (CSS)"), chapterSel),
      h("label", {class: "field"}, h("span", {class: "label"}, "Images des pages (CSS)"), imageSel),
      h("label", {class: "check"}, browser,
        "Toujours lire avec le navigateur (automatique si rien n'est trouvé)")),
    h("p", {class: "field"}, search),
    h("div", {id: "progress", class: "progress", role: "status", hidden: true}));

  return [h("div", {class: "narrow"},
    h("div", {class: "head"}, h("h1", {}, "Ajouter")), form, results)];
}

function settingsView() {
  const s = state.settings;
  const key = h("input", {class: "text", type: "password", autocomplete: "off"});
  const lan = h("input", {type: "checkbox", checked: s.lan, id: "lan",
    onchange: () => api("/api/settings", {lan: lan.checked})
      .then(refresh).then(() => paint(true), fail)});
  return [h("div", {class: "narrow"},
    h("div", {class: "head"}, h("h1", {}, "Réglages")),
    h("p", {class: "field"}, h("span", {class: "label"}, "Traducteur automatique"),
      s.claude ? "Claude" : s.ollama ? `Ollama (${s.ollama})` :
        "Hors ligne. Pour de meilleures traductions, installez Ollama (ollama.com) puis " +
        "lancez « ollama pull qwen3:8b »."),
    s.local ? [
      h("label", {class: "field"}, h("span", {class: "label"},
        "Clé API Anthropic, facultative — " + (s.claude ? "configurée" : "aucune")), key),
      h("p", {class: "field"}, h("button", {class: "btn", onclick: () =>
        api("/api/settings", {api_key: key.value}).then(() => {
          key.value = ""; toast("Clé enregistrée"); refresh().then(() => paint(true));
        }, fail)}, "Enregistrer la clé")),
      h("label", {class: "check"}, lan, h("span", {}, "Autoriser le téléphone. ",
        "Réseau de confiance uniquement : la connexion n'est pas chiffrée.")),
      s.phone_url && h("div", {}, h("p", {class: "label", style: "margin-top:18px"},
        "Lien à saisir dans l'application Android"), h("code", {class: "url"}, s.phone_url)),
    ] : h("p", {}, "Les autres réglages se changent depuis le PC.")),
    s.local && logsBox()];
}

function logsBox() {
  const output = h("pre", {class: "log"});
  const errors = h("input", {type: "checkbox"});
  const where = h("p", {class: "label"});
  const load = () => api(`/api/logs?errors=${errors.checked ? 1 : 0}`).then(data => {
    output.textContent = data.text || "Rien à signaler.";
    where.textContent = data.path;
    output.scrollTop = output.scrollHeight;
  }, fail);
  errors.onchange = load;
  load();
  return h("section", {class: "journal"}, h("h2", {}, "Journal"),
    h("div", {class: "actions"},
      h("label", {class: "check"}, errors, "Problèmes seulement"),
      h("button", {class: "quiet", type: "button", onclick: load}, "Actualiser"),
      h("a", {class: "quiet", href: "/logs.txt"}, "Télécharger")),
    output, where);
}

function ticker() {
  const running = state.series.flatMap(s => s.chapters
    .filter(c => c.status === "running").map(c => [s, c]))[0];
  $("ticker").hidden = !running && !state.captcha;
  if (state.captcha) {
    $("ticker").replaceChildren(h("b", {}, "À vous"), h("span", {},
      "Le site demande une vérification : faites-la dans la fenêtre Chrome ouverte sur le PC."));
  } else if (running) {
    const [s, c] = running;
    $("ticker").replaceChildren(h("b", {}, "Traduction"),
      h("span", {}, `${s.title} — ${c.title}, page ${c.done} / ${c.pages || "?"}`));
  }
}

// Étape de lecture du site : texte simple, mis à jour sans redessiner le formulaire.
function updateProgress() {
  const box = $("progress"), p = state.progress;
  if (!box) return;
  box.hidden = !p;
  if (!p) return;
  box.classList.toggle("failed", p.stage === "error");
  const rows = [h("p", {class: "label"}, p.stage === "error" ? "Échec" : "En cours")];
  if (p.stage === "error") {
    rows.push(h("p", {class: "what"}, p.error));
    if (p.hint) rows.push(h("p", {class: "hint"}, p.hint));
  } else {
    rows.push(h("p", {class: "what"}, p.text));
    if (p.stage === "human") rows.push(h("p", {class: "hint"}, "Le chargement reprend ensuite tout seul."));
  }
  rows.push(h("p", {class: "meta"}, `${p.host} · ${p.elapsed} s`));
  box.replaceChildren(...rows);
}

let cleanup = () => {};

async function reader(sid, cid) {
  const series = state.series.find(s => s.id === sid);
  const index = series ? series.chapters.findIndex(c => c.id === cid) : -1;
  if (index < 0) { location.hash = "#/"; return; }
  const chapter = series.chapters[index];
  const data = await api(`/api/chapter/${sid}/${cid}`);
  const spot = `pos:${sid}:${cid}`;
  const editors = [];
  const strip = h("div", {class: "strip", id: "pages"}, data.pages.map(page => {
    const src = `/img/${sid}/${cid}/${page.n}`;
    const img = h("img", {src, alt: `Page ${page.n}`, width: page.w, height: page.h,
      loading: "lazy"});
    const areas = page.blocks.map(b => {
      const area = h("textarea", {rows: 2, "data-id": b.id});
      area.value = b.text;
      return [h("small", {}, b.source), area];
    });
    const panel = h("div", {class: "fix", hidden: true},
      areas.map(([source, area]) => h("label", {}, source, area)),
      h("button", {class: "btn", onclick: () => api(`/api/page/${sid}/${cid}/${page.n}`,
        {texts: Object.fromEntries(areas.map(([, a]) => [a.dataset.id, a.value]))})
        .then(() => img.src = `${src}?v=${Date.now()}`, fail)}, "Appliquer"));
    editors.push(panel);
    return [img, panel];
  }));
  const fix = h("button", {"aria-pressed": "false", onclick: () => {
    const on = fix.getAttribute("aria-pressed") !== "true";
    fix.setAttribute("aria-pressed", on);
    editors.forEach(e => e.hidden = !on);
  }}, "Corriger");
  const go = (step, label) => {
    const other = series.chapters[index + step];
    return other && other.done
      ? h("a", {class: "btn", href: `#/r/${sid}/${other.id}`}, label) : h("span");
  };
  const bar = h("div", {class: "bar"},
    h("a", {href: `#/s/${sid}`}, "← Sommaire"),
    h("p", {class: "name"}, chapter.title, h("span", {class: "wide"}, ` · ${series.title}`)),
    fix, h("a", {href: `/cbz/${sid}/${cid}`}, "CBZ"));
  const progress = h("div", {id: "progress"});
  view.replaceChildren(bar, strip,
    h("div", {class: "next"}, go(-1, "Précédent"), go(1, "Chapitre suivant")), progress);

  let last = 0;
  const onScroll = () => {
    const max = document.documentElement.scrollHeight - innerHeight;
    const ratio = max > 0 ? scrollY / max : 0;
    progress.style.width = `${100 * ratio}%`;
    bar.classList.toggle("away", scrollY > last && scrollY > 120);
    last = scrollY;
    localStorage.setItem(spot, ratio.toFixed(4));
  };
  const saved = Number(localStorage.getItem(spot)) || 0;
  scrollTo(0, saved * (document.documentElement.scrollHeight - innerHeight));
  addEventListener("scroll", onScroll, {passive: true});
  cleanup = () => removeEventListener("scroll", onScroll);
}

function route() { return location.hash.slice(2).split("/"); }

function paint(force) {
  const [page, a] = route();
  ticker();
  updateProgress();
  if (page === "r") return;
  // Le formulaire d'ajout et la saisie d'une clé ne sont pas redessinés pendant la frappe.
  if (!force && (page === "add" || page === "settings")) return;
  const next = JSON.stringify([page, a, state]);
  if (!force && next === painted) return;
  painted = next;
  const nodes = page === "add" ? addView() : page === "settings" ? settingsView()
    : page === "s" ? seriesView(a) : libraryView();
  view.replaceChildren(...nodes.flat().filter(Boolean));
  updateProgress();
}

function navigate() {
  if (!loaded) return;  // le premier chargement appellera navigate
  cleanup();
  cleanup = () => {};
  const [page, a, b] = route();
  document.body.classList.toggle("reading", page === "r");
  const tab = page === "add" || page === "settings" ? page : "library";
  document.querySelectorAll("nav a").forEach(link =>
    link.toggleAttribute("aria-current", link.dataset.tab === tab));
  if (page === "r") reader(a, b).catch(fail);
  else { paint(true); scrollTo(0, 0); }
}

let fastRefresh = null;
async function refresh() {
  try {
    const first = !loaded;
    state = await api("/api/state");
    loaded = true;
    if (first) return;
    paint(false);
    // Pendant une lecture, on rafraîchit chaque seconde pour suivre les étapes.
    if (state.progress && state.progress.stage !== "error" && !fastRefresh) {
      fastRefresh = setTimeout(() => { fastRefresh = null; refresh(); }, 1000);
    }
  } catch (error) { fail(error); }
}

addEventListener("hashchange", navigate);
refresh().then(navigate);  // en cas d'échec, la boucle réessaie
setInterval(refresh, 2500);
