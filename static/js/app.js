/**
 * YQ Remote v0.3
 * ==============
 * Mobile-first Vanilla JS.
 * Нет зависимостей, нет фреймворков.
 *
 * Архитектура:
 *   AUTH  → checkSession → showLogin / showApp
 *   POLL  → fetchStats каждые POLL_MS (только когда вкладка видима)
 *   ACTION → doAction(name) → POST /action → toast / quickLog
 *   CONFIRM → confirmAction(name, msg) → modal → doAction
 *   VOLUME  → slider управляет volume_up / volume_down пачками
 */

'use strict';

/* ══════════════════════════════════════════
   CONSTANTS
══════════════════════════════════════════ */
const POLL_MS  = 6000;
const APPS_POLL_MS = 5000;
const PIN_LEN  = 6;
const API_BASE = '';   // пустой = относительный URL, работает с любого IP

/* ══════════════════════════════════════════
   STATE
══════════════════════════════════════════ */
let _pin        = '';
let _pollTimer  = null;
let _appsTimer  = null;
let _lockTimer  = null;
let _toastTimer = null;
let _pendingModal = null;
let _apps = [];
let _appsBusy = false;
let _pendingAction = null;       // для modal confirmation

/* ══════════════════════════════════════════
   DOM HELPERS
══════════════════════════════════════════ */
const $  = id => document.getElementById(id);
const tx = (id, v) => { const e = $(id); if (e) e.textContent = v; };

function currentConnectionLabel(d = {}) {
  if (d.local_ip) return d.local_ip;
  if (d.tailscale_ip) return d.tailscale_ip;
  return window.location.host || window.location.hostname || 'local';
}

/* ══════════════════════════════════════════
   FETCH WRAPPER
   Перехватывает 401 → экран логина
══════════════════════════════════════════ */
async function api(url, opts = {}) {
  const r = await fetch(API_BASE + url, {
    credentials: 'include',
    ...opts,
  });
  if (r.status === 401) {
    showLogin();
    throw new Error('401');
  }
  return r;
}

/* ══════════════════════════════════════════
   TOAST
══════════════════════════════════════════ */
function toast(msg, type = 'ok', ms = 2200) {
  const t = $('toast');
  if (!t) return;
  clearTimeout(_toastTimer);
  t.textContent  = msg;
  t.className    = `toast ${type}`;
  t.classList.remove('hidden');
  _toastTimer = setTimeout(() => t.classList.add('hidden'), ms);
}

/* ══════════════════════════════════════════
   AUTH
══════════════════════════════════════════ */
async function checkSession() {
  try {
    const r = await fetch(API_BASE + '/api/auth/check', { credentials: 'include' });
    const d = await r.json();
    d.authenticated ? showApp() : showLogin();
  } catch {
    showLogin();
  }
}

function showLogin() {
  stopPoll();
  stopAppsPoll();
  $('login-screen').classList.remove('hidden');
  $('app').classList.add('hidden');
  pinReset();
}

function showApp() {
  $('login-screen').classList.add('hidden');
  $('app').classList.remove('hidden');
  startPoll();
  startAppsPoll();
  fetchVolume();
}

async function doLogout() {
  try { await fetch(API_BASE + '/api/auth/logout', { method: 'POST', credentials: 'include' }); }
  catch {}
  showLogin();
}

/* ── PIN keyboard ── */
function pi(d) {
  if (_pin.length >= PIN_LEN) return;
  const m = $('login-msg');
  if (m && m.classList.contains('error')) {
    m.textContent = ''; m.className = 'login-msg';
  }
  _pin += d;
  renderDots();
  if (_pin.length === PIN_LEN) setTimeout(submitPin, 100);
}

function pb() { _pin = _pin.slice(0, -1); renderDots(); }
function pc() { pinReset(); }
function pinReset() { _pin = ''; renderDots(); }

function renderDots() {
  for (let i = 0; i < PIN_LEN; i++) {
    $(`d${i}`)?.classList.toggle('on', i < _pin.length);
  }
}

function numpadLock(lock) {
  document.querySelectorAll('.key').forEach(k => k.disabled = lock);
}

function loginMsg(txt, type) {
  const e = $('login-msg');
  if (!e) return;
  e.textContent = txt;
  e.className = 'login-msg' + (type ? ` ${type}` : '');
}

async function submitPin() {
  const pin = _pin;
  pinReset();
  numpadLock(true);
  try {
    const r = await fetch(API_BASE + '/api/auth/login', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pin }),
    });
    const d = await r.json();
    if (r.ok) {
      loginMsg('', '');
      showApp();
    } else if (r.status === 429) {
      lockdown(d.retry_after || 600);
    } else {
      const left = d.attempts_left ?? '?';
      loginMsg(`Неверный PIN. Осталось попыток: ${left}`, 'error');
      shakeDots();
      numpadLock(false);
    }
  } catch {
    loginMsg('Ошибка соединения', 'error');
    numpadLock(false);
  }
}

function shakeDots() {
  const e = $('pin-dots');
  if (!e) return;
  e.classList.add('shake');
  setTimeout(() => e.classList.remove('shake'), 450);
}

function lockdown(sec) {
  numpadLock(true);
  clearInterval(_lockTimer);
  const tick = () => {
    if (sec <= 0) {
      clearInterval(_lockTimer);
      loginMsg('', '');
      numpadLock(false);
      return;
    }
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    loginMsg(`Блокировка: ${m}:${String(s).padStart(2, '0')}`, 'locked');
    sec--;
  };
  tick();
  _lockTimer = setInterval(tick, 1000);
}

/* ══════════════════════════════════════════
   SYSTEM STATS POLLING
══════════════════════════════════════════ */
async function fetchStats() {
  if (document.hidden) return;
  try {
    const r = await api('/api/system/stats');
    if (!r.ok) return;
    const d = await r.json();

    /* CPU */
    tx('cpu-val', `${d.cpu}%`);
    const cpuBar = $('cpu-bar');
    if (cpuBar) {
      cpuBar.style.width = Math.min(100, d.cpu) + '%';
      cpuBar.parentElement?.setAttribute('aria-valuenow', d.cpu);
    }

    /* RAM */
    tx('ram-val', `${d.ram_pct}%`);
    tx('ram-sub', `${d.ram_used_gb} / ${d.ram_total_gb} ГБ`);
    const ramBar = $('ram-bar');
    if (ramBar) {
      ramBar.style.width = Math.min(100, d.ram_pct) + '%';
      ramBar.parentElement?.setAttribute('aria-valuenow', d.ram_pct);
    }

    /* Battery is included in the existing stats response: no extra polling. */
    const batteryCard = $('battery-card');
    if (d.battery) {
      const pct = Math.max(0, Math.min(100, Number(d.battery.percent) || 0));
      tx('battery-val', `${Math.round(pct)}%`);
      tx('battery-state', d.battery.power_plugged ? 'Charging' : 'Discharging');
      tx('battery-time', formatBatteryTime(d.battery.seconds_left, d.battery.power_plugged));
      batteryCard?.classList.toggle('charging', !!d.battery.power_plugged);
      batteryCard?.classList.toggle('low', !d.battery.power_plugged && pct <= 20);
      const hdrBattery = $('hdr-battery');
      if (hdrBattery) {
        hdrBattery.textContent = `${Math.round(pct)}%`;
        hdrBattery.classList.remove('hidden');
        hdrBattery.classList.toggle('charging', !!d.battery.power_plugged);
      }
      const batteryBar = $('battery-bar');
      if (batteryBar) {
        batteryBar.style.width = pct + '%';
        batteryBar.parentElement?.setAttribute('aria-valuenow', String(Math.round(pct)));
      }
    } else {
      tx('battery-val', '—');
      tx('battery-state', 'Unavailable');
      tx('battery-time', 'Батарея не обнаружена');
      batteryCard?.classList.remove('charging', 'low');
      $('hdr-battery')?.classList.add('hidden');
    }

    /* PC Name (в header и в карточке) */
    if (d.pc_name) {
      tx('hdr-pcname', d.pc_name);
      tx('stat-pcname', d.pc_name);
    }
    tx('hdr-address', currentConnectionLabel(d));

    /* Online status */
    tx('stat-online', 'Онлайн');
    const so = $('stat-online');
    if (so) { so.className = 'sc-info-value online-text'; }

    /* Updated time */
    tx('upd-time', new Date().toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit', second: '2-digit' }));

    connDot(true);
  } catch (e) {
    if (e.message !== '401') {
      connDot(false);
      const so = $('stat-online');
      if (so) { so.textContent = 'Офлайн'; so.className = 'sc-info-value offline-text'; }
    }
  }
}

function formatBatteryTime(seconds, plugged) {
  if (plugged) return 'Подключено к питанию';
  if (!Number.isFinite(seconds) || seconds < 0) return 'Оставшееся время неизвестно';
  const totalMinutes = Math.max(0, Math.round(seconds / 60));
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return hours === 0 ? `${minutes} мин осталось` : `${hours} ч ${minutes} мин осталось`;
}

function startPoll() {
  fetchStats();
  clearInterval(_pollTimer);
  _pollTimer = setInterval(fetchStats, POLL_MS);
}

function stopPoll() {
  clearInterval(_pollTimer);
  _pollTimer = null;
}

function connDot(online) {
  const e = $('conn-dot');
  if (e) {
    e.className = `conn-dot ${online ? 'online' : 'offline'}`;
    e.title = online ? 'Подключено' : 'Нет соединения';
    e.setAttribute('aria-label', online ? 'Подключено' : 'Нет соединения');
  }
  const dot = $('hdr-status-dot');
  if (dot) dot.className = `hdr-status-dot ${online ? 'online' : 'offline'}`;
  tx('hdr-status-text', online ? 'Connected' : 'Offline');
}

/* ══════════════════════════════════════════
   ACTION — универсальная отправка команды
══════════════════════════════════════════ */
async function doAction(action, quiet = false) {
  try {
    const r = await api('/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action }),
    });
    const d = await r.json();

    if (r.ok) {
      if (!quiet) {
        toast(`✓ ${action}`, 'ok');
        quickLog(`✓ ${action}`);
      }
      return { ok: true, data: d };
    } else {
      const msg = d.detail || 'Ошибка';
      toast(`✗ ${action}: ${msg}`, 'error');
      quickLog(`✗ ${action}: ${msg}`);
      return { ok: false };
    }
  } catch (e) {
    if (e.message !== '401') {
      toast(`✗ Нет соединения`, 'error');
      quickLog('✗ Нет соединения');
    }
    return { ok: false };
  }
}

function quickLog(msg) {
  const el = $('quick-log');
  if (!el) return;
  const ts  = new Date().toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  el.textContent = `[${ts}] ${msg}`;
}

/* ══════════════════════════════════════════
   SAFETY MODAL — подтверждение опасных команд
══════════════════════════════════════════ */
const _MODAL_ICONS = {
  shutdown: '⚠️',
  reboot:   '🔄',
  sleep:    '🌙',
};

function confirmAction(action, message) {
  _pendingAction = action;
  _pendingModal = null;

  /* Иконка */
  const iconEl = $('modal-icon');
  if (iconEl) iconEl.textContent = _MODAL_ICONS[action] || '⚠️';

  /* Заголовок */
  const titleMap = {
    shutdown: 'Выключение ПК',
    reboot:   'Перезагрузка ПК',
    sleep:    'Режим сна',
  };
  tx('modal-title', titleMap[action] || 'Подтверждение');

  /* Сообщение */
  tx('modal-msg', message);

  /* Цвет кнопки */
  const btn = $('modal-confirm-btn');
  if (btn) {
    btn.style.background = action === 'shutdown' ? 'var(--danger)'
                         : action === 'reboot'   ? 'var(--warn)'
                                                 : 'var(--info)';
    btn.textContent = 'Run';
  }

  $('modal-overlay').classList.remove('hidden');
  $('modal-confirm-btn')?.focus();
}

function confirmCustom({ title, message, icon = '!', confirmText = 'Run', tone = 'info', onConfirm }) {
  _pendingAction = null;
  _pendingModal = typeof onConfirm === 'function' ? onConfirm : null;

  const iconEl = $('modal-icon');
  if (iconEl) iconEl.textContent = icon;

  tx('modal-title', title);
  tx('modal-msg', message);

  const btn = $('modal-confirm-btn');
  if (btn) {
    btn.textContent = confirmText;
    btn.style.background = tone === 'danger' ? 'var(--danger)'
                         : tone === 'warn'   ? 'var(--warn)'
                                             : 'var(--accent)';
  }

  $('modal-overlay').classList.remove('hidden');
  $('modal-confirm-btn')?.focus();
}

function modalClose() {
  $('modal-overlay').classList.add('hidden');
  _pendingAction = null;
  _pendingModal = null;
}

async function modalConfirm() {
  const act = _pendingAction;
  const cb = _pendingModal;
  modalClose();
  if (act) await doAction(act);
  if (cb) await cb();
}

/* Закрыть по клику вне modal-box */
$('modal-overlay')?.addEventListener('click', e => {
  if (e.target === $('modal-overlay')) modalClose();
});

/* ══════════════════════════════════════════
   VOLUME — новый слайдер V2
   Snap-points: 0, 30, 50, 70, 100
   Один запрос POST /api/volume при отпускании
   Нет спама volume_up/volume_down
══════════════════════════════════════════ */

const VOL_SNAPS   = [0, 30, 50, 70, 100];
const VOL_SNAP_R  = 8;   // px — радиус прилипания к snap-точке (% пространство)

let _volCurrent   = 50;  // текущий уровень 0-100
let _volMuted     = false;
let _volDebounce  = null;
let _volDragging  = false;

/* SVG иконки громкости */
const _VOL_ICONS = {
  mute: `<svg viewBox="0 0 24 24" fill="currentColor" width="22" height="22"><path d="M16.5 12c0-1.77-1.02-3.29-2.5-4.03v2.21l2.45 2.45c.03-.2.05-.41.05-.63zm2.5 0c0 .94-.2 1.82-.54 2.64l1.51 1.51C20.63 14.91 21 13.5 21 12c0-4.28-2.99-7.86-7-8.77v2.06c2.89.86 5 3.54 5 6.71zM4.27 3L3 4.27 7.73 9H3v6h4l5 5v-6.73l4.25 4.25c-.67.52-1.42.93-2.25 1.18v2.06c1.38-.31 2.63-.95 3.69-1.81L19.73 21 21 19.73l-9-9L4.27 3zM12 4L9.91 6.09 12 8.18V4z"/></svg>`,
  low:  `<svg viewBox="0 0 24 24" fill="currentColor" width="22" height="22"><path d="M18.5 12c0-1.77-1.02-3.29-2.5-4.03v8.05c1.48-.73 2.5-2.25 2.5-4.02zM5 9v6h4l5 5V4L9 9H5z"/></svg>`,
  high: `<svg viewBox="0 0 24 24" fill="currentColor" width="22" height="22"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3c0-1.77-1.02-3.29-2.5-4.03v8.05c1.48-.73 2.5-2.25 2.5-4.02zM14 3.23v2.06c2.89.86 5 3.54 5 6.71s-2.11 5.85-5 6.71v2.06c4.01-.91 7-4.49 7-8.77 0-4.28-2.99-7.86-7-8.77z"/></svg>`,
};

function _snapVolume(v) {
  /* Находим ближайшую snap-точку в радиусе VOL_SNAP_R */
  let best = null, bestDist = Infinity;
  for (const s of VOL_SNAPS) {
    const d = Math.abs(v - s);
    if (d < bestDist) { bestDist = d; best = s; }
  }
  return (bestDist <= VOL_SNAP_R) ? best : Math.round(v);
}

function _volUpdateUI(value, muted) {
  /* Позиция в % от 0 до 100 — напрямую как left */
  const pct = value + '%';

  /* Thumb и заливка */
  const thumb  = $('vol-thumb');
  const active = $('vol-track-active');
  if (thumb)  thumb.style.left   = pct;
  if (active) active.style.width = pct;

  /* Нативный input */
  const native = $('vol-slider-native');
  if (native) native.value = value;

  /* ARIA */
  const container = $('vol-track-container');
  if (container) container.setAttribute('aria-valuenow', value);

  /* Цифровой дисплей */
  const display = $('vol-level-display');
  if (display) {
    display.textContent = muted ? 'Muted' : value + '%';
    display.className   = 'vol-level-display' + (muted ? ' muted' : '');
  }

  /* Иконка кнопки mute */
  const iconBtn = $('vol-mute-icon');
  if (iconBtn) {
    iconBtn.classList.toggle('muted', muted);
    iconBtn.innerHTML = muted          ? _VOL_ICONS.mute
                      : value <= 35   ? _VOL_ICONS.low
                      : _VOL_ICONS.high;
  }

  /* Snap-точки — подсвечиваем */
  document.querySelectorAll('.vol-snap-dot').forEach(dot => {
    const dotVal = parseInt(dot.dataset.val, 10);
    dot.classList.toggle('active', !muted && dotVal <= value);
    dot.classList.toggle('exact',  !muted && dotVal === value);
  });

  /* Трек — тускнеет при mute */
  if (container) container.classList.toggle('muted', muted);
}

function _volFromPointer(clientX) {
  const container = $('vol-track-container');
  if (!container) return _volCurrent;
  const rect = container.getBoundingClientRect();
  const raw  = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
  return _snapVolume(Math.round(raw * 100));
}

async function _sendVolume(value) {
  try {
    const r = await api('/api/volume', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ value }),
    });
    const d = await r.json();
    if (r.ok) {
      quickLog(`✓ volume → ${value}%`);
    } else {
      quickLog(`✗ volume: ${d.detail || 'ошибка'}`);
      toast(`✗ volume: ${d.detail || 'ошибка'}`, 'error');
    }
  } catch (e) {
    if (e.message !== '401') {
      quickLog('✗ volume: нет соединения');
    }
  }
}

async function doVolMute() {
  _volMuted = !_volMuted;
  _volUpdateUI(_volCurrent, _volMuted);
  /* Mute через существующий action */
  await doAction(_volMuted ? 'mute' : 'unmute', true);
  quickLog(_volMuted ? '🔇 Muted' : '🔊 Unmuted');
}

function _initVolSlider() {
  const container = $('vol-track-container');
  if (!container) return;

  /* Позиционируем snap-точки и thumb в координатах дорожки.
     Дорожка: container.offsetWidth - 20px (padding 10px с каждой стороны).
     Snap-точки в HTML имеют left:X% — оставляем как есть,
     т.к. они абсолютно позиционированы внутри container. */

  /* Начальное состояние */
  _volUpdateUI(_volCurrent, false);

  /* ── Получаем координату из pointer ── */
  function volFromX(clientX) {
    const rect = container.getBoundingClientRect();
    const raw  = Math.max(0, Math.min(rect.width, clientX - rect.left));
    const pct  = raw / rect.width * 100;
    return _snapVolume(Math.round(pct));
  }

  /* ── Mouse ── */
  container.addEventListener('mousedown', e => {
    _volDragging = true;
    container.classList.add('dragging');
    const v = volFromX(e.clientX);
    _volCurrent = v;
    _volUpdateUI(v, _volMuted);
    e.preventDefault();
  });

  document.addEventListener('mousemove', e => {
    if (!_volDragging) return;
    const v = volFromX(e.clientX);
    if (v !== _volCurrent) { _volCurrent = v; _volUpdateUI(v, _volMuted); }
  });

  document.addEventListener('mouseup', () => {
    if (!_volDragging) return;
    _volDragging = false;
    container.classList.remove('dragging');
    clearTimeout(_volDebounce);
    _volDebounce = setTimeout(() => _sendVolume(_volCurrent), 80);
  });

  /* ── Touch ── */
  container.addEventListener('touchstart', e => {
    e.preventDefault();
    _volDragging = true;
    container.classList.add('dragging');
    const v = volFromX(e.touches[0].clientX);
    _volCurrent = v;
    _volUpdateUI(v, _volMuted);
  }, { passive: false });

  document.addEventListener('touchmove', e => {
    if (!_volDragging) return;
    e.preventDefault();
    const v = volFromX(e.touches[0].clientX);
    if (v !== _volCurrent) { _volCurrent = v; _volUpdateUI(v, _volMuted); }
  }, { passive: false });

  document.addEventListener('touchend', () => {
    if (!_volDragging) return;
    _volDragging = false;
    container.classList.remove('dragging');
    clearTimeout(_volDebounce);
    _volDebounce = setTimeout(() => _sendVolume(_volCurrent), 80);
  });

  /* ── Keyboard ── */
  container.addEventListener('keydown', e => {
    let delta = 0;
    if (e.key === 'ArrowRight' || e.key === 'ArrowUp')  delta = +5;
    if (e.key === 'ArrowLeft'  || e.key === 'ArrowDown') delta = -5;
    if (e.key === 'Home') { _volCurrent = 0;   _volUpdateUI(0,   _volMuted); clearTimeout(_volDebounce); _volDebounce = setTimeout(() => _sendVolume(0),   300); return; }
    if (e.key === 'End')  { _volCurrent = 100; _volUpdateUI(100, _volMuted); clearTimeout(_volDebounce); _volDebounce = setTimeout(() => _sendVolume(100), 300); return; }
    if (!delta) return;
    e.preventDefault();
    const v = _snapVolume(Math.max(0, Math.min(100, _volCurrent + delta)));
    _volCurrent = v;
    _volUpdateUI(v, _volMuted);
    clearTimeout(_volDebounce);
    _volDebounce = setTimeout(() => _sendVolume(v), 300);
  });

  /* ── Клик по snap-точке ── */
  document.querySelectorAll('.vol-snap-dot').forEach(dot => {
    dot.addEventListener('click', e => {
      e.stopPropagation();
      const v = parseInt(dot.dataset.val, 10);
      _volCurrent = v;
      _volUpdateUI(v, _volMuted);
      clearTimeout(_volDebounce);
      _volDebounce = setTimeout(() => _sendVolume(v), 80);
    });
  });
}

/* Запрос текущей громкости с сервера при загрузке */
async function fetchVolume() {
  try {
    const r = await api('/api/volume');
    if (!r.ok) return;
    const d = await r.json();
    if (typeof d.value === 'number') {
      _volCurrent = d.value;
      _volMuted   = !!d.muted;
      _volUpdateUI(_volCurrent, _volMuted);
    }
  } catch { /* молча */ }
}

/* ══════════════════════════════════════════
   QUICK ACTIONS
══════════════════════════════════════════ */
/* Apps Manager */
function startAppsPoll() {
  fetchApps();
  clearInterval(_appsTimer);
  _appsTimer = setInterval(fetchApps, APPS_POLL_MS);
}

function stopAppsPoll() {
  clearInterval(_appsTimer);
  _appsTimer = null;
}

async function fetchApps() {
  if (document.hidden || _appsBusy) return;
  try {
    const r = await api('/api/apps');
    if (!r.ok) return;
    const d = await r.json();
    _apps = Array.isArray(d.apps) ? d.apps : [];
    renderRunningApps();
    renderAppsManager();
  } catch (e) {
    if (e.message !== '401') renderRunningApps(true);
  }
}

function appById(id) {
  return _apps.find(app => app.id === id);
}

function renderRunningApps(error = false) {
  const list = $('running-apps-list');
  if (!list) return;
  if (error) {
    list.innerHTML = '<div class="running-empty">Unable to load apps</div>';
    return;
  }
  const running = _apps.filter(app => app.running);
  if (!running.length) {
    list.innerHTML = '<div class="running-empty">No tracked apps running</div>';
    return;
  }
  list.innerHTML = running.map(app => `
    <div class="running-app-pill">
      <span class="running-app-icon">${escapeHtml(app.icon || '▣')}</span>
      <span class="running-app-name">${escapeHtml(app.name)}</span>
      <span class="running-dot" aria-label="Running"></span>
    </div>
  `).join('');
}

function renderAppsManager() {
  const grid = $('apps-grid');
  if (!grid) return;
  const q = ($('apps-search')?.value || '').trim().toLowerCase();
  const apps = _apps
    .filter(app => !q || `${app.name} ${app.category}`.toLowerCase().includes(q))
    .sort((a, b) => Number(b.favorite) - Number(a.favorite) || a.category.localeCompare(b.category) || a.name.localeCompare(b.name));

  tx('apps-count', `${apps.length} apps`);

  if (!apps.length) {
    grid.innerHTML = '<div class="apps-empty">No apps found</div>';
    return;
  }

  const groups = new Map();
  for (const app of apps) {
    const group = app.favorite ? 'Favorites' : (app.category || 'Other');
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(app);
  }

  grid.innerHTML = Array.from(groups.entries()).map(([group, items]) => `
    <section class="apps-group" aria-label="${escapeHtml(group)}">
      <h3 class="apps-group-title">${escapeHtml(group)}</h3>
      <div class="apps-card-grid">
        ${items.map(renderAppCard).join('')}
      </div>
    </section>
  `).join('');
}

function renderAppCard(app) {
  const status = app.running ? 'Running' : 'Stopped';
  const closeBtn = app.can_close ? `
    <button class="app-action app-action-close" onclick="confirmCloseApp('${escapeAttr(app.id)}')" ${app.running ? '' : 'disabled'}>
      Close
    </button>
  ` : '';
  return `
    <article class="app-card ${app.running ? 'is-running' : ''}">
      <div class="app-card-top">
        <span class="app-icon">${escapeHtml(app.icon || '▣')}</span>
        <span class="app-status ${app.running ? 'running' : 'stopped'}"><span class="app-status-dot" aria-hidden="true"></span>${status}</span>
      </div>
      <div class="app-name">${escapeHtml(app.name)}</div>
      <div class="app-category">${escapeHtml(app.category || 'Other')}</div>
      <div class="app-actions">
        <button class="app-action app-action-open" onclick="confirmOpenApp('${escapeAttr(app.id)}')" ${app.running ? 'disabled' : ''}>
          Open
        </button>
        ${closeBtn}
      </div>
    </article>
  `;
}

function showAppsManager() {
  $('apps-overlay')?.classList.remove('hidden');
  fetchApps();
  $('apps-search')?.focus();
}

function hideAppsManager() {
  $('apps-overlay')?.classList.add('hidden');
}

function confirmOpenApp(id) {
  const app = appById(id);
  if (!app) return;
  confirmCustom({
    title: `Open ${app.name}?`,
    message: 'Будет запущено приложение на ноутбуке.',
    icon: app.icon || '▣',
    confirmText: 'Open',
    tone: 'info',
    onConfirm: () => openApp(id),
  });
}

function confirmCloseApp(id) {
  const app = appById(id);
  if (!app || !app.can_close) return;
  confirmCustom({
    title: `Close ${app.name}?`,
    message: 'Приложение будет закрыто на ноутбуке.',
    icon: app.icon || '▣',
    confirmText: 'Close',
    tone: 'danger',
    onConfirm: () => closeApp(id),
  });
}

async function openApp(id) {
  await appRequest(id, 'open');
}

async function closeApp(id) {
  await appRequest(id, 'close');
}

async function appRequest(id, action) {
  const app = appById(id);
  if (!app || _appsBusy) return;
  _appsBusy = true;
  renderAppsManager();
  try {
    const r = await api(`/api/apps/${encodeURIComponent(id)}/${action}`, { method: 'POST' });
    const d = await r.json();
    if (r.ok && d.success !== false) {
      toast(d.message || (action === 'open' ? 'Started' : 'Closed'), 'ok');
      quickLog(`✓ ${app.name}: ${d.message || action}`);
    } else {
      const msg = d.detail || 'Error';
      toast(`${app.name}: ${msg}`, 'error');
      quickLog(`✗ ${app.name}: ${msg}`);
    }
  } catch (e) {
    if (e.message !== '401') {
      toast(`${app.name}: no connection`, 'error');
      quickLog(`✗ ${app.name}: no connection`);
    }
  } finally {
    _appsBusy = false;
    await fetchApps();
  }
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[ch]));
}

function escapeAttr(value) {
  return escapeHtml(value).replace(/`/g, '&#96;');
}

async function doRefresh() {
  quickLog('Обновляю…');
  await fetchStats();
  quickLog('✓ Статус обновлён');
  toast('Обновлено', 'ok', 1500);
}

async function doPing() {
  quickLog('Ping…');
  const t0 = Date.now();
  try {
    const r = await api('/api/ping');
    const d = await r.json();
    const ms = Date.now() - t0;
    quickLog(`✓ Pong — ${ms}ms  (${d.ts})`);
    toast(`Pong ${ms}ms`, 'ok', 2000);
  } catch (e) {
    if (e.message !== '401') {
      quickLog('✗ Нет ответа от сервера');
      toast('Нет ответа', 'error');
    }
  }
}

async function checkWakeStatus() {
  quickLog('Проверяю статус…');
  await fetchStats();
  const dot = $('conn-dot');
  const online = dot && dot.classList.contains('online');
  quickLog(online ? '✓ ПК онлайн и отвечает' : '✗ ПК не отвечает');
  toast(online ? 'ПК онлайн' : 'ПК офлайн', online ? 'ok' : 'error');
}

/* ══════════════════════════════════════════
   SETTINGS
══════════════════════════════════════════ */

function showSettings() {
  $('settings-overlay').classList.remove('hidden');
  loadSettings();
}

function hideSettings() {
  $('settings-overlay').classList.add('hidden');
}

/* Закрыть Settings по свайпу вправо (touch) */
(function () {
  let _tx = 0;
  document.addEventListener('touchstart', e => {
    const ov = $('settings-overlay');
    if (ov && !ov.classList.contains('hidden')) _tx = e.touches[0].clientX;
  }, { passive: true });
  document.addEventListener('touchend', e => {
    const ov = $('settings-overlay');
    if (ov && !ov.classList.contains('hidden')) {
      if (e.changedTouches[0].clientX - _tx > 80) hideSettings();
    }
  }, { passive: true });
})();

async function loadSettings() {
  try {
    const r = await api('/api/settings/get');
    if (!r.ok) return;
    const d = await r.json();

    /* Имя ПК */
    const inp = $('inp-pcname');
    if (inp && d.pc_name) inp.value = d.pc_name;

    tx('local-access-url', d.local_url || 'Локальный адрес не найден');
    tx('tailscale-access-url', d.tailscale_url || 'Tailscale не подключён');

    /* Features — toggles */
    const feats = d.features || {};
    for (const [key, val] of Object.entries(feats)) {
      const cb = $(`feat-${key}`);
      if (cb) cb.checked = !!val;
    }
  } catch { /* молча */ }

  /* Agent status (отдельный запрос) */
  loadAgentStatus();
}

async function loadAgentStatus() {
  try {
    const r = await api('/api/agent/status');
    if (!r.ok) return;
    const d = await r.json();

    const dot  = $('agent-dot');
    const txt  = $('agent-status-text');
    const meta = $('agent-meta');

    if (dot)  dot.className  = `agent-dot ${d.connected ? 'online' : 'offline'}`;
    if (txt)  txt.textContent = d.connected ? 'Агент подключён' : 'Агент не подключён';
    if (meta) {
      meta.textContent = d.connected
        ? `v${d.version} · Session ${d.session_id} · PID ${d.pid}`
        : (d.last_seen ? `Последний раз: ${d.last_seen}` : 'Запустите agent\\start_agent.bat');
    }
  } catch { /* молча */ }
}

async function savePcName() {
  const val = ($('inp-pcname')?.value || '').trim();
  try {
    const r = await api('/api/settings/pc_name', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ name: val }),
    });
    const d = await r.json();
    if (r.ok) {
      toast('✓ Имя сохранено', 'ok', 1800);
      tx('hdr-pcname', d.pc_name || val);
      tx('stat-pcname', d.pc_name || val);
    } else {
      toast('✗ Ошибка сохранения', 'error');
    }
  } catch {
    toast('✗ Нет соединения', 'error');
  }
}

function settingsPinMsg(txt, type) {
  const e = $('pin-change-msg');
  if (!e) return;
  e.textContent = txt;
  e.className   = 'settings-msg' + (type ? ` ${type}` : '');
}

async function savePin() {
  const current = ($('inp-pin-current')?.value || '').trim();
  const newPin  = ($('inp-pin-new')?.value     || '').trim();

  if (!current || !newPin) {
    settingsPinMsg('Заполните оба поля', 'error'); return;
  }
  if (!/^\d{6}$/.test(newPin)) {
    settingsPinMsg('Новый PIN — ровно 6 цифр', 'error'); return;
  }

  const btn = $('btn-save-pin');
  if (btn) btn.disabled = true;
  settingsPinMsg('Сохраняю…', '');

  try {
    const r = await api('/api/settings/set_pin', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ current_pin: current, pin: newPin }),
    });
    const d = await r.json();
    if (r.ok) {
      settingsPinMsg('✓ PIN успешно изменён', 'ok');
      if ($('inp-pin-current')) $('inp-pin-current').value = '';
      if ($('inp-pin-new'))     $('inp-pin-new').value     = '';
      toast('PIN изменён', 'ok');
    } else {
      settingsPinMsg(`✗ ${d.detail || 'Ошибка'}`, 'error');
    }
  } catch (e) {
    if (e.message !== '401') settingsPinMsg('✗ Нет соединения', 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function toggleFeature(feature, enabled) {
  const endpoint = enabled ? '/api/settings/enable_feature' : '/api/settings/disable_feature';
  try {
    const r = await api(endpoint, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ feature }),
    });
    if (r.ok) {
      const labels = { lock: 'Lock', volume: 'Volume', media: 'Media', shutdown: 'Shutdown', apps: 'Apps' };
      toast(
        `${enabled ? '✓' : '○'} ${labels[feature] || feature} ${enabled ? 'включён' : 'выключен'}`,
        enabled ? 'ok' : 'warn', 1800
      );
    } else {
      /* Откатываем toggle */
      const cb = $(`feat-${feature}`);
      if (cb) cb.checked = !enabled;
      toast('✗ Ошибка сохранения', 'error');
    }
  } catch {
    const cb = $(`feat-${feature}`);
    if (cb) cb.checked = !enabled;
    toast('✗ Нет соединения', 'error');
  }
}

function togglePinVis(inputId, btn) {
  const inp = $(inputId);
  if (!inp) return;
  const show = inp.type === 'password';
  inp.type = show ? 'text' : 'password';
  btn.innerHTML = show
    ? `<svg viewBox="0 0 24 24" fill="currentColor" width="18" height="18"><path d="M12 7c2.76 0 5 2.24 5 5 0 .65-.13 1.26-.36 1.83l2.92 2.92c1.51-1.26 2.7-2.89 3.43-4.75-1.73-4.39-6-7.5-11-7.5-1.4 0-2.74.25-3.98.7l2.16 2.16C10.74 7.13 11.35 7 12 7zM2 4.27l2.28 2.28.46.46C3.08 8.3 1.78 10.02 1 12c1.73 4.39 6 7.5 11 7.5 1.55 0 3.03-.3 4.38-.84l.42.42L19.73 22 21 20.73 3.27 3 2 4.27zM7.53 9.8l1.55 1.55c-.05.21-.08.43-.08.65 0 1.66 1.34 3 3 3 .22 0 .44-.03.65-.08l1.55 1.55c-.67.33-1.41.53-2.2.53-2.76 0-5-2.24-5-5 0-.79.2-1.53.53-2.2zm4.31-.78l3.15 3.15.02-.16c0-1.66-1.34-3-3-3l-.17.01z"/></svg>`
    : `<svg viewBox="0 0 24 24" fill="currentColor" width="18" height="18"><path d="M12 4.5C7 4.5 2.73 7.61 1 12c1.73 4.39 6 7.5 11 7.5s9.27-3.11 11-7.5c-1.73-4.39-6-7.5-11-7.5zM12 17c-2.76 0-5-2.24-5-5s2.24-5 5-5 5 2.24 5 5-2.24 5-5 5zm0-8c-1.66 0-3 1.34-3 3s1.34 3 3 3 3-1.34 3-3-1.34-3-3-3z"/></svg>`;
}

/* ══════════════════════════════════════════
   INIT
══════════════════════════════════════════ */
document.addEventListener('DOMContentLoaded', () => {
  checkSession();
  _initVolSlider();
  $('apps-search')?.addEventListener('input', renderAppsManager);

  /* Пауза polling когда вкладка скрыта */
  document.addEventListener('visibilitychange', () => {
    const appVisible = $('app') && !$('app').classList.contains('hidden');
    if (document.hidden) {
      stopPoll();
      stopAppsPoll();
    } else if (appVisible) {
      startPoll();
      startAppsPoll();
    }
  });

  /* Закрыть Settings по Escape */
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      if ($('apps-overlay') && !$('apps-overlay').classList.contains('hidden')) {
        hideAppsManager();
      } else if ($('settings-overlay') && !$('settings-overlay').classList.contains('hidden')) {
        hideSettings();
      } else {
        modalClose();
      }
    }
  });
});
