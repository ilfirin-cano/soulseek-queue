'use strict';
const $ = selector => document.querySelector(selector);
const PAGE = 100;
const REFRESH_MS = 2500;

const LABELS = {
  queued: 'В очереди', staged: 'Отложено', claimed: 'Подготовка', searching: 'Поиск',
  retry_wait: 'Повтор после очереди', retry_queued: 'Ждёт повтора', retrying: 'Повторный поиск',
  error_queued: 'Повтор после ошибки', sequential_queued: 'Ждёт повтора', sequential_searching: 'Повторный поиск',
  found: 'Найдено', download_queuing: 'Передача в slskd', download_queued: 'Ждёт скачивания', downloading: 'Скачивается',
  downloaded: 'Скачано', download_error: 'Ошибка скачивания', not_found: 'Не найдено', error: 'Ошибка поиска',
  api: 'API', auto: 'Автопополнение', app: 'Приложение', recommended: 'Не в очереди', available: 'Скачано',
};
const BADGES = {
  searching: 'searching', retrying: 'searching', sequential_searching: 'searching', found: 'found',
  retry_wait: 'repeat', retry_queued: 'repeat', error_queued: 'repeat', sequential_queued: 'repeat',
  download_queuing: 'downloading', download_queued: 'downloading', downloading: 'downloading',
  downloaded: 'downloaded', available: 'available', staged: 'staged', not_found: 'not_found',
  error: 'failed', download_error: 'failed',
};
const GROUPS = [
  ['', 'Все'], ['waiting', 'Ждут'], ['searching', 'Ищем'], ['downloading', 'Качаем'],
  ['downloaded', 'Скачано'], ['found', 'Найдено'], ['not_found', 'Нет файла'], ['failed', 'Ошибки'],
];
const RETRYABLE = ['not_found', 'error', 'download_error', 'found'];
const SWITCHABLE = ['found', 'not_found', 'download_error', 'download_queued', 'downloading'];

/* Общее */
function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, char => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[char]));
}
function plural(count, one, few, many) {
  const tens = count % 100, units = count % 10;
  return `${count} ${tens > 10 && tens < 20 ? many : units === 1 ? one : units > 1 && units < 5 ? few : many}`;
}
const tracksWord = count => plural(count, 'трек', 'трека', 'треков');
function formatSeconds(value) {
  if (value < 60) return `${Math.round(value)} с`;
  const minutes = Math.floor(value / 60);
  return minutes < 60 ? `${minutes} мин ${Math.floor(value % 60)} с` : `${Math.floor(minutes / 60)} ч ${minutes % 60} мин`;
}
const formatSize = bytes => bytes ? `${(bytes / 1048576).toFixed(1)} МБ` : '';
const formatLength = seconds => seconds ? `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}` : '';
const baseName = path => String(path || '').split(/[\\/]/).pop();
function fileInfo(filename, bitrate, size, length) {
  const extension = filename.includes('.') ? filename.split('.').pop().toUpperCase() : '';
  return [extension, bitrate ? `${bitrate} кбит/с` : '', formatLength(length), formatSize(size)].filter(Boolean).join(' · ');
}

let toastTimer;
function toast(text, isError = false) {
  const element = $('#toast');
  clearTimeout(toastTimer);
  /* Открытый dialog перекрывает остальную страницу, поэтому уведомление показываем внутри него. */
  (document.querySelector('dialog[open]') || document.body).append(element);
  element.textContent = text;
  element.classList.toggle('error', isError);
  element.classList.add('show');
  toastTimer = setTimeout(() => element.classList.remove('show'), isError ? 6000 : 3500);
}
async function request(path, {method = 'GET', body} = {}) {
  let response;
  try {
    response = await fetch(path, {method, headers: body ? {'Content-Type': 'application/json'} : {}, body: body ? JSON.stringify(body) : undefined});
  } catch {
    throw Error('Сервер приложения недоступен');
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || data === null) throw Error(data?.error || `Ошибка сервера: HTTP ${response.status}`);
  return {data, response};
}
const api = async (path, options) => (await request(path, options)).data;
/* Выполнить действие кнопки: заблокировать её и показать ошибку, если она случилась. */
async function act(button, action) {
  if (button) button.disabled = true;
  try {
    await action();
  } catch (error) {
    toast(error.message, true);
  } finally {
    if (button) button.disabled = false;
  }
}
/* Диалог подтверждения; с field возвращает введённый текст, иначе true. При отмене — null. */
function ask({title, text = '', ok, danger = false, field, value = ''}) {
  const dialog = $('#confirm-dialog'), input = $('#confirm-input');
  $('#confirm-title').textContent = title;
  $('#confirm-text').textContent = text;
  $('#confirm-ok').textContent = ok;
  $('#confirm-ok').className = danger ? 'danger' : 'primary';
  $('#confirm-field').hidden = !field;
  $('#confirm-label').textContent = field || '';
  input.required = Boolean(field);
  input.value = value;
  dialog.returnValue = '';
  dialog.showModal();
  if (field) input.select();
  return new Promise(resolve => dialog.addEventListener('close', () => {
    resolve(dialog.returnValue !== 'ok' ? null : field ? input.value.trim() || null : true);
  }, {once: true}));
}
/* Enter в поле должен подтверждать, а не нажимать первую кнопку («Отмена»). */
$('#confirm-input').addEventListener('keydown', event => {
  if (event.key === 'Enter') { event.preventDefault(); $('#confirm-ok').click(); }
});

/* Вкладки */
const tabs = [...document.querySelectorAll('.tab-button')];
function openTab(name) {
  for (const tab of tabs) {
    const selected = tab.dataset.tab === name;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    $(`#${tab.dataset.tab}-view`).hidden = !selected;
  }
  if (name === 'lastfm') loadLastfmConfig();
  if (name === 'wave') act(null, loadWaveConfig);
  if (name === 'playlists') showPlaylists();
  if (name === 'queue') refresh();
}
tabs.forEach((tab, index) => {
  tab.onclick = () => openTab(tab.dataset.tab);
  tab.onkeydown = event => {
    const step = {ArrowRight: 1, ArrowLeft: -1}[event.key];
    if (!step) return;
    const next = tabs[(index + step + tabs.length) % tabs.length];
    next.focus();
    next.click();
  };
});

/* Очередь */
let group = '', search = '', shown = PAGE, refreshId = 0;
let paused = false;
const tracks = new Map();
$('#stats').innerHTML = GROUPS.map(([key, label]) => `<button class="stat" data-group="${key}" aria-pressed="${key === ''}"><span>${label}</span><strong>0</strong></button>`).join('');

/* Подключения и поиск показаны отдельно и не вытесняют друг друга. */
function setConnection(name, text, className = '') {
  const element = $(`#connection-${name}`);
  if (element.textContent !== text) element.textContent = text;
  element.className = `connection ${className}`;
}
function renderConnections({slskd_error: error, slskd_checked: checked, navidrome, groups, paused, search_wait: wait}) {
  setConnection('slskd', error || (checked ? 'slskd подключён' : 'slskd: проверяю'), error ? 'bad' : checked ? 'ok' : '');
  setConnection('navidrome', {ok: 'Navidrome подключён', bad: navidrome.error?.includes('Navidrome') ? navidrome.error : `Navidrome: ${navidrome.error}`,
    off: 'Navidrome не подключён', wait: 'Navidrome: проверяю'}[navidrome.state], {ok: 'ok', bad: 'bad'}[navidrome.state]);
  const work = [groups.searching && `ищем ${groups.searching}`, groups.downloading && `качаем ${groups.downloading}`].filter(Boolean).join(', ');
  setConnection('search', paused ? `Поиск на паузе${groups.downloading ? `, качаем ${groups.downloading}` : ''}` : work ? work[0].toUpperCase() + work.slice(1)
    : groups.waiting && wait > 0 ? `Поиск через ${formatSeconds(wait)}` : groups.waiting ? `Ждут поиска: ${groups.waiting}` : 'Поиск не идёт',
  !paused && work ? 'busy' : '');
}
function rowParts(track) {
  const parts = [];
  if (track.filename) {
    const name = track.local_path ? baseName(track.local_path) : baseName(track.filename);
    parts.push(`<div class="row-file"><span>${esc(name)}</span> <span>${esc([fileInfo(name, track.bitrate, track.filesize), track.username && `от ${track.username}`].filter(Boolean).join(' · '))}</span></div>`);
  }
  if (track.status === 'downloading' && track.download_percent != null)
    parts.push(`<progress max="100" value="${Number(track.download_percent)}" aria-label="Скачано ${Math.round(track.download_percent)}%"></progress>`);
  const buttons = [];
  const add = (action, label, className = '') => buttons.push(`<button data-action="${action}" class="${className}">${label}</button>`);
  if (track.status === 'found') add('download', 'Скачать');
  if (track.status === 'download_error' && track.filename) add('download', 'Скачать ещё раз');
  if (track.status === 'downloaded' && !track.local_path) add('move', 'Повторить перенос');
  if (SWITCHABLE.includes(track.status) && track.candidate_count) add('files', `Выбрать файл (${track.candidate_count})`);
  if (RETRYABLE.includes(track.status)) { add('retry', 'Искать снова'); add('edit', 'Изменить запрос'); }
  add('remove', 'Удалить', 'remove');
  parts.push(`<div class="row-actions">${buttons.join('')}</div>`);
  return parts.join('');
}
function rowDetails(track) {
  const lines = [track.error || track.result];
  if (track.local_path) lines.push(`Папка: ${track.local_path}`);
  else if (track.filename) lines.push(`Путь у пира: ${track.filename}`);
  if (track.search_seconds_total) lines.push(`Поиск занял ${formatSeconds(track.search_seconds_total)}${track.first_pass_seconds ? `, первый проход ${formatSeconds(track.first_pass_seconds)}` : ''}`);
  return lines.filter(Boolean).map(line => `<p>${esc(line)}</p>`).join('');
}
/* Меняем только изменившиеся строки, чтобы не сбрасывать выделение, фокус и раскрытые подробности. */
function renderTracks(rows) {
  const list = $('#track-list');
  if (!rows.length) {
    tracks.clear();
    const message = search || group ? 'Ничего не найдено' : 'Здесь появятся добавленные треки';
    if (list.textContent !== message) list.innerHTML = `<div class="empty">${message}</div>`;
    return;
  }
  if (!tracks.size) list.replaceChildren();
  const present = new Set(rows.map(row => row.id));
  for (const [id, entry] of tracks) if (!present.has(id)) { entry.element.remove(); tracks.delete(id); }
  rows.forEach((track, index) => {
    let entry = tracks.get(track.id);
    if (!entry) {
      const element = document.createElement('div');
      element.className = 'row';
      element.dataset.id = track.id;
      element.innerHTML = '<div class="row-title"></div><span class="badge"></span><div class="row-body" style="display:contents"></div><details><summary>Подробности</summary><div></div></details>';
      entry = {element, body: '', details: ''};
      tracks.set(track.id, entry);
    }
    entry.track = track;
    const [title, badge, body, details] = entry.element.children;
    if (title.textContent !== track.title) title.textContent = track.title;
    const label = track.status === 'downloading' && track.download_percent != null
      ? `Скачивается · ${Math.round(track.download_percent)}%` : LABELS[track.status] || track.status;
    if (badge.textContent !== label) badge.textContent = label;
    badge.className = `badge ${BADGES[track.status] || ''}`;
    const nextBody = rowParts(track), nextDetails = rowDetails(track);
    if (entry.body !== nextBody) body.innerHTML = entry.body = nextBody;
    if (entry.details !== nextDetails) details.lastElementChild.innerHTML = entry.details = nextDetails;
    details.hidden = !nextDetails;
    if (list.children[index] !== entry.element) list.insertBefore(entry.element, list.children[index] || null);
  });
}
function renderSummary(summary) {
  paused = summary.paused;
  for (const button of document.querySelectorAll('.stat')) {
    const key = button.dataset.group;
    button.lastElementChild.textContent = key ? summary.groups[key] : summary.total;
    button.setAttribute('aria-pressed', String(key === group));
  }
  $('#control-button').textContent = paused ? 'Возобновить поиск' : 'Остановить поиск';
  $('#queue-times').textContent = [paused && 'Поиск остановлен', !paused && summary.search_wait > 0 && `Новые поиски через ${formatSeconds(summary.search_wait)}: слишком частые Soulseek блокирует`, summary.search_seconds && `Время поиска: ${formatSeconds(summary.search_seconds)}, первый проход ${formatSeconds(summary.first_pass_seconds)}`].filter(Boolean).join(' · ');
  const {found, not_found: missed, failed} = summary.groups;
  const button = (id, count, text) => { $(id).hidden = !count; $(id).textContent = `${text} · ${count}`; };
  button('#start-staged-button', summary.staged, 'Запустить отложенные');
  button('#download-found-button', found, 'Скачать найденное');
  button('#retry-failed-button', missed + failed, 'Повторить неудачные');
  renderConnections(summary);
}
async function refresh() {
  const id = ++refreshId;
  try {
    const query = new URLSearchParams({limit: shown, group, q: search});
    const [summary, list] = await Promise.all([api('/api/tracks/summary'), $('#queue-view').hidden ? null : request(`/api/tracks?${query}`)]);
    if (id !== refreshId) return;
    renderSummary(summary);
    if (list) {
      renderTracks(list.data);
      const rest = Number(list.response.headers.get('X-Total-Count')) - list.data.length;
      $('#more-button').hidden = rest <= 0 || shown >= 1000;
      $('#more-button').textContent = `Показать ещё · осталось ${rest}`;
    }
  } catch (error) {
    if (id !== refreshId) return;
    setConnection('slskd', 'slskd: неизвестно');
    setConnection('navidrome', 'Navidrome: неизвестно');
    setConnection('search', error.message, 'bad');
  }
}
function filterChanged() { shown = PAGE; refresh(); }
$('#stats').onclick = event => {
  const button = event.target.closest('.stat');
  if (button) { group = button.dataset.group; filterChanged(); }
};
let searchTimer;
$('#track-search').oninput = event => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { search = event.target.value.trim(); filterChanged(); }, 250);
};
$('#more-button').onclick = () => { shown = Math.min(1000, shown + PAGE); refresh(); };

const input = $('#track-input');
input.oninput = () => { $('#line-count').textContent = tracksWord(input.value.split('\n').filter(line => line.trim()).length); };
const addTracks = download => event => act(event.currentTarget, async () => {
  const result = await api('/api/tracks', {method: 'POST', body: {tracks: input.value, download}});
  input.value = '';
  input.oninput();
  toast(`Добавлено: ${tracksWord(result.added)}${result.resumed ? ' · поиск возобновлён' : ''}`);
  refresh();
});
$('#add-button').onclick = addTracks(true);
$('#search-only-button').onclick = addTracks(false);

const pausedNote = () => paused ? ' · поиск на паузе, возобновите его' : '';
const queueAction = (id, path, message, method = 'POST') => {
  $(id).onclick = event => act(event.currentTarget, async () => { toast(message(await api(path, {method}))); refresh(); });
};
queueAction('#download-found-button', '/api/tracks/download-found', result => `Передано на скачивание: ${result.queued}`);
queueAction('#start-staged-button', '/api/tracks/start-staged', result => `Запущено: ${tracksWord(result.started)}`);
queueAction('#retry-failed-button', '/api/tracks/retry-failed', result => `Повторный поиск: ${tracksWord(result.retried)}${pausedNote()}`);
$('#clear-button').onclick = event => {
  const button = event.currentTarget;
  act(button, async () => {
    if (!await ask({title: 'Очистить завершённые?', text: 'Из списка исчезнут скачанные, найденные, ненайденные и ошибочные записи. Скачанные файлы останутся.', ok: 'Очистить'})) return;
    await api('/api/tracks', {method: 'DELETE'});
    toast('Завершённые записи очищены');
    refresh();
  });
};
$('#stop-clear-button').onclick = event => {
  const button = event.currentTarget;
  act(button, async () => {
    if (!await ask({title: 'Остановить и очистить всё?', text: 'Поиски и загрузки в slskd будут отменены, вся очередь удалена. Уже скачанные файлы останутся.', ok: 'Очистить всё', danger: true})) return;
    await api('/api/tracks/stop-clear', {method: 'POST'});
    toast('Очередь очищена, поиск остановлен');
    refresh();
  });
};
$('#control-button').onclick = event => act(event.currentTarget, async () => {
  const result = await api('/api/control', {method: 'POST', body: {action: paused ? 'resume' : 'stop'}});
  toast(result.paused ? 'Поиск остановлен' : 'Поиск возобновлён');
  refresh();
});

const trackActions = {
  async download(track) { await api(`/api/tracks/${track.id}/download`, {method: 'POST', body: {}}); toast('Передано в slskd'); },
  async move(track) { await api(`/api/tracks/${track.id}/move`, {method: 'POST'}); toast('Перенос будет повторён'); },
  async retry(track) { await api(`/api/tracks/${track.id}/retry`, {method: 'POST', body: {}}); toast(`Трек снова в очереди${pausedNote()}`); },
  async edit(track) {
    const query = await ask({title: 'Изменить запрос', ok: 'Искать', field: 'Исполнитель — Название', value: track.title});
    if (!query) return;
    await api(`/api/tracks/${track.id}/retry`, {method: 'POST', body: {query}});
    toast(`Трек снова в очереди${pausedNote()}`);
  },
  async files(track) { await showFiles(track); },
  async remove(track) {
    const busy = ['downloading', 'download_queued'].includes(track.status);
    if (busy && !await ask({title: 'Удалить трек?', text: 'Его загрузка в slskd будет отменена.', ok: 'Удалить', danger: true})) return;
    await api(`/api/tracks/${track.id}`, {method: 'DELETE'});
    toast('Удалено из очереди');
  },
};
$('#track-list').onclick = event => {
  const button = event.target.closest('[data-action]');
  const entry = button && tracks.get(button.closest('.row').dataset.id);
  if (entry) act(button, async () => { await trackActions[button.dataset.action](entry.track); refresh(); });
};

/* Выбор другого файла */
async function showFiles(track) {
  const {items, username, filename} = await api(`/api/tracks/${track.id}/candidates`);
  $('#files-title').textContent = track.title;
  const list = $('#files-list');
  list.innerHTML = items.map((item, index) => {
    const current = item.username === username && item.filename === filename;
    const folder = item.filename.split(/[\\/]/).slice(-3, -1).join(' / ');
    const peer = `от ${item.username} · ${item.free_slot ? 'есть свободный слот' : `очередь: ${item.queue}`}`;
    return `<div class="row"><div><div class="row-title">${esc(baseName(item.filename))}</div><div class="row-file">${esc(folder)}</div>
      <div class="row-file">${esc([`совпадение ${Math.round(item.score * 100)}%`, fileInfo(item.filename, item.bitrate, item.size, item.length)].join(' · '))}<br>${esc(peer)}</div></div>
      ${current ? '<span class="badge">Выбран</span>' : `<button class="secondary" data-index="${index}">Скачать</button>`}</div>`;
  }).join('');
  list.onclick = event => {
    const button = event.target.closest('[data-index]');
    if (button) act(button, async () => {
      const item = items[button.dataset.index];
      await api(`/api/tracks/${track.id}/download`, {method: 'POST', body: {username: item.username, filename: item.filename}});
      $('#files-dialog').close();
      toast('Выбранный файл передан в slskd');
      refresh();
    });
  };
  $('#files-dialog').showModal();
}
$('#files-close').onclick = () => $('#files-dialog').close();

/* Настройки */
const settingsPanel = $('#settings-panel'), settingsForm = $('#settings-form');
const CHECKBOXES = ['retry_enabled', 'burst_searches', 'fast_search', 'prefer_mp3'];
function toggleSettings(open) {
  settingsPanel.hidden = !open;
  $('#settings-open').setAttribute('aria-expanded', String(open));
}
$('#settings-open').onclick = event => {
  if (!settingsPanel.hidden) return toggleSettings(false);
  return act(event.currentTarget, async () => {
    const values = await api('/api/settings');
    for (const field of settingsForm.elements) {
      if (CHECKBOXES.includes(field.name)) field.checked = values[field.name];
      else if (field.name in values) field.value = values[field.name];
    }
    settingsForm.elements.api_key.value = '';
    settingsForm.elements.api_key.placeholder = values.api_key_set ? 'Сохранён · введите новый для замены' : 'Не задан';
    await loadNavidrome();
    await loadAccessKey();
    await loadAppBuild();
    await loadPeople();
    toggleSettings(true);
    settingsForm.elements.slskd_url.focus();
  });
};
const navidromeForm = $('#navidrome-form');
async function loadNavidrome() {
  const {url, username, password_set, connected, enabled, saved} = await api('/api/navidrome');
  Object.assign(navidromeForm.elements.url, {value: url});
  Object.assign(navidromeForm.elements.username, {value: username});
  Object.assign(navidromeForm.elements.password, {value: '', placeholder: password_set ? 'Сохранён · введите новый для замены' : 'Не задан'});
  $('#navidrome-state').textContent = !connected ? 'Не подключён.' : !enabled ? 'Временно выключен, данные для входа сохранены.' : saved ? 'Подключён.' : 'Подключён через файл .env.';
  $('#navidrome-forget').hidden = !saved;
  $('#navidrome-switch').hidden = !connected;
  $('#navidrome-enabled').checked = enabled;
}
navidromeForm.onsubmit = event => {
  event.preventDefault();
  act(navidromeForm.querySelector('.full'), async () => {
    await api('/api/navidrome', {method: 'PUT', body: Object.fromEntries(new FormData(navidromeForm))});
    toast('Navidrome подключён');
    await loadNavidrome();
    await loadWaveConfig();
  });
};
$('#navidrome-enabled').onchange = event => {
  const field = event.currentTarget;
  act(field, async () => {
    try {
      await api('/api/navidrome', {method: 'PATCH', body: {enabled: field.checked}});
      toast(field.checked ? 'Navidrome включён' : 'Navidrome временно выключен');
    } finally {
      await loadNavidrome();
      await loadWaveConfig();
    }
  });
};
$('#navidrome-forget').onclick = event => {
  const button = event.currentTarget;
  act(button, async () => {
    if (!await ask({title: 'Удалить подключение к Navidrome?', text: 'Адрес, имя и пароль будут стёрты из приложения.', ok: 'Удалить', danger: true})) return;
    await api('/api/navidrome', {method: 'DELETE'});
    await loadNavidrome();
    await loadWaveConfig();
  });
};
/* Ключ плеера для /api/v1 */
async function loadAccessKey(key = '') {
  const state = await api('/api/access-key');
  $('#access-key-state').textContent = state.from_env ? 'Ключ задан в файле .env.' : state.set ? 'Ключ создан.' : 'Ключа нет: плеер подключиться не может.';
  $('#access-key-field').hidden = !key;
  $('#access-key-value').value = key;
  $('#access-key-create').hidden = state.from_env;
  $('#access-key-create').textContent = state.set ? 'Заменить ключ' : 'Создать ключ';
  $('#access-key-create').dataset.replace = state.set ? 'yes' : '';
  $('#access-key-delete').hidden = !state.set || state.from_env;
}
$('#access-key-create').onclick = event => {
  const button = event.currentTarget;
  act(button, async () => {
    if (button.dataset.replace && !await ask({title: 'Заменить ключ?', text: 'Плеер с прежним ключом потеряет доступ.', ok: 'Заменить', danger: true})) return;
    await loadAccessKey((await api('/api/access-key', {method: 'POST'})).key);
    $('#access-key-value').select();
  });
};
$('#access-key-delete').onclick = event => {
  const button = event.currentTarget;
  act(button, async () => {
    if (!await ask({title: 'Удалить ключ?', text: 'Плеер потеряет доступ, пока вы не создадите новый.', ok: 'Удалить', danger: true})) return;
    await api('/api/access-key', {method: 'DELETE'});
    await loadAccessKey();
  });
};
/* Сборка плеера, которую сервис отдаёт телефону */
let appBuildTimer;
function showAppBuild({enabled, latest, downloading, percent, problem, checked}) {
  clearTimeout(appBuildTimer);
  $('#app-build').hidden = !enabled;
  const when = checked && new Date(checked * 1000).toLocaleString('ru', {day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit'});
  $('#app-build-state').textContent = [
    latest ? `На сервисе сборка ${latest.build} (версия ${latest.version}, ${formatSize(latest.size)}).` : 'Файла на сервисе пока нет.',
    downloading ? `Скачивается новая: ${percent}%.` : when ? `Проверено ${when}.` : '',
  ].filter(Boolean).join(' ');
  $('#app-build-problem').hidden = !problem;
  $('#app-build-problem').textContent = problem || '';
  $('#app-build-links').hidden = !latest;
  if (latest) {
    $('#app-build-file').href = `/api/app/${latest.build}.apk`;
    $('#app-build-page').href = latest.page;
  }
  if (downloading) appBuildTimer = setTimeout(() => settingsPanel.hidden || loadAppBuild().catch(() => {}), 1500);
}
const loadAppBuild = async () => showAppBuild(await api('/api/app'));
$('#app-build-check').onclick = event => act(event.currentTarget, async () => showAppBuild(await api('/api/app/check', {method: 'POST'})));
/* Другие пользователи со своими волнами */
async function loadPeople({username = '', key = ''} = {}) {
  const {people, problem} = await api('/api/people');
  $('#people-problem').hidden = !problem;
  $('#people-problem').textContent = problem || '';
  $('#people-key-field').hidden = !key;
  $('#people-key-label').textContent = `Ключ для ${username}`;
  $('#people-key').value = key;
  $('#people-list').replaceChildren(...people.map(personRow));
  if (key) $('#people-key').select();
}
function personRow({id, username, problem}) {
  const row = document.createElement('li'), name = document.createElement('strong');
  name.textContent = username;
  row.append(name);
  const button = (text, action) => {
    const element = Object.assign(document.createElement('button'), {type: 'button', className: 'text-button', textContent: text});
    element.onclick = () => act(element, action);
    row.append(element);
  };
  button('Заменить ключ', async () => {
    if (!await ask({title: `Заменить ключ для ${username}?`, text: 'Плеер с прежним ключом потеряет доступ.', ok: 'Заменить', danger: true})) return;
    await loadPeople({username, key: (await api(`/api/people/${id}/key`, {method: 'POST'})).key});
  });
  button('Удалить', async () => {
    if (!await ask({title: `Удалить пользователя ${username}?`, text: 'Его ключ перестанет работать, а его волны и «Загрузки» исчезнут из Navidrome. Скачанные файлы и учётная запись Navidrome останутся.', ok: 'Удалить', danger: true})) return;
    await api(`/api/people/${id}`, {method: 'DELETE'});
    await loadPeople();
  });
  if (problem) row.append(Object.assign(document.createElement('small'), {textContent: problem}));
  return row;
}
$('#people-form').onsubmit = event => {
  event.preventDefault();
  const form = event.currentTarget;
  act(form.querySelector('.full'), async () => {
    const body = Object.fromEntries(new FormData(form));
    const {key} = await api('/api/people', {method: 'POST', body});
    form.reset();
    toast(key ? 'Пользователь добавлен' : 'Пароль обновлён');
    await loadPeople({username: body.username, key: key || ''});
  });
};
$('#settings-close').onclick = () => { toggleSettings(false); $('#settings-open').focus(); };
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !settingsPanel.hidden && !document.querySelector('dialog[open]')) $('#settings-close').click();
});
settingsForm.onsubmit = event => {
  event.preventDefault();
  act(settingsForm.querySelector('.full'), async () => {
    const body = Object.fromEntries(new FormData(settingsForm));
    for (const name of CHECKBOXES) body[name] = settingsForm.elements[name].checked;
    await api('/api/settings', {method: 'PUT', body});
    toggleSettings(false);
    toast('Настройки сохранены');
  });
};

/* Плейлисты */
let openedPlaylist = null, playlistHtml = '';
async function showPlaylists() {
  openedPlaylist = null;
  $('#playlist-detail').hidden = true;
  $('#playlist-list').hidden = false;
  try {
    const {playlists} = await api('/api/playlists');
    $('#playlist-list').innerHTML = playlists.map(item => `<div class="row" data-playlist="${esc(item.id)}"><button class="playlist-link">${esc(item.title || item.name)}</button>
      <span class="badge">${item.downloaded_count} скачано · ${item.recommendation_count} в списке</span></div>`).join('')
      || '<div class="empty">Плейлистов пока нет. Получите рекомендации и сохраните их плейлистом.</div>';
  } catch (error) {
    $('#playlist-list').innerHTML = `<div class="empty">${esc(error.message)}</div>`;
  }
}
$('#playlist-list').onclick = event => {
  const row = event.target.closest('.playlist-link')?.closest('[data-playlist]');
  if (row) act(null, () => openPlaylist(row.dataset.playlist));
};
async function openPlaylist(id) {
  openedPlaylist = id;
  const playlist = await api(`/api/playlists/${encodeURIComponent(id)}`);
  if (openedPlaylist !== id) return;
  const missing = playlist.items.filter(item => ['recommended', 'not_found', 'error', 'download_error'].includes(item.state)).length;
  const found = playlist.items.filter(item => item.state === 'found').length;
  const row = (name, info, state) => `<div class="row"><div><div class="row-title">${esc(name)}</div>${info ? `<div class="row-file">${esc(info)}</div>` : ''}</div><span class="badge ${BADGES[state] || ''}">${esc(LABELS[state] || state)}</span></div>`;
  /* Треки прошлых версий плейлиста остаются в M3U, хотя в текущем списке рекомендаций их уже нет. */
  const listed = new Set(playlist.items.map(item => item.downloaded_path));
  const earlier = playlist.downloaded_items.filter(item => !listed.has(item.path));
  const html = `<div class="section-head playlist-head"><div><button class="text-button" data-playlist-action="back">← Все плейлисты</button><h2>${esc(playlist.title || playlist.name)}</h2>
    <p>Скачано: ${playlist.downloaded_items.length} · в списке: ${playlist.items.length}</p></div><div class="queue-actions">
    ${found ? `<button class="primary" data-playlist-action="download">Скачать найденное · ${found}</button>` : ''}
    ${missing ? `<button class="${found ? 'secondary' : 'primary'}" data-playlist-action="queue">Скачать недостающие · ${missing}</button>` : ''}
    <a class="secondary" href="/api/playlists/${encodeURIComponent(id)}/download">Файл M3U</a>
    <button class="danger" data-playlist-action="delete">Удалить</button></div></div>
    <div class="card">${playlist.items.map(item => row([item.artist, item.title].filter(Boolean).join(' — '), item.source, item.state)).join('')}
    ${earlier.map(item => row(item.title, 'Скачано раньше', 'available')).join('')}${playlist.items.length + earlier.length ? '' : '<div class="empty">Плейлист пуст</div>'}</div>`;
  if (html !== playlistHtml || $('#playlist-detail').hidden) $('#playlist-detail').innerHTML = playlistHtml = html;
  $('#playlist-detail').dataset.name = playlist.title || playlist.name;
  $('#playlist-list').hidden = true;
  $('#playlist-detail').hidden = false;
}
$('#playlist-detail').onclick = event => {
  const button = event.target.closest('[data-playlist-action]'), id = openedPlaylist;
  if (!button) return;
  act(button, async () => {
    const path = `/api/playlists/${encodeURIComponent(id)}`;
    if (button.dataset.playlistAction === 'back') return showPlaylists();
    if (button.dataset.playlistAction === 'download') {
      const result = await api(`${path}/download-found`, {method: 'POST'});
      toast(`Передано на скачивание: ${result.queued}`);
      return openPlaylist(id);
    }
    if (button.dataset.playlistAction === 'queue') {
      const result = await api(`${path}/queue`, {method: 'POST'});
      toast(`Отправлено на поиск: ${tracksWord(result.added + result.retried)}`);
      return openPlaylist(id);
    }
    if (!await ask({title: 'Удалить плейлист?', text: `«${$('#playlist-detail').dataset.name}» и его M3U будут удалены. Скачанные аудиофайлы останутся в папке.`, ok: 'Удалить', danger: true})) return;
    await api(path, {method: 'DELETE'});
    toast('Плейлист удалён');
    showPlaylists();
  });
};

/* Волна */
let wave = [], wavePlaylist = {}, waveRunPlaylist = null, waveArtistsSaved = null, waveSeeds = 30;
function showWaveShare() {
  const share = Math.max(0, Math.min(100, Number($('#wave-history-share').value) || 0));
  const songs = share && Math.max(1, Math.round(waveSeeds * share / 100)), favourites = waveSeeds - songs;
  $('#wave-share-note').textContent = `Похожее ищется по ${waveSeeds} отправным точкам: из прослушиваний — ${songs}, из избранного Navidrome — ${favourites}. Если чего-то не хватает, добавляется другое.`;
}
$('#wave-history-share').oninput = showWaveShare;
/* Доли источников: сумма всегда 100, сдвиг одного ползунка делят остальные незакреплённые. */
const mix = {shares: null, base: null, locked: new Set(), saving: Promise.resolve(), pending: 0};
function splitShares(total, weights) {
  const names = Object.keys(weights), whole = names.reduce((sum, name) => sum + weights[name], 0);
  if (!whole) return splitShares(total, Object.fromEntries(names.map(name => [name, 1])));
  const parts = Object.fromEntries(names.map(name => [name, Math.floor(total * weights[name] / whole)]));
  const left = total - names.reduce((sum, name) => sum + parts[name], 0);
  [...names].sort((a, b) => total * weights[b] % whole - total * weights[a] % whole).slice(0, left).forEach(name => { parts[name]++; });
  return parts;
}
function showMix() {
  $('#wave-mix').hidden = $('#wave-source').value !== 'all' || !mix.shares;
  if (!mix.shares) return;
  const tracks = splitShares(Math.max(1, Math.min(50, Math.trunc(Number($('#wave-limit').value)) || 1)), mix.shares);
  for (const [name, share] of Object.entries(mix.shares)) {
    const row = $(`#wave-mix-rows [data-source="${name}"]`), range = row.querySelector('input[type=range]');
    range.value = share;
    range.setAttribute('aria-valuetext', `${share}%`);
    range.disabled = mix.locked.has(name) || Object.keys(mix.shares).length - mix.locked.size < 2;
    row.querySelector('input[type=checkbox]').checked = mix.locked.has(name);
    row.querySelector('output').textContent = share ? `${share}% · ${tracksWord(tracks[name])}` : 'не спрашивать';
    $(`#wave-mix-bar [data-source="${name}"]`).style.flexGrow = share;
  }
}
function buildMix(sources, shares) {
  /* Пока правка сохраняется, ответ сервера может быть старым. */
  if (mix.base || mix.pending) return;
  /* Порядок как на сервере: от него зависит, кому достанется лишний трек при округлении. */
  mix.shares = Object.fromEntries(sources.map(([name]) => [name, shares[name]]));
  if (!$('#wave-mix-rows').children.length) {
    $('#wave-mix-bar').innerHTML = sources.map(([name]) => `<span data-source="${esc(name)}"></span>`).join('');
    $('#wave-mix-rows').innerHTML = sources.map(([name, title]) => `<div class="wave-mix-row" data-source="${esc(name)}">
      <strong>${esc(title)}</strong><input type="range" min="0" max="100" aria-label="Доля: ${esc(title)}"><output></output>
      <label><input type="checkbox" aria-label="Закрепить долю: ${esc(title)}">Закрепить</label></div>`).join('');
  }
  showMix();
}
function saveMix() {
  const body = {source_shares: {...mix.shares}};
  mix.pending++;
  mix.saving = mix.saving.then(() => api('/api/wave/config', {method: 'PUT', body}))
    .catch(error => toast(`Доли источников не сохранены: ${error.message}`, true)).finally(() => { mix.pending--; });
}
$('#wave-mix-rows').oninput = event => {
  if (event.target.type !== 'range') return;
  /* Считаем от положения до начала сдвига: тогда ползунок можно увести в край и вернуть, не потеряв соотношение остальных. */
  mix.base ||= mix.shares;
  const name = event.target.closest('[data-source]').dataset.source, names = Object.keys(mix.base);
  const fixed = names.filter(other => other !== name && mix.locked.has(other)), others = names.filter(other => other !== name && !mix.locked.has(other));
  const room = 100 - fixed.reduce((sum, other) => sum + mix.base[other], 0), share = Math.min(room, Number(event.target.value));
  mix.shares = {...mix.base, [name]: share, ...splitShares(room - share, Object.fromEntries(others.map(other => [other, mix.base[other]])))};
  showMix();
};
$('#wave-mix-rows').onchange = event => {
  if (event.target.type === 'range') {
    mix.base = null;
    return saveMix();
  }
  const name = event.target.closest('[data-source]').dataset.source;
  mix.locked[event.target.checked ? 'add' : 'delete'](name);
  showMix();
};
$('#wave-mix-even').onclick = () => {
  mix.locked.clear();
  mix.shares = splitShares(100, Object.fromEntries(Object.keys(mix.shares).map(name => [name, 1])));
  showMix();
  saveMix();
};
$('#wave-source').onchange = $('#wave-limit').oninput = showMix;
function showAutofill({enabled, ready, pending, wanted, problem, next_order: next, tries, unreachable}) {
  const at = next && new Date(next * 1000).toLocaleString('ru', {day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit'});
  $('#wave-autofill').checked = enabled;
  $('#wave-autofill-state').textContent = !enabled ? 'Выключено: новые треки появляются только после ручного подбора или заказа плеера.'
    : problem ? `Сейчас не работает: ${problem}. Продолжится само, когда причина исчезнет.`
      : at && unreachable ? `Источники не ответили, следующая попытка: ${at}. Новых треков готово: ${ready}, в работе: ${pending}.`
      : at && tries >= 3 ? `Новых треков мало (${ready}), но заказы подряд не помогли: ${tries}. Следующий: ${at} или раньше, если вы послушаете что-нибудь из волны.`
      : `Новых треков готово: ${ready}, в работе: ${pending}. Когда их меньше ${wanted}, заказывается ещё 15. Через 2 часа после прослушивания старые уходят из плейлиста, файлы остаются.`;
}
$('#wave-autofill').onchange = event => {
  const field = event.currentTarget;
  act(field, async () => {
    try {
      await api('/api/wave/config', {method: 'PUT', body: {autofill: field.checked}});
      toast(field.checked ? 'Автопополнение включено' : 'Автопополнение выключено');
    } finally {
      await loadWaveConfig();
    }
  });
};
async function loadWaveConfig() {
  const config = await api('/api/wave/config');
  buildMix(config.sources, config.source_shares);
  showWaveKinds(config.kinds);
  const field = $('#wave-artists'), saved = config.artists.join('\n');
  /* Несохранённые правки не затираем. */
  if (waveArtistsSaved === null || field.value === waveArtistsSaved) field.value = saved;
  waveArtistsSaved = saved;
  waveSeeds = config.seeds;
  if (document.activeElement !== $('#wave-history-share')) $('#wave-history-share').value = config.history_share;
  showWaveShare();
  showAutofill(config.autofill);
  $('#wave-config-state').textContent = [plural(config.artists.length, 'исполнитель', 'исполнителя', 'исполнителей'),
    config.history ? `в истории ${tracksWord(config.history)}` : 'история не загружена'].join(', ');
  $('#wave-clear').hidden = !config.history;
  $('#wave-navidrome').textContent = config.navidrome
    ? 'Недавние, частые и любимые песни из Navidrome учитываются сами.' : config.navidrome_off ? 'Navidrome временно выключен, его прослушивания не учитываются.' : 'Navidrome не подключён, его прослушивания не учитываются.';
  if (config.running && !waveBusy) followRun(config.running);
  $('#wave-navidrome-open').textContent = config.navidrome || config.navidrome_off ? 'Настройки подключения' : 'Подключить Navidrome';
}
function waveMessage(text) {
  $('#wave-block').hidden = Boolean(text);
  $('#wave-message').hidden = !text;
  $('#wave-message').textContent = text;
}
$('#wave-save').onclick = event => act(event.currentTarget, async () => {
  const names = $('#wave-artists').value.split('\n').map(name => name.trim()).filter(Boolean);
  const {artists} = await api('/api/wave/config', {method: 'PUT', body: {artists: names, history_share: $('#wave-history-share').value}});
  $('#wave-artists').value = waveArtistsSaved = artists.join('\n');
  toast('Настройки волны сохранены');
  await loadWaveConfig();
});
$('#wave-import').onclick = () => $('#wave-file').click();
$('#wave-file').onchange = event => {
  const file = event.target.files[0];
  if (file) act($('#wave-import'), async () => {
    const text = await file.text();
    event.target.value = '';
    const {history} = await api('/api/wave/history', {method: 'POST', body: {text}});
    toast(`История загружена: ${tracksWord(history)}`);
    await loadWaveConfig();
  });
};
$('#wave-clear').onclick = event => {
  const button = event.currentTarget;
  act(button, async () => {
    if (!await ask({title: 'Удалить загруженную историю?', text: 'Волна будет строиться по списку исполнителей и Navidrome.', ok: 'Удалить', danger: true})) return;
    await api('/api/wave/history', {method: 'DELETE'});
    await loadWaveConfig();
  });
};
$('#wave-navidrome-open').onclick = event => act(event.currentTarget, async () => {
  if (settingsPanel.hidden) await $('#settings-open').onclick({currentTarget: $('#settings-open')});
  navidromeForm.scrollIntoView();
  navidromeForm.elements.url.focus();
});
/* Пока сервер подбирает треки, показываем, чем он занят. */
function showWaveProgress({stage = 'Начинаю', seconds = 0, active = [], sources = []}) {
  $('#wave-stage').textContent = `${stage}… ${seconds.toFixed(0)} с`;
  $('#wave-counts').innerHTML = sources.map(row => `<li>${esc(row.name)}: ${row.asked ? `ответов ${row.answered} из ${row.asked}, вариантов ${row.tracks}` : ''}${row.error ? `${row.asked ? ' · ' : ''}${esc(row.error)}` : ''}</li>`).join('');
  $('#wave-active').innerHTML = active.slice(0, 6).map(text => `<li>${esc(text)}</li>`).join('') + (active.length > 6 ? `<li>и ещё ${active.length - 6}</li>` : '');
}
function resetWave() {
  $('#wave-block').hidden = $('#wave-message').hidden = $('#wave-log').hidden = $('#wave-run').hidden = true;
  $('#wave-sources').textContent = '';
  $('#wave-progress').hidden = false;
  showWaveProgress({});
}
/* Пока идёт один подбор, другой не начинаем. */
let waveBusy = false;
function setWaveBusy(busy) {
  waveBusy = busy;
  for (const id of ['wave-load', 'wave-start-find', 'wave-start-download']) $(`#${id}`).disabled = busy;
}
let waveReportJob = null;
function showWaveReport(result, job) {
  waveReportJob = job;
  $('#wave-variants').open = false;
  $('#wave-variants-list').innerHTML = '';
  $('#wave-variants summary').textContent = `Все предложенные варианты · ${result.variants}`;
  $('#wave-variants').hidden = !result.variants;
  $('#wave-log').hidden = false;
  $('#wave-log summary').textContent = `Как подбиралось · ${result.seconds.toFixed(1)} с`;
  $('#wave-log ol').innerHTML = result.log.map(line => `<li>${line.at.toFixed(1)} с · ${esc(line.text)}</li>`).join('');
  $('#wave-sources').textContent = [
    ...result.sources.map(source => source.tracks ? `${source.name}: ${tracksWord(source.tracks)}${source.error ? ', были сбои' : ''}` : source.error),
    ...result.notes].join(' · ');
}
const waveRow = (item, box = '') => `<${box ? 'label' : 'div'} class="recommendation-row">${box}
  <span>${esc(`${item.artist} — ${item.title}`)}</span><span class="recommendation-source">${esc(item.source)}</span>
  ${/^https?:/.test(item.url || '') ? `<a href="${esc(item.url)}" target="_blank" rel="noopener">Слушать ↗</a>` : ''}</${box ? 'label' : 'div'}>`;
$('#wave-variants').ontoggle = async () => {
  const list = $('#wave-variants-list'), job = waveReportJob;
  if (!$('#wave-variants').open || list.innerHTML) return;
  list.textContent = 'Загружаю…';
  try {
    const {items} = await api(`/api/wave/variants/${encodeURIComponent(job)}`);
    if (job !== waveReportJob) return;
    $('#wave-variants summary').textContent = `Все предложенные варианты · ${items.length}`;
    const groups = new Map();
    for (const item of items) groups.set(item.reason, [...(groups.get(item.reason) || []), item]);
    list.innerHTML = [...groups].map(([reason, rows]) => `<h3>${esc(reason)} · ${rows.length}</h3>`
      + rows.map(item => waveRow({...item, source: `Похоже на ${item.seeds.join(', ')} · ${item.sources.join(', ')}`})).join('')).join('');
  } catch (error) {
    if (job !== waveReportJob) return;
    list.innerHTML = '';
    $('#wave-variants').open = false;
    toast(error.message, true);
  }
};
/* Подробный лог начинается с последнего подбора, постоянный хранит всё, новые строки сверху. В обоих поиск и скачивание любых треков. Оба хранятся на сервере и дополняются. */
const waveLogDialog = $('#wave-log-dialog');
let waveLogHtml = '', waveLogHistory = false, waveLogOlder = new Map(), waveLogMore = false;
async function loadWaveLog() {
  const history = waveLogHistory, older = waveLogOlder;
  let entries;
  if (history) {
    const page = await api('/api/wave/log/history');
    if (!older.size) waveLogMore = page.more;
    for (const entry of page.entries) older.set(entry.id, entry);
    entries = [...older.values()].sort((left, right) => right.id - left.id);
  } else {
    ({entries} = await api('/api/wave/log'));
  }
  /* Пока ждали ответа, лог могли переключить или очистить. */
  if (history === waveLogHistory && older === waveLogOlder) renderWaveLog(entries);
}
function renderWaveLog(entries) {
  $('#wave-log-title').textContent = waveLogHistory ? 'Постоянный лог' : 'Подробный лог';
  $('#wave-log-note').textContent = waveLogHistory
    ? entries.length ? 'Все подборы, поиски и скачивания, новые строки сверху. Лог не стирается при новом подборе и обновлении приложения.' : 'Лог пуст: он пополнится при следующем подборе или скачивании.'
    : entries.length ? `Последний подбор, поиск и скачивание с ${new Date(entries[0].at * 1000).toLocaleString('ru')}. Строк: ${entries.length}, обновляется само.`
      : 'Лог пуст: он пополнится при следующем подборе или скачивании.';
  const time = at => waveLogHistory ? new Date(at * 1000).toLocaleString('ru') : new Date(at * 1000).toLocaleTimeString('ru');
  const html = entries.map(({at, status, track, text}) => `<li><time>${time(at)}</time>
    <span class="badge ${BADGES[status] || ''}">${esc(status ? LABELS[status] || status : 'Подбор')}</span>${track ? `<strong>${esc(track)}</strong> ` : ''}${esc(text.replace(/^ · /, ''))}</li>`).join('');
  if (html !== waveLogHtml) $('#wave-log-lines').innerHTML = waveLogHtml = html;
  $('#wave-log-clear').disabled = !entries.length;
  $('#wave-log-more').hidden = !waveLogHistory || !waveLogMore;
}
const openWaveLog = history => event => act(event.currentTarget, async () => {
  waveLogHistory = history;
  waveLogOlder = new Map();
  await loadWaveLog();
  waveLogDialog.showModal();
  waveLogDialog.scrollTop = 0;
});
$('#wave-full-log').onclick = openWaveLog(false);
$('#wave-history-log').onclick = openWaveLog(true);
$('#wave-log-close').onclick = () => waveLogDialog.close();
$('#wave-log-more').onclick = event => act(event.currentTarget, async () => {
  const older = waveLogOlder;
  const page = await api(`/api/wave/log/history?before=${Math.min(...older.keys())}`);
  if (older !== waveLogOlder) return;
  for (const entry of page.entries) older.set(entry.id, entry);
  waveLogMore = page.more;
  await loadWaveLog();
});
$('#wave-log-clear').onclick = async () => {
  const history = waveLogHistory;
  if (history && !await ask({title: 'Очистить постоянный лог?', text: 'Записи обо всех прошлых подборах, поисках и скачиваниях будут удалены без возможности восстановления. Очередь, плейлисты и файлы останутся.', ok: 'Очистить', danger: true})) return;
  try {
    await api(history ? '/api/wave/log/history' : '/api/wave/log', {method: 'DELETE'});
    waveLogOlder = new Map();
    await loadWaveLog();
    toast(history ? 'Постоянный лог очищен' : 'Подробный лог очищен');
  } catch (error) {
    toast(error.message, true);
  }
};
/* Виды волн описаны на сервере: новый появится здесь сам. */
let waveKinds = [];
function showWaveKinds(kinds) {
  if (waveKinds.length) return;
  waveKinds = kinds.map(kind => kind.kind === 'wave' ? {...kind, kind: ''} : kind);
  $('#wave-kind').innerHTML = waveKinds.map(({kind, title}) => `<option value="${esc(kind)}">${esc(title)}</option>`).join('');
}
$('#wave-kind').onchange = () => {
  const chosen = waveKinds.find(({kind}) => kind && kind === $('#wave-kind').value);
  for (const name of ['artist', 'title']) {
    const shown = Boolean(chosen?.asks.includes(name));
    $(`#wave-${name}-field`).hidden = !shown;
    $(`#wave-${name}`).required = shown;
  }
  $('#wave-kind-note').hidden = !chosen;
  $('#wave-kind-note').textContent = chosen ? `${chosen.note} Попадает в свой плейлист, «Мою волну» не трогает. Такая же прежняя волна начнётся заново; файлы остаются.` : '';
};
function waveAbout() {
  const kind = $('#wave-kind').value;
  return kind ? {about: {kind, artist: $('#wave-artist').value, title: $('#wave-title').value}} : {};
}
const waveOptions = () => ({...waveAbout(), limit: $('#wave-limit').value, level: $('#wave-level').value, source: $('#wave-source').value,
  ...($('#wave-source').value === 'all' && mix.shares ? {source_shares: mix.shares} : {})});
/* Подбор с немедленным поиском идёт на сервере; страница только показывает его, в том числе после перезагрузки. */
async function followRun(job) {
  setWaveBusy(true);
  resetWave();
  let shown = 0, silent = 0;
  try {
    while (true) {
      const run = await api(`/api/wave/progress/${job}`).catch(() => ({}));
      silent = run.stage ? 0 : silent + 1;
      if (silent > 20) return waveMessage('Не удалось узнать ход подбора. Отправленные треки видны в очереди.');
      if (run.stage) {
        waveRunPlaylist = run.playlist_id;
        showWaveProgress(run);
        if (run.items.length !== shown) {
          shown = run.items.length;
          $('#wave-run').hidden = false;
          $('#wave-run-caption').textContent = `Отправлено на поиск: ${tracksWord(shown)}`;
          $('#wave-run-items').innerHTML = run.items.map(item => waveRow(item)).join('');
        }
        if (run.done) {
          if (run.result) showWaveReport(run.result, job);
          if (run.error) waveMessage(run.error);
          else if (!shown) waveMessage('Источники не дали новых треков. Попробуйте другой источник или добавьте исполнителей.');
          return;
        }
      }
      await new Promise(resolve => setTimeout(resolve, 500));
    }
  } finally {
    $('#wave-progress').hidden = true;
    setWaveBusy(false);
  }
}
const startWave = download => async () => {
  if (!$('#wave-form').reportValidity()) return;
  setWaveBusy(true);
  try {
    const {job, started} = await api('/api/wave/start', {method: 'POST', body: {...waveOptions(), download}});
    if (!started) toast('Подбор уже идёт, показываю его');
    await followRun(job);
  } catch (error) {
    toast(error.message, true);
  } finally {
    setWaveBusy(false);
  }
};
$('#wave-start-find').onclick = startWave(false);
$('#wave-start-download').onclick = startWave(true);
$('#wave-run-open').onclick = event => act(event.currentTarget, async () => {
  openTab('playlists');
  await openPlaylist(waveRunPlaylist);
});
async function followWave(job, running) {
  while (running()) {
    const state = await api(`/api/wave/progress/${job}`).catch(() => ({}));
    if (running() && state.stage) showWaveProgress(state);
    await new Promise(resolve => setTimeout(resolve, 400));
  }
}
$('#wave-form').onsubmit = event => {
  event.preventDefault();
  if (waveBusy) return;
  resetWave();
  setWaveBusy(true);
  act(null, async () => {
    let result, running = true;
    const job = `${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`;
    followWave(job, () => running);
    try {
      result = await api('/api/wave/recommendations', {method: 'POST', body: {...waveOptions(), job}});
    } catch (error) {
      return waveMessage(error.message);
    } finally {
      running = false;
      $('#wave-progress').hidden = true;
      setWaveBusy(false);
    }
    showWaveReport(result, job);
    wave = result.items;
    wavePlaylist = result.playlist;
    if (!wave.length) return waveMessage('Источники не дали новых треков. Попробуйте другой источник или добавьте исполнителей.');
    $('#wave-results').innerHTML = wave.map((item, index) => waveRow(item, `<input type="checkbox" data-index="${index}" checked>`)).join('');
    waveSelectionChanged();
    waveMessage('');
  });
};
/* Исключения и повторы: что волна не предлагает или предлагает реже */
const exclusionsDialog = $('#exclusions-dialog');
let exclusionReason = '', exclusionItems = [], exclusionRequest = 0;
const shortDate = at => new Date(at * 1000).toLocaleDateString('ru', {day: 'numeric', month: 'long'});
function exclusionText({reason, limit, percent, back, free}) {
  if (reason === 'held') return 'Не предлагается, пока лежит там';
  if (!free) return `Оценка ${percent}%: когда слушали, неизвестно`;
  const full = `полная оценка с ${shortDate(free)}`;
  if (limit === 'lowered') return `Оценка ${percent}% · ${full}`;
  return `${limit === 'banned' ? 'Первые сутки не предлагается' : 'Только если больше нечего предложить'} · вернётся ${shortDate(back)} · ${full}`;
}
async function loadExclusions(more = false) {
  const current = ++exclusionRequest, offset = more ? exclusionItems.length : 0;
  const query = new URLSearchParams({reason: exclusionReason, q: $('#exclusions-search').value, offset});
  const data = await api(`/api/wave/exclusions?${query}`);
  if (current !== exclusionRequest) return;
  exclusionItems = more ? [...exclusionItems, ...data.items] : data.items;
  const {free_days: free, lowest, familiar} = data.rules, titles = new Map(data.groups.map(group => [group.id, group.title]));
  const waits = data.groups.filter(group => group.days).map(group => `${group.title.toLowerCase()} — ${plural(group.days, 'день', 'дня', 'дней')}`);
  $('#exclusions-rules').textContent = `Через сколько трек возвращается: ${waits.join(', ')}. Сначала его оценка ${lowest}% от обычной, `
    + `к ${free}-му дню — полная. Уже прослушанных в порции ${familiar ? `не больше ${familiar}%, пока хватает других` : 'не бывает'}.`;
  $('#exclusions-problem').hidden = !data.problem;
  $('#exclusions-problem').textContent = data.problem ? `Прослушивания из Navidrome не показаны: ${data.problem}` : '';
  $('#exclusions-groups').innerHTML = [{id: '', title: 'Все', count: data.every}, ...data.groups.filter(group => group.count)]
    .map(({id, title, count}) => `<button type="button" data-reason="${id}" aria-pressed="${id === exclusionReason}">${esc(title)} <b>${count}</b></button>`).join('');
  $('#exclusions-list').innerHTML = exclusionItems.map(item => `<div class="exclusion-row"><strong>${esc(`${item.artist} — ${item.title}`)}</strong>
    <span class="badge">${esc(titles.get(item.reason))}</span><small>${esc(exclusionText(item))}</small></div>`).join('')
    || '<p>Здесь пусто: ничего не исключено.</p>';
  $('#exclusions-more').hidden = exclusionItems.length >= data.total;
}
$('#wave-exclusions').onclick = event => act(event.currentTarget, async () => {
  exclusionReason = '';
  $('#exclusions-search').value = '';
  await loadExclusions();
  exclusionsDialog.showModal();
  exclusionsDialog.scrollTop = 0;
});
$('#exclusions-close').onclick = () => exclusionsDialog.close();
$('#exclusions-more').onclick = event => act(event.currentTarget, () => loadExclusions(true));
$('#exclusions-groups').onclick = event => {
  const chip = event.target.closest('[data-reason]');
  if (!chip) return;
  exclusionReason = chip.dataset.reason;
  act(null, loadExclusions);
};
let exclusionTimer;
$('#exclusions-search').oninput = () => {
  clearTimeout(exclusionTimer);
  exclusionTimer = setTimeout(() => act(null, loadExclusions), 250);
};
$('#exclusions-clear').onclick = async () => {
  if (!await ask({title: 'Очистить исключения?', text: 'Показанное, найденное и скачанное волна сможет предложить снова. Недавно прослушанное останется в списке. Очередь, плейлисты и файлы не изменятся.', ok: 'Очистить', danger: true})) return;
  act($('#exclusions-clear'), async () => {
    const {shown, owned} = await api('/api/wave/forget', {method: 'POST'});
    exclusionReason = '';
    await loadExclusions();
    toast(`Забыто: показанных ${shown}, имеющихся ${owned}. Файлы и очередь на месте`);
  });
};
const waveBoxes = () => [...document.querySelectorAll('#wave-results input')];
const selectedWave = () => waveBoxes().filter(box => box.checked).map(box => wave[box.dataset.index]);
function waveSelectionChanged() {
  const count = selectedWave().length, all = $('#wave-all');
  $('#wave-caption').textContent = `Выбрано ${count} из ${wave.length}`;
  all.checked = count === wave.length;
  all.indeterminate = count > 0 && !all.checked;
  $('#wave-find').disabled = $('#wave-download').disabled = !count;
}
$('#wave-results').onchange = waveSelectionChanged;
$('#wave-all').onchange = event => {
  waveBoxes().forEach(box => { box.checked = event.target.checked; });
  waveSelectionChanged();
};
const sendWave = download => event => act(event.currentTarget, async () => {
  const {queue} = await api('/api/playlists', {method: 'POST', body: {...wavePlaylist, items: selectedWave(), queue: true, download}});
  toast(`${download ? 'Ищу и скачиваю' : 'Ищу без скачивания'}: ${tracksWord(queue.added)}${queue.skipped ? `, уже были: ${queue.skipped}` : ''}`);
  openTab('playlists');
  await openPlaylist(wavePlaylist.playlist_id);
});
$('#wave-find').onclick = sendWave(false);
$('#wave-download').onclick = sendWave(true);

/* Last.fm */
const lastfmForm = $('#lastfm-form');
let lastfmLoaded = false;
async function loadLastfmConfig() {
  try {
    const config = await api('/api/lastfm/config');
    $('#lastfm-connection').textContent = config.connected ? `Last.fm: ${config.username}` : 'Last.fm не подключён · настроить доступ';
    if (!lastfmLoaded || config.connected) $('#lastfm-config').open = !config.connected;
    lastfmLoaded = true;
    lastfmForm.reset();
    lastfmForm.elements.api_key.placeholder = config.api_key_set ? 'Сохранён · введите новый для замены' : '';
    lastfmForm.elements.shared_secret.placeholder = config.secret_set ? 'Сохранён · введите новый для замены' : '';
    lastfmForm.elements.username.value = config.username || '';
    $('#lastfm-finish').hidden = !config.auth_pending;
    $('#lastfm-connect').hidden = config.connected;
    $('#lastfm-disconnect').hidden = !config.connected;
  } catch (error) {
    toast(error.message, true);
  }
}
lastfmForm.onsubmit = event => {
  event.preventDefault();
  act(lastfmForm.querySelector('[type=submit]'), async () => {
    await api('/api/lastfm/config', {method: 'PUT', body: Object.fromEntries(new FormData(lastfmForm))});
    toast('Доступ Last.fm сохранён');
    await loadLastfmConfig();
  });
};
$('#lastfm-connect').onclick = event => {
  /* Окно открывается сразу, иначе браузер посчитает его всплывающей рекламой. */
  const popup = window.open('about:blank', 'lastfm-auth');
  act(event.currentTarget, async () => {
    try {
      const {url} = await api('/api/lastfm/auth/start', {method: 'POST'});
      if (popup) popup.location = url; else location.href = url;
      $('#lastfm-finish').hidden = false;
      toast('Разрешите доступ на странице Last.fm и вернитесь сюда');
    } catch (error) {
      popup?.close();
      throw error;
    }
  });
};
$('#lastfm-finish').onclick = event => act(event.currentTarget, async () => {
  const result = await api('/api/lastfm/auth/complete', {method: 'POST'});
  toast(`Last.fm подключён: ${result.username}`);
  await loadLastfmConfig();
});
$('#lastfm-disconnect').onclick = event => act(event.currentTarget, async () => {
  if (!await ask({title: 'Отключить аккаунт Last.fm?', text: 'Ключ и секрет сохранятся, подключить аккаунт можно снова.', ok: 'Отключить'})) return;
  await api('/api/lastfm/session', {method: 'DELETE'});
  toast('Last.fm отключён');
  await loadLastfmConfig();
});

/* Рекомендации */
let recommendations = [], recommendationRequest = {};
const mode = $('#lastfm-mode');
function updateRecommendationFields() {
  $('#period-field').hidden = !['top_tracks', 'top_artists'].includes(mode.value);
  $('#genre-field').hidden = !mode.value.startsWith('genre_');
  $('#artist-field').hidden = !mode.value.startsWith('similar_');
  $('#track-field').hidden = mode.value !== 'similar_track';
}
mode.onchange = updateRecommendationFields;
function recommendationMessage(text) {
  $('#recommendation-block').hidden = Boolean(text);
  $('#recommendation-message').hidden = !text;
  $('#recommendation-message').textContent = text;
}
$('#recommendation-form').onsubmit = event => {
  event.preventDefault();
  const similarTrack = mode.value === 'similar_track', artist = $('#similar-artist').value.trim();
  recommendationRequest = {
    mode: mode.value, period: $('#lastfm-period').value, limit: $('#lastfm-limit').value,
    query: mode.value.startsWith('genre_') ? $('#genre-query').value.trim() : similarTrack ? $('#similar-query').value.trim() : artist,
    artist: similarTrack ? artist : '',
  };
  recommendationMessage('Обращаюсь к Last.fm…');
  act($('#load-recommendations'), async () => {
    try {
      recommendations = (await api('/api/lastfm/recommendations', {method: 'POST', body: recommendationRequest})).items || [];
    } catch (error) {
      return recommendationMessage(error.message);
    }
    if (!recommendations.length) return recommendationMessage('Last.fm не вернул рекомендаций для этого запроса');
    $('#recommendation-results').innerHTML = recommendations.map((item, index) => `<label class="recommendation-row"><input type="checkbox" data-index="${index}" checked>
      <span>${esc([item.artist, item.title].filter(Boolean).join(' — '))}</span>
      <span class="recommendation-source">${esc(item.source || 'Last.fm')}${item.match ? ` · ${Math.round(Number(item.match) * 100)}%` : ''}</span>
      ${/^https?:/.test(item.url || '') ? `<a href="${esc(item.url)}" target="_blank" rel="noopener">Last.fm ↗</a>` : ''}</label>`).join('');
    selectionChanged();
    recommendationMessage('');
  });
};
const recommendationBoxes = () => [...document.querySelectorAll('#recommendation-results input')];
const selectedRecommendations = () => recommendationBoxes().filter(box => box.checked).map(box => recommendations[box.dataset.index]);
function selectionChanged() {
  const count = selectedRecommendations().length, all = $('#recommendation-all');
  $('#recommendation-caption').textContent = `Выбрано ${count} из ${recommendations.length}`;
  all.checked = count === recommendations.length;
  all.indeterminate = count > 0 && !all.checked;
  for (const id of ['#save-recommendations', '#stage-recommendations', '#queue-recommendations']) $(id).disabled = !count;
}
$('#recommendation-results').onchange = selectionChanged;
$('#recommendation-all').onchange = event => {
  recommendationBoxes().forEach(box => { box.checked = event.target.checked; });
  selectionChanged();
};
const transfer = start => event => act(event.currentTarget, async () => {
  const items = selectedRecommendations();
  const result = await api('/api/tracks', {method: 'POST', body: {
    tracks: items.map(item => [item.artist, item.title].filter(Boolean).join(' - ')).join('\n'),
    recommendation_ids: items.map(item => item.id || null), download: true, start,
  }});
  toast(`${start ? 'Добавлено' : 'Отложено'}: ${tracksWord(result.added)}${result.skipped ? ` · уже есть: ${result.skipped}` : ''}`);
  openTab('queue');
});
$('#queue-recommendations').onclick = transfer(true);
$('#stage-recommendations').onclick = transfer(false);
$('#save-recommendations').onclick = event => {
  act(event.currentTarget, async () => {
    const name = await ask({title: 'Сохранить плейлистом', ok: 'Сохранить', field: 'Название', value: mode.selectedOptions[0].textContent});
    if (!name) return;
    const result = await api('/api/playlists', {method: 'POST', body: {...recommendationRequest, name, items: selectedRecommendations()}});
    toast(`Плейлист «${result.name}» сохранён`);
    openTab('playlists');
    await openPlaylist(result.playlist_id);
  });
};

updateRecommendationFields();
(async function poll() {
  if (!document.hidden) {
    await refresh();
    if (openedPlaylist && !$('#playlists-view').hidden) await openPlaylist(openedPlaylist).catch(() => {});
    if (waveLogDialog.open) await loadWaveLog().catch(() => {});
    if (!$('#wave-view').hidden && !$('#wave-autofill').disabled) await api('/api/wave/config').then(config => showAutofill(config.autofill)).catch(() => {});
  }
  setTimeout(poll, REFRESH_MS);
})();
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
