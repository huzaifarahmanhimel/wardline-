// Wardline voice assistant: hold the mic, speak, hear the answer. Typing works too.
(() => {
  const fab = document.getElementById('vfab'), panel = document.getElementById('vpanel');
  if (!fab || !panel) return;
  const body = document.getElementById('vbody'), hint = document.getElementById('vhint');
  const status = document.getElementById('vstatus'), statusText = document.getElementById('vstatustext');
  const form = document.getElementById('vtype'), input = document.getElementById('vtext'), mic = document.getElementById('vmic');
  const MAX_MS = 20000;
  const SPEAKER = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 4.7a.7.7 0 0 0-1.2-.5L6.4 7.6A1.4 1.4 0 0 1 5.4 8H3a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2.4a1.4 1.4 0 0 1 1 .4l3.4 3.4a.7.7 0 0 0 1.2-.5Z"/><path d="M16 9a5 5 0 0 1 0 6"/></svg>';
  let rec = null, chunks = [], stream = null, startedAt = 0, timer = null, busy = false, warnedVoice = false;

  const esc = t => String(t).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
  const open = () => { panel.hidden = false; fab.classList.add('on'); };
  const close = () => { panel.hidden = true; fab.classList.remove('on'); stopRec(true); speechSynthesis && speechSynthesis.cancel(); };
  document.getElementById('vclose').addEventListener('click', close);
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && !panel.hidden) close(); });

  const setStatus = (on, text) => { status.hidden = !on; if (text) statusText.textContent = text; status.classList.toggle('rec', text === 'Listening'); };
  const add = html => {
    const isErr = html.startsWith('<div class="va err">');
    if (isErr && body.lastElementChild && body.lastElementChild.outerHTML === html) return;   // same error twice in a row
    if (!isErr && hint && hint.isConnected) hint.remove();
    body.insertAdjacentHTML('beforeend', html); body.scrollTop = body.scrollHeight;
  };

  // ---------- speaking the answer
  const voiceFor = lang => {
    const vs = speechSynthesis.getVoices();
    return lang === 'bn' ? vs.find(v => /^bn/i.test(v.lang)) : (vs.find(v => /^en-(IN|GB|US)/i.test(v.lang)) || vs.find(v => /^en/i.test(v.lang)));
  };
  if ('speechSynthesis' in window) speechSynthesis.getVoices();
  const say = (text, lang) => {
    if (!('speechSynthesis' in window)) return false;
    speechSynthesis.cancel();
    const v = voiceFor(lang);
    if (!v && lang === 'bn') return false;
    const u = new SpeechSynthesisUtterance(text.replace(/·/g, ','));
    if (v) { u.voice = v; u.lang = v.lang; } else u.lang = lang === 'bn' ? 'bn-BD' : 'en-IN';
    u.rate = lang === 'bn' ? 0.95 : 1;
    speechSynthesis.speak(u);
    return true;
  };

  // ---------- asking
  const ask = async (fd, typed) => {
    if (busy) return;
    busy = true;
    if (typed) add(`<div class="vq">${esc(typed)}</div>`);
    setStatus(true, typed ? 'Thinking' : 'Hearing you');
    try {
      const r = await fetch('/voice', {method: 'POST', body: fd});
      const d = await r.json();
      if (d.error) { add(`<div class="va err">${esc(d.error)}</div>`); return; }
      if (!typed) add(`<div class="vq">${esc(d.heard)}</div>`);
      const chips = (d.chips || []).map(c => `<span class="vchip">${esc(c)}</span>`).join('');
      const asks = (d.ask || []).map(([label, q]) => `<button type="button" class="vchip ask" data-ask="${esc(q)}">${esc(label)}</button>`).join('');
      const detail = (d.detail || []).map(l => `<div class="vdetail">${esc(l)}</div>`).join('');
      const spoke = say(d.text, d.lang);
      let note = '';
      if (!spoke && d.lang === 'bn' && !warnedVoice) { note = '<div class="vnote">This device has no Bangla voice, so the answer is shown as text.</div>'; warnedVoice = true; }
      add(`<div class="va ${d.command === 'clinical' ? 'stop' : ''}" lang="${d.lang === 'bn' ? 'bn' : 'en'}">
        <div class="va-meta"><span>${d.source === 'ai' ? 'Understood by AI' : 'Understood by keyword rules'} · numbers from the database</span>
          <button type="button" class="va-say" aria-label="Say again">${SPEAKER}</button></div>
        <p>${esc(d.text)}</p>${chips || asks ? `<div class="vchips">${chips}${asks}</div>` : ''}${detail}
        ${d.link && !d.go ? `<a class="btn small" href="${esc(d.link)}">Open the page</a>` : ''}${note}</div>`);
      const last = body.lastElementChild;
      last.querySelector('.va-say').addEventListener('click', () => say(d.text, d.lang));
      if (d.go && d.link) setTimeout(() => { location.href = d.link; }, 900);
      if (d.command === 'run_agent') setTimeout(() => { if (panel.hidden) return; last.insertAdjacentHTML('beforeend', '<a class="btn small" href="">Refresh this page</a>'); }, 200);
    } catch (e) {
      add('<div class="va err">Could not reach the server. Check the connection and try again.</div>');
    } finally { busy = false; setStatus(false); }
  };

  form.addEventListener('submit', e => {
    e.preventDefault();
    const t = input.value.trim(); if (!t) { input.focus(); return; }
    input.value = ''; const fd = new FormData(); fd.append('text', t); ask(fd, t);
  });
  panel.addEventListener('click', e => {
    const b = e.target.closest('[data-ask]'); if (!b) return;
    const fd = new FormData(); fd.append('text', b.dataset.ask); ask(fd, b.dataset.ask);
  });

  // ---------- recording: hold to talk, or tap to start and tap to stop
  const canRecord = !!(navigator.mediaDevices && window.MediaRecorder);
  const startRec = async () => {
    if (rec || busy) return;
    open();
    if (!canRecord) { add('<div class="va err">This browser cannot record audio. Type your question instead.</div>'); input.focus(); return; }
    try {
      stream = await navigator.mediaDevices.getUserMedia({audio: true});
    } catch (e) {
      add('<div class="va err">Microphone blocked. Allow the mic for this site in the browser, or type your question.</div>'); return;
    }
    const type = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg'].find(t => MediaRecorder.isTypeSupported(t)) || '';
    rec = new MediaRecorder(stream, type ? {mimeType: type} : undefined);
    chunks = [];
    rec.ondataavailable = e => e.data.size && chunks.push(e.data);
    rec.onstop = () => {
      stream.getTracks().forEach(t => t.stop());
      const cancelled = rec._cancel; const mime = rec.mimeType || 'audio/webm'; rec = null;
      fab.classList.remove('rec'); mic.classList.remove('rec');
      if (cancelled) { setStatus(false); return; }
      if (Date.now() - startedAt < 500) { setStatus(false); add('<div class="va err">Hold the mic a little longer while you speak.</div>'); return; }
      const blob = new Blob(chunks, {type: mime});
      const fd = new FormData(); fd.append('audio', blob, 'voice.' + (mime.includes('mp4') ? 'mp4' : mime.includes('ogg') ? 'ogg' : 'webm'));
      ask(fd, null);
    };
    rec.start(); startedAt = Date.now();
    fab.classList.add('rec'); mic.classList.add('rec'); setStatus(true, 'Listening');
    if (navigator.vibrate) navigator.vibrate(20);
    clearTimeout(timer); timer = setTimeout(() => stopRec(false), MAX_MS);
  };
  const stopRec = cancel => { clearTimeout(timer); if (rec && rec.state !== 'inactive') { rec._cancel = !!cancel; rec.stop(); } };

  [fab, mic].forEach(btn => {
    let downAt = 0, holding = false;
    btn.addEventListener('pointerdown', e => {
      e.preventDefault();
      if (rec) { stopRec(false); holding = false; return; }   // tap again to stop
      downAt = Date.now(); holding = true; startRec();
    });
    const up = () => {
      if (!holding) return; holding = false;
      if (Date.now() - downAt > 350) stopRec(false);          // held: release sends
      // a quick tap keeps recording until the next tap
    };
    btn.addEventListener('pointerup', up);
    btn.addEventListener('pointerleave', up);
    btn.addEventListener('contextmenu', e => e.preventDefault());
    btn.addEventListener('keydown', e => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); rec ? stopRec(false) : startRec(); } });
  });
})();
