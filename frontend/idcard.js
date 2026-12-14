/* ID card: front and back photos placed on one A4 page, made on the phone. */
(function () {
  const CARD_W = 1011, CARD_H = 638;   // 85.6 x 54 mm at 300 DPI
  const PAGE_W = 2480, PAGE_H = 3508;  // A4 at 300 DPI

  // Draw one side into a w x h box. x/y are shifts as a fraction of the box.
  function drawSide(ctx, w, h, s) {
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, w, h);
    const sideways = s.turn % 180 !== 0;
    const iw = sideways ? s.img.height : s.img.width;
    const ih = sideways ? s.img.width : s.img.height;
    const k = Math.max(w / iw, h / ih) * s.zoom;
    ctx.save();
    ctx.translate(w / 2 + s.x * w, h / 2 + s.y * h);
    ctx.rotate(s.turn * Math.PI / 180);
    ctx.drawImage(s.img, -s.img.width * k / 2, -s.img.height * k / 2, s.img.width * k, s.img.height * k);
    ctx.restore();
  }

  // A one-page A4 PDF holding one JPEG, so the card prints at its real size.
  function jpegToPdf(jpeg) {
    const enc = new TextEncoder();
    const parts = [], offsets = [];
    let length = 0;
    const push = d => { const b = typeof d === 'string' ? enc.encode(d) : d; parts.push(b); length += b.length; };
    const obj = (n, ...body) => { offsets[n] = length; push(`${n} 0 obj\n`); body.forEach(push); push('\nendobj\n'); };
    const draw = 'q 595.28 0 0 841.89 0 0 cm /Im0 Do Q';
    push('%PDF-1.4\n');
    obj(1, '<< /Type /Catalog /Pages 2 0 R >>');
    obj(2, '<< /Type /Pages /Kids [3 0 R] /Count 1 >>');
    obj(3, '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595.28 841.89] /Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>');
    obj(4, `<< /Type /XObject /Subtype /Image /Width ${PAGE_W} /Height ${PAGE_H} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${jpeg.length} >>\nstream\n`, jpeg, '\nendstream');
    obj(5, `<< /Length ${draw.length} >>\nstream\n${draw}\nendstream`);
    const xref = length;
    push('xref\n0 6\n0000000000 65535 f \n');
    for (let n = 1; n <= 5; n++) push(String(offsets[n]).padStart(10, '0') + ' 00000 n \n');
    push(`trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF`);
    return new File(parts, 'ID-card.pdf', { type: 'application/pdf' });
  }

  async function makePage(sides) {
    const page = document.createElement('canvas');
    page.width = PAGE_W; page.height = PAGE_H;
    const ctx = page.getContext('2d');
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, PAGE_W, PAGE_H);
    sides.forEach((s, i) => {
      const card = document.createElement('canvas');
      card.width = CARD_W; card.height = CARD_H;
      drawSide(card.getContext('2d'), CARD_W, CARD_H, s);
      ctx.drawImage(card, (PAGE_W - CARD_W) / 2, 450 + i * (CARD_H + 236));
    });
    const blob = await new Promise(done => page.toBlob(done, 'image/jpeg', 0.9));
    return jpegToPdf(new Uint8Array(await blob.arrayBuffer()));
  }

  // Shrink big camera photos first so dragging stays smooth.
  async function loadPhoto(file) {
    const url = URL.createObjectURL(file);
    try {
      const img = new Image();
      img.src = url;
      await img.decode();
      const k = Math.min(1, 2000 / Math.max(img.naturalWidth, img.naturalHeight));
      const c = document.createElement('canvas');
      c.width = Math.round(img.naturalWidth * k); c.height = Math.round(img.naturalHeight * k);
      c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
      return c;
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  window.openIdCard = function (onDone) {
    const sides = [null, null];
    let step = 0, drag = null;

    const box = document.createElement('div');
    box.id = 'idcard-overlay';
    box.style.cssText = 'position:fixed;inset:0;z-index:1000;background:rgba(0,0,0,.6);display:flex;align-items:flex-start;justify-content:center;overflow:auto;padding:16px;';
    box.innerHTML = `
      <div class="card" style="width:100%;max-width:420px;margin:auto;">
        <div class="card-title" style="justify-content:space-between;">
          <span id="id-title"></span>
          <button type="button" class="btn btn-sm btn-secondary" id="id-close">✕ Close</button>
        </div>
        <div id="id-crop" style="display:none;">
          <canvas id="id-canvas" width="${CARD_W}" height="${CARD_H}" style="width:100%;touch-action:none;cursor:move;border:2px dashed var(--accent);border-radius:8px;"></canvas>
          <p style="font-size:12.5px;color:var(--grey-600);margin:6px 0;">Drag to move and zoom until the card fills the box.</p>
          <input type="range" id="id-zoom" min="0.5" max="5" step="0.01" aria-label="Zoom" style="width:100%;">
          <button type="button" class="btn btn-sm btn-secondary" id="id-turn">⟳ Rotate</button>
        </div>
        <input type="file" id="id-file" accept="image/*" style="display:none;">
        <div id="id-error" style="color:var(--red);font-size:13px;margin-top:8px;"></div>
        <button type="button" class="btn btn-secondary btn-block" id="id-pick" style="margin-top:10px;"></button>
        <button type="button" class="btn btn-primary btn-block" id="id-next" style="margin-top:8px;"></button>
      </div>`;
    document.body.appendChild(box);

    const el = id => box.querySelector('#' + id);
    const canvas = el('id-canvas');
    const paint = () => drawSide(canvas.getContext('2d'), CARD_W, CARD_H, sides[step]);
    const show = () => {
      const s = sides[step];
      el('id-title').textContent = step === 0 ? 'ID card: front side' : 'ID card: back side';
      el('id-pick').textContent = s ? 'Change photo' : (step === 0 ? '📷 Choose front photo' : '📷 Choose back photo');
      el('id-next').textContent = step === 0 ? 'Next: back side →' : '✓ Add to order';
      el('id-next').disabled = !s;
      el('id-crop').style.display = s ? 'block' : 'none';
      el('id-error').textContent = '';
      if (s) { el('id-zoom').value = s.zoom; paint(); }
    };

    el('id-close').onclick = () => box.remove();
    el('id-pick').onclick = () => el('id-file').click();
    el('id-file').onchange = async e => {
      const file = e.target.files[0];
      e.target.value = '';
      if (!file) return;
      try {
        sides[step] = { img: await loadPhoto(file), zoom: 1, x: 0, y: 0, turn: 0 };
        show();
      } catch (_) {
        el('id-error').textContent = 'Could not open that photo. Choose a JPG or PNG.';
      }
    };
    el('id-zoom').oninput = e => { sides[step].zoom = Number(e.target.value); paint(); };
    el('id-turn').onclick = () => { sides[step].turn = (sides[step].turn + 90) % 360; paint(); };
    canvas.onpointerdown = e => { drag = { x: e.clientX, y: e.clientY }; canvas.setPointerCapture(e.pointerId); };
    canvas.onpointerup = canvas.onpointercancel = () => { drag = null; };
    canvas.onpointermove = e => {
      if (!drag) return;
      sides[step].x += (e.clientX - drag.x) / canvas.clientWidth;
      sides[step].y += (e.clientY - drag.y) / canvas.clientHeight;
      drag = { x: e.clientX, y: e.clientY };
      paint();
    };
    el('id-next').onclick = async () => {
      if (step === 0) { step = 1; show(); return; }
      el('id-next').disabled = true;
      try {
        const file = await makePage(sides);
        box.remove();
        onDone(file);
      } catch (_) {
        el('id-next').disabled = false;
        el('id-error').textContent = 'Could not make the page. Please try again.';
      }
    };
    show();
  };
})();
