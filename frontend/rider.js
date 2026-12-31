/* Varna Rider page: sign up, sign in, wallet, withdraw. Runs in the rider's phone browser; nothing to install. */
(function () {
  const $ = id => document.getElementById(id);
  const TOKEN_KEY = 'varna_rider_token';
  let me = null;

  // Everything that came from the server goes through esc() before it is put into the page.
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function rupees(n) { const x = Number(n); return '₹' + x.toLocaleString('en-IN', { minimumFractionDigits: Number.isInteger(x) ? 0 : 2, maximumFractionDigits: 2 }); }
  function when(iso) {
    if (!iso) return '';
    const d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + 'Z');     // the server sends UTC without a Z
    return isNaN(d) ? '' : d.toLocaleString('en-IN', { day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' });
  }
  function getToken() { try { return localStorage.getItem(TOKEN_KEY) || ''; } catch (_) { return ''; } }
  function setToken(t) { try { t ? localStorage.setItem(TOKEN_KEY, t) : localStorage.removeItem(TOKEN_KEY); } catch (_) {} }

  function view(id) {
    ['authView', 'doneView', 'walletView'].forEach(v => $(v).classList.toggle('on', v === id));
    $('signout').hidden = id !== 'walletView';
    window.scrollTo(0, 0);
  }
  function say(id, text, kind) {
    const el = $(id);
    el.textContent = text || '';
    el.className = 'msg ' + (kind || 'err');
    el.style.display = text ? 'block' : 'none';
  }
  function problem(data, status) {
    if (data && typeof data.detail === 'string') return data.detail;
    if (status === 429) return 'Too many tries. Please wait a little and try again.';
    return 'Something went wrong. Please try again.';
  }

  async function call(method, path, body, authed) {
    const headers = { 'Content-Type': 'application/json' };
    if (authed) headers.Authorization = 'Bearer ' + getToken();
    let res;
    try {
      res = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : undefined });
    } catch (_) {
      return { ok: false, status: 0, data: { detail: 'No internet. Please check your connection and try again.' } };
    }
    let data = null;
    try { data = await res.json(); } catch (_) {}
    if (res.status === 401 && authed) {            // signed out by the server: suspended, password changed, or the week is over
      setToken('');
      me = null;
      showAuth('Please sign in again.');
    }
    return { ok: res.ok, status: res.status, data };
  }

  // ---------------------------------------------------------------- signed out
  function showAuth(notice) {
    view('authView');
    tab('in');
    say('inMsg', notice || '', 'err');
  }
  function tab(which) {
    $('tabIn').classList.toggle('on', which === 'in');
    $('tabUp').classList.toggle('on', which === 'up');
    $('inForm').hidden = which !== 'in';
    $('upForm').hidden = which !== 'up';
  }

  async function signIn() {
    say('inMsg', '');
    $('inGo').disabled = true;
    const r = await call('POST', '/api/rider/login', { phone: $('inPhone').value, password: $('inPass').value }, false);
    $('inGo').disabled = false;
    if (!r.ok) { say('inMsg', problem(r.data, r.status)); return; }
    setToken(r.data.access_token);
    $('inPass').value = '';
    await openWallet();
  }

  async function signUp() {
    say('upMsg', '');
    $('upGo').disabled = true;
    const r = await call('POST', '/api/rider/signup', {
      name: $('upName').value, phone: $('upPhone').value, upi_id: $('upUpi').value, password: $('upPass').value,
    }, false);
    $('upGo').disabled = false;
    if (!r.ok) { say('upMsg', problem(r.data, r.status)); return; }
    $('upPass').value = '';
    $('doneText').textContent = 'Your sign-up is waiting for approval. When it is approved, sign in here with your phone number and password.';
    view('doneView');
  }

  // ---------------------------------------------------------------- signed in
  async function openWallet() {
    const m = await call('GET', '/api/rider/me', null, true);
    if (!m.ok) { if (m.status !== 401) showAuth(problem(m.data, m.status)); return; }
    me = m.data;
    view('walletView');
    $('hello').textContent = 'Hello, ' + me.name;
    $('acPhone').textContent = me.phone;
    $('acName').value = me.name;
    $('acUpi').value = me.upi_id;
    await refresh();
  }

  async function refresh() {
    const r = await call('GET', '/api/rider/wallet', null, true);
    if (!r.ok) { if (r.status !== 401) say('wdMsg', problem(r.data, r.status)); return; }
    const w = r.data;
    me.balance = w.balance;
    $('bal').textContent = rupees(w.balance);
    const below = w.balance < w.min_withdrawal;
    $('barBox').hidden = !below;
    $('bar').style.width = Math.max(0, Math.min(100, (w.balance / w.min_withdrawal) * 100)) + '%';
    const waiting = w.withdrawals.find(x => x.status === 'requested');
    $('barText').textContent = below
      ? 'Withdraw when your wallet has ' + rupees(w.min_withdrawal) + '. ' + rupees(w.min_withdrawal - w.balance) + ' to go.'
      : (waiting ? '' : 'You can withdraw now.');
    $('wdGo').disabled = !w.can_withdraw;
    $('wdGo').textContent = w.can_withdraw ? 'Withdraw ' + rupees(w.balance) + ' to my UPI' : 'Withdraw';
    $('wdGo').dataset.amount = w.balance;

    const open = $('open');
    open.hidden = !waiting;
    if (waiting) open.innerHTML = '<b>' + esc(rupees(waiting.amount)) + '</b> is waiting to be paid to <b>' + esc(waiting.upi_id)
      + '</b>. You will get it in your UPI app soon.';

    const label = e => {
      if (e.kind === 'earning') return 'Delivery' + (e.job_id ? ' (order ' + esc(e.job_id) + ')' : '');
      if (e.kind === 'withdrawal') return 'Withdrawal asked';
      if (e.kind === 'withdrawal_reversed') return 'Money returned to your wallet';
      return 'Adjustment';
    };
    $('entries').innerHTML = w.entries.map(e =>
      '<li><div>' + label(e) + '<small>' + esc(when(e.created_at)) + (e.note ? ' · ' + esc(e.note) : '') + '</small></div>'
      + '<span class="' + (e.amount >= 0 ? 'plus' : 'minus') + '">' + (e.amount >= 0 ? '+' : '−') + esc(rupees(Math.abs(e.amount))) + '</span></li>').join('');
    $('noEntries').hidden = w.entries.length > 0;

    const words = { requested: 'Waiting', paid: 'Paid', rejected: 'Not paid' };
    $('wdCard').hidden = w.withdrawals.length === 0;
    $('wds').innerHTML = w.withdrawals.map(x =>
      '<li><div>' + esc(rupees(x.amount)) + ' to ' + esc(x.upi_id)
      + '<small>' + esc(when(x.paid_at || x.requested_at))
      + (x.status === 'paid' && x.reference ? ' · UPI ref ' + esc(x.reference) : '')
      + (x.status === 'rejected' && x.note ? ' · ' + esc(x.note) : '') + '</small></div>'
      + '<span class="tag ' + esc(x.status) + '">' + esc(words[x.status] || x.status) + '</span></li>').join('');
  }

  async function withdraw() {
    say('wdMsg', '');
    const amount = Number($('wdGo').dataset.amount || 0);
    if (!window.confirm('Withdraw ' + rupees(amount) + ' to ' + me.upi_id + '?\nCheck that this UPI ID is right.')) return;
    $('wdGo').disabled = true;
    const r = await call('POST', '/api/rider/withdraw', null, true);
    if (!r.ok) say('wdMsg', problem(r.data, r.status));
    else say('wdMsg', 'Done. It will be paid to your UPI soon.', 'ok');
    await refresh();
  }

  async function saveAccount() {
    say('acMsg', '');
    const body = { name: $('acName').value };
    if ($('acUpi').value.trim() !== me.upi_id) { body.upi_id = $('acUpi').value; body.password = $('acPass').value; }
    const r = await call('PATCH', '/api/rider/me', body, true);
    if (!r.ok) { if (r.status !== 401) say('acMsg', problem(r.data, r.status)); return; }
    me = Object.assign(me, r.data);
    $('acPass').value = '';
    $('hello').textContent = 'Hello, ' + me.name;
    say('acMsg', 'Saved.', 'ok');
    await refresh();
  }

  async function changePassword() {
    say('pwMsg', '');
    const r = await call('POST', '/api/rider/password', { current_password: $('pwOld').value, new_password: $('pwNew').value }, true);
    if (!r.ok) { if (r.status !== 401) say('pwMsg', problem(r.data, r.status)); return; }
    setToken(r.data.access_token);                // the old password's sessions are over; this phone carries on with the new one
    $('pwOld').value = '';
    $('pwNew').value = '';
    say('pwMsg', 'Password changed.', 'ok');
  }

  function signOut() { setToken(''); me = null; showAuth(''); }

  // ---------------------------------------------------------------- wiring
  $('tabIn').onclick = () => tab('in');
  $('tabUp').onclick = () => tab('up');
  $('inGo').onclick = signIn;
  $('upGo').onclick = signUp;
  $('doneBack').onclick = () => showAuth('');
  $('inShow').onchange = e => { $('inPass').type = e.target.checked ? 'text' : 'password'; };
  $('upShow').onchange = e => { $('upPass').type = e.target.checked ? 'text' : 'password'; };
  $('wdGo').onclick = withdraw;
  $('acSave').onclick = saveAccount;
  $('pwSave').onclick = changePassword;
  $('signout').onclick = signOut;
  ['inPhone', 'inPass'].forEach(id => $(id).addEventListener('keydown', e => { if (e.key === 'Enter') signIn(); }));

  if (getToken()) openWallet(); else showAuth('');
})();
