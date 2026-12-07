// Wardline voice assistant.
// Tap the mic once and speak: words appear live, it stops by itself when you stop talking, answers out loud,
// then listens a few seconds for a follow-up. Actions (check in, discharge, book...) always wait for a yes.
(() => {
  const $ = id => document.getElementById(id);
  const fab = $('vfab'), panel = $('vpanel');
  if (!fab || !panel) return;
  const body = $('vbody'), hint = $('vhint'), status = $('vstatus'), live = $('vstatustext'), sub = $('vsub');
  const form = $('vtype'), input = $('vtext'), mic = $('vmic'), conv = $('vconv');
  const bars = [...status.querySelectorAll('.vp-meter i')];
  let SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const store = (k, v) => { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { return null; } };
  const SPEAKER = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 4.7a.7.7 0 0 0-1.2-.5L6.4 7.6A1.4 1.4 0 0 1 5.4 8H3a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2.4a1.4 1.4 0 0 1 1 .4l3.4 3.4a.7.7 0 0 0 1.2-.5Z"/><path d="M16 9a5 5 0 0 1 0 6"/></svg>';

  let lang = store('wl-voice-lang') || 'bn-BD';
  let followOn = store('wl-voice-follow') !== '0';
  let ctx = null, pending = null, busy = false, listening = false, followUp = false;
  let rec = null, recorder = null, stream = null, audioCtx = null, analyser = null, raf = 0, timers = [];

  const esc = t => String(t).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
  const clearTimers = () => { timers.forEach(clearTimeout); timers = []; };
  const later = (fn, ms) => timers.push(setTimeout(fn, ms));

  // ---------- panel, language, follow-up switch
  const open = () => { panel.hidden = false; fab.classList.add('on'); };
  const close = () => { stop(true); panel.hidden = true; fab.classList.remove('on'); if ('speechSynthesis' in window) speechSynthesis.cancel(); };
  $('vclose').addEventListener('click', close);
  $('vstop').addEventListener('click', () => stop(false));
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && !panel.hidden) close(); });
  const paintLang = () => panel.querySelectorAll('.vlang button').forEach(b => b.classList.toggle('on', b.dataset.lang === lang));
  panel.querySelectorAll('.vlang button').forEach(b => b.addEventListener('click', () => { lang = b.dataset.lang; store('wl-voice-lang', lang); paintLang(); }));
  const paintConv = () => { conv.setAttribute('aria-pressed', followOn); conv.textContent = followOn ? 'Follow-up on' : 'Follow-up off'; };
  conv.addEventListener('click', () => { followOn = !followOn; store('wl-voice-follow', followOn ? '1' : '0'); paintConv(); });
  paintLang(); paintConv();
  sub.textContent = 'Tap the mic and speak';

  const add = html => {
    const isErr = html.startsWith('<div class="va err">');
    if (isErr && body.lastElementChild && body.lastElementChild.outerHTML === html) return null;
    if (!isErr && hint && hint.isConnected) hint.remove();
    body.insertAdjacentHTML('beforeend', html); body.scrollTop = body.scrollHeight;
    return body.lastElementChild;
  };
  const showStatus = (on, text, recording) => {
    status.hidden = !on; if (text !== undefined) live.textContent = text;
    status.classList.toggle('rec', !!recording);
    fab.classList.toggle('rec', !!recording); mic.classList.toggle('rec', !!recording);
  };

  // ---------- a short tone and a buzz so you know it heard the tap
  const beep = (f, ms = 70) => {
    try {
      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      const o = audioCtx.createOscillator(), g = audioCtx.createGain();
      o.frequency.value = f; g.gain.value = 0.06; o.connect(g); g.connect(audioCtx.destination);
      o.start(); g.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + ms / 1000); o.stop(audioCtx.currentTime + ms / 1000);
    } catch (e) {}
  };

  // ---------- mic level meter (and silence detection when recording for Whisper)
  const startMeter = async onLevel => {
    try { stream = await navigator.mediaDevices.getUserMedia({audio: {echoCancellation: true, noiseSuppression: true}}); }
    catch (e) { return false; }
    try {
      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      const src = audioCtx.createMediaStreamSource(stream);
      analyser = audioCtx.createAnalyser(); analyser.fftSize = 512; src.connect(analyser);
      const data = new Uint8Array(analyser.fftSize);
      const tick = () => {
        analyser.getByteTimeDomainData(data);
        let sum = 0; for (const v of data) { const x = (v - 128) / 128; sum += x * x; }
        const level = Math.min(1, Math.sqrt(sum / data.length) * 6);
        bars.forEach((b, i) => { const k = 0.35 + 0.65 * Math.abs(Math.sin((i + 1) * 1.3 + performance.now() / 180)); b.style.height = (14 + level * 86 * k) + '%'; });
        if (onLevel) onLevel(level);
        raf = requestAnimationFrame(tick);
      };
      tick();
    } catch (e) {}
    return true;
  };
  const stopMeter = () => {
    cancelAnimationFrame(raf); raf = 0;
    if (stream) { stream.getTracks().forEach(t => t.stop()); stream = null; }
    bars.forEach(b => b.style.height = '');
  };

  // ---------- listening: live browser speech recognition when there is one, otherwise record for Whisper
  const start = async (asFollowUp = false) => {
    if (listening || busy) return;
    open(); clearTimers();
    if ('speechSynthesis' in window) speechSynthesis.cancel();
    followUp = asFollowUp; listening = true;
    if (!asFollowUp) { beep(880); if (navigator.vibrate) navigator.vibrate(15); }
    showStatus(true, asFollowUp ? 'Listening for a follow-up…' : 'Listening…', true);
    return SR ? startRecognition() : startRecording();
  };

  const startRecognition = () => {
    let finalText = '', heardAny = false;
    rec = new SR();
    rec.lang = lang; rec.interimResults = true; rec.continuous = false; rec.maxAlternatives = 1;
    rec.onresult = e => {
      let interim = '';
      for (let i = e.resultIndex; i < e.results.length; i++) {
        if (e.results[i].isFinal) finalText += e.results[i][0].transcript; else interim += e.results[i][0].transcript;
      }
      heardAny = true; clearTimers(); later(() => { if (rec) rec.stop(); }, 15000);
      live.textContent = (finalText + ' ' + interim).trim() || 'Listening…';
    };
    let fellBack = false;
    rec.onerror = e => {
      if (e.error === 'not-allowed' || e.error === 'service-not-allowed') {
        add('<div class="va err">Microphone blocked. Allow the mic for this site in the browser settings, or type below.</div>');
      } else if (e.error === 'network' || e.error === 'language-not-supported') {
        fellBack = true;
      }
    };
    rec.onend = () => {
      const text = finalText.trim();
      rec = null; listening = false; stopMeter(); showStatus(false);
      if (fellBack && !text) {   // live speech service not reachable: record and send to Whisper from now on
        SR = null; add('<div class="va err">Live captions aren\'t available here, so I\'ll record instead. Tap the mic again.</div>'); return;
      }
      if (text) { beep(660); send({text}, null, text); }
      else if (!followUp && !heardAny) add('<div class="va err">I didn\'t hear anything. Tap the mic and speak a little louder.</div>');
    };
    try { rec.start(); } catch (e) { listening = false; showStatus(false); return; }
    startMeter();
    later(() => { if (rec && !heardAny) rec.stop(); }, followUp ? 5000 : 8000);   // nobody spoke
  };

  const startRecording = async () => {
    if (!(navigator.mediaDevices && window.MediaRecorder)) {
      listening = false; showStatus(false);
      add('<div class="va err">This browser cannot record. Type your question below.</div>'); input.focus(); return;
    }
    let spoke = false, quietSince = 0;
    const ok = await startMeter(level => {
      if (!recorder) return;
      const now = performance.now();
      if (level > 0.12) { spoke = true; quietSince = 0; live.textContent = 'Hearing you…'; }
      else if (spoke) { quietSince = quietSince || now; if (now - quietSince > 1100) finishRecording(); }   // they stopped talking
    });
    if (!ok) { listening = false; showStatus(false); add('<div class="va err">Microphone blocked. Allow the mic for this site, or type below.</div>'); return; }
    const type = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg'].find(t => MediaRecorder.isTypeSupported(t)) || '';
    const chunks = [];
    recorder = new MediaRecorder(stream, type ? {mimeType: type} : undefined);
    recorder.ondataavailable = e => e.data.size && chunks.push(e.data);
    recorder.onstop = () => {
      const mime = recorder.mimeType || 'audio/webm', cancelled = recorder._cancel;
      recorder = null; listening = false; stopMeter(); showStatus(false);
      if (cancelled || !spoke) { if (!followUp && !cancelled) add('<div class="va err">I didn\'t hear anything. Tap the mic and try again.</div>'); return; }
      beep(660);
      const fd = new FormData();
      fd.append('audio', new Blob(chunks, {type: mime}), 'voice.' + (mime.includes('mp4') ? 'mp4' : mime.includes('ogg') ? 'ogg' : 'webm'));
      send(fd, null, null);
    };
    recorder.start(250);
    later(() => { if (recorder && !spoke) { recorder._cancel = true; recorder.stop(); } }, followUp ? 5000 : 7000);
    later(() => finishRecording(), 15000);
  };
  const finishRecording = () => { if (recorder && recorder.state !== 'inactive') recorder.stop(); };

  const stop = cancel => {
    clearTimers();
    if (rec) { try { cancel ? rec.abort() : rec.stop(); } catch (e) {} }
    if (recorder && recorder.state !== 'inactive') { recorder._cancel = !!cancel; recorder.stop(); }
    if (cancel) { listening = false; stopMeter(); showStatus(false); }
  };

  // ---------- speaking the answer
  const voiceFor = l => {
    const vs = speechSynthesis.getVoices();
    return l === 'bn' ? vs.find(v => /^bn/i.test(v.lang)) : (vs.find(v => /^en-(IN|GB|US)/i.test(v.lang)) || vs.find(v => /^en/i.test(v.lang)));
  };
  if ('speechSynthesis' in window) speechSynthesis.getVoices();
  const say = (text, l, then) => {
    if (!('speechSynthesis' in window)) { if (then) setTimeout(then, 600); return false; }
    speechSynthesis.cancel();
    const v = voiceFor(l);
    if (!v && l === 'bn') { if (then) setTimeout(then, 1500); return false; }
    const u = new SpeechSynthesisUtterance(text.replace(/·/g, ','));
    if (v) { u.voice = v; u.lang = v.lang; }
    u.rate = l === 'bn' ? 0.98 : 1.05;
    let done = false;
    const fin = () => { if (!done) { done = true; if (then) then(); } };
    u.onend = fin; u.onerror = fin;
    setTimeout(fin, Math.min(15000, 1500 + text.length * 90));   // some browsers never fire onend
    speechSynthesis.speak(u);
    return true;
  };
  const listenAgain = () => { if (followOn && !panel.hidden && !busy && !listening && !document.hidden) start(true); };

  // ---------- asking and answering
  const YES = /^\s*(?:(?:yes|yeah|yep|ok|okay|haan|ha|hya|ji|koro|confirm|sure|do it)\b|হ্যাঁ|হ্যা|হা|জি|করো|করে দাও|ঠিক আছে)/i;
  const NO = /^\s*(?:(?:no|nope|na|cancel|thak|stop|baad)\b|না|থাক|বাদ|ক্যান্সেল)/i;

  // payload: {text} or FormData with audio. shown: text to put in the "you said" bubble now (null = wait for the server)
  const send = async (payload, typed, spoken) => {
    if (busy) return;
    const text = payload instanceof FormData ? null : payload.text;
    if (pending && text && (YES.test(text) || NO.test(text))) { add(`<div class="vq">${esc(text)}</div>`); return confirm(YES.test(text), false); }
    busy = true;
    const fd = payload instanceof FormData ? payload : new FormData();
    if (text) fd.append('text', text);
    if (ctx) fd.append('prev', JSON.stringify(ctx));
    fd.append('page', location.pathname);
    const shown = typed || spoken;
    if (shown) add(`<div class="vq">${esc(shown)}</div>`);
    showStatus(true, 'Thinking…', false);
    let d;
    try { d = await (await fetch('/voice', {method: 'POST', body: fd})).json(); }
    catch (e) { busy = false; showStatus(false); add('<div class="va err">Could not reach the server. Check the connection.</div>'); return; }
    busy = false; showStatus(false);
    if (d.error) { add(`<div class="va err">${esc(d.error)}</div>`); return; }
    if (!shown) add(`<div class="vq">${esc(d.heard)}</div>`);
    if (d.heard && pending && (YES.test(d.heard) || NO.test(d.heard))) return confirm(YES.test(d.heard), false);
    ctx = d.ctx || ctx;
    render(d);
  };

  const render = d => {
    const chips = (d.chips || []).map(c => `<span class="vchip">${esc(c)}</span>`).join('');
    const asks = (d.ask || []).map(([label, q]) => `<button type="button" class="vchip ask" data-ask="${esc(q)}">${esc(label)}</button>`).join('');
    const detail = (d.detail || []).map(l => `<div class="vdetail">${esc(l)}</div>`).join('');
    const box = add(`<div class="va ${d.command === 'clinical' ? 'stop' : ''} ${d.confirm ? 'ask-yes' : ''}" lang="${d.lang === 'bn' ? 'bn' : 'en'}">
      <div class="va-meta"><span>${d.confirm ? 'Needs your yes' : (d.source === 'ai' ? 'Understood by AI' : 'Understood instantly')} · from the database</span>
        <button type="button" class="va-say" aria-label="Say again">${SPEAKER}</button></div>
      <p>${esc(d.text)}</p>${chips || asks ? `<div class="vchips">${chips}${asks}</div>` : ''}${detail}
      ${d.confirm ? `<div class="va-confirm">${d.confirm.tap ? '<span class="va-tap">Tap to confirm</span>' : ''}<button type="button" class="btn small go" data-yes="1">Yes, do it</button><button type="button" class="btn small quiet" data-yes="0">No</button></div>` : ''}
      ${d.link && !d.go && !d.do ? `<a class="btn small" href="${esc(d.link)}">Open the page</a>` : ''}</div>`);
    box.querySelector('.va-say').addEventListener('click', () => say(d.text, d.lang));
    pending = d.confirm ? {...d.confirm, lang: d.lang} : null;
    box.querySelectorAll('[data-yes]').forEach(b => b.addEventListener('click', () => confirm(b.dataset.yes === '1', true)));
    if (d.do) applyFilter(d.do);
    const leaving = (d.go && d.link) || (d.do && location.pathname !== d.do.path);
    say(d.text, d.lang, leaving || (d.confirm && d.confirm.tap) ? null : listenAgain);
    if (d.go && d.link) setTimeout(() => { location.href = d.link; }, 900);
  };

  const confirm = async (yes, tapped) => {
    if (!pending) return;
    if (yes && pending.tap && !tapped) {   // money and approvals: a spoken yes is not enough
      const bn = pending.lang === 'bn';
      const m = bn ? 'এটার জন্য স্ক্রিনে Yes ট্যাপ করুন।' : 'For this one, please tap Yes on the screen.';
      add(`<div class="va" lang="${bn ? 'bn' : 'en'}"><p>${esc(m)}</p></div>`); say(m, bn ? 'bn' : 'en'); return;
    }
    const p = pending; pending = null;
    body.querySelectorAll('.va-confirm').forEach(x => x.remove());
    busy = true; showStatus(true, yes ? 'Doing it…' : 'Cancelling…', false);
    let d;
    try { d = await (await fetch('/voice/confirm', {method: 'POST', body: new URLSearchParams({id: p.id, yes: yes ? '1' : '0', via: tapped ? 'tap' : 'voice'})})).json(); }
    catch (e) { d = {text: 'Could not reach the server. Nothing was changed.', lang: 'en'}; }
    busy = false; showStatus(false);
    const box = add(`<div class="va ${d.done ? 'ok' : ''}" lang="${d.lang === 'bn' ? 'bn' : 'en'}"><p>${esc(d.text)}</p>${d.reload ? '<button type="button" class="btn small" data-reload>Refresh this page</button>' : ''}</div>`);
    const r = box && box.querySelector('[data-reload]'); if (r) r.addEventListener('click', () => location.reload());
    if (d.link && d.done) box.insertAdjacentHTML('beforeend', `<a class="btn small" href="${esc(d.link)}">Open</a>`);
    say(d.text, d.lang, listenAgain);
  };

  // filter the page you're on, or go to the page that has the list
  const applyFilter = d => {
    if (location.pathname === d.path) {
      if (d.filter === 'gaps') { const g = document.getElementById('gaps'); if (g) g.scrollIntoView({behavior: 'smooth'}); return; }
      const b = document.querySelector(`.bed-filters [data-filter="${d.filter}"], .bed-filters [data-status="${d.filter}"], [data-status="${d.filter}"]`);
      if (b) { b.click(); b.scrollIntoView({block: 'nearest', behavior: 'smooth'}); return; }
    }
    setTimeout(() => { location.href = d.url; }, 900);
  };

  form.addEventListener('submit', e => {
    e.preventDefault();
    const t = input.value.trim(); if (!t) { input.focus(); return; }
    input.value = ''; stop(true); send({text: t}, t);
  });
  panel.addEventListener('click', e => {
    const b = e.target.closest('[data-ask]'); if (!b) return;
    stop(true); send({text: b.dataset.ask}, b.dataset.ask);
  });

  // tap to start (it stops when you stop talking); tap again to send right away; holding also works
  [fab, mic].forEach(btn => {
    let downAt = 0;
    btn.addEventListener('pointerdown', e => {
      e.preventDefault();
      if (listening) { stop(false); return; }
      downAt = Date.now(); start(false);
    });
    btn.addEventListener('pointerup', () => { if (listening && downAt && Date.now() - downAt > 700) stop(false); downAt = 0; });
    btn.addEventListener('pointerleave', () => { downAt = 0; });
    btn.addEventListener('contextmenu', e => e.preventDefault());
    btn.addEventListener('keydown', e => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); listening ? stop(false) : start(false); } });
  });
})();
