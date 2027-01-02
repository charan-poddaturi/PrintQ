/* One-time move of saved settings from the old product name to Varna (keeps people signed in, keeps drafts). */
(function () {
  try {
    var ls = window.localStorage, keys = [], i;
    for (i = 0; i < ls.length; i++) keys.push(ls.key(i));
    keys.forEach(function (k) {
      var nk = k.indexOf('printq_') === 0 ? 'varna_' + k.slice(7) : (k === 'pq_lang' ? 'varna_lang' : null);
      if (!nk) return;
      try {
        if (ls.getItem(nk) === null) ls.setItem(nk, ls.getItem(k));
        ls.removeItem(k);
      } catch (_) {}
    });
  } catch (_) {}
})();

const API = '';

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function apiFetch(url, opts = {}) {
  const headers = Object.assign(
    { 'Content-Type': 'application/json', 'X-Requested-With': 'Varna' },
    opts.headers || {},
  );
  return fetch(url, Object.assign({ credentials: 'same-origin' }, opts, { headers }));
}

function fmt(n) {
  return typeof n === 'number' ? '₹' + n.toFixed(2) : '—';
}

function rupees(n) {
  const x = Number(n || 0);
  return '₹' + (Number.isInteger(x) ? String(x) : x.toFixed(2));
}

// ---- fee and commission link ----
// One simple rule so you can bargain on the spot: each Rs 100 off the setup fee adds 0.25 percentage points of
// commission (and the other way round). Rs 2,000 = 5%, Rs 1,000 = 7.5%, Rs 0 = 10%, Rs 4,000 = 0%.
const LINK_TOTAL = 4000;
function feeToCommission(fee) {
  const pct = (LINK_TOTAL - Math.max(0, Number(fee || 0))) / 400;
  return Math.min(50, Math.max(0, Math.round(pct * 100) / 100));
}
function commissionToFee(pct) {
  const fee = LINK_TOTAL - 400 * Number(pct || 0);
  return Math.max(0, Math.round(fee / 10) * 10);
}
// ---- end of fee and commission link ----

function fmtDate(s) {
  if (!s) return '—';
  return new Date(s).toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: 'numeric' });
}

async function doLogin() {
  const email = document.getElementById('loginEmail').value.trim();
  const pwd   = document.getElementById('loginPwd').value;
  document.getElementById('loginErr').style.display = 'none';
  try {
    const r = await apiFetch(`${API}/api/admin/login`, {
      method: 'POST',
      body: JSON.stringify({ email, password: pwd }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || 'Invalid credentials');
    }
    localStorage.removeItem('varna_admin_token');
    showApp();
  } catch (e) {
    const el = document.getElementById('loginErr');
    el.textContent = e.message;
    el.style.display = 'block';
  }
}

async function logout() {
  localStorage.removeItem('varna_admin_token');
  try { await apiFetch(`${API}/api/admin/logout`, { method: 'POST' }); } catch (_) {}
  document.getElementById('app').style.display = 'none';
  document.getElementById('loginWrap').style.display = 'flex';
}

// ---- attention list ----
// What is waiting for the admin, as plain sentences. Pure functions: a test runs them with node.
function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
function asCount(n) { n = Number(n); return Number.isFinite(n) && n > 0 ? Math.floor(n) : 0; }
function attentionItems(c) {
  const signups = asCount(c.signups), wd = asCount(c.riderWd), apps = asCount(c.riderApps);
  const fees = asCount(c.unpaidFees), shops = asCount(c.pendingShops);
  const items = [];
  if (signups) items.push({ view: 'signups', text: plural(signups, 'new shop signup', 'new shop signups') + ' to approve' });
  if (wd) items.push({ view: 'riders', text: plural(wd, 'rider withdrawal', 'rider withdrawals') + ' to pay' });
  if (apps) items.push({ view: 'riders', text: plural(apps, 'rider', 'riders') + ' waiting for approval' });
  if (fees) items.push({ view: 'shops', text: fees === 1 ? '1 shop has not paid the setup fee' : fees + ' shops have not paid the setup fee' });
  if (shops) items.push({ view: 'money', text: '\u20b9' + Number(c.pendingAmount || 0).toFixed(2) + ' commission to collect from ' + plural(shops, 'shop', 'shops') });
  return items;
}
function navBadges(c) {
  return { signups: asCount(c.signups), riders: asCount(c.riderApps) + asCount(c.riderWd), money: asCount(c.pendingShops) };
}
// ---- end of attention list ----

// Numbers the loaders report; the Overview list and the menu badges are drawn from them.
const counts = { signups: 0, riderApps: 0, riderWd: 0, unpaidFees: 0, pendingShops: 0, pendingAmount: 0 };
const loadState = {};   // 'ok' or 'fail' per loader, so "nothing waiting" is never shown before the numbers arrive

function reported(name, ok) {
  loadState[name] = ok ? 'ok' : 'fail';
  refreshOverview();
}

function refreshOverview() {
  const list = document.getElementById('attnList');
  if (list) {
    const items = attentionItems(counts);
    const states = ['signups', 'riders', 'shops', 'money'].map(k => loadState[k]);
    const failed = states.includes('fail');
    const pendingLoad = states.includes(undefined);
    let html = items.map(i =>
      `<button type="button" class="attn-item" data-go="${esc(i.view)}"><span>${esc(i.text)}</span><span class="go" aria-hidden="true">\u203a</span></button>`).join('');
    if (!items.length && pendingLoad && !failed) html = '<div style="color:var(--faint);font-size:.85rem">Loading\u2026</div>';
    else if (!items.length && !failed) html = '<div class="attn-clear"><span aria-hidden="true">\u2713</span> Nothing is waiting for you.</div>';
    if (failed) html += '<div class="hint">Some numbers could not be loaded. Tap Refresh to try again.</div>';
    list.innerHTML = html;
  }
  const b = navBadges(counts);
  Object.keys(b).forEach(k => {
    const el = document.getElementById('badge-' + k);
    if (!el) return;
    el.textContent = b[k] > 99 ? '99+' : String(b[k]);
    el.classList.toggle('on', b[k] > 0);
  });
}

// One section at a time, chosen by the address (#shops), so Back, reload and a shared link all land in the right place.
const VIEWS = ['overview', 'shops', 'signups', 'money', 'riders', 'account'];

function showView(name, opts = {}) {
  if (!VIEWS.includes(name)) name = 'overview';
  document.querySelectorAll('.view').forEach(v => v.classList.toggle('active', v.dataset.view === name));
  document.querySelectorAll('.nav-item').forEach(a => {
    if (a.dataset.view === name) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  });
  if (opts.updateHash !== false && location.hash !== '#' + name) history.replaceState(null, '', '#' + name);
  if (!opts.keepScroll) window.scrollTo(0, 0);
  const active = document.querySelector('.nav-item[aria-current="page"]');
  if (active && active.scrollIntoView) active.scrollIntoView({ block: 'nearest', inline: 'center' });
  document.title = (name === 'overview' ? '' : name.charAt(0).toUpperCase() + name.slice(1) + ' \u2014 ') + 'Varna \u2014 Platform Admin';
}

function currentViewFromHash() {
  const h = (location.hash || '').replace('#', '');
  return VIEWS.includes(h) ? h : 'overview';
}

function setCreateOpen(open) {
  const card = document.getElementById('createCard');
  const btn = document.getElementById('btnToggleCreate');
  if (!card || !btn) return;
  card.hidden = !open;
  btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  btn.textContent = open ? 'Close' : '+ New shop';
  if (open) { const n = document.getElementById('shopName'); if (n) n.focus({ preventScroll: true }); }
}

function refreshAll() {
  loadSignups();
  loadRiders();
  loadShops();
  loadCommission();
}

function showApp() {
  document.getElementById('loginWrap').style.display = 'none';
  document.getElementById('app').style.display = 'flex';
  document.getElementById('app').style.flexDirection = 'column';
  showView(currentViewFromHash(), { updateHash: false, keepScroll: true });
  loadSignups();
  loadRiders();
  loadPlatform();
  loadShops();
  loadCommission();
}

function autoSlug() {
  const name = document.getElementById('shopName').value;
  const slug = name
    .toLowerCase()
    .replace(/[^a-z0-9\s-]/g, '')
    .trim()
    .replace(/\s+/g, '-')
    .replace(/-+/g, '-');
  document.getElementById('shopSlug').value = slug;
}

let defaultFee = 2000;     // the usual setup fee (from "Let owners sign up themselves"), pre-filled for each new shop

async function createShop() {
  document.getElementById('createErr').style.display = 'none';
  document.getElementById('createResult').style.display = 'none';
  const name    = document.getElementById('shopName').value.trim();
  const slug    = document.getElementById('shopSlug').value.trim();
  const email   = document.getElementById('ownerEmail').value.trim();
  const phone   = document.getElementById('shopPhone').value.trim();
  const address = document.getElementById('shopAddress').value.trim();
  const feeRaw  = document.getElementById('shopFee').value.trim();
  const commRaw = document.getElementById('shopCommPct').value.trim();
  const paid    = document.getElementById('shopFeePaid').checked;
  const fee     = feeRaw === '' ? 0 : Number(feeRaw);
  const commPct = commRaw === '' ? 5 : Number(commRaw);
  const fail = (m) => { const el = document.getElementById('createErr'); el.textContent = m; el.style.display = 'block'; };
  if (!name || !email) return fail('Shop name and owner email are required.');
  if (!isFinite(fee) || fee < 0 || fee > 100000) return fail('Setup fee must be between 0 and 100000.');
  if (!isFinite(commPct) || commPct < 0 || commPct > 50) return fail('Commission % must be between 0 and 50.');
  try {
    const r = await apiFetch(`${API}/api/admin/shops`, {
      method: 'POST',
      body: JSON.stringify({
        name,
        slug: slug || undefined,
        owner_email: email,
        phone: phone || undefined,
        address: address || undefined,
        commission_pct: commPct,
        onboarding_fee: fee,
        onboarding_paid: paid,
      }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(typeof err.detail === 'string' ? err.detail : 'Failed to create shop');
    }
    const d = await r.json();
    const upi = document.getElementById('platUpi').value.trim();
    const feeLine = !d.onboarding_fee ? 'No setup fee.'
      : d.onboarding_paid ? `Setup fee ${rupees(d.onboarding_fee)}: received.`
      : `Setup fee: ${rupees(d.onboarding_fee)}${upi ? ' (pay to UPI ' + upi + ')' : ''}.`;
    const waText = 'Hi! Your Varna shop "' + d.name + '" is ready.\n'
      + 'Sign in: ' + location.origin + '/dashboard\nEmail: ' + email + '\nTemporary password: ' + d.temp_password + '\n'
      + '(Change it under Settings after you sign in.)\n'
      + 'Please read and agree to the Terms: ' + location.origin + '/terms (you will see an I agree button on your dashboard).\n'
      + 'Commission: ' + d.commission_pct + '% of each order. ' + feeLine + '\n'
      + 'Your customers scan the QR or open: ' + location.origin + '/s/' + d.slug;
    document.getElementById('createResultBody').innerHTML = `
      <div style="margin-top:.5rem"><b>Shop:</b> ${esc(d.name)} (/${esc(d.slug)}) • <b>Commission:</b> ${esc(d.commission_pct)}%</div>
      <div><b>Setup fee:</b> ${esc(!d.onboarding_fee ? 'none' : rupees(d.onboarding_fee) + (d.onboarding_paid ? ' (received)' : ' (not paid yet)'))}</div>
      <div><b>Agent Pairing Code:</b> <code style="font-size:.95rem;font-weight:700">${esc(d.pairing_code || '')}</code></div>
      <div><b>Owner Login:</b> ${esc(email)}</div>
      <div><b>Temp Password:</b> <code>${esc(d.temp_password)}</code></div>
      <div style="margin-top:.5rem;display:flex;gap:.5rem;flex-wrap:wrap">
        <a class="btn btn-sm btn-secondary" href="/api/shop/${esc(d.slug)}/qr.png" target="_blank" rel="noopener">🖨 Printable QR Poster</a>
        <a class="btn btn-sm btn-success" href="${esc(waLink(d.phone || '', waText))}" target="_blank" rel="noopener">Send on WhatsApp</a>
      </div>
      <div style="color:#92400e;margin-top:.5rem;font-size:.8rem">⚠️ Save these now — the password won't be shown again.</div>
    `;
    document.getElementById('createResult').style.display = 'block';
    ['shopName', 'shopSlug', 'ownerEmail', 'shopPhone', 'shopAddress'].forEach(id => { document.getElementById(id).value = ''; });
    document.getElementById('shopFee').value = defaultFee;
    document.getElementById('shopCommPct').value = '5';
    document.getElementById('shopFeePaid').checked = false;
    document.getElementById('shopSpecial').checked = false;
    document.getElementById('shopTradeoff').disabled = false;
    syncSliderFromFee();
    loadShops();
    loadCommission();
  } catch (e) {
    fail(e.message);
  }
}

// Create Shop: the slider, the two boxes and the "special deal" tick stay in step.
function showTermsNow() {
  const fee = Number(document.getElementById('shopFee').value || 0);
  const pct = Number(document.getElementById('shopCommPct').value || 0);
  const special = document.getElementById('shopSpecial').checked;
  document.getElementById('tradeoffNow').textContent =
    (special ? 'Special deal: ' : '') + rupees(fee) + ' setup fee + ' + pct + '% of each order';
}
function syncSliderFromFee() {
  const slider = document.getElementById('shopTradeoff');
  slider.value = Math.min(LINK_TOTAL, Math.max(0, Number(document.getElementById('shopFee').value || 0)));
  showTermsNow();
}
function initTermsLink() {
  const fee = document.getElementById('shopFee');
  const pct = document.getElementById('shopCommPct');
  const slider = document.getElementById('shopTradeoff');
  const special = document.getElementById('shopSpecial');
  const linked = () => !special.checked;
  slider.addEventListener('input', () => {
    fee.value = slider.value;
    pct.value = feeToCommission(slider.value);
    showTermsNow();
  });
  fee.addEventListener('input', () => {
    if (linked()) pct.value = feeToCommission(fee.value);
    syncSliderFromFee();
  });
  pct.addEventListener('input', () => {
    if (linked() && pct.value.trim() !== '') fee.value = commissionToFee(pct.value);
    syncSliderFromFee();
  });
  special.addEventListener('change', () => { slider.disabled = special.checked; showTermsNow(); });
  syncSliderFromFee();
}

function feeCell(s) {
  const id = Number(s.id);
  const hasFee = Number(s.onboarding_fee || 0) > 0;
  let state;
  if (!hasFee) state = '<span class="badge badge-grey">No fee</span>';
  else if (s.onboarding_paid) {
    state = `<span class="badge badge-green">Paid ${esc(fmtDate(s.onboarding_paid_at))}</span>
      <button type="button" class="btn btn-sm btn-secondary" data-action="mark-unpaid" data-shop-id="${id}" data-shop-name="${esc(s.name)}">Undo</button>`;
  } else {
    state = `<span class="badge badge-red">Not paid</span>
      <button type="button" class="btn btn-sm btn-success" data-action="mark-paid" data-shop-id="${id}" data-shop-name="${esc(s.name)}">✅ Mark paid</button>`;
  }
  return `
    <div style="display:flex;align-items:center;gap:4px;margin-bottom:.35rem">
      <span style="color:var(--faint);font-size:.8rem">₹</span>
      <input id="fee-${id}" data-action="fee-input" data-shop-id="${id}" data-shop-name="${esc(s.name)}" type="number" min="0" max="100000" step="1"
        value="${esc(Number(s.onboarding_fee || 0))}" style="width:90px;padding:.3rem .45rem;font-size:.82rem">
    </div>
    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">${state}</div>`;
}

async function loadShops() {
  try {
    const r = await apiFetch(`${API}/api/admin/shops`);
    if (r.status === 401) { logout(); return; }
    const shops = await r.json();
    const activeShops = shops.filter(s => s.is_active);
    counts.unpaidFees = activeShops.filter(s => Number(s.onboarding_fee || 0) > 0 && !s.onboarding_paid).length;
    const sc = document.getElementById('shopCount');
    if (sc) sc.textContent = String(activeShops.length);
    reported('shops', true);
    const tbody = document.getElementById('shopsBody');
    if (!shops.length) {
      tbody.innerHTML = '<tr><td colspan="8" style="text-align:center;color:var(--ghost);padding:2rem">No shops yet.</td></tr>';
      return;
    }
    tbody.innerHTML = shops.map((s, i) => `
      <tr>
        <td>${i + 1}</td>
        <td data-label="Shop">
          <b>${esc(s.name)}</b>
          <div class="hint" style="margin-top:.1rem">${esc(s.owner_email || '')}</div>
          <div class="hint" style="margin-top:.1rem">${esc(s.phone || 'no phone')}${s.address ? ' • ' + esc(s.address) : ''}</div>
          <div class="hint" style="margin-top:.1rem">${s.terms_accepted_at ? '✅ Agreed to Terms ' + esc(fmtDate(s.terms_accepted_at)) : '⚠️ Has not agreed to Terms yet'}</div>
          <div class="hint" style="margin-top:.1rem">${s.delivery_on ? '🛵 Delivery: on' : s.delivery_allowed ? '🛵 Delivery: allowed, switched off' : 'Delivery: not allowed'}</div>
        </td>
        <td data-label="Link"><a href="/s/${esc(encodeURIComponent(s.slug))}" target="_blank" rel="noopener" style="color:var(--ink);text-decoration:none;"><code style="font-size:.8rem">/s/${esc(s.slug)}</code></a></td>
        <td data-label="Commission %">
          <div style="display:flex;align-items:center;gap:4px">
            <input id="comm-${Number(s.id)}" data-action="comm-input" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}" type="number" min="0" max="50" step="0.25"
              value="${esc(Number(s.commission_pct ?? 5).toFixed(2))}"
              style="width:76px;padding:.3rem .45rem;font-size:.82rem">
            <span style="color:var(--faint);font-size:.8rem">%</span>
          </div>
        </td>
        <td data-label="Setup fee (Rs.)">${feeCell(s)}</td>
        <td data-label="Status">${s.is_active
          ? '<span class="badge badge-green">Active</span>'
          : '<span class="badge badge-red">Disabled</span>'}</td>
        <td data-label="Created">${esc(fmtDate(s.created_at))}</td>
        <td data-label="Actions"><div class="row-acts">
          <button type="button" class="btn btn-sm btn-secondary" data-action="save-shop" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">💾 Save fee &amp; %</button>
          <button type="button" class="btn btn-sm btn-secondary" data-action="edit-details" data-shop-id="${Number(s.id)}">✏️ Details</button>
          <button type="button" class="btn btn-sm btn-primary" data-action="pc-app" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">💻 PC app</button>
          <button type="button" class="btn btn-sm btn-secondary" data-action="pair-code" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">🔑 Code</button>
          <button type="button" class="btn btn-sm btn-secondary" data-action="pc-reset" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">⛔ Disconnect PC</button>
          <button type="button" class="btn btn-sm btn-secondary" data-action="reset-pw" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">🔒 Reset password</button>
          ${s.delivery_allowed
            ? `<button type="button" class="btn btn-sm btn-secondary" data-action="delivery-off" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">🛵 Stop delivery</button>`
            : `<button type="button" class="btn btn-sm btn-success" data-action="delivery-on" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">🛵 Allow delivery</button>`}
          ${s.is_active
            ? `<button type="button" class="btn btn-sm btn-danger" data-action="toggle-shop" data-shop-id="${Number(s.id)}" data-active="0">Disable</button>`
            : `<button type="button" class="btn btn-sm btn-success" data-action="toggle-shop" data-shop-id="${Number(s.id)}" data-active="1">Enable</button>`}
          <button type="button" class="btn btn-sm btn-danger" data-action="delete-shop" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">🗑️ Delete</button>
        </div></td>
      </tr>
      <tr class="edit-row" id="del-${Number(s.id)}" style="display:none">
        <td></td>
        <td colspan="7"><div id="del-body-${Number(s.id)}"></div></td>
      </tr>
      <tr class="edit-row" id="edit-${Number(s.id)}" style="display:none">
        <td></td>
        <td colspan="7">
          <div class="edit-grid">
            <div><label for="ed-name-${Number(s.id)}">Shop name</label><input id="ed-name-${Number(s.id)}" type="text" maxlength="60" value="${esc(s.name)}"></div>
            <div><label for="ed-phone-${Number(s.id)}">Owner phone</label><input id="ed-phone-${Number(s.id)}" type="tel" inputmode="numeric" maxlength="16" value="${esc(s.phone || '')}"></div>
            <div><label for="ed-addr-${Number(s.id)}">Shop address</label><input id="ed-addr-${Number(s.id)}" type="text" maxlength="200" value="${esc(s.address || '')}"></div>
            <div style="display:flex;gap:.4rem">
              <button type="button" class="btn btn-sm btn-primary" style="width:auto" data-action="save-details" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">Save</button>
              <button type="button" class="btn btn-sm btn-secondary" data-action="cancel-details" data-shop-id="${Number(s.id)}">Cancel</button>
            </div>
          </div>
          <div class="hint">The web address (and the printed QR) stays the same when the name changes.</div>
        </td>
      </tr>
    `).join('');
  } catch (e) {
    console.error(e);
    reported('shops', false);
  }
}

// One place for every change to a shop's agreed terms, so each button shows the same success / error text.
async function patchShop(shopId, payload, doneText) {
  try {
    const r = await apiFetch(`${API}/api/admin/shops/${shopId}`, { method: 'PATCH', body: JSON.stringify(payload) });
    const err = r.ok ? null : await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(err && typeof err.detail === 'string' ? err.detail : 'Update failed');
    showBox('shopsMsg', doneText, 4000);
    loadShops();
    return true;
  } catch (e) {
    alert('Error: ' + e.message);
    return false;
  }
}

function readTerms(shopId) {
  const pct = parseFloat(document.getElementById(`comm-${shopId}`).value);
  const feeRaw = document.getElementById(`fee-${shopId}`).value.trim();
  const fee = feeRaw === '' ? 0 : Number(feeRaw);
  if (isNaN(pct) || pct < 0 || pct > 50) { alert('Commission % must be between 0 and 50.'); return null; }
  if (!isFinite(fee) || fee < 0 || fee > 100000) { alert('Setup fee must be between 0 and 100000.'); return null; }
  return { pct, fee };
}

async function saveShopTerms(shopId, shopName) {
  const t = readTerms(shopId);
  if (!t) return;
  await patchShop(shopId, { commission_pct: t.pct, onboarding_fee: t.fee },
    `✅ Updated ${shopName}: ${t.pct}% commission, setup fee ${rupees(t.fee)}`);
}

async function markFeePaid(shopId, shopName, paid) {
  const t = readTerms(shopId);
  if (!t) return;
  if (paid) {
    if (t.fee <= 0) { alert('Enter the setup fee first.'); return; }
    if (!confirm(`Did you receive ${rupees(t.fee)} from ${shopName} in your UPI app?\n\nOK = mark the setup fee as paid. The owner will stop seeing it.`)) return;
    await patchShop(shopId, { onboarding_fee: t.fee, onboarding_paid: true }, `✅ ${shopName}: setup fee ${rupees(t.fee)} marked as paid`);
  } else {
    if (!confirm(`Mark the setup fee of ${shopName} as NOT paid?\n\nThe owner will see it on their dashboard again.`)) return;
    await patchShop(shopId, { onboarding_paid: false }, `${shopName}: setup fee marked as not paid`);
  }
}

async function setDeliveryAllowed(shopId, shopName, allowed) {
  const ask = allowed
    ? `Allow ${shopName} to deliver prints?\n\nThe owner will then see a Delivery switch on their dashboard.`
    : `Stop delivery for ${shopName}?\n\nDelivery is switched off at once. Their list of places is kept.`;
  if (!confirm(ask)) return;
  await patchShop(shopId, { delivery_allowed: allowed },
    allowed ? `✅ ${shopName} may now deliver` : `${shopName}: delivery switched off`);
}

function toggleDetails(shopId, open) {
  const row = document.getElementById(`edit-${shopId}`);
  if (row) row.style.display = open ? '' : 'none';
}

async function saveShopDetails(shopId, shopName) {
  const name = document.getElementById(`ed-name-${shopId}`).value.trim();
  const phone = document.getElementById(`ed-phone-${shopId}`).value.trim();
  const address = document.getElementById(`ed-addr-${shopId}`).value.trim();
  if (!name) { alert('Shop name cannot be empty.'); return; }
  await patchShop(shopId, { name, phone, address }, `✅ Saved the details of ${name || shopName}`);
}

// ---- delete shop ----
// Click Delete: the server says what is possible (open orders and unpaid commission stop it). Then the admin picks Archive or
// Erase and types the shop's name. The server checks everything again, so this page only makes it easy to do the right thing.
function sameName(typed, name) {
  const squash = t => String(t || '').split(/\s+/).filter(Boolean).join(' ').toLowerCase();
  return squash(typed) !== '' && squash(typed) === squash(name);
}

async function openDelete(shopId, shopName) {
  const row = document.getElementById(`del-${shopId}`);
  const body = document.getElementById(`del-body-${shopId}`);
  if (!row || !body) return;
  if (row.style.display !== 'none') { row.style.display = 'none'; return; }      // a second click closes it
  row.style.display = '';
  body.innerHTML = '<div class="hint">Checking this shop…</div>';
  try {
    const r = await apiFetch(`${API}/api/admin/shops/${shopId}/delete-check`);
    if (r.status === 401) { logout(); return; }
    const c = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof c.detail === 'string' ? c.detail : 'Could not check this shop');
    body.innerHTML = deletePanel(shopId, shopName, c);
  } catch (e) {
    body.innerHTML = `<div class="hint" style="color:var(--red)">${esc(e.message)}</div>`;
  }
}

function deletePanel(shopId, shopName, c) {
  const id = Number(shopId);
  const close = `<button type="button" class="btn btn-sm btn-secondary" style="width:auto" data-action="delete-cancel" data-shop-id="${id}">Close</button>`;
  if (!c.can_delete) {
    return `<div style="color:var(--red);font-weight:600">${esc(shopName)} cannot be deleted yet:</div>
      <ul style="margin:.3rem 0 .6rem 1.1rem">${(c.blockers || []).map(b => `<li>${esc(b)}</li>`).join('')}</ul>${close}`;
  }
  const erase = c.can_erase;
  return `
    <div style="font-weight:600">Delete ${esc(shopName)}? ${Number(c.orders || 0)} order${Number(c.orders) === 1 ? '' : 's'} so far.</div>
    <label style="display:flex;gap:.5rem;align-items:flex-start;margin:.5rem 0 .2rem;font-weight:400">
      <input type="radio" name="del-mode-${id}" value="archive" checked style="width:auto;margin:.25rem 0 0">
      <span><b>Archive</b> (recommended): the shop, its QR, link, PC and owner login stop working. Customer files, names and phone numbers are removed.
      Order amounts and commission records are kept for your accounts. The name, address and owner email can be used again.</span>
    </label>
    <label style="display:flex;gap:.5rem;align-items:flex-start;margin:.2rem 0;font-weight:400;${erase ? '' : 'opacity:.6'}">
      <input type="radio" name="del-mode-${id}" value="erase"${erase ? '' : ' disabled'} style="width:auto;margin:.25rem 0 0">
      <span><b>Erase completely</b>: everything about the shop is removed for good.
      ${erase ? 'Possible because this shop has no money records.' : esc((c.erase_blockers || []).join(' '))}</span>
    </label>
    <div class="edit-grid" style="margin-top:.5rem;grid-template-columns:1fr auto auto">
      <div><label for="del-name-${id}">Type the shop name to confirm</label>
        <input id="del-name-${id}" data-action="delete-name" data-shop-id="${id}" data-shop-name="${esc(shopName)}" type="text" autocomplete="off" placeholder="${esc(shopName)}"></div>
      <button type="button" class="btn btn-sm btn-danger" style="width:auto" id="del-go-${id}" data-action="delete-go" data-shop-id="${id}" data-shop-name="${esc(shopName)}" disabled>Delete shop</button>
      ${close}
    </div>`;
}

async function doDelete(shopId, shopName) {
  const picked = document.querySelector(`input[name="del-mode-${shopId}"]:checked`);
  const mode = picked ? picked.value : 'archive';
  const typed = (document.getElementById(`del-name-${shopId}`) || {}).value || '';
  if (!sameName(typed, shopName)) return;
  if (mode === 'erase' && !confirm(`Erase ${shopName} for good?\n\nEvery order, file and record of this shop is removed. This cannot be undone.`)) return;
  try {
    const r = await apiFetch(`${API}/api/admin/shops/${shopId}/delete`, {
      method: 'POST',
      body: JSON.stringify({ confirm_name: typed, mode }),
    });
    if (r.status === 401) { logout(); return; }
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Delete failed');
    showBox('shopsMsg', `${shopName} was ${mode === 'erase' ? 'erased' : 'archived'}.`, 6000);
    loadShops();
    loadCommission();
  } catch (e) {
    alert('Error: ' + e.message);
  }
}
// ---- end of delete shop ----

async function toggleShop(shopId, active) {
  try {
    const r = await apiFetch(`${API}/api/admin/shops/${shopId}`, {
      method: 'PATCH',
      body: JSON.stringify({ is_active: active }),
    });
    if (!r.ok) throw new Error('Failed');
    loadShops();
  } catch (e) {
    alert('Error: ' + e.message);
  }
}

async function loadCommission() {
  try {
    const r = await apiFetch(`${API}/api/admin/commission`);
    if (!r.ok) { reported('money', false); return; }
    const d = await r.json();
    document.getElementById('gmvTotal').textContent = '₹' + (d.total_gmv || 0).toFixed(2);
    document.getElementById('commTotal').textContent = '₹' + (d.total_commission || 0).toFixed(2);

    let pending = 0;
    const rows = d.per_shop || [];
    rows.forEach(s => { pending += (s.commission || 0) - (s.settled || 0); });
    document.getElementById('commPending').textContent = '₹' + pending.toFixed(2);
    counts.pendingShops = rows.filter(s => Math.max(0, (s.commission || 0) - (s.settled || 0)) > 0).length;
    counts.pendingAmount = counts.pendingShops ? Math.max(0, pending) : 0;
    reported('money', true);

    const tbody = document.getElementById('commBody');
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--ghost);padding:1.5rem">No commission data yet.</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map(s => {
      const pend = Math.max(0, (s.commission || 0) - (s.settled || 0));
      return `
      <tr>
        <td><b>${esc(s.shop_name)}${s.archived ? ' (archived)' : ''}</b></td>
        <td>${esc(fmt(s.gmv))}</td>
        <td>${esc(fmt(s.commission))}</td>
        <td>${esc(fmt(s.settled || 0))}</td>
        <td style="color:${pend > 0 ? 'var(--red)' : 'var(--green-dark)'}">${esc(fmt(pend))}</td>
        <td>
          ${pend > 0
            ? `<button type="button" class="btn btn-sm btn-success" data-action="settle" data-shop-id="${Number(s.shop_id)}" data-shop-name="${esc(s.shop_name)}" data-amount="${esc(pend.toFixed(2))}">✅ Mark Settled</button>`
            : '<span class="badge badge-green">Settled</span>'}
        </td>
      </tr>`;
    }).join('');
  } catch (e) {
    console.error(e);
    reported('money', false);
  }
}

async function settleCommission(shopId, shopName, amount) {
  if (!confirm(`Confirm you collected ₹${amount} commission from ${shopName} for this month?`)) return;
  try {
    const r = await apiFetch(`${API}/api/admin/shops/${shopId}/settle-commission`, {
      method: 'POST',
    });
    if (!r.ok) throw new Error('Failed to mark settled');
    loadCommission();
  } catch (e) {
    alert('Error: ' + e.message);
  }
}

async function newPairingCode(shopId, shopName) {
  try {
    const r = await apiFetch(`${API}/api/admin/shops/${shopId}/pairing-code`, { method: 'POST' });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || 'Failed to generate pairing code');
    alert(`One-time pairing code for ${shopName} (valid 15 min, single use):\n\n${d.pairing_code}\n\nThe PC that uses it becomes the shop's PC; a PC on the old key stops.`);
  } catch (e) {
    alert('Error: ' + e.message);
  }
}

// Download the shop PC app with this shop's settings inside (open /admin on the shop PC, tap this, unzip, double-click Varna).
async function downloadPcApp(shopId, shopName) {
  try {
    const r = await apiFetch(`${API}/api/admin/shops/${shopId}/agent-download`, { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Could not start the download');
    window.location.href = d.url;
  } catch (e) {
    alert(`Error for ${shopName}: ${e.message}`);
  }
}

// Cut the shop PC off at once (lost or shared zip, stolen PC). It must pair again with a new code or download.
async function resetPcKey(shopId, shopName) {
  if (!confirm(`Disconnect the shop PC of ${shopName}?\n\nIts key stops working at once. Printing stops until the PC pairs again (Code or Download).`)) return;
  try {
    const r = await apiFetch(`${API}/api/admin/shops/${shopId}/agent-key/reset`, { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Could not disconnect the PC');
    alert(`${shopName}: the shop PC is disconnected.`);
  } catch (e) {
    alert('Error: ' + e.message);
  }
}

async function resetOwnerPassword(shopId, shopName) {
  if (!confirm(`Reset the owner's password for ${shopName}?\n\nThe old password stops working and the owner is signed out everywhere.`)) return;
  try {
    const r = await apiFetch(`${API}/api/admin/shops/${shopId}/reset-owner-password`, { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || 'Could not reset the password');
    alert(`New temporary password for ${shopName}:\n\nLogin: ${d.owner_email}\nPassword: ${d.temp_password}\n\nSave it now. It will not be shown again. Tell the owner to change it under Settings.`);
  } catch (e) {
    alert('Error: ' + e.message);
  }
}

// ---- WhatsApp helper: phone is a 10-digit Indian number or empty (opens the contact picker) ----
function waLink(phone, text) {
  const digits = String(phone || '').replace(/\D/g, '').slice(-10);
  return `https://wa.me/${digits ? '91' + digits : ''}?text=${encodeURIComponent(text)}`;
}

function showBox(id, text, ms) {
  const el = document.getElementById(id);
  el.textContent = text;
  el.style.display = 'block';
  if (ms) setTimeout(() => { el.style.display = 'none'; }, ms);
}

// ---- New shop signups (owners who paid the setup fee on /join) ----
async function loadSignups() {
  const list = document.getElementById('signupList');
  try {
    const r = await apiFetch(`${API}/api/admin/signups`);
    if (r.status === 401) { logout(); return; }
    const rows = await r.json();
    document.getElementById('signupCount').textContent = String(rows.length);
    counts.signups = rows.length;
    reported('signups', true);
    if (!rows.length) {
      list.innerHTML = '<div style="color:#71717A;font-size:.85rem">No new signups waiting.</div>';
      return;
    }
    list.innerHTML = rows.map(s => `
      <div class="signup">
        <div class="who">
          <b>${esc(s.name)}</b> <span style="color:#71717A">/s/${esc(s.slug)}</span><br>
          ${esc(s.owner_name || '')} • ${esc(s.phone || '')} • ${esc(s.owner_email || '')}<br>
          Paid <b>${esc(fmt(s.fee))}</b> • Payment ID <code>${esc(s.utr || '')}</code> • ${esc(fmtDate(s.created_at))}
        </div>
        <div class="acts">
          <button type="button" class="btn btn-sm btn-success" data-action="approve" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">Approve</button>
          <button type="button" class="btn btn-sm btn-danger" data-action="reject" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">Reject</button>
        </div>
      </div>`).join('');
  } catch (e) {
    console.error(e);
    list.innerHTML = '<div style="color:#B91C1C;font-size:.85rem">Could not load signups. Tap Refresh on the Overview to try again.</div>';
    reported('signups', false);
  }
}

async function approveSignup(shopId, shopName) {
  if (!confirm(`Did you receive the setup fee for "${shopName}" in your UPI app?\n\nOK = open the shop for the owner.`)) return;
  const bad = document.getElementById('signupErr');
  bad.style.display = 'none';
  try {
    const r = await apiFetch(`${API}/api/admin/signups/${shopId}/approve`, { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Could not approve');
    const url = location.origin;
    const msg = `Hi ${d.owner_name || ''}! Your Varna shop "${d.name}" is approved.\n`
      + `Sign in with your email and the password you chose: ${url}/dashboard\n`
      + `Your customers scan your QR or open: ${url}/s/${d.slug}\n`
      + `To connect your shop PC, open Settings after you sign in.`;
    const box = document.getElementById('signupMsg');
    box.innerHTML = `<strong>✅ ${esc(d.name)} is live</strong>
      <div>Owner: ${esc(d.owner_email)}</div>
      <div>Shop PC pairing code (valid 15 minutes): <code style="font-weight:700">${esc(d.pairing_code)}</code></div>
      <div style="margin-top:.6rem;display:flex;gap:.5rem;flex-wrap:wrap">
        <a class="btn btn-sm btn-success" href="${esc(waLink(d.phone, msg))}" target="_blank" rel="noopener">Tell the owner on WhatsApp</a>
        <a class="btn btn-sm btn-secondary" href="/api/shop/${esc(encodeURIComponent(d.slug))}/qr.png" target="_blank" rel="noopener">🖨 Printable QR Poster</a>
      </div>`;
    box.style.display = 'block';
    loadSignups();
    loadShops();
    loadCommission();
  } catch (e) {
    showBox('signupErr', e.message);
    loadSignups();
  }
}

async function rejectSignup(shopId, shopName) {
  const reason = prompt(`Why are you rejecting "${shopName}"? The owner will see this when they try to sign in.\n(Example: Payment not received. Please pay again.)`);
  if (reason === null) return;
  document.getElementById('signupErr').style.display = 'none';
  try {
    const r = await apiFetch(`${API}/api/admin/signups/${shopId}/reject`, {
      method: 'POST',
      body: JSON.stringify({ reason: reason.trim() }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Could not reject');
    showBox('signupMsg', `Rejected ${shopName}.`, 4000);
    loadSignups();
  } catch (e) {
    showBox('signupErr', e.message);
    loadSignups();
  }
}

// ---- Delivery riders: approve, pay withdrawals by UPI, correct a wallet, set the two money rules ----
const RIDER_STATUS = { pending: ['badge-grey', 'Waiting for you'], active: ['badge-green', 'Active'], suspended: ['badge-red', 'Suspended'], rejected: ['badge-red', 'Not approved'] };

async function riderCall(path, method, body) {
  const r = await apiFetch(`${API}${path}`, { method, body: body ? JSON.stringify(body) : undefined });
  if (r.status === 401) { logout(); throw new Error('Please sign in again.'); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Something went wrong. Please try again.');
  return d;
}

async function loadRiders() {
  const list = document.getElementById('riderList');
  const wds = document.getElementById('riderWithdrawals');
  try {
    const [riders, waiting, settings] = await Promise.all([
      riderCall('/api/admin/riders', 'GET'), riderCall('/api/admin/rider-withdrawals?status=requested', 'GET'), riderCall('/api/admin/rider-settings', 'GET'),
    ]);
    document.getElementById('riderMin').value = settings.min_withdrawal;
    document.getElementById('riderShare').value = settings.fee_share_pct;
    document.getElementById('riderCount').textContent = riders.filter(r => r.status === 'pending').length + ' waiting';
    document.getElementById('riderWdCount').textContent = String(waiting.length);
    counts.riderApps = riders.filter(r => r.status === 'pending').length;
    counts.riderWd = waiting.length;
    reported('riders', true);

    wds.innerHTML = waiting.length ? waiting.map(w => {
      const upi = `upi://pay?pa=${encodeURIComponent(w.upi_id)}&pn=${encodeURIComponent(w.rider_name)}&am=${Number(w.amount).toFixed(2)}&cu=INR&tn=${encodeURIComponent('Varna rider earnings')}`;
      return `
      <div class="signup">
        <div class="who">
          <b>${esc(w.rider_name)}</b> • ${esc(w.phone)}<br>
          <b>${esc(rupees(w.amount))}</b> to UPI <code>${esc(w.upi_id)}</code> • asked ${esc(fmtDate(w.requested_at))}
        </div>
        <div class="acts">
          <a class="btn btn-sm btn-secondary" href="${esc(upi)}">Pay in UPI app</a>
          <button type="button" class="btn btn-sm btn-success" data-action="rider-paid" data-id="${Number(w.id)}" data-name="${esc(w.rider_name)}" data-amount="${esc(w.amount)}">Paid</button>
          <button type="button" class="btn btn-sm btn-danger" data-action="rider-wd-reject" data-id="${Number(w.id)}" data-name="${esc(w.rider_name)}">Not paid</button>
        </div>
      </div>`;
    }).join('') : '<div style="color:#71717A;font-size:.85rem">No withdrawals waiting.</div>';

    list.innerHTML = riders.length ? riders.map(r => {
      const [cls, label] = RIDER_STATUS[r.status] || ['badge-grey', r.status];
      const id = Number(r.id), nm = esc(r.name);
      const btn = (action, text, kind) => `<button type="button" class="btn btn-sm btn-${kind}" data-action="${action}" data-id="${id}" data-name="${nm}">${text}</button>`;
      const approve = `<button type="button" class="btn btn-sm btn-success" data-action="rider-approve" data-id="${id}" data-name="${nm}">Approve</button>`;
      const acts = [];
      if (r.status === 'pending') acts.push(approve, btn('rider-decline', 'Reject', 'danger'));
      if (r.status === 'rejected') acts.push(approve);
      if (r.status === 'suspended') acts.push(btn('rider-reactivate', 'Allow again', 'success'));
      if (r.status === 'active') acts.push(btn('rider-suspend', 'Suspend', 'danger'));
      acts.push(btn('rider-adjust', 'Adjust wallet', 'secondary'), btn('rider-reset-pw', '🔒 Reset password', 'secondary'));
      return `
      <div class="signup">
        <div class="who">
          <b>${nm}</b> <span class="badge ${cls}">${esc(label)}</span><br>
          ${esc(r.phone)} • UPI <code>${esc(r.upi_id)}</code><br>
          Wallet <b>${esc(rupees(r.balance))}</b>${r.waiting_withdrawal ? ' • withdrawal waiting' : ''} • joined ${esc(fmtDate(r.created_at))}
        </div>
        <div class="acts">${acts.join('')}</div>
      </div>`;
    }).join('') : '<div style="color:#71717A;font-size:.85rem">No riders yet. Tell them to open <code>/rider</code> on their phone.</div>';
  } catch (e) {
    console.error(e);
    list.innerHTML = '<div style="color:#B91C1C;font-size:.85rem">Could not load riders. Tap Refresh on the Overview to try again.</div>';
    reported('riders', false);
  }
}

async function riderAction(btn) {
  const id = Number(btn.dataset.id), name = btn.dataset.name || '';
  const act = btn.dataset.action;
  document.getElementById('riderErr').style.display = 'none';
  try {
    if (act === 'rider-approve' || act === 'rider-reactivate') {
      if (act === 'rider-approve' && !confirm(`Approve ${name} as a delivery rider?`)) return;
      await riderCall(`/api/admin/riders/${id}/status`, 'POST', { status: 'active' });
      showBox('riderMsg', `${name} can sign in now.`, 5000);
    } else if (act === 'rider-decline') {
      if (!confirm(`Reject ${name}? They will see that their sign-up was not approved.`)) return;
      await riderCall(`/api/admin/riders/${id}/status`, 'POST', { status: 'rejected' });
      showBox('riderMsg', `Rejected ${name}.`, 4000);
    } else if (act === 'rider-suspend') {
      if (!confirm(`Suspend ${name}? They are signed out at once and cannot sign in until you allow them again. Their wallet is kept.`)) return;
      await riderCall(`/api/admin/riders/${id}/status`, 'POST', { status: 'suspended' });
      showBox('riderMsg', `${name} is suspended.`, 5000);
    } else if (act === 'rider-reset-pw') {
      if (!confirm(`Make a new temporary password for ${name}? Their phone is signed out.`)) return;
      const d = await riderCall(`/api/admin/riders/${id}/reset-password`, 'POST');
      const box = document.getElementById('riderMsg');
      box.innerHTML = `<strong>New password for ${esc(name)}</strong> (shown once): <code style="font-weight:700">${esc(d.temp_password)}</code>
        <div style="margin-top:.4rem"><a class="btn btn-sm btn-success" href="${esc(waLink(d.phone, `Your Varna rider password is now: ${d.temp_password}\nSign in at ${location.origin}/rider and change it under My account.`))}" target="_blank" rel="noopener">Send on WhatsApp</a></div>`;
      box.style.display = 'block';
    } else if (act === 'rider-adjust') {
      const raw = prompt(`Add or take money from ${name}'s wallet.\nType an amount in rupees: 50 adds, -50 takes away.`);
      if (raw === null) return;
      const amount = Number(raw.trim());
      if (!raw.trim() || !isFinite(amount) || amount === 0) { showBox('riderErr', 'Type an amount like 50 or -50.'); return; }
      const note = prompt('Why? The rider will see this note in their wallet.');
      if (note === null) return;
      const d = await riderCall(`/api/admin/riders/${id}/adjust`, 'POST', { amount, note: note.trim() });
      showBox('riderMsg', `${name}'s wallet now has ${rupees(d.balance)}.`, 6000);
    } else if (act === 'rider-paid') {
      const ref = prompt(`You paid ${name} ${rupees(btn.dataset.amount)}.\nType the UPI reference (UTR) of that payment. It is kept for your accounts.`);
      if (ref === null) return;
      await riderCall(`/api/admin/rider-withdrawals/${id}/paid`, 'POST', { reference: ref.trim() });
      showBox('riderMsg', `Recorded: ${name} was paid.`, 5000);
    } else if (act === 'rider-wd-reject') {
      const reason = prompt(`Why can you not pay ${name}? The rider will see this, and the money goes back to their wallet.\n(Example: UPI ID is wrong. Please correct it.)`);
      if (reason === null) return;
      await riderCall(`/api/admin/rider-withdrawals/${id}/reject`, 'POST', { reason: reason.trim() });
      showBox('riderMsg', `Not paid: the money is back in ${name}'s wallet.`, 5000);
    }
  } catch (e) {
    showBox('riderErr', e.message);
  }
  loadRiders();
}

async function saveRiderSettings() {
  document.getElementById('riderErr').style.display = 'none';
  try {
    const d = await riderCall('/api/admin/rider-settings', 'PUT', {
      min_withdrawal: Number(document.getElementById('riderMin').value),
      fee_share_pct: Number(document.getElementById('riderShare').value),
    });
    showBox('riderMsg', `Saved: riders can withdraw from ${rupees(d.min_withdrawal)}, and get ${d.fee_share_pct}% of each delivery fee.`, 6000);
  } catch (e) {
    showBox('riderErr', e.message);
  }
}

// ---- Signup link + UPI settings ----
async function loadPlatform() {
  try {
    const r = await apiFetch(`${API}/api/admin/platform`);
    if (!r.ok) return;
    const d = await r.json();
    document.getElementById('platUpi').value = d.upi_id || '';
    document.getElementById('platPayee').value = d.payee_name || 'Varna';
    document.getElementById('platFee').value = d.fee;
    // new shops start with the usual fee, unless you are in the middle of typing a different one
    const feeBox = document.getElementById('shopFee');
    if (feeBox && Number(feeBox.value) === defaultFee) feeBox.value = d.fee;
    defaultFee = Number(d.fee) || defaultFee;
    syncSliderFromFee();
    const link = `${location.origin}/join`;
    document.getElementById('joinLink').textContent = link;
    document.getElementById('btnShareJoin').href = waLink('', `Open your print shop on Varna: ${link}`);
  } catch (e) {
    console.error(e);
  }
}

async function savePlatform() {
  document.getElementById('platErr').style.display = 'none';
  try {
    const r = await apiFetch(`${API}/api/admin/platform`, {
      method: 'PUT',
      body: JSON.stringify({
        upi_id: document.getElementById('platUpi').value.trim(),
        payee_name: document.getElementById('platPayee').value.trim(),
        onboarding_fee: Number(document.getElementById('platFee').value),
      }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Could not save');
    showBox('platMsg', d.open ? '✅ Saved. Owners can now sign up at the link below.' : 'Saved. Signups stay closed until you enter a UPI ID.', 5000);
    loadPlatform();
  } catch (e) {
    showBox('platErr', e.message);
  }
}

async function copyJoinLink() {
  const btn = document.getElementById('btnCopyJoin');
  try { await navigator.clipboard.writeText(`${location.origin}/join`); btn.textContent = 'Copied ✓'; }
  catch (_) { btn.textContent = 'Select the link and copy'; }
  setTimeout(() => { btn.textContent = 'Copy link'; }, 2500);
}

async function changeMyPassword() {
  const cur = document.getElementById('pwCurrent').value;
  const nw = document.getElementById('pwNew').value;
  const nw2 = document.getElementById('pwNew2').value;
  const ok = document.getElementById('pwMsg');
  const bad = document.getElementById('pwErr');
  ok.style.display = 'none'; bad.style.display = 'none';
  try {
    if (nw !== nw2) throw new Error('The two new passwords are not the same.');
    const r = await apiFetch(`${API}/api/account/change-password`, {
      method: 'POST',
      body: JSON.stringify({ current_password: cur, new_password: nw }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Could not change the password');
    ['pwCurrent', 'pwNew', 'pwNew2'].forEach(id => { document.getElementById(id).value = ''; });
    ok.textContent = 'Password changed. Other devices signed in with the old password are signed out.';
    ok.style.display = 'block';
  } catch (e) {
    bad.textContent = e.message;
    bad.style.display = 'block';
  }
}

document.addEventListener('DOMContentLoaded', async () => {
  document.getElementById('btnChangePw').addEventListener('click', changeMyPassword);
  document.getElementById('btnSignIn').addEventListener('click', doLogin);
  document.getElementById('btnLogout').addEventListener('click', logout);
  document.getElementById('shopName').addEventListener('input', autoSlug);
  document.getElementById('btnCreateShop').addEventListener('click', createShop);
  document.getElementById('btnRefreshShops').addEventListener('click', () => { loadSignups(); loadRiders(); loadShops(); });
  document.getElementById('btnRefreshAll').addEventListener('click', refreshAll);
  document.getElementById('btnToggleCreate').addEventListener('click', () => setCreateOpen(document.getElementById('createCard').hidden));
  document.querySelectorAll('.nav-item').forEach(a => a.addEventListener('click', e => {
    e.preventDefault();
    showView(a.dataset.view);
  }));
  window.addEventListener('hashchange', () => showView(currentViewFromHash(), { updateHash: false }));
  // a shortcut (data-go) jumps to a section; data-open="create" also opens the New shop form
  document.addEventListener('click', e => {
    const go = e.target.closest('[data-go]');
    if (!go) return;
    showView(go.dataset.go);
    if (go.dataset.open === 'create') setCreateOpen(true);
  });
  document.getElementById('btnSavePlat').addEventListener('click', savePlatform);
  document.getElementById('btnCopyJoin').addEventListener('click', copyJoinLink);
  document.getElementById('signupList').addEventListener('click', e => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const id = Number(btn.dataset.shopId);
    if (btn.dataset.action === 'approve') approveSignup(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'reject') rejectSignup(id, btn.dataset.shopName || '');
  });
  document.getElementById('ridersCard').addEventListener('click', e => {
    const btn = e.target.closest('button[data-action^="rider-"]');
    if (btn) riderAction(btn);
  });
  document.getElementById('btnSaveRiderSettings').addEventListener('click', saveRiderSettings);
  document.getElementById('btnRefreshComm').addEventListener('click', loadCommission);
  initTermsLink();
  document.getElementById('loginPwd').addEventListener('keydown', e => {
    if (e.key === 'Enter') doLogin();
  });

  document.getElementById('shopsBody').addEventListener('click', e => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const id = Number(btn.dataset.shopId);
    if (btn.dataset.action === 'pc-app') downloadPcApp(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'pair-code') newPairingCode(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'pc-reset') resetPcKey(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'reset-pw') resetOwnerPassword(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'save-shop') saveShopTerms(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'mark-paid') markFeePaid(id, btn.dataset.shopName || '', true);
    if (btn.dataset.action === 'mark-unpaid') markFeePaid(id, btn.dataset.shopName || '', false);
    if (btn.dataset.action === 'edit-details') toggleDetails(id, true);
    if (btn.dataset.action === 'cancel-details') toggleDetails(id, false);
    if (btn.dataset.action === 'save-details') saveShopDetails(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'toggle-shop') toggleShop(id, btn.dataset.active === '1');
    if (btn.dataset.action === 'delete-shop') openDelete(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'delete-cancel') { const row = document.getElementById(`del-${id}`); if (row) row.style.display = 'none'; }
    if (btn.dataset.action === 'delete-go') doDelete(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'delivery-on') setDeliveryAllowed(id, btn.dataset.shopName || '', true);
    if (btn.dataset.action === 'delivery-off') setDeliveryAllowed(id, btn.dataset.shopName || '', false);
  });
  document.getElementById('shopsBody').addEventListener('input', e => {
    const t = e.target;
    if (!t.dataset || t.dataset.action !== 'delete-name') return;
    const go = document.getElementById(`del-go-${Number(t.dataset.shopId)}`);
    if (go) go.disabled = !sameName(t.value, t.dataset.shopName || '');
  });
  document.getElementById('shopsBody').addEventListener('keydown', e => {
    const act = e.target.dataset && e.target.dataset.action;
    if (e.key === 'Enter' && (act === 'comm-input' || act === 'fee-input')) {
      saveShopTerms(Number(e.target.dataset.shopId), e.target.dataset.shopName || '');
    }
  });
  document.getElementById('commBody').addEventListener('click', e => {
    const btn = e.target.closest('button[data-action="settle"]');
    if (!btn) return;
    settleCommission(Number(btn.dataset.shopId), btn.dataset.shopName || '', btn.dataset.amount || '0');
  });

  try {
    const probe = await apiFetch(`${API}/api/admin/session`);
    if (probe.ok && (await probe.json()).logged_in) showApp();
  } catch (_) {}
});
