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
    { 'Content-Type': 'application/json', 'X-Requested-With': 'PrintQ' },
    opts.headers || {},
  );
  return fetch(url, Object.assign({ credentials: 'same-origin' }, opts, { headers }));
}

function fmt(n) {
  return typeof n === 'number' ? '₹' + n.toFixed(2) : '—';
}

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
    localStorage.removeItem('printq_admin_token');
    showApp();
  } catch (e) {
    const el = document.getElementById('loginErr');
    el.textContent = e.message;
    el.style.display = 'block';
  }
}

async function logout() {
  localStorage.removeItem('printq_admin_token');
  try { await apiFetch(`${API}/api/admin/logout`, { method: 'POST' }); } catch (_) {}
  document.getElementById('app').style.display = 'none';
  document.getElementById('loginWrap').style.display = 'flex';
}

function showApp() {
  document.getElementById('loginWrap').style.display = 'none';
  document.getElementById('app').style.display = 'flex';
  document.getElementById('app').style.flexDirection = 'column';
  loadSignups();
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

async function createShop() {
  document.getElementById('createErr').style.display = 'none';
  document.getElementById('createResult').style.display = 'none';
  const name    = document.getElementById('shopName').value.trim();
  const slug    = document.getElementById('shopSlug').value.trim();
  const email   = document.getElementById('ownerEmail').value.trim();
  const commPct = parseFloat(document.getElementById('shopCommPct').value);
  if (!name || !email) {
    const el = document.getElementById('createErr');
    el.textContent = 'Name and email are required.';
    el.style.display = 'block';
    return;
  }
  try {
    const r = await apiFetch(`${API}/api/admin/shops`, {
      method: 'POST',
      body: JSON.stringify({
        name,
        slug: slug || undefined,
        owner_email: email,
        commission_pct: isNaN(commPct) ? 5.0 : commPct,
      }),
    });
    if (!r.ok) {
      const err = await r.json();
      throw new Error(err.detail || 'Failed to create shop');
    }
    const d = await r.json();
    document.getElementById('createResultBody').innerHTML = `
      <div style="margin-top:.5rem"><b>Shop:</b> ${esc(d.name)} (/${esc(d.slug)}) • <b>Commission:</b> ${esc(d.commission_pct)}%</div>
      <div><b>Agent Pairing Code:</b> <code style="font-size:.95rem;font-weight:700">${esc(d.pairing_code || '')}</code></div>
      <div><b>Owner Login:</b> ${esc(email)}</div>
      <div><b>Temp Password:</b> <code>${esc(d.temp_password)}</code></div>
      <div style="margin-top:.5rem;display:flex;gap:.5rem;flex-wrap:wrap">
        <a class="btn btn-sm btn-secondary" href="/api/shop/${esc(d.slug)}/qr.png" target="_blank" rel="noopener">🖨 Printable QR Poster</a>
        <a class="btn btn-sm btn-success" href="${esc(waLink('', 'Hi! Your PrintQ shop "' + d.name + '" is ready.\nSign in: ' + location.origin + '/dashboard\nEmail: ' + email + '\nTemporary password: ' + d.temp_password + '\n(Change it under Settings after you sign in.)\nYour customers scan the QR or open: ' + location.origin + '/s/' + d.slug))}" target="_blank" rel="noopener">Send on WhatsApp</a>
      </div>
      <div style="color:#92400e;margin-top:.5rem;font-size:.8rem">⚠️ Save these now — the password won't be shown again.</div>
    `;
    document.getElementById('createResult').style.display = 'block';
    document.getElementById('shopName').value = '';
    document.getElementById('shopSlug').value = '';
    document.getElementById('ownerEmail').value = '';
    document.getElementById('shopCommPct').value = '5';
    loadShops();
    loadCommission();
  } catch (e) {
    const el = document.getElementById('createErr');
    el.textContent = e.message;
    el.style.display = 'block';
  }
}

async function loadShops() {
  try {
    const r = await apiFetch(`${API}/api/admin/shops`);
    if (r.status === 401) { logout(); return; }
    const shops = await r.json();
    const tbody = document.getElementById('shopsBody');
    if (!shops.length) {
      tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:#94a3b8;padding:2rem">No shops yet.</td></tr>';
      return;
    }
    tbody.innerHTML = shops.map((s, i) => `
      <tr>
        <td>${i + 1}</td>
        <td><b>${esc(s.name)}</b></td>
        <td><a href="/s/${esc(encodeURIComponent(s.slug))}" target="_blank" rel="noopener" style="color:#4f46e5;text-decoration:none;"><code style="font-size:.8rem">/s/${esc(s.slug)}</code></a></td>
        <td>
          <div style="display:flex;align-items:center;gap:4px">
            <input id="comm-${Number(s.id)}" data-action="comm-input" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}" type="number" min="0" max="50" step="0.25"
              value="${esc(Number(s.commission_pct ?? 5).toFixed(2))}"
              style="width:76px;padding:.3rem .45rem;font-size:.82rem">
            <span style="color:#64748b;font-size:.8rem">%</span>
          </div>
        </td>
        <td>${s.is_active
          ? '<span class="badge badge-green">Active</span>'
          : '<span class="badge badge-red">Disabled</span>'}</td>
        <td>${esc(fmtDate(s.created_at))}</td>
        <td style="white-space:nowrap">
          <button type="button" class="btn btn-sm btn-primary" data-action="pc-app" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">💻 PC app</button>
          <button type="button" class="btn btn-sm btn-secondary" data-action="pair-code" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">🔑 Code</button>
          <button type="button" class="btn btn-sm btn-secondary" data-action="reset-pw" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">🔒 Reset password</button>
          <button type="button" class="btn btn-sm btn-secondary" data-action="save-shop" data-shop-id="${Number(s.id)}" data-shop-name="${esc(s.name)}">💾 Save</button>
          ${s.is_active
            ? `<button type="button" class="btn btn-sm btn-danger" data-action="toggle-shop" data-shop-id="${Number(s.id)}" data-active="0">Disable</button>`
            : `<button type="button" class="btn btn-sm btn-success" data-action="toggle-shop" data-shop-id="${Number(s.id)}" data-active="1">Enable</button>`}
        </td>
      </tr>
    `).join('');
  } catch (e) {
    console.error(e);
  }
}

async function saveShopTerms(shopId, shopName) {
  const pct  = parseFloat(document.getElementById(`comm-${shopId}`).value);
  if (isNaN(pct) || pct < 0 || pct > 50) {
    alert('Commission % must be between 0 and 50.');
    return;
  }
  try {
    const r = await apiFetch(`${API}/api/admin/shops/${shopId}`, {
      method: 'PATCH',
      body: JSON.stringify({ commission_pct: pct }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || 'Update failed');
    }
    const msgEl = document.getElementById('shopsMsg');
    msgEl.textContent = `✅ Updated ${shopName}: ${pct}% commission`;
    msgEl.style.display = 'block';
    setTimeout(() => { msgEl.style.display = 'none'; }, 3500);
    loadShops();
  } catch (e) {
    alert('Error: ' + e.message);
  }
}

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
    if (!r.ok) return;
    const d = await r.json();
    document.getElementById('gmvTotal').textContent = '₹' + (d.total_gmv || 0).toFixed(2);
    document.getElementById('commTotal').textContent = '₹' + (d.total_commission || 0).toFixed(2);

    let pending = 0;
    const rows = d.per_shop || [];
    rows.forEach(s => { pending += (s.commission || 0) - (s.settled || 0); });
    document.getElementById('commPending').textContent = '₹' + pending.toFixed(2);

    const tbody = document.getElementById('commBody');
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:#94a3b8;padding:1.5rem">No commission data yet.</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map(s => {
      const pend = Math.max(0, (s.commission || 0) - (s.settled || 0));
      return `
      <tr>
        <td><b>${esc(s.shop_name)}</b></td>
        <td>${esc(fmt(s.gmv))}</td>
        <td>${esc(fmt(s.commission))}</td>
        <td>${esc(fmt(s.settled || 0))}</td>
        <td style="color:${pend > 0 ? '#dc2626' : '#059669'}">${esc(fmt(pend))}</td>
        <td>
          ${pend > 0
            ? `<button type="button" class="btn btn-sm btn-success" data-action="settle" data-shop-id="${Number(s.shop_id)}" data-shop-name="${esc(s.shop_name)}" data-amount="${esc(pend.toFixed(2))}">✅ Mark Settled</button>`
            : '<span class="badge badge-green">Settled</span>'}
        </td>
      </tr>`;
    }).join('');
  } catch (e) {
    console.error(e);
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
    alert(`One-time pairing code for ${shopName} (valid 15 min, single use):\n\n${d.pairing_code}`);
  } catch (e) {
    alert('Error: ' + e.message);
  }
}

// Download the shop PC app with this shop's settings inside (open /admin on the shop PC, tap this, unzip, double-click PrintQ).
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
    list.innerHTML = '<div style="color:#B91C1C;font-size:.85rem">Could not load signups. Tap Refresh on the shops list to try again.</div>';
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
    const msg = `Hi ${d.owner_name || ''}! Your PrintQ shop "${d.name}" is approved.\n`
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

// ---- Signup link + UPI settings ----
async function loadPlatform() {
  try {
    const r = await apiFetch(`${API}/api/admin/platform`);
    if (!r.ok) return;
    const d = await r.json();
    document.getElementById('platUpi').value = d.upi_id || '';
    document.getElementById('platPayee').value = d.payee_name || 'PrintQ';
    document.getElementById('platFee').value = d.fee;
    const link = `${location.origin}/join`;
    document.getElementById('joinLink').textContent = link;
    document.getElementById('btnShareJoin').href = waLink('', `Open your print shop on PrintQ: ${link}`);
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
  document.getElementById('btnRefreshShops').addEventListener('click', () => { loadSignups(); loadShops(); });
  document.getElementById('btnSavePlat').addEventListener('click', savePlatform);
  document.getElementById('btnCopyJoin').addEventListener('click', copyJoinLink);
  document.getElementById('signupList').addEventListener('click', e => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const id = Number(btn.dataset.shopId);
    if (btn.dataset.action === 'approve') approveSignup(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'reject') rejectSignup(id, btn.dataset.shopName || '');
  });
  document.getElementById('btnRefreshComm').addEventListener('click', loadCommission);
  document.getElementById('loginPwd').addEventListener('keydown', e => {
    if (e.key === 'Enter') doLogin();
  });

  document.getElementById('shopsBody').addEventListener('click', e => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const id = Number(btn.dataset.shopId);
    if (btn.dataset.action === 'pc-app') downloadPcApp(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'pair-code') newPairingCode(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'reset-pw') resetOwnerPassword(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'save-shop') saveShopTerms(id, btn.dataset.shopName || '');
    if (btn.dataset.action === 'toggle-shop') toggleShop(id, btn.dataset.active === '1');
  });
  document.getElementById('shopsBody').addEventListener('keydown', e => {
    if (e.key === 'Enter' && e.target.dataset && e.target.dataset.action === 'comm-input') {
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
