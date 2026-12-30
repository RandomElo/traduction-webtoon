(action) => {
  const hint = e => (e.getAttribute('aria-label') || '') + ' ' + (typeof e.className === 'string' ? e.className : '');
  const roots = [...document.querySelectorAll('nav, ul, ol, div, section')]
    .filter(e => /pagina|pager|page-numbers|page-nav/i.test(hint(e)));
  const num = e => { const t = (e.innerText || '').trim(); return /^\d{1,4}$/.test(t) ? +t : null; };
  const active = e => {
    if (e.getAttribute('aria-current') && e.getAttribute('aria-current') !== 'false') return true;
    if (e.getAttribute('aria-selected') === 'true') return true;
    const own = (typeof e.className === 'string' ? e.className : '') + ' ' + (e.parentElement && typeof e.parentElement.className === 'string' ? e.parentElement.className : '');
    return /(^|[\s_-])(active|current|selected|is-on)([\s_-]|$)/i.test(own);
  };
  const dead = e => e.disabled || e.getAttribute('aria-disabled') === 'true' || /disabled/i.test(typeof e.className === 'string' ? e.className : '');
  let best = null;
  for (const root of roots) {
    let items = [...root.querySelectorAll('a, button, [role=button]')];
    if (!items.length) items = [...root.querySelectorAll('li')];
    const numbered = items.filter(i => num(i) !== null);
    if (numbered.length >= 2 && (!best || root.contains(best.root))) best = {root, items, numbered};
  }
  if (!best) return null;
  const {items, numbered} = best;
  const cur = numbered.find(active);
  const current = cur ? num(cur) : null;
  const total = Math.max(...numbered.map(num));
  const nextish = items.find(i => !dead(i) && num(i) === null &&
    /next|suivant|siguiente|›|»|→|^>$/i.test((i.getAttribute('aria-label') || '') + ' ' + (i.getAttribute('rel') || '') + ' ' + (i.getAttribute('title') || '') + ' ' + (i.innerText || '')));
  const byNumber = current !== null ? numbered.find(i => num(i) === current + 1 && !dead(i)) : null;
  const next = byNumber || (current !== null ? nextish : null);
  const first = current !== null && current > 1 ? numbered.find(i => num(i) === 1) : null;
  if (action === 'next' && next) { next.click(); return {clicked: true}; }
  if (action === 'first' && first) { first.click(); return {clicked: true}; }
  return {current, total, hasNext: !!next, hasFirst: !!first};
}
