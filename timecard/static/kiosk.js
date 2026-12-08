(() => {
  const $ = (id) => document.getElementById(id);
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const WEEK = ['日', '月', '火', '水', '木', '金', '土'];
  const RESET_MS = 15000; // 一定時間操作がなければ入力をクリア（共用端末のため）
  let resetTimer = null;
  let focused = $('code');

  // 時計
  // 端末の設定ではなく、アプリのタイムゾーン（既定: 日本時間）で表示する
  const timeZone = document.querySelector('meta[name="app-timezone"]').content;
  const fmt = new Intl.DateTimeFormat('en-US', {
    timeZone, year: 'numeric', month: 'numeric', day: 'numeric', weekday: 'short',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  });
  const WD = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 };
  const tick = () => {
    const v = Object.fromEntries(fmt.formatToParts(new Date()).map((x) => [x.type, x.value]));
    $('clock-date').textContent = `${v.year}年${v.month}月${v.day}日（${WEEK[WD[v.weekday]]}）`;
    $('clock-time').textContent = `${v.hour}:${v.minute}:${v.second}`;
  };
  tick();
  setInterval(tick, 1000);

  // テンキー
  ['code', 'pin'].forEach((id) => $(id).addEventListener('focus', () => (focused = $(id))));
  $('numpad').addEventListener('click', (e) => {
    const key = e.target.dataset.key;
    if (!key) return;
    if (key === 'C') focused.value = '';
    else if (key === '←') focused.value = focused.value.slice(0, -1);
    else focused.value += key;
    focused.focus();
  });

  const post = async (url, body) => {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      body: JSON.stringify(body),
    });
    let data = {};
    try { data = await res.json(); } catch (_) { data = { ok: false, error: '通信エラーが発生しました' }; }
    return data;
  };

  const toast = (msg, kind = 'success') => {
    const t = $('toast');
    t.textContent = msg;
    t.className = `toast toast-${kind}`;
    t.hidden = false;
    clearTimeout(t._timer);
    t._timer = setTimeout(() => (t.hidden = true), 4000);
  };

  const render = (data) => {
    $('who').innerHTML = '';
    const name = document.createElement('strong');
    name.textContent = `${data.name} さん`;
    const badge = document.createElement('span');
    badge.className = `badge status-${data.status}`;
    badge.textContent = data.status_label;
    $('who').append(name, ' ', badge);
    $('who').classList.remove('muted');
    document.querySelectorAll('.btn-action').forEach((b) => {
      b.disabled = !data.allowed.includes(b.dataset.kind);
    });
    $('today').innerHTML = '';
    data.today.forEach((p) => {
      const li = document.createElement('li');
      li.textContent = `${p.time}　${p.kind}`;
      $('today').appendChild(li);
    });
  };

  const reset = () => {
    $('code').value = '';
    $('pin').value = '';
    $('who').textContent = '社員番号と PIN を入力してください';
    $('who').classList.add('muted');
    $('today').innerHTML = '';
    document.querySelectorAll('.btn-action').forEach((b) => (b.disabled = true));
    $('code').focus();
  };

  const scheduleReset = (ms = RESET_MS) => {
    clearTimeout(resetTimer);
    resetTimer = setTimeout(reset, ms);
  };

  const creds = () => ({ code: $('code').value.trim(), pin: $('pin').value.trim() });

  $('auth-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const data = await post('/api/status', creds());
    if (!data.ok) { toast(data.error, 'error'); $('pin').value = ''; return; }
    render(data);
    scheduleReset();
  });

  document.querySelectorAll('.btn-action').forEach((btn) => {
    btn.addEventListener('click', async () => {
      document.querySelectorAll('.btn-action').forEach((b) => (b.disabled = true));
      const data = await post('/api/punch', { ...creds(), kind: btn.dataset.kind });
      if (!data.ok) { toast(data.error, 'error'); scheduleReset(3000); return; }
      render(data);
      document.querySelectorAll('.btn-action').forEach((b) => (b.disabled = true));
      toast(data.message);
      scheduleReset(3000);
    });
  });
})();
