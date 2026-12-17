from __future__ import annotations


USERS_HTML = r"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Пользователи — Tanker Watch</title>
  <style nonce="__CSP_NONCE__">
    :root{color-scheme:dark;--bg:#061019;--panel:#0d1a25;--panel-hi:#122433;--line:rgba(150,190,215,.17);--text:#f3f8fb;--muted:#8ca3b3;--cyan:#40d8e8;--green:#4ddd91;--red:#ff6b76;--amber:#ffbd3d}
    *{box-sizing:border-box}body{margin:0;min-height:100vh;background:radial-gradient(circle at 12% -10%,rgba(42,117,153,.28),transparent 36%),linear-gradient(150deg,#081520,#061019 52%,#07131c);color:var(--text);font:15px/1.45 Inter,"Segoe UI",Arial,sans-serif}
    main{width:min(1120px,100%);margin:auto;padding:22px}header,.panel{background:linear-gradient(145deg,rgba(18,36,51,.92),rgba(10,23,34,.94));border:1px solid var(--line);border-radius:16px;box-shadow:0 16px 48px rgba(0,0,0,.22)}
    header{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:14px 16px;margin-bottom:16px}.brand{display:flex;align-items:center;gap:12px}.mark{display:grid;place-items:center;width:42px;height:42px;border-radius:12px;color:#071018;font-weight:900;background:linear-gradient(145deg,var(--amber),#ff8b38)}h1{font-size:25px;margin:0}.subtitle,.hint,.meta{color:var(--muted);font-size:12px}.back{padding:8px 12px;border:1px solid rgba(64,216,232,.3);border-radius:10px;color:var(--cyan);background:rgba(64,216,232,.08);text-decoration:none;font-weight:700}
    .grid{display:grid;grid-template-columns:minmax(0,.85fr) minmax(0,1.15fr);gap:16px}.panel{padding:18px;margin-bottom:16px}h2{font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:var(--muted);margin:0 0 13px}.form{display:flex;gap:8px}input{min-width:0;flex:1;padding:10px 11px;border:1px solid var(--line);border-radius:9px;color:var(--text);background:#07141e;font:inherit}button{padding:9px 12px;border:1px solid var(--line);border-radius:9px;color:var(--text);background:#0a1924;font:inherit;font-weight:700;cursor:pointer}button:hover:not(:disabled){border-color:var(--cyan)}button:disabled{opacity:.45;cursor:default}.primary{color:#071018;border:0;background:linear-gradient(135deg,var(--cyan),#8deaf3)}.danger{color:var(--red);border-color:rgba(255,107,118,.35)}.success{color:var(--green);border-color:rgba(77,221,145,.35)}
    .code-result{display:none;margin-top:13px;padding:13px;border:1px solid rgba(77,221,145,.35);border-radius:11px;background:rgba(77,221,145,.08)}.code-result.visible{display:block}.code-row{display:flex;gap:8px;margin-top:8px}.code-row input{font:700 17px/1.2 ui-monospace,Consolas,monospace;color:var(--green)}.notice{min-height:22px;margin-top:8px;color:var(--muted);font-size:12px}.notice.error{color:var(--red)}
    .list{display:grid;gap:8px}.item{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:12px;padding:11px 12px;border:1px solid var(--line);border-radius:11px;background:rgba(5,15,23,.58)}.item strong,.item span{display:block;overflow:hidden;text-overflow:ellipsis}.name{white-space:nowrap}.key{font:12px ui-monospace,Consolas,monospace;color:var(--cyan)}.badges{display:flex;gap:5px;flex-wrap:wrap;margin-top:5px}.badge{display:inline-flex!important;padding:2px 6px;border-radius:999px;background:rgba(140,163,179,.12);color:var(--muted);font-size:10px}.badge.owner{color:var(--amber)}.badge.active{color:var(--green)}.badge.blocked,.status-used,.status-revoked,.status-expired{color:var(--red)}.status-pending{color:var(--green)}.empty{padding:12px;color:var(--muted);text-align:center;border:1px dashed var(--line);border-radius:10px}.section-head{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:12px}.section-head h2{margin:0}.counter{color:var(--muted);font-size:12px}
    @media(max-width:780px){main{padding:12px}.grid{grid-template-columns:1fr}header{align-items:flex-start;flex-direction:column}.back{width:100%;text-align:center}.form,.code-row{flex-direction:column}.item{grid-template-columns:1fr}.item button{width:100%}}
  </style>
</head>
<body>
<main>
  <header><div class="brand"><div class="mark">TW</div><div><h1>Пользователи</h1><div class="subtitle">Доступ к Telegram-боту · v__APP_VERSION__</div></div></div><a class="back" href="/">← Назад к камере</a></header>
  <div class="grid">
    <div>
      <section class="panel">
        <h2>Новый одноразовый код</h2>
        <div class="form"><input id="label" type="text" maxlength="80" autocomplete="off" placeholder="Имя или комментарий (необязательно)"><button id="create" class="primary" type="button">Создать код</button></div>
        <div id="code-result" class="code-result"><strong>Код создан — он показывается полностью только сейчас</strong><div class="code-row"><input id="new-code" type="text" readonly><button id="copy" type="button">Копировать</button></div><div class="hint">Код действует 7 дней и сработает только один раз.</div></div>
        <div id="notice" class="notice"></div>
      </section>
      <section class="panel"><div class="section-head"><h2>Последние коды</h2><span id="codes-count" class="counter">—</span></div><div id="codes" class="list"><div class="empty">Загрузка…</div></div></section>
    </div>
    <section class="panel"><div class="section-head"><h2>Зарегистрированные пользователи</h2><span id="users-count" class="counter">—</span></div><div id="users" class="list"><div class="empty">Загрузка…</div></div></section>
  </div>
</main>
<script nonce="__CSP_NONCE__">
  const q=id=>document.getElementById(id),csrfToken='__CSRF_TOKEN__';
  const esc=value=>String(value).replace(/[&<>'"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
  const when=value=>{const date=new Date(value);return Number.isNaN(date.valueOf())?'—':date.toLocaleString('ru-RU')};
  async function request(path,payload){const response=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrfToken},body:JSON.stringify(payload)});const data=await response.json().catch(()=>({}));if(!response.ok)throw new Error(data.error||'Операция не выполнена');return data}
  function renderUsers(users){q('users-count').textContent=users.length; q('users').innerHTML=users.length?users.map(user=>{const title=user.username?`@${user.username}`:(user.first_name||'Без имени');const action=user.blocked?'Разблокировать':'Заблокировать';return `<article class="item"><div><strong class="name">${esc(title)}</strong><span class="key">${esc(user.user_key)}</span><div class="badges">${user.owner?'<span class="badge owner">владелец</span>':''}<span class="badge ${user.blocked?'blocked':user.active?'active':''}">${user.blocked?'заблокирован':user.active?'активен':'отключил уведомления'}</span><span class="badge">с ${esc(when(user.registered_at))}</span></div></div>${user.owner?'':`<button class="${user.blocked?'success':'danger'}" type="button" data-user-key="${esc(user.user_key)}" data-blocked="${user.blocked?'1':'0'}">${action}</button>`}</article>`}).join(''):'<div class="empty">Пользователей пока нет</div>'}
  const statusTitles={pending:'действует',used:'использован',revoked:'отозван',expired:'истёк'};
  function renderCodes(codes){q('codes-count').textContent=codes.length; q('codes').innerHTML=codes.length?codes.map(code=>`<article class="item"><div><strong>${esc(code.label||'Без комментария')}</strong><span class="meta">••••-${esc(code.hint)} · до ${esc(when(code.expires_at))}</span><span class="status-${esc(code.status)}">${esc(statusTitles[code.status]||code.status)}</span></div>${code.status==='pending'?`<button class="danger" type="button" data-revoke-id="${Number(code.id)}">Отозвать</button>`:''}</article>`).join(''):'<div class="empty">Коды ещё не создавались</div>'}
  async function load(){try{const response=await fetch('/api/users',{cache:'no-store'});if(!response.ok)throw new Error();const data=await response.json();renderUsers(data.users||[]);renderCodes(data.codes||[])}catch(error){q('notice').textContent='Не удалось загрузить данные';q('notice').classList.add('error')}}
  q('create').addEventListener('click',async()=>{const button=q('create');button.disabled=true;q('notice').textContent='';try{const data=await request('/api/invite-codes',{label:q('label').value});q('new-code').value=data.code;q('code-result').classList.add('visible');q('label').value='';await load()}catch(error){q('notice').textContent=error.message;q('notice').classList.add('error')}finally{button.disabled=false}});
  q('copy').addEventListener('click',async()=>{const input=q('new-code');input.select();try{if(navigator.clipboard)await navigator.clipboard.writeText(input.value);q('notice').textContent='Код скопирован'}catch(error){q('notice').textContent='Код выделен — нажмите Ctrl+C'}});
  q('users').addEventListener('click',async event=>{const button=event.target.closest('[data-user-key]');if(!button)return;button.disabled=true;try{await request('/api/users/block',{user_key:button.dataset.userKey,blocked:button.dataset.blocked!=='1'});await load()}catch(error){q('notice').textContent=error.message;q('notice').classList.add('error')}finally{button.disabled=false}});
  q('codes').addEventListener('click',async event=>{const button=event.target.closest('[data-revoke-id]');if(!button)return;button.disabled=true;try{await request('/api/invite-codes/revoke',{id:Number(button.dataset.revokeId)});await load()}catch(error){q('notice').textContent=error.message;q('notice').classList.add('error')}finally{button.disabled=false}});
  load();
</script>
</body>
</html>"""
