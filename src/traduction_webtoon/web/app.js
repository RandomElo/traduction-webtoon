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
    headers: {"X-Traduction-Webtoon": "1", "Content-Type": "application/json"}} : {};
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
const shorten = (text, n) => text.length <= n ? text : text.slice(0, n - 1).trimEnd() + "…";
const plural = (n, word) => `${n} ${word}${n > 1 ? "s" : ""}`;
const trialOn = () => !!state.settings.trial;
const open = c => !["done", "removed"].includes(c.status);  // chapitre encore à traduire
// Mode essai : un seul chapitre par série (même règle que le worker). null : essai terminé.
function trialChapter(s) {
  const rank = Number(state.settings.trial_chapter) || 0;
  if (rank > 1 && rank <= s.chapters.length) {
    const c = s.chapters[rank - 1];
    return open(c) ? c : null;
  }
  if (s.chapters.some(c => c.status === "done" && c.essai)) return null;
  return s.chapters.find(open) || null;
}
const busy = s => {
  if (s.paused) return false;
  if (!trialOn()) return s.chapters.some(c => ["pending", "running"].includes(c.status));
  const t = trialChapter(s);
  return !!t && ["pending", "running", "trial"].includes(t.status);
};
const trialLeft = s => trialOn() && s.chapters.some(open);

// Boîte de dialogue maison (jamais confirm()) : titre, texte court, boutons. Échap ou clic à côté : annule.
let closeModal = () => {};
function modal({title, text, actions}) {
  closeModal();
  const before = document.activeElement;
  const buttons = actions.map(a => h("button", {class: `btn${a.red ? " red" : ""}`, type: "button",
    onclick: () => { closeModal(); if (a.run) a.run(); }}, a.label));
  const box = h("div", {class: "dialog", role: "dialog", "aria-modal": "true", "aria-labelledby": "dlg-title"},
    h("h2", {id: "dlg-title"}, title), text && h("p", {}, text), h("div", {class: "actions"}, buttons));
  const overlay = h("div", {class: "overlay", onmousedown: event => { if (event.target === overlay) closeModal(); }}, box);
  const keys = event => {
    if (event.key === "Escape") { event.stopPropagation(); closeModal(); }
    if (event.key !== "Tab") return;
    const stops = [...box.querySelectorAll("button")];
    const at = stops.indexOf(document.activeElement);
    const next = stops[(at + (event.shiftKey ? -1 : 1) + stops.length) % stops.length];
    event.preventDefault();
    next.focus();
  };
  closeModal = () => {
    overlay.remove();
    removeEventListener("keydown", keys, true);
    closeModal = () => {};
    if (before && document.contains(before)) before.focus();
  };
  addEventListener("keydown", keys, true);
  document.body.append(overlay);
  (buttons.find((_, i) => actions[i].focus) || buttons[0]).focus();
}

const DELETE_SERIES = "Supprime les pages traduites et les images de la série. Irréversible.";
const RESET_TEXT = "Efface les pages traduites et les images, puis relance la traduction depuis le début.";

function seriesGone() {
  if (route()[0] === "s") location.hash = "#/";
  return refresh();
}
function askDeleteSeries(series) {
  modal({title: `Supprimer « ${series.title} » ?`, text: DELETE_SERIES, actions: [
    {label: "Annuler", focus: true},
    {label: "Supprimer", red: true, run: () => api(`/api/series/${series.id}/delete`, {})
      .then(() => { toast("Série supprimée"); return seriesGone(); }, fail)}]});
}
function askResetSeries(series) {
  modal({title: "Réinitialiser la série ?", text: RESET_TEXT, actions: [
    {label: "Annuler", focus: true},
    {label: "Réinitialiser", red: true, run: () => api(`/api/series/${series.id}/reset`, {})
      .then(() => { toast("Série réinitialisée"); return refresh(); }, fail)}]});
}
function seriesMenu(series) {
  modal({title: series.title, actions: [
    {label: "Réinitialiser", run: () => askResetSeries(series)},
    {label: "Supprimer la série", red: true, run: () => askDeleteSeries(series)},
    {label: "Fermer", focus: true}]});
}
function askChapter(series, c, action) {
  const del = action === "delete";
  modal({title: del ? "Supprimer ce chapitre traduit ?" : "Réinitialiser ce chapitre ?",
    text: del ? "Supprime ses pages traduites et ses images. Le chapitre reste dans la liste, " +
      "sans être retraduit. Irréversible." : RESET_TEXT,
    actions: [{label: "Annuler", focus: true},
      {label: del ? "Supprimer" : "Réinitialiser", red: true, run: () =>
        api(`/api/chapter/${series.id}/${c.id}/${action}`, {})
          .then(() => { toast(del ? "Chapitre supprimé" : "Chapitre réinitialisé"); return refresh(); }, fail)}]});
}
function chapterMenu(series, c) {
  modal({title: c.title, actions: [
    {label: "Réinitialiser", run: () => askChapter(series, c, "reset")},
    c.status !== "removed" && {label: "Supprimer ce chapitre traduit", red: true,
      run: () => askChapter(series, c, "delete")},
    {label: "Fermer", focus: true}].filter(Boolean)});
}

function cover(series) {
  const box = h("div", {class: "cover"});
  const done = series.chapters.reduce((n, c) => n + c.done, 0);
  if (done) box.append(h("img", {src: `/cover/${series.id}`, alt: "", loading: "lazy"}));
  if (series.paused) box.append(h("span", {class: "stamp"}, "En pause"));
  else if (busy(series)) box.append(h("span", {class: "stamp"}, trialOn() ? "Essai" : "En cours"));
  else if (trialLeft(series)) box.append(h("span", {class: "stamp"}, "Essai"));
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
      h("div", {class: "book"},
        h("a", {href: `#/s/${s.id}`}, cover(s), h("h3", {}, s.title), meter(s),
          h("p", {class: "label"}, `${doneCount(s)} / ${plural(s.chapters.length, "chapitre")}`)),
        h("button", {class: "more", type: "button", "aria-label": `Actions : ${s.title}`,
          title: "Réinitialiser ou supprimer", onclick: () => seriesMenu(s)}, "\u22EF"))))
    : h("div", {class: "empty"},
        h("p", {}, "Rien sur l'étagère. Collez le lien d'une série libre de droits : " +
          "ses chapitres arriveront ici, traduits."),
        h("a", {class: "btn red", href: "#/add"}, "Ajouter une série")),
  ];
}

const rate = n => String(n).replace(".", ",");

// Une phrase simple par chapitre : [texte, classe, précision].
function chapterLine(series, c) {
  const w = state.work;
  const live = !!w && w.series_id === series.id && w.chapter === c.title;
  const target = trialOn() ? trialChapter(series) : null;
  const isTrial = !!target && c === target;
  if (c.status === "done") return c.essai && trialOn() ? ["Essai : traduit en entier", "done"] : ["Traduit", "done"];
  if (c.status === "removed") return ["Supprimé : pages et images effacées", "off"];
  if (c.status === "failed") return [`Échec : ${shorten(c.error || "cause inconnue", 90)}`, "failed"];
  if (series.paused && ["pending", "running", "trial"].includes(c.status)) return ["En pause", "off"];
  if (c.status === "running") {
    if (live && w.state !== "running") return [w.text, "failed"];
    const page = live && w.page ? Math.max(w.page, w.done) : c.done;
    return [isTrial ? `Essai : en cours, page ${page}/${c.pages || "?"}` : `En cours : page ${page}/${c.pages || "?"}`,
      "running"];
  }
  if (c.status === "trial" && !trialOn()) return ["En attente : sera traduit en entier" + etaTag(c), ""];
  if (isTrial) {
    return [(c.done ? `Essai : en pause, page ${c.done}/${c.pages || "?"}` : "Essai : en attente") + etaTag(c),
      "trial", "Mode essai actif (Réglages)"];
  }
  if (trialOn()) return ["En attente : après l'essai", "off"];
  return ["En attente" + etaTag(c), ""];
}

function trialBanner(series) {
  const target = trialChapter(series);
  const text = target
    ? ["Mode essai : ", `seul le chapitre « ${target.title} » est traduit, en entier. Les autres chapitres attendent.`]
    : ["Essai terminé : ", "le chapitre d'essai est traduit en entier. Les autres chapitres attendent."];
  return h("div", {class: "trialnote"},
    h("p", {}, h("b", {}, text[0]), text[1]),
    state.settings.local
      ? h("button", {class: "btn red", onclick: () => api("/api/settings", {trial: false})
          .then(() => { toast("Mode essai coupé : tout se traduit"); return refresh(); }, fail)},
        "Traduire tout (quitter le mode essai)")
      : h("span", {class: "hint"}, "À couper depuis le PC (Réglages)"),
    h("a", {href: "#/settings"}, "Réglages"));
}

function seriesView(id) {
  const series = state.series.find(s => s.id === id);
  if (!series) return [h("p", {}, "Série introuvable.")];
  const act = action => api(`/api/series/${id}/${action}`, {}).then(refresh, fail);
  const chapterAct = (c, action) => api(`/api/chapter/${id}/${c.id}/${action}`, {}).then(refresh, fail);
  return [
    h("div", {class: "head"}, h("h1", {}, series.title),
      h("p", {class: "label"}, `${doneCount(series)} / ${series.chapters.length} traduits`)),
    series.error && h("p", {class: "alert"}, series.error),
    trialLeft(series) && trialBanner(series),
    h("div", {class: "series"},
      h("aside", {}, cover(series), h("div", {}, meter(series), h("div", {class: "actions"},
        h("button", {class: "btn", onclick: () => act(series.paused ? "resume" : "pause")},
          series.paused ? "Reprendre" : "Pause"),
        series.chapters.some(c => c.status === "failed") &&
          h("button", {class: "quiet", onclick: () => act("resume")}, "Réessayer les échecs"),
        h("button", {class: "quiet", onclick: () => askResetSeries(series)}, "Réinitialiser"),
        h("button", {class: "quiet danger", onclick: () => askDeleteSeries(series)},
          "Supprimer la série")))),
      h("ol", {class: "toc"}, series.chapters.map((c, i) => {
        const [text, tone, why] = chapterLine(series, c);
        return h("li", {class: c.done ? "" : "off"},
          h("span", {class: "num"}, String(i + 1).padStart(2, "0")),
          h("div", {},
            h("a", {class: "title", href: c.done ? `#/r/${id}/${c.id}` : null}, c.title),
            h("small", {class: `line ${tone}`}, text, why && h("span", {class: "why"}, ` · ${why}`))),
          h("div", {class: "row-actions"},
            c.status === "failed" && h("button", {class: "btn small", onclick: () => chapterAct(c, "retry")},
              "Réessayer"),
            c.status === "removed" && h("button", {class: "btn small", onclick: () => chapterAct(c, "retry")},
              "Retraduire"),
            h("button", {class: "more inline", type: "button", "aria-label": `Actions : ${c.title}`,
              title: "Réinitialiser ou supprimer", onclick: () => chapterMenu(series, c)}, "\u22EF")));
      }))),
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
      const trialEta = trialOn() && state.settings.page_speed_s
        ? h("p", {class: "hint"}, `~ ${fmtEta(chapterEta({}))} pour le chapitre d'essai`) : null;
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
        trialEta, start);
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
    h("div", {id: "read-status", class: "progress", role: "status", hidden: true}));

  return [h("div", {class: "narrow"},
    h("div", {class: "head"}, h("h1", {}, "Ajouter")), form, results)];
}

function settingsView() {
  const s = state.settings;
  const key = h("input", {class: "text", type: "password", autocomplete: "off"});
  const lan = h("input", {type: "checkbox", checked: s.lan, id: "lan",
    onchange: () => api("/api/settings", {lan: lan.checked})
      .then(refresh).then(() => paint(true), fail)});
  const save = body => api("/api/settings", body).then(refresh).then(() => paint(true), fail);
  const trial = h("input", {type: "checkbox", checked: s.trial, id: "trial",
    onchange: () => save({trial: trial.checked})});
  const trialChap = h("input", {class: "text num", type: "number", min: 0, max: 9999,
    value: s.trial_chapter || "", id: "trial-chapter", placeholder: "auto",
    onchange: () => save({trial_chapter: Number(trialChap.value) || 0})});
  return [h("div", {class: "narrow"},
    h("div", {class: "head"}, h("h1", {}, "Réglages")),
    s.local && h("section", {class: "field"},
      h("label", {class: "check"}, trial, h("span", {}, h("b", {}, "Mode essai : un seul chapitre par série"),
        h("small", {class: "hint"}, "Traduit en entier le premier chapitre non traduit de chaque série, " +
          "pour vérifier le résultat avant de lancer tout le reste."))),
      s.trial && h("label", {class: "field try"},
        h("span", {class: "label"}, "Chapitre d'essai (position dans la liste, vide : automatique)"), trialChap)),
    h("p", {class: "field"}, h("span", {class: "label"}, "Traducteur automatique"),
      s.claude ? "Claude" : s.ollama ? `Ollama (${s.ollama})` :
        "Hors ligne. Pour de meilleures traductions, installez Ollama (ollama.com) puis " +
        "lancez « ollama pull qwen3:8b »."),
    s.local && computerBox(),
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

// « Ton ordinateur » : matériel détecté et réglages conseillés (appliqués seulement au clic).
function computerBox() {
  const info = h("p", {class: "hint"}, "Détection…");
  const tip = h("p", {class: "hint"});
  const apply = h("button", {class: "btn", type: "button", hidden: true}, "Appliquer");
  const reset = h("button", {class: "quiet", type: "button", hidden: true}, "Revenir au réglage d'origine");
  const box = h("section", {class: "field"}, h("span", {class: "label"}, "Ton ordinateur"), info, tip,
    h("div", {class: "actions"}, apply, reset));
  api("/api/hardware").then(d => {
    const r = d.recommendation;
    info.textContent = d.text;
    const bits = [r.summary];
    if (r.model) bits.push(`Modèle conseillé : ${r.model}, ${plural(r.parallel, "page")} à la fois.` +
      (d.model_installed === false ? ` Pas encore installé (ollama pull ${r.model}).` : ""));
    tip.textContent = bits.join(" ");
    const same = d.applied.model === r.model && d.applied.parallel === r.parallel;
    apply.hidden = !r.model || same;
    reset.hidden = !d.applied.model && !d.applied.parallel;
    apply.onclick = () => api("/api/settings", {hardware: {model: r.model, parallel: r.parallel}})
      .then(() => { toast("Réglages appliqués"); return refresh(); }).then(() => paint(true), fail);
    reset.onclick = () => api("/api/settings", {hardware: null})
      .then(() => { toast("Réglage d'origine rétabli"); return refresh(); }).then(() => paint(true), fail);
  }, () => { info.textContent = "Matériel non détecté."; });
  return box;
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

const WORK_LABELS = {running: "Traduction", retry: "Nouvel essai", paused: "En pause", failed: "Échec"};
let tickerMode = "", tk = {}, workAt = 0, linesKey = "";

function tickerParts() {
  tk = {
    label: h("b", {}),
    step: h("p", {class: "step"}),
    meta: h("p", {class: "meta"}),
    list: h("ul", {}),
  };
  const details = h("details", {class: "recent"},
    h("summary", {}, "Derniers textes traduits"), tk.list);
  tk.details = details;
  $("ticker").replaceChildren(tk.label, h("div", {class: "work"}, tk.step, tk.meta, details));
  linesKey = "";
}

const seconds = n => n < 90 ? `${n} s` : `${Math.round(n / 60)} min`;

// Durée estimée : « moins d'1 min », « 12 min », « 1 h 05 min » (même règle que work.format_eta).
function fmtEta(n) {
  if (n == null) return "";
  if (n < 60) return "moins d'1 min";
  const min = Math.round(n / 60);
  return min < 60 ? `${min} min` : `${Math.floor(min / 60)} h ${String(min % 60).padStart(2, "0")} min`;
}

// Temps restant lissé : il descend avec l'horloge, et ne remonte que doucement (pas de saut).
const etaShown = {key: "", value: null, at: 0};
function smoothEta(key, target) {
  const now = performance.now();
  if (target == null) { etaShown.value = null; return null; }
  if (etaShown.key !== key || etaShown.value == null) {
    Object.assign(etaShown, {key, value: target, at: now});
    return target;
  }
  const dt = (now - etaShown.at) / 1000;
  etaShown.at = now;
  let value = etaShown.value - dt;  // le temps passe
  // Estimation plus haute que l'affichage : il remonte de 0,2 s par seconde ; plus basse : il la rejoint en douceur.
  value += target > value ? Math.min(target - value, dt * 0.2) : (target - value) * Math.min(dt / 5, 1);
  etaShown.value = Math.max(value, 0);
  return etaShown.value;
}

// Durée estimée d'un chapitre en attente (secondes), ou null tant que la vitesse est inconnue.
function chapterEta(c) {
  const speed = state.settings.page_speed_s;
  if (!speed) return null;
  const pages = c.pages || state.settings.avg_pages || 30;
  return Math.max(pages - (c.done || 0), 1) * speed;
}
const etaTag = c => { const s = chapterEta(c); return s == null ? "" : ` · ~ ${fmtEta(s)}`; };

// Chiffres de l'étape en cours (compteurs qui avancent entre deux rafraîchissements).
function workMeta(w) {
  const gone = Math.floor((performance.now() - workAt) / 1000);
  const live = w.state === "running";
  const meta = [];
  if (w.trial && w.chapter) meta.push(`Mode essai : ${w.chapter} seulement`);
  if (w.pages) {
    const multi = w.page_to > w.page;
    meta.push(`page${multi ? "s" : ""} ${multi ? `${w.page}-${w.page_to}` : Math.max(w.page, 1)} / ${w.pages}`);
  }
  if (w.blocks != null) meta.push(plural(w.blocks, "bulle"));
  if (live && w.step !== "done") meta.push(`étape ${w.step_s + gone} s`);
  if (live) meta.push(`page ${w.page_s + gone} s`);
  if (w.per_min != null) meta.push(`${rate(w.per_min)} pages / min`);
  else if (w.avg_s != null) meta.push(`~${Math.round(w.avg_s)} s / page`);
  const target = w.eta_s != null ? Math.max(w.eta_s - gone, 0) : null;
  if (live && target != null && w.state === "running") {
    meta.push(`Il reste environ ${fmtEta(smoothEta(`${w.series_id}/${w.chapter}`, target))}`);
  }
  if (live && state.eta_queue_s != null && state.eta_queue_s > (w.eta_s || 0) + 60) {
    meta.push(`file entière : ${fmtEta(Math.max(state.eta_queue_s - gone, 0))}`);
  }
  return meta;
}

// Bandeau du haut : étape en cours du worker.
function updateWork() {
  const w = state.work;
  updateActivity();
  if (tickerMode !== "work" || !w) return;
  tk.label.textContent = WORK_LABELS[w.state] || "Traduction";
  tk.step.textContent = `${w.series} — ${w.chapter} · ${w.text}`;
  tk.meta.textContent = workMeta(w).join(" · ");
}

// Panneau d'activité (bas à droite, toutes les vues) : action en cours, puis historique.
const act = {events: [], last: 0, open: false, shown: -1, text: ""};
const ICONS = {ok: "\u2713", error: "\u2717", pause: "\u23F8", info: "\u00B7"};

function activityParts() {
  act.now = h("p", {class: "now-text"});
  act.meta = h("p", {class: "now-meta"});
  act.list = h("ol", {class: "hist"});
  act.spin = h("span", {class: "spin", "aria-hidden": "true"});
  act.pillText = h("span", {class: "pill-text"});
  act.rate = h("span", {class: "pill-rate"});
  act.live = h("span", {class: "sr", role: "status", "aria-live": "polite"});
  act.bar = h("i");
  act.panel = h("section", {id: "act-panel", "aria-label": "Historique de l'activité", hidden: true},
    h("div", {class: "act-head"}, h("b", {}, "Activité"),
      h("button", {class: "act-close", type: "button", "aria-label": "Réduire", onclick: () => setActivity(false)}, "\u00D7")),
    h("div", {class: "now"}, act.now, act.meta), act.list);
  act.pill = h("button", {id: "act-pill", type: "button", "aria-expanded": "false", "aria-controls": "act-panel",
    onclick: () => setActivity(!act.open)}, act.spin, act.pillText, act.rate, h("span", {class: "prog"}, act.bar));
  const box = h("aside", {id: "activity"}, act.panel, act.pill, act.live);
  box.addEventListener("keydown", event => { if (event.key === "Escape" && act.open) { setActivity(false); act.pill.focus(); } });
  document.body.append(box);
}

function setActivity(on) {
  act.open = on;
  act.panel.hidden = !on;
  act.pill.setAttribute("aria-expanded", String(on));
  act.shown = -1;
  updateActivity();
}

function takeActivity(data) {
  if (!data) return;
  if (data.last < act.last) act.events = [];  // le serveur a redémarré
  act.last = data.last;
  act.events = [...data.events.slice().reverse(), ...act.events].slice(0, 50);
}

function currentLine() {
  const w = state.work, p = state.progress;
  if (state.captcha) return {text: "À vous : faites la vérification dans la fenêtre Chrome", mode: "alarm"};
  if (w) {
    const parts = [w.chapter];
    if (w.pages) parts.push(`page ${Math.max(w.page, 1)}/${w.pages}`);
    parts.push(w.text);
    return {text: parts.join(" · "), mode: w.state === "running" ? "run" : w.state === "paused" ? "pause" : "alarm",
      rate: [w.per_min != null ? `${rate(w.per_min)} p/min` : "",
        w.state === "running" && w.eta_s != null ? `~ ${fmtEta(w.eta_s)}` : ""].filter(Boolean).join(" · "), pct: w.pages ? 100 * w.done / w.pages : 0};
  }
  if (p) return {text: p.stage === "error" ? `Échec : ${shorten(p.error || "", 80)}` : `${p.host} · ${p.text}`,
    mode: p.stage === "error" ? "alarm" : "run"};
  return {text: "Rien en cours", mode: "idle"};
}

function updateActivity() {
  if (!act.pill) return;
  const cur = currentLine();
  act.pillText.textContent = cur.text;
  act.rate.textContent = cur.rate || "";
  act.bar.style.width = `${Math.min(cur.pct || 0, 100)}%`;
  act.bar.parentNode.hidden = !cur.pct;
  act.pill.dataset.mode = cur.mode;
  if (cur.text !== act.text) { act.text = cur.text; act.live.textContent = cur.text; }
  if (!act.open) return;
  act.now.textContent = cur.text;
  const w = state.work;
  act.meta.textContent = w ? workMeta(w).join(" · ") : "";
  if (act.shown === act.last) return;
  act.shown = act.last;
  act.list.replaceChildren(...act.events.map(e => h("li", {class: e.kind},
    h("span", {class: "ic", "aria-hidden": "true"}, ICONS[e.kind] || "\u00B7"),
    h("div", {}, h("p", {}, e.text), h("time", {}, new Date(e.t * 1000).toLocaleTimeString("fr-FR") +
      (e.dur != null ? ` · ${e.dur < 90 ? `${rate(Math.round(e.dur * 10) / 10)} s` : seconds(Math.round(e.dur))}` : ""))))));
  if (!act.events.length) act.list.append(h("li", {class: "none"}, "Rien pour l'instant."));
}

function ticker() {
  const running = state.series.flatMap(s => s.chapters
    .filter(c => c.status === "running").map(c => [s, c]))[0];
  const w = state.work;
  $("ticker").hidden = !running && !state.captcha && !w;
  if (state.captcha) {
    tickerMode = "captcha";
    $("ticker").replaceChildren(h("b", {}, "À vous"), h("span", {},
      "Le site demande une vérification : faites-la dans la fenêtre Chrome ouverte sur le PC."));
  } else if (w) {
    if (tickerMode !== "work") { tickerMode = "work"; tickerParts(); }
    workAt = performance.now();
    $("ticker").classList.toggle("alarm", w.state !== "running");
    const key = JSON.stringify(w.lines);
    if (key !== linesKey) {
      linesKey = key;
      tk.list.replaceChildren(...w.lines.map(l => h("li", {}, `${l.src || "?"} → ${l.fr}`)));
      tk.details.hidden = !w.lines.length;
    }
    updateWork();
  } else if (running) {
    tickerMode = "plain";
    const [s, c] = running;
    $("ticker").classList.remove("alarm");
    $("ticker").replaceChildren(h("b", {}, "Traduction"),
      h("span", {}, `${s.title} — ${c.title}, page ${c.done} / ${c.pages || "?"}`));
  } else tickerMode = "";
  updateActivity();
}

// Étape de lecture du site : texte simple, mis à jour sans redessiner le formulaire.
function updateProgress() {
  const box = $("read-status"), p = state.progress;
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

const KINDS = {dialogue: "dialogue", pensee: "pensée", narration: "narration",
  onomatopee: "onomatopée"};
const pref = (key, value) => value === undefined
  ? localStorage.getItem(`tw:${key}`) === "1" : localStorage.setItem(`tw:${key}`, value ? "1" : "0");

// Une page du lecteur : traduction, original superposé sous un curseur, zones détectées.
function pageBlock(sid, cid, page, onRedo, editors) {
  const base = `/img/${sid}/${cid}/${page.n}`;
  const stamp = `v=${page.v || 0}`;
  const after = h("img", {class: "after", src: `${base}?${stamp}`, alt: `Page ${page.n}`,
    width: page.w, height: page.h, loading: "lazy", decoding: "async"});
  const frame = h("div", {class: "frame"}, after);
  frame.style.setProperty("aspect-ratio", `${page.w} / ${page.h}`);
  frame.style.setProperty("--pos", "50%");

  if (page.original) {
    const boxes = page.blocks.filter(b => b.bbox).map(b => {
      const [x0, y0, x1, y1] = b.bbox;
      const box = h("span", {class: `zone${b.skip ? " skip" : ""}`}, h("i", {}, String(b.id)));
      box.style.setProperty("left", `${100 * x0 / page.w}%`);
      box.style.setProperty("top", `${100 * y0 / page.h}%`);
      box.style.setProperty("width", `${100 * (x1 - x0) / page.w}%`);
      box.style.setProperty("height", `${100 * (y1 - y0) / page.h}%`);
      return box;
    });
    const before = h("div", {class: "before"},
      h("img", {src: `${base}?k=original&${stamp}`, alt: `Page ${page.n}, original`, loading: "lazy", decoding: "async"}),
      boxes);
    const move = pct => {
      const v = Math.min(100, Math.max(0, pct));
      frame.style.setProperty("--pos", `${v}%`);
      grip.setAttribute("aria-valuenow", String(Math.round(v)));
    };
    const grip = h("div", {class: "handle", role: "slider", tabindex: "0",
      "aria-label": "Original à gauche, traduction à droite", "aria-valuemin": "0",
      "aria-valuemax": "100", "aria-valuenow": "50"}, h("b", {}, h("span", {}, "\u25C0 \u25B6")));
    const at = event => {
      const r = frame.getBoundingClientRect();
      move(100 * (event.clientX - r.left) / r.width);
    };
    grip.addEventListener("pointerdown", event => {
      grip.setPointerCapture(event.pointerId);
      grip.classList.add("drag");
      event.preventDefault();
    });
    grip.addEventListener("pointermove", event => {
      if (grip.hasPointerCapture(event.pointerId)) at(event);
    });
    const drop = event => { grip.classList.remove("drag"); grip.releasePointerCapture?.(event.pointerId); };
    grip.addEventListener("pointerup", drop);
    grip.addEventListener("pointercancel", drop);
    grip.addEventListener("keydown", event => {
      const now = Number(grip.getAttribute("aria-valuenow"));
      const step = event.shiftKey ? 10 : 2;
      const target = {ArrowLeft: now - step, ArrowRight: now + step, Home: 0, End: 100}[event.key];
      if (target === undefined) return;
      event.preventDefault();
      move(target);
    });
    frame.append(before, grip,
      h("span", {class: "tag left"}, "Avant"), h("span", {class: "tag right"}, "Après"));
  }

  const areas = page.blocks.map(b => {
    const area = h("textarea", {rows: 2, "data-id": b.id});
    area.value = b.text;
    return [h("small", {}, b.source), area];
  });
  const panel = h("div", {class: "fix", hidden: !editors.on},
    areas.map(([source, area]) => h("label", {}, source, area)),
    h("button", {class: "btn", onclick: () => api(`/api/page/${sid}/${cid}/${page.n}`,
      {texts: Object.fromEntries(areas.map(([, a]) => [a.dataset.id, a.value]))})
      .then(() => { after.src = `${base}?t=${Date.now()}`; }, fail)}, "Appliquer"));
  editors.list.push(panel);

  const texts = h("details", {class: "texts"}, h("summary", {}, "Textes de la page"),
    page.blocks.length ? h("ol", {}, page.blocks.map(b =>
      h("li", {class: b.skip ? "skip" : ""},
        h("span", {class: "n"}, String(b.id)),
        h("div", {}, h("span", {class: "kind"}, KINDS[b.kind] || b.kind,
          b.skip ? " · laissé tel quel" : ""),
          h("p", {}, b.source || "?", b.skip ? "" : h("span", {class: "arrow"}, " \u2192 "),
            b.skip ? "" : h("b", {}, b.text)))))) : h("p", {class: "hint"}, "Aucune bulle détectée."));
  const redo = h("button", {class: "redo", onclick: () => {
    redo.disabled = true;
    api(`/api/redo/${sid}/${cid}/${page.n}`, {}).then(() => onRedo(page.n), error => {
      redo.disabled = false;
      fail(error);
    });
  }}, "Retraduire cette page");
  // Détails (bouton du haut) : par page, retraduire et lire les textes. Masqué par défaut.
  return h("section", {class: "page", "data-n": page.n}, frame,
    h("div", {class: "info"},
      h("div", {class: "pagebar"},
        h("span", {}, `Page ${page.n} · ${plural(page.blocks.length, "bulle")}`), redo),
      texts),
    panel);
}

async function reader(sid, cid) {
  const series = state.series.find(s => s.id === sid);
  const index = series ? series.chapters.findIndex(c => c.id === cid) : -1;
  if (index < 0) { location.hash = "#/"; return; }
  const chapter = series.chapters[index];
  const data = await api(`/api/chapter/${sid}/${cid}`);
  const spot = `pos:${sid}:${cid}`;
  const editors = {on: false, list: []};
  const strip = h("div", {class: "strip", id: "pages"});
  let timer = null;
  const wait = n => {
    // Page remise en file : on attend qu'elle revienne, puis on la remet à sa place.
    const slot = strip.querySelector(`[data-n="${n}"]`);
    slot.replaceChildren(h("p", {class: "waiting"}, `Page ${n} : retraduction en cours…`));
    slot.classList.add("busy");
    clearInterval(timer);
    timer = setInterval(async () => {
      try {
        const fresh = (await api(`/api/chapter/${sid}/${cid}`)).pages.find(p => p.n === n);
        if (!fresh) return;
        clearInterval(timer);
        slot.replaceWith(pageBlock(sid, cid, fresh, wait, editors));
      } catch { /* on réessaie au prochain tour */ }
    }, 2000);
  };
  strip.append(...data.pages.map(page => pageBlock(sid, cid, page, wait, editors)));
  if (!data.pages.length) strip.append(h("p", {class: "waiting"}, "Aucune page traduite."));

  const toggle = (label, key, apply, title) => {
    const button = h("button", {"aria-pressed": String(pref(key)), title,
      "aria-label": typeof label === "string" ? label : label.textContent, onclick: () => {
      const on = button.getAttribute("aria-pressed") !== "true";
      button.setAttribute("aria-pressed", String(on));
      pref(key, on);
      apply(on);
    }}, label);
    apply(pref(key));
    return button;
  };
  const compare = toggle("Avant / Après", "compare", on => strip.classList.toggle("compare", on),
    "Original à gauche, traduction à droite");
  const zones = toggle(h("span", {}, "Zones", h("span", {class: "wide"}, " détectées")), "zones", on => strip.classList.toggle("zones", on),
    "Montre les bulles trouvées sur l'original");
  const details = toggle("Détails", "details", on => strip.classList.toggle("details", on),
    "Par page : retraduire et lire les textes");
  const fix = h("button", {"aria-pressed": "false", onclick: () => {
    editors.on = fix.getAttribute("aria-pressed") !== "true";
    fix.setAttribute("aria-pressed", String(editors.on));
    editors.list.forEach(e => e.hidden = !editors.on);
  }}, "Corriger");
  const go = (step, label) => {
    const other = series.chapters[index + step];
    return other && other.done
      ? h("a", {class: "btn", href: `#/r/${sid}/${other.id}`}, label) : h("span");
  };
  const bar = h("div", {class: "bar"},
    h("a", {href: `#/s/${sid}`}, "← Sommaire"),
    h("p", {class: "name"}, chapter.title, h("span", {class: "wide"}, ` · ${series.title}`)),
    h("div", {class: "tools"}, compare, zones, details, fix, h("a", {href: `/cbz/${sid}/${cid}`}, "CBZ")));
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
  cleanup = () => { removeEventListener("scroll", onScroll); clearInterval(timer); };
}

function route() { return location.hash.slice(2).split("/"); }

function paint(force) {
  const [page, a] = route();
  ticker();
  updateProgress();
  if (page === "r") return;
  // Le formulaire d'ajout et la saisie d'une clé ne sont pas redessinés pendant la frappe.
  if (!force && (page === "add" || page === "settings")) return;
  // Le bandeau et la lecture du site changent chaque seconde : ils ne redessinent pas la vue.
  const next = JSON.stringify([page, a, {...state, work: null, progress: null, activity: null, eta_queue_s: null}]);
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
    state = await api(`/api/state?since=${act.last}`);
    takeActivity(state.activity);
    loaded = true;
    if (first) return;
    paint(false);
    // Pendant une lecture, on rafraîchit chaque seconde pour suivre les étapes.
    const active = state.work || (state.progress && state.progress.stage !== "error");
    if (active && !fastRefresh) {
      fastRefresh = setTimeout(() => { fastRefresh = null; refresh(); }, 1000);
    }
  } catch (error) { fail(error); }
}

activityParts();
addEventListener("hashchange", navigate);
refresh().then(navigate);  // en cas d'échec, la boucle réessaie
setInterval(refresh, 2500);
setInterval(updateWork, 1000);
