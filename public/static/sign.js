/* Signature pad: draw with finger or mouse, or type a name. Fills hidden fields "method" and "sig" for the form. */
(function () {
  document.querySelectorAll('.sigpad').forEach(function (pad) {
    var form = pad.closest('form'), method = form.querySelector('[name=method]'), sig = form.querySelector('[name=sig]');
    var canvas = pad.querySelector('canvas'), ctx = canvas.getContext('2d'), drawing = false, inked = false;
    var nameBox = form.querySelector('[name=name]'), typed = pad.querySelector('.sig-typed');
    function size() {
      var r = canvas.getBoundingClientRect(), ratio = window.devicePixelRatio || 1;
      canvas.width = r.width * ratio; canvas.height = r.height * ratio;
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0); ctx.lineWidth = 2.4; ctx.lineCap = 'round'; ctx.lineJoin = 'round'; ctx.strokeStyle = '#111';
      inked = false; sig.value = '';
    }
    function pos(e) { var r = canvas.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; }
    canvas.addEventListener('pointerdown', function (e) { drawing = true; canvas.setPointerCapture(e.pointerId); var p = pos(e); ctx.beginPath(); ctx.moveTo(p[0], p[1]); e.preventDefault(); });
    canvas.addEventListener('pointermove', function (e) { if (!drawing) return; var p = pos(e); ctx.lineTo(p[0], p[1]); ctx.stroke(); inked = true; e.preventDefault(); });
    function up() { if (!drawing) return; drawing = false; if (inked) { sig.value = canvas.toDataURL('image/png'); method.value = 'drawn'; } }
    canvas.addEventListener('pointerup', up); canvas.addEventListener('pointercancel', up);
    pad.querySelector('.sig-clear').addEventListener('click', function () { ctx.clearRect(0, 0, canvas.width, canvas.height); inked = false; sig.value = ''; });
    pad.querySelectorAll('.sig-tab').forEach(function (t) {
      t.addEventListener('click', function () {
        pad.querySelectorAll('.sig-tab').forEach(function (x) { x.classList.toggle('on', x === t); });
        var isType = t.dataset.mode === 'typed';
        pad.classList.toggle('typing', isType);
        method.value = isType ? 'typed' : 'drawn';
        if (isType) { sig.value = ''; typed.textContent = nameBox.value || 'Your name'; } else { size(); }
      });
    });
    nameBox.addEventListener('input', function () { typed.textContent = nameBox.value || 'Your name'; });
    method.value = 'drawn'; size(); window.addEventListener('resize', function () { if (!pad.classList.contains('typing')) size(); });
  });
})();
