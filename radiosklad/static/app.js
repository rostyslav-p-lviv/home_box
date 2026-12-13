// Підтвердження небезпечних дій
document.addEventListener('submit', (e) => {
  const msg = e.target.dataset.confirm;
  if (msg && !window.confirm(msg)) e.preventDefault();
});

// "Вибрати все" у таблиці контейнера
document.querySelectorAll('[data-checkall]').forEach((box) => {
  box.addEventListener('change', () => {
    document.querySelectorAll(`input[name="${box.dataset.checkall}"]`).forEach((c) => { c.checked = box.checked; });
  });
});

// Вкладки в накладній
document.querySelectorAll('.tab').forEach((tab) => {
  tab.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach((t) => t.classList.toggle('on', t === tab));
    document.querySelectorAll('.tabpane').forEach((p) => { p.hidden = p.dataset.pane !== tab.dataset.tab; });
    localStorage.setItem('invoiceTab', tab.dataset.tab);
  });
});
const savedTab = localStorage.getItem('invoiceTab');
if (savedTab) document.querySelector(`.tab[data-tab="${savedTab}"]`)?.click();

// Пошук існуючої деталі для накладної
const search = document.getElementById('partsearch');
if (search) {
  const results = document.getElementById('results');
  const picked = document.getElementById('picked');
  const partId = document.getElementById('part_id');
  const chipSvg = '<div class="noimg"><svg viewBox="0 0 32 32"><rect x="7" y="7" width="18" height="18" rx="3"/></svg></div>';
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  let timer;

  const run = async () => {
    const r = await fetch('/api/parts?q=' + encodeURIComponent(search.value.trim()));
    const items = await r.json();
    results.innerHTML = items.length ? items.map((p) => `
      <button type="button" class="pick" data-id="${p.id}" data-name="${esc(p.name)}${p.model ? ' · ' + esc(p.model) : ''}">
        ${p.photo ? `<img src="/media/photo/${esc(p.photo)}" alt="" loading="lazy">` : chipSvg}
        <span>${esc(p.name)}</span><small>${esc(p.model || p.category)} · ${p.total} шт.</small>
      </button>`).join('') : '<p class="muted">Нічого не знайдено. Створіть нову картку на сусідній вкладці.</p>';
  };

  search.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(run, 200); });
  search.addEventListener('focus', () => { if (!results.innerHTML) run(); });
  search.addEventListener('keydown', (e) => { if (e.key === 'Enter') e.preventDefault(); });

  results.addEventListener('click', (e) => {
    const b = e.target.closest('.pick');
    if (!b) return;
    partId.value = b.dataset.id;
    picked.innerHTML = `<span>Обрано:</span><b>${b.dataset.name}</b><button type="button" class="linkbtn">змінити</button>`;
    picked.hidden = false;
    results.innerHTML = '';
    search.value = '';
    search.closest('form').querySelector('input[name=qty]').focus();
  });
  picked.addEventListener('click', (e) => {
    if (e.target.matches('button')) { partId.value = ''; picked.hidden = true; search.focus(); run(); }
  });
  search.closest('form').addEventListener('submit', (e) => {
    if (!partId.value) { e.preventDefault(); search.focus(); search.placeholder = 'Спершу оберіть деталь зі списку'; run(); }
  });
}
