// Preview: a few minutes of a title, in the browser, before downloading it.
//
// The server resolves the stream and hands back a session (app/core/preview.py).
// The browser then plays the host's own playlists with hls.js, which fetches
// and decrypts the segments itself: measured on a Raspberry Pi 4, that leaves
// the panel one stream resolution per preview and nothing per minute watched.
// When the browser cannot reach the host — an ISP block the panel gets round
// with a proxy — the same session is replayed through the panel instead, and
// the choice is remembered for this browser.
//
// One rendition is offered, the one a download would take, so what is judged
// here is what lands in the library.
//
// By default a preview is a window — ten minutes from where it starts — not the
// whole title: the panel cuts the playlists, so the player has a short video
// with an end and fetches nothing past it. The jump buttons move the window
// (a new cut of the same session) instead of seeking inside a two-hour film.

let _pv = null;   // { hls, video, session, via, token, start, bytes, seconds }
let _pvToken = 0;

const PV_VIA_KEY = 'scpanel.previewVia';
const PV_LEN_KEY = 'scpanel.previewMinutes';
const PV_LENGTHS = [[5, '5 min'], [10, '10 min'], [0, 'Intero']];

function _pvMinutes() {
  try {
    const v = localStorage.getItem(PV_LEN_KEY);
    if (v !== null && PV_LENGTHS.some(([m]) => String(m) === v)) return Number(v);
  } catch { /* no storage: the default */ }
  return 10;
}
function _pvRememberMinutes(m) {
  try { localStorage.setItem(PV_LEN_KEY, String(m)); } catch { /* idem */ }
}

function _pvClock(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  const mm = String(m).padStart(h ? 2 : 1, '0'), ss = String(r).padStart(2, '0');
  return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

function _pvPreferredVia() {
  try { return localStorage.getItem(PV_VIA_KEY) === 'panel' ? 'panel' : 'direct'; }
  catch { return 'direct'; }
}
function _pvRememberVia(via) {
  try {
    if (via === 'panel') localStorage.setItem(PV_VIA_KEY, 'panel');
    else localStorage.removeItem(PV_VIA_KEY);
  } catch { /* private window: decide again next time */ }
}

// avc1.64001f → "H.264 High 3.1". Only the families this host serves are named.
function _pvCodec(codecs) {
  if (!codecs) return null;
  const v = codecs.split(',').map(s => s.trim()).find(c => /^(avc1|hvc1|hev1|av01|vp09)/.test(c));
  if (!v) return null;
  if (v.startsWith('avc1')) {
    const profile = { '42': 'Baseline', '4d': 'Main', '58': 'Extended', '64': 'High' }[v.slice(5, 7).toLowerCase()] || '';
    const level = parseInt(v.slice(9, 11), 16);
    return `H.264${profile ? ' ' + profile : ''}${level ? ' ' + (level / 10).toFixed(1) : ''}`;
  }
  if (/^(hvc1|hev1)/.test(v)) return 'HEVC';
  if (v.startsWith('av01')) return 'AV1';
  return 'VP9';
}

function _pvMbps(bps) { return bps ? `${(bps / 1e6).toFixed(1)} Mbps` : null; }

function _pvHeight(res) {
  const h = Number(String(res || '').split('x')[1]);
  return h ? `${h}p` : null;
}

// Entry points ────────────────────────────────────────────────────────────────

function previewFilm() {
  openPreview({ kind: 'movie', id: _tp.id }, _tp.name);
}

function previewEpisode(index) {
  const ep = _tp?.episodes?.[index];
  if (!ep) return;
  if (_tp.type === 'anime') {
    // One video per language: preview the version picked on the page, the one
    // a download would take, else whichever the episode has.
    const videos = ep.videos || [];
    const lang = typeof _tpAnimeLang === 'function' ? _tpAnimeLang() : null;
    const video = videos.find(v => v.language === lang) || videos.find(v => v.language === 'ita') || videos[0];
    if (!video) return;
    const animeId = parseInt(String(_tp.id), 10);
    openPreview({ kind: 'anime', id: animeId, episode_id: video.id },
                `${_tp.name} — E${ep.n}${videos.length > 1 ? ` (${String(video.language).toUpperCase()})` : ''}`);
  } else {
    openPreview({ kind: 'episode', id: _tp.id, episode_id: ep.id },
                `${_tp.name} — S${String(_tp.season).padStart(2, '0')}E${String(ep.n).padStart(2, '0')}`);
  }
}

async function openPreview(body, label) {
  const token = ++_pvToken;
  _pvTeardown();
  document.getElementById('pv-title').textContent = label || 'Anteprima';
  document.getElementById('pv-stage').innerHTML =
    `<div class="pv-wait"><span class="spinner-border spinner-border-sm me-2"></span>Preparazione dello stream…</div>`;
  document.getElementById('pv-quality').innerHTML = '';
  document.getElementById('pv-jumps').innerHTML = '';
  document.getElementById('pv-note').textContent = '';
  showModal('preview-modal');

  if (typeof Hls === 'undefined' || !Hls.isSupported()) {
    _pvFail('Questo browser non supporta la riproduzione HLS.');
    return;
  }
  let session;
  try {
    session = await api.post('/api/preview', body);
  } catch (e) {
    if (token === _pvToken) _pvFail(errText(e, 'Anteprima non disponibile'));
    return;
  }
  if (token !== _pvToken) return;
  _pvPlay(session, _pvPreferredVia(), token);
}

// Playback ────────────────────────────────────────────────────────────────────

function _pvPlay(session, via, token, start = 0) {
  const stage = document.getElementById('pv-stage');
  stage.innerHTML = `<video class="pv-video" controls playsinline preload="auto"></video>
    <div class="pv-loading" id="pv-loading"><span class="spinner-border spinner-border-sm me-2"></span>Caricamento…</div>`;
  const video = stage.querySelector('video');
  const minutes = _pvMinutes();
  const hls = new Hls({
    // The host answers every segment in about a second, whatever its size
    // (measured), so a hiccup there is a stall here unless there is margin.
    // Two minutes ahead absorbs it; a window caps what that costs anyway.
    maxBufferLength: 90,
    maxMaxBufferLength: 120,
    backBufferLength: 30,
    // Fetch the first segment while the media is still being attached.
    startFragPrefetch: true,
    // The whole title starts where asked; a window starts at its own beginning.
    startPosition: minutes ? -1 : start,
    capLevelToPlayerSize: false,
    startLevel: 0,          // there is only one level; see app/core/preview.py
  });
  _pv = { hls, video, session, via, token, start, minutes, bytes: 0, seconds: 0, triedFallback: false };

  // Waiting is shown, so a second of buffering does not read as a freeze.
  const loading = stage.querySelector('#pv-loading');
  const busy = on => loading.classList.toggle('pv-on', on);
  busy(true);
  video.addEventListener('waiting', () => busy(true));
  video.addEventListener('seeking', () => busy(true));
  for (const ev of ['playing', 'canplay', 'seeked', 'pause', 'ended']) {
    video.addEventListener(ev, () => busy(video.readyState < 3 && !video.paused));
  }
  video.addEventListener('playing', () => busy(false));

  hls.on(Hls.Events.FRAG_LOADED, (_, data) => {
    if (data.frag.type !== 'main') return;
    _pv.bytes += data.frag.stats?.total || data.payload?.byteLength || 0;
    _pv.seconds += data.frag.duration || 0;
    _pvRenderQuality();
  });
  video.addEventListener('loadedmetadata', () => _pvRenderQuality());
  hls.on(Hls.Events.AUDIO_TRACKS_UPDATED, () => _pvRenderQuality());
  hls.on(Hls.Events.AUDIO_TRACK_SWITCHED, () => _pvRenderQuality());
  hls.on(Hls.Events.MANIFEST_PARSED, () => {
    video.play().catch(() => { /* autoplay refused: the controls are there */ });
  });
  hls.on(Hls.Events.ERROR, (_, data) => {
    if (!data.fatal || token !== _pvToken) return;
    // The browser could not reach the host: try once through the panel.
    if (via === 'direct' && data.type === Hls.ErrorTypes.NETWORK_ERROR && !_pv.triedFallback) {
      _pv.triedFallback = true;
      _pvTeardown();
      _pvRememberVia('panel');
      _pvPlay(session, 'panel', token, start);
      return;
    }
    if (data.type === Hls.ErrorTypes.MEDIA_ERROR) { hls.recoverMediaError(); return; }
    _pvFail(data.response?.code === 404
      ? 'Anteprima scaduta: riaprila.'
      : `Riproduzione interrotta (${data.details}).`);
  });

  const q = new URLSearchParams({ via });
  if (minutes) { q.set('start', String(start)); q.set('minutes', String(minutes)); }
  hls.loadSource(`${session.master}?${q}`);
  hls.attachMedia(video);
  _pvRenderQuality();
  _pvRenderJumps();
  const parts = [];
  if (minutes && session.duration) {
    const end = Math.min(start + minutes * 60, session.duration);
    parts.push(`Spezzone ${_pvClock(start)}–${_pvClock(end)} di ${_pvClock(session.duration)}.`);
  }
  parts.push(via === 'panel'
    ? 'Stream inoltrato dal pannello: questo browser non raggiunge direttamente la sorgente.'
    : 'Stessa qualità del download. Nessun file viene salvato.');
  document.getElementById('pv-note').textContent = parts.join(' ');
}

function _pvRenderQuality() {
  if (!_pv) return;
  const v = _pv.session.video || {};
  const parts = [];
  const h = _pvHeight(v.resolution);
  if (h) parts.push(`<span class="pv-badge pv-badge-strong" title="Variante dichiarata dalla sorgente">${escapeHtml(h)}</span>`);
  // The picture as decoded, which is not always what the playlist declares:
  // a 2.40:1 film is served 1280×534 under a "1280x720" variant. That is the
  // number that says how sharp it will look.
  const el = _pv.video;
  if (el?.videoWidth) {
    const real = `${el.videoWidth}×${el.videoHeight}`;
    const declared = (v.resolution || '').replace('x', '×');
    parts.push(`<span class="pv-badge" title="Dimensioni effettive del video${declared && declared !== real ? ` (dichiarate ${escapeHtml(declared)})` : ''}">
      ${escapeHtml(real)}</span>`);
  } else if (v.resolution) {
    parts.push(`<span class="pv-badge">${escapeHtml(v.resolution.replace('x', '×'))}</span>`);
  }
  const codec = _pvCodec(v.codecs);
  if (codec) parts.push(`<span class="pv-badge">${escapeHtml(codec)}</span>`);
  const declared = _pvMbps(v.bandwidth);
  if (declared) parts.push(`<span class="pv-badge" title="Bitrate dichiarato dalla sorgente">${escapeHtml(declared)}</span>`);
  // What actually arrived, video only: the honest number for "how good is it".
  if (_pv.seconds >= 8) {
    parts.push(`<span class="pv-badge" title="Media dei segmenti video scaricati finora">
      misurati ${escapeHtml(_pvMbps(_pv.bytes * 8 / _pv.seconds))}</span>`);
  }
  if (v.variants?.length > 1) {
    parts.push(`<span class="pv-dim" title="Varianti offerte dalla sorgente; il download prende la migliore">
      disponibili: ${v.variants.map(n => `${n}p`).join(' / ')}</span>`);
  }
  const tracks = _pv.hls?.audioTracks || [];
  if (tracks.length > 1) {
    const cur = _pv.hls.audioTrack;
    parts.push(`<select class="form-select form-select-sm pv-audio" data-change="pv:audio" title="Traccia audio">
      ${tracks.map((t, i) => `<option value="${i}"${i === cur ? ' selected' : ''}>
        ${escapeHtml(t.lang ? langName(t.lang) : (t.name || `Audio ${i + 1}`))}</option>`).join('')}
    </select>`);
  }
  document.getElementById('pv-quality').innerHTML = parts.join('');
}

function _pvRenderJumps() {
  if (!_pv) return;
  const marks = [[0, 'Inizio'], [0.1, '10%'], [0.25, '25%'], [0.5, '50%'], [0.75, '75%']];
  const cur = _pv.minutes;
  document.getElementById('pv-jumps').innerHTML =
    `<span class="pv-dim">Durata</span>` +
    PV_LENGTHS.map(([m, l]) => `<button class="btn btn-sm ${m === cur ? 'btn-secondary' : 'btn-outline-secondary'}"
      data-action="pv:len" data-m="${m}">${l}</button>`).join('') +
    `<span class="pv-dim ms-2">Vai a</span>` +
    marks.map(([f, l]) => `<button class="btn btn-sm btn-outline-secondary" data-action="pv:jump" data-f="${f}">${l}</button>`).join('');
}

// Whole title: seek. A window: cut a new one starting there, same session.
function _pvJump(fraction) {
  if (!_pv) return;
  const { session, via, token, minutes } = _pv;
  if (minutes && session.duration) {
    const start = Math.floor(session.duration * fraction);
    _pvTeardown();
    _pvPlay(session, via, token, start);
    return;
  }
  const v = _pv.video;
  if (!v || !isFinite(v.duration)) return;
  v.currentTime = v.duration * fraction;
  v.play().catch(() => {});
}

function _pvSetLength(m) {
  if (!_pv) return;
  _pvRememberMinutes(m);
  const { session, via, token, video } = _pv;
  // Keep the place: the window starts where the picture is now.
  const here = _pv.start + (video && isFinite(video.currentTime) ? video.currentTime : 0);
  _pvTeardown();
  _pvPlay(session, via, token, Math.floor(here));
}

function _pvFail(message) {
  _pvTeardown();
  document.getElementById('pv-stage').innerHTML =
    `<div class="pv-wait text-danger"><i class="ti ti-alert-triangle me-2"></i>${escapeHtml(message)}</div>`;
}

function _pvTeardown() {
  if (!_pv) return;
  try { _pv.hls.destroy(); } catch { /* already gone */ }
  try { _pv.video.removeAttribute('src'); _pv.video.load(); } catch { /* idem */ }
  _pv = null;
}

// Closing the modal — button, backdrop, Escape — must stop the fetching too.
// hideModal() is shared and knows nothing of players, so watch the modal.
(function watchPreviewModal() {
  const el = document.getElementById('preview-modal');
  if (!el) return;
  new MutationObserver(() => {
    if (el.style.display === 'none') { _pvToken++; _pvTeardown(); }
  }).observe(el, { attributes: true, attributeFilter: ['style'] });
})();

registerActions({
  'pv:film':    () => previewFilm(),
  'pv:episode': d => previewEpisode(Number(d.index)),
  'pv:jump':    d => _pvJump(Number(d.f)),
  'pv:len':     d => _pvSetLength(Number(d.m)),
  'pv:audio':   (d, el) => { if (_pv?.hls) _pv.hls.audioTrack = Number(el.value); },
});
