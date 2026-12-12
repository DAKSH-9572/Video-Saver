/* Video Saver: how the page talks to whatever does the downloading.
   local  = python app.py on your own PC (the server keeps jobs, library and files)
   hosted = the website (the server keeps nothing: jobs and library live in this browser)
   native = the Android app (yt-dlp runs on the phone itself) */
(function () {
  const Native = window.VSNative || null;
  const read = (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } };
  const write = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} };
  const fail = (msg, hint) => { const e = new Error(msg); e.hint = hint; return e; };
  const size = n => { if (!n) return null; const u = ['B','KB','MB','GB','TB']; let i = 0; while (n >= 1024 && i < 4) { n /= 1024; i++; } return (i < 2 ? Math.round(n) : n.toFixed(1)) + ' ' + u[i]; };

  async function http(path, opts = {}) {
    const init = {method: opts.method || 'GET', headers: {}};
    if (opts.form) init.body = opts.form;
    else if (opts.body !== undefined) { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(opts.body); }
    const r = await fetch(path, init);
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw fail(d.error || `Server error (${r.status})`, d.hint);
    return d;
  }

  /* ---------- Android bridge: calls go out with an id, answers come back through __vs ---------- */
  const waiting = new Map(), listeners = new Map();
  let seq = 0;
  window.__vs = m => {
    if (m.event === 'progress') { listeners.get(m.id)?.(m); return; }
    const w = waiting.get(m.id); if (!w) return;
    waiting.delete(m.id); listeners.delete(m.id);
    m.error ? w.no(fail(m.error, nativeHint(m.error))) : w.ok(m.data);
  };
  function callNative(method, arg, onProgress, id = 'c' + (++seq)) {
    return new Promise((ok, no) => {
      waiting.set(id, {ok, no}); if (onProgress) listeners.set(id, onProgress);
      Native[method](id, typeof arg === 'string' ? arg : JSON.stringify(arg ?? {}));
    });
  }
  function nativeHint(msg) {
    const m = msg.toLowerCase();
    if (/resolve|network|timed out|connection|unreachable/.test(m)) return 'Check your internet connection and try again.';
    if (/no space/.test(m)) return 'Your phone is out of storage space.';
    if (/instagram/.test(m) && /login|rate|private|empty/.test(m)) return 'This post is private, or Instagram wants a login. Public posts work.';
    if (/not a bot|sign in/.test(m)) return 'YouTube wants a sign-in for this video. Wait a while, or try another video.';
    if (/403|challenge|requested format|extract/.test(m)) return 'YouTube changed something. Go to Settings, tap Update engine, then try again.';
    return undefined;
  }

  /* ---------- quality list on the phone (same rules as youtube_options in app.py) ---------- */
  const isPlaylist = url => { try { const u = new URL(url); return /(^|\.)youtube\.com$/.test(u.hostname) && u.searchParams.has('list') && (!u.searchParams.has('v') || u.pathname.startsWith('/playlist')); } catch { return false; } };
  const platform = url => { try { const h = new URL(url).hostname; return /(^|\.)(youtube\.com|youtu\.be)$/.test(h) ? 'youtube' : /(^|\.)instagram\.com$/.test(h) ? 'instagram' : 'other'; } catch { return 'other'; } };
  const MP3 = {id:'mp3', label:'MP3', height:0, tags:['Audio'], ext:'mp3', codec:'', size:null, kind:'audio'};
  function youtubeOptions(info) {
    const formats = info.formats || [], bytes = f => f.filesize || f.filesize_approx || 0;
    const audios = formats.filter(f => f.vcodec === 'none' && f.acodec && f.acodec !== 'none');
    const audioSize = Math.max(0, ...audios.map(bytes)), groups = new Map();
    for (const f of formats) {
      if (!f.vcodec || f.vcodec === 'none' || !f.height || (f.protocol || '').startsWith('m3u8')) continue;
      const q = Math.min(f.height, f.width || f.height), fps = (f.fps || 30) >= 48 ? 60 : 30;
      const hdr = (f.dynamic_range || 'SDR').toUpperCase() !== 'SDR', key = `${q}|${fps}|${hdr}`, had = groups.get(key);
      if (!had || (f.tbr || 0) > (had.f.tbr || 0)) groups.set(key, {q, fps, hdr, f});
    }
    const opts = [...groups.values()].sort((a, b) => b.q - a.q || b.fps - a.fps || b.hdr - a.hdr).map(({q, fps, hdr, f}) => {
      const name = {4320:'8K', 2160:'4K', 1440:'2K', 1080:'Full HD', 720:'HD'}[q], tags = name ? [name] : [];
      if (fps === 60) tags.push(Math.round(f.fps || 60) + 'fps');
      if (hdr) tags.push('HDR');
      return {id: f.format_id, label: q + 'p', height: q, fps, hdr, vertical: !!f.width && f.width < f.height, tags,
        ext: f.ext === 'mp4' ? 'mp4' : 'webm', size: bytes(f) ? size(bytes(f) + audioSize) : null, kind: 'video',
        codec: {avc1:'H.264', vp09:'VP9', vp9:'VP9', av01:'AV1'}[f.vcodec.split('.')[0].toLowerCase()] || ''};
    });
    if (audios.length) opts.push({id:'audio', label:'Audio', height:0, tags:['M4A'], ext:'m4a', codec:'AAC', size:size(audioSize), kind:'audio'});
    return [...opts, MP3];
  }
  function describe(info, url) {
    const plat = platform(url);
    if (info._type === 'playlist' && isPlaylist(url)) return {playlist:true, platform:plat, title:info.title || 'Playlist', uploader:info.uploader || info.channel || '',
      entries:(info.entries || []).filter(Boolean).map(e => ({url:e.url || 'https://www.youtube.com/watch?v=' + e.id, title:e.title}))};
    if (info._type === 'playlist') info = (info.entries || []).find(Boolean) || info;
    let options;
    if (plat === 'youtube') options = youtubeOptions(info);
    else {
      const best = (info.formats || []).filter(f => f.height).sort((a, b) => b.height - a.height || (b.tbr || 0) - (a.tbr || 0))[0];
      const q = best ? Math.min(best.height, best.width || best.height) : 0;
      options = [{id:'best', label:q ? q + 'p' : 'Best', height:q, tags:['Best quality'], ext:'mp4', codec:'', size:null, kind:'video'}, MP3];
      if ((info.formats || []).length && info.formats.every(f => f.acodec === 'none')) options.pop();   // silent video
    }
    return {playlist:false, platform:plat, title:info.title || (info.description || '').slice(0, 80) || 'Video', uploader:info.uploader || info.channel || '',
      duration:info.duration, thumbnail:info.thumbnail, views:info.view_count, upload_date:info.upload_date, url:info.webpage_url || url, options};
  }
  function formatFor(j) {                       // same rules as build_format in app.py
    if (j.id === 'mp3') return {format:'bestaudio/best', mp3:true};
    if (j.id === 'audio') return {format:'bestaudio[ext=m4a]/bestaudio'};
    if (j.id === 'best') return {format:'bv*+ba/b', merge:'mp4'};
    const a = j.ext === 'mp4' ? 'bestaudio[ext=m4a]' : 'bestaudio[ext=webm]', dim = j.vertical ? 'width' : 'height', fps = (j.fps || 30) >= 48 ? '[fps>=48]' : '';
    return {format:`${j.id}+${a}/${j.id}+ba/bv*[${dim}=${j.height}]${fps}+ba/bv*[${dim}<=${j.height}]+ba/bv*+ba/b`, merge:j.ext};
  }

  /* ---------- jobs + library kept in the page (website and Android) ---------- */
  const jobs = new Map();
  const settings = () => ({folder: Native ? 'Downloads/VideoSaver' : "your browser's downloads", parallel: 2, quality_in_name: true, ...read('vs-settings', {})});
  const history = () => read('vs-history', []);
  const pub = j => { const {spec, abort, ...rest} = j; return rest; };

  function startJob(spec) {
    const id = 'j' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
    jobs.set(id, {id, spec, title:spec.title, platform:spec.platform, uploader:spec.uploader, label:spec.label, tags:spec.tags || [], thumb:spec.thumb,
      status:'queued', percent:0, created:Date.now() / 1000});
    pump(); return id;
  }
  function pump() {
    const all = [...jobs.values()], max = Native ? settings().parallel : Math.min(2, settings().parallel);
    let free = max - all.filter(j => j.status === 'downloading' || j.status === 'processing').length;
    for (const j of all.filter(j => j.status === 'queued').sort((a, b) => a.created - b.created)) { if (free-- <= 0) break; run(j); }
  }
  async function run(j) {
    j.status = 'downloading';
    try {
      const out = Native ? await runNative(j) : await runHosted(j);
      if (j.cancelled) throw fail('Cancelled');
      Object.assign(j, {status:'done', percent:100, size:size(out.bytes), history_id:j.id});
      const s = j.spec;
      write('vs-history', [{id:j.id, title:s.title, uploader:s.uploader || '', platform:s.platform, url:s.url, label:s.label, tags:s.tags || [], thumb:s.thumb,
        has_thumb:!!s.thumb, size:size(out.bytes), bytes:out.bytes, duration:s.duration, date:new Date().toISOString(), kind:s.kind || 'video', ext:s.ext,
        uri:out.uri || null, exists:!!out.uri, remote:!Native}, ...history()].slice(0, 500));
    } catch (e) {
      if (j.cancelled) j.status = 'cancelled';
      else Object.assign(j, {status:'error', error:e.message, hint:e.hint});
    }
    j.finished = Date.now() / 1000; j.speed = j.speed_bps = j.eta = null; pump();
  }
  async function runHosted(j) {
    j.abort = new AbortController(); j.preparing = true;
    let r;
    try { r = await fetch('/api/stream', {method:'POST', signal:j.abort.signal, headers:{'Content-Type':'application/json'}, body:JSON.stringify(j.spec)}); }
    catch (e) { throw j.cancelled ? e : fail('The connection to the website was lost.', 'Check your internet and try again.'); }
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      throw fail(d.error || (r.status === 504 ? 'The website ran out of time on this video.' : `Server error (${r.status})`), d.hint || (r.status === 504 ? 'Pick a lower quality, or use the Android or PC app.' : undefined));
    }
    const total = +r.headers.get('X-File-Size') || 0, parts = [], reader = r.body.getReader(), t0 = Date.now();
    let got = 0; j.preparing = false;
    for (;;) {
      const {done, value} = await reader.read(); if (done) break;
      parts.push(value); got += value.length;
      const speed = got / Math.max(.3, (Date.now() - t0) / 1000);
      Object.assign(j, {percent:total ? Math.min(99, got / total * 100) : 50, downloaded:size(got), total:size(total), speed_bps:speed, speed:size(speed) + '/s', eta:total ? Math.round((total - got) / speed) : null});
    }
    if (total && got !== total) throw fail('The download stopped before it finished.', 'Try again, or pick a lower quality.');
    const name = decodeURIComponent((r.headers.get('Content-Disposition') || '').split("UTF-8''")[1] || 'video.' + j.spec.ext);
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob(parts, {type:r.headers.get('Content-Type') || 'application/octet-stream'})); a.download = name;
    document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 60000);
    return {bytes:got};
  }
  function runNative(j) {
    const s = j.spec, extra = (s.tags || []).filter(t => t === 'HDR' || /fps$/.test(t));
    const suffix = settings().quality_in_name && s.label ? ` [${[s.label, ...extra].join(' ').replace(/[^\w .+-]/g, '')}]` : '';
    return callNative('download', {url:s.url, suffix, ...formatFor(s)}, m => {
      if (m.processing) { j.status = 'processing'; j.percent = 99; }
      else { j.status = 'downloading'; j.percent = Math.max(0, Math.min(99, m.percent)); j.eta = m.eta > 0 ? m.eta : null; j.speed = m.speed || null; }
    }, j.id);
  }
  function cancel(j) {
    if (!['queued', 'downloading', 'processing'].includes(j.status)) return;
    j.cancelled = true;
    if (j.status === 'queued') { j.status = 'cancelled'; j.finished = Date.now() / 1000; }
    else if (Native) Native.cancel(j.id); else j.abort?.abort();
  }

  async function clientApi(path, o = {}) {
    const m = o.method || 'GET', [, , area, id, act] = path.split('?')[0].split('/');
    if (area === 'info') return Native ? describe(await callNative('info', {url:o.body.url, flat:isPlaylist(o.body.url)}), o.body.url) : http(path, o);
    if (area === 'health') return Native ? {native:true, ytdlp:Native.version(), settings:settings()} : {...hostedHealth, settings:settings()};
    if (area === 'download') return {job: startJob(o.body)};
    if (area === 'jobs') {
      if (!id) return [...jobs.values()].map(pub);
      if (id === 'clear') { for (const [k, j] of jobs) if (['done', 'error', 'cancelled'].includes(j.status)) jobs.delete(k); }
      else if (id === 'cancel-all') jobs.forEach(cancel);
      else { const j = jobs.get(id); if (j && act === 'cancel') cancel(j); if (j && act === 'retry') { jobs.delete(id); startJob(j.spec); } }
      return {ok:true};
    }
    if (area === 'history') {
      if (m !== 'DELETE') return history();
      const item = history().find(h => h.id === id);
      if (Native && item?.uri && path.endsWith('file=1')) Native.remove(item.uri);
      write('vs-history', id ? history().filter(h => h.id !== id) : []); return {ok:true};
    }
    if (area === 'settings') { write('vs-settings', {...read('vs-settings', {}), ...o.body}); pump(); return {settings:settings()}; }
    if (area === 'update' && Native) { const d = await callNative('update'); return {ok:true, output:d.message}; }
    throw fail('Not available here.');
  }

  let hostedHealth = null;
  const ready = Native ? Promise.resolve('native') : http('/api/health').then(h => { if (h.hosted) hostedHealth = h; return h.hosted ? 'hosted' : 'local'; }, () => 'local');
  ready.then(mode => { document.documentElement.dataset.mode = mode; });
  window.VS = {ready, native:Native, play: h => Native && Native.play(h.uri)};
  window.api = async (path, opts) => (await ready) === 'local' ? http(path, opts) : clientApi(path, opts);
  window.addEventListener('beforeunload', e => { if ([...jobs.values()].some(j => ['queued', 'downloading', 'processing'].includes(j.status))) e.preventDefault(); });
  if (!Native && 'serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
})();
