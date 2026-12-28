'use strict';

const $=s=>document.querySelector(s);
const paths={
 branch:'M6 3v12m0 0a3 3 0 1 0 0 6 3 3 0 0 0 0-6zm3 2q9 0 9-8m0 0a3 3 0 1 0 0-6 3 3 0 0 0 0 6z',
 plus:'M12 5v14M5 12h14',x:'M6 6l12 12M6 18 18 6',arrow:'M3 12h17m-6-6 6 6-6 6',
 send:'M3 10 21 3l-7 18-3-8zM11 13 21 3',
 code:'M7 7 2 12l5 5m10-10 5 5-5 5m-3-13-4 16',
 review:'M16 16l5 5M18 10a8 8 0 1 0-16 0 8 8 0 0 0 16 0M7 10l2 2 4-4',
 verify:'M12 2l9 4v6q0 6-9 10-9-4-9-10V6zM8 12l3 3 5-6',
 ok:'M8 3H4v18h16V3h-4M8 2h8v4H8zM8 13l3 3 5-6',
 merge:'M6 7a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zm0 10a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5zM6 7v10M6 7q0 9 10 9m3 2.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5z',
 clip:'M20 11 11 20a5.7 5.7 0 0 1-8-8l9-9a4 4 0 0 1 6 6l-9 9a2.1 2.1 0 0 1-3-3l9-9',
 alert:'M12 3 2 20h20zM12 9v4m0 3v.3',clock:'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M12 6v6l4 2',
 done:'m4 12 5 5L20 6',tip:'M9 18h6m-5 4h4M9 15c0-2-4-2-4-7a7 7 0 0 1 14 0c0 5-4 5-4 7',
 file:'M5 2h9l5 5v15H5zM14 2v6h5M9 12h6m-6 4h4',
 lead:'M3 4h18v6H3zM12 10v5M5 18v-3h14v3M3 18h4v4H3zM17 18h4v4h-4z'
};
const icon=(key,cls='')=>'<svg class="'+cls+'" viewBox="0 0 24 24" aria-hidden="true"><path d="'+paths[key]+'"/></svg>';
document.querySelectorAll('[data-i]').forEach(n=>n.outerHTML=icon(n.dataset.i));
const esc=v=>String(v).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');

const symbols = {lead:'lead', queued:'send', coder:'code', prepare:'branch', reviewer:'review',
                 verifier:'verify', ui:'ok', merge:'merge'};
const filters = {
  '全部': () => true,
  '需处理': t => t.attention,
  '进行中': t => !t.terminal && !t.attention,
  '已合入': t => t.state === 'merged'
};
// Only this tab may reuse the credential on reload. Never persist drafts or task data.
let token = location.hash.slice(1);
try { token ||= sessionStorage.getItem('flow') || '' } catch {}
// Leaf's offscreen WebKit view can report hidden even when its Rex pane is visible.
const leaf = token.startsWith('leaf.') || history.state?.leaf === true;
history.replaceState({leaf}, '', '/');
let snapshot, etag, selected, filter = '全部', timer, pending;
let revoked = false;
const viewer = $('#viewer'), editor = $('#editor');

function notice(text = '') {
  $('#notice').textContent = text;
  $('#notice').hidden = !text;
}

function showSyncWarning(show) {
  for (const warning of document.querySelectorAll('.sync-warning')) warning.hidden = !show;
}

function badge(t) {
  const [tone, symbol] = ({
    blocked:['red','alert'], failed:['red','alert'], merged:['green','done'],
    cancelled:['grey','x'], queued:['grey','send']
  })[t.state] || (t.attention ? ['gold','clock'] : ['', symbols[t.stage]]);
  return '<span class="tag '+tone+'">'+icon(symbol)+esc(t.label)+'</span>';
}

function heading(t) {
  const date = t.updated ? new Date(t.updated * 1000) : null;
  const time = date ? date.toTimeString().slice(0,5) : '—';
  const day = date && date.toDateString() !== new Date().toDateString()
    ? (date.getMonth()+1)+'/'+date.getDate()+' ' : '';
  return '<span class="row"><span class="mono">'+esc(t.id)+'</span>'+badge(t)+
    '</span><time>'+day+time+'</time>';
}

function matches(t) {
  return filters[filter] ? filters[filter](t) : t.stage === filter;
}

function renderDetail() {
  const t = snapshot.tasks.find(t => t.id === selected);
  const stage = t && snapshot.stations.findIndex(s => s.id === t.stage);
  $('#step').textContent = t ? snapshot.stations[stage].name+' · '+(stage+1)+'/8' : '';
  let html = '<p class="empty">'+(selected ? '任务已不可用，请重新选择' : '选择任务后查看详情')+'</p>';
  if (t) {
    const fact = (name, value) => '<span>'+name+'</span><div>'+esc(value)+'</div>';
    const sha = [t.base,t.head].filter(Boolean).map(v => v.slice(0,10)).join(' → ');
    html = (!matches(t) ? '<p class="notice">已移出当前筛选 · 仍在查看原任务</p>' : '') +
      '<div class="head row">'+heading(t)+'</div><div class="summary"><h2>'+esc(t.title)+'</h2>'+
      '<p>'+esc(t.note)+'</p></div>'+
      (t.conflicts.length ? '<div class="conflicts">'+t.conflicts.map(p => '<code>'+esc(p)+'</code>').join('')+'</div>' : '')+
      '<div class="facts">'+fact('分支', (t.branch || '尚未派发')+' → '+snapshot.branch)+
      (sha ? fact(t.head ? '候选' : '基线', sha) : '')+
      fact('预约路径',t.paths.join('\n') || '派发时独占仓库')+
      fact('界面范围',t.scopes.join('、') || '无')+
      (t.files.length ? fact('附件',t.files.map(f => f.name+' · '+f.size.toLocaleString()+' B').join('\n')) : '')+
      '</div><div class="advice"><b class="row">'+icon('tip')+'建议命令</b><code>'+esc(t.command)+'</code></div>'+
      '<div class="summary"><h3>任务简报</h3><p>'+esc(t.brief || '未填写简报')+'</p></div>';
  }
  for (const pane of [$('#info'), $('#smallInfo')]) {
    if (pane.innerHTML !== html) pane.innerHTML = html;
  }
}

function render() {
  const focus = document.activeElement.dataset.key;
  const focusedCard = document.activeElement.closest('.task');
  const restore = focusedCard && focusedCard.getBoundingClientRect().bottom > 0 &&
    focusedCard.getBoundingClientRect().top < innerHeight;
  const visible = snapshot.tasks.filter(matches);
  if (!selected) selected = visible[0]?.id;
  const station = snapshot.stations.find(s => s.id === filter);
  $('#flow').innerHTML = snapshot.stations.map(({id,name}, i) => {
    const here = snapshot.tasks.filter(t => t.stage === id);
    const tone = here.some(t => ['failed','blocked'].includes(t.state)) ? 'blocked' :
      here.some(t => t.attention) ? 'warning' : here.some(t => !t.terminal) ? 'live' : '';
    return '<button class="station '+tone+'" data-key="'+id+'" aria-label="'+name+'，'+here.length+
      ' 个任务" aria-pressed="'+(filter === id)+'">'+icon(symbols[id])+'<span class="num">'+here.length+
      '</span><strong>'+name+'</strong>'+(i === 7 ? '' : icon('arrow','arrow'))+'</button>';
  }).join('');
  $('#count').textContent = (station ? '· '+station.name+' ' : '')+visible.length;
  $('#filters').innerHTML = station ? '<button class="link" data-key="全部">清除筛选 '+icon('x')+'</button>' :
    Object.keys(filters).map(name => '<button data-key="'+name+'" aria-pressed="'+(filter===name)+'">'+name+'</button>').join('');
  $('#tasks').innerHTML = visible.map(t => {
    const note = t.conflicts.length ? t.conflicts[0]+' · '+t.note : t.note === t.label ? t.branch || snapshot.branch : t.note;
    return '<button class="task" data-key="'+esc(t.id).replaceAll('"','&quot;')+'" aria-pressed="'+(t.id===selected)+'">'+
      heading(t)+'<strong>'+esc(t.title)+'</strong><span class="meta row">'+icon(t.conflicts.length ? 'file':'branch')+
      '<span class="truncate">'+esc(note)+'</span></span></button>';
  }).join('') || '<div class="sheet empty">'+(snapshot.tasks.length ?
    '当前筛选没有任务<button class="link" data-key="全部">查看全部</button>' : '项目中还没有任务')+'</div>';
  renderDetail();
  if (focus) {
    const next = [...document.querySelectorAll('[data-key]')].find(el => el.dataset.key === focus);
    next?.focus({preventScroll:true});
    if (restore) next?.scrollIntoView({block:'nearest'});
  }
}

$('main').addEventListener('click', e => {
  const button = e.target.closest('[data-key]');
  if (!button) return;
  const key = button.dataset.key;
  if (button.classList.contains('task')) {
    selected = key;
    for (const b of document.querySelectorAll('.task')) b.setAttribute('aria-pressed', String(b === button));
    renderDetail();
    $('#info').scrollTop = 0;
    if ($('#mini').offsetWidth) {
      viewer.showModal();
      viewer.scrollTop = 0;
    }
  } else {
    filter = key === filter ? '全部' : key;
    selected = null;
    render();
    $('#info').scrollTop = 0;
  }
});

async function request(path, options = {}) {
  const response = await fetch(path, {...options, cache:'no-store', redirect:'error',
    signal:AbortSignal.timeout(path === '/api/tasks' ? 120000 : 12000),
    headers:{...options.headers, Authorization:'Bearer '+token}});
  if (response.status === 403) {
    revoked = true;
    token = '';
    clearTimeout(timer);
    try { sessionStorage.removeItem('flow') } catch {}
    document.title = 'rex-flow';
    snapshot = etag = selected = null;
    for (const id of ['tasks','info','smallInfo','filters','flow','count','branch','mode','project','step']) $('#'+id).replaceChildren();
    $('#add').hidden = true;
    viewer.close();
    editor.close();
    notice('链接无效或权限已变更，请从 Rex 重新打开。');
    $('#sync').textContent = '已断开';
    $('#sync').className = 'offline';
    throw Error($('#notice').textContent);
  }
  return response;
}

async function refresh() {
  clearTimeout(timer);
  if (pending) return pending;
  pending = (async () => {
    try {
      if (!token) throw Error('请从 Rex 打开包含授权信息的完整链接。');
      if (token.startsWith('leaf.')) {
        token = token.slice(5);
        const exchange = await request('/api/leaf',{method:'POST'});
        if (!exchange.ok) throw Error('Leaf 连接失败，请重新打开。');
        token = (await exchange.json()).token;
      }
      const r = await request('/api/board', {headers:etag ? {'If-None-Match':etag} : {}});
      if (!token) return;
      if (r.status !== 304) {
        if (!r.ok) throw Error();
        // A concurrent submission may have revoked access while the body was loading.
        const next = await r.json();
        if (!token) return;
        snapshot = next;
        $('#project').textContent = snapshot.project;
        document.title = snapshot.project+' · rex-flow';
        $('#branch').textContent = snapshot.branch;
        $('#mode').textContent = snapshot.allowAdd ? '可录入' : '只读';
        $('#add').hidden = !snapshot.allowAdd;
        render();
        etag = r.headers.get('ETag');
      }
      try { sessionStorage.setItem('flow', token) } catch {}
      $('#sync').className = 'online';
      $('#sync').textContent = '已同步 · #'+snapshot.seq;
      showSyncWarning(false);
      if ($('#notice').dataset.error) {
        delete $('#notice').dataset.error;
        notice();
      }
    } catch (e) {
      if (revoked) return;
      $('#sync').className = 'offline';
      $('#sync').textContent = '未连接';
      showSyncWarning(true);
      $('#notice').dataset.error = '1';
      notice(token ? '刷新失败，当前内容可能已过期。请确认服务仍在运行，页面会自动重试。' : e.message);
    }
  })();
  await pending;
  pending = null;
  if (token && (leaf || !document.hidden)) timer = setTimeout(refresh, 3000);
}
$('#refresh').onclick = refresh;
document.addEventListener('visibilitychange', () => {
  if (document.hidden && !leaf) clearTimeout(timer);
  else refresh();
});
for (const dialog of [viewer,editor]) {
  dialog.querySelector('.close').onclick = () => dialog.close();
  dialog.addEventListener('click', e => {if (e.target === dialog && !saving) dialog.close()});
}

let files = [], saving = false, submission;
const field = id => $('#'+id).value;
const owned = () => field('paths').split('\n').map(p => p.trim()).filter(Boolean);
$('#paths').oninput = () => {
  $('#range').textContent = owned().length ? '已填写 '+owned().length+' 条路径' : '未填路径，派发时独占仓库';
};
$('#add').onclick = () => {editor.showModal(); $('#title').focus()};
editor.oncancel = e => {if (saving) e.preventDefault()};
$('#draft').oninput = () => { submission = null; $('#error').textContent = '' };

function renderFiles() {
  submission = null;
  $('#picked').innerHTML = files.map(({file,url},i) =>
    '<div class="attachment">'+(url ? '<img alt="附件缩略图" src="'+url+'">' : icon('file'))+
    '<span class="truncate">'+esc(file.name)+'</span><button aria-label="移除第 '+(i+1)+
    ' 个附件" class="close" type="button" data-index="'+i+'">'+icon('x')+'</button></div>').join('');
}
$('#files').onchange = e => {
  const incoming = [...e.target.files];
  e.target.value = '';
  if (files.length + incoming.length > 12 ||
      [...files.map(f => f.file), ...incoming].reduce((n,f) => n+f.size,0) > 64*1024*1024) {
    $('#error').textContent = '最多 12 个附件，合计不超过 64 MiB。本次选择未添加。';
    return;
  }
  for (const file of incoming) {
    const image = /^image\/(jpeg|png|gif|webp|avif|heic)$/i.test(file.type);
    files.push({file,url:image ? URL.createObjectURL(file) : null});
  }
  renderFiles();
};
$('#picked').onclick = e => {
  const button = e.target.closest('[data-index]');
  if (!button) return;
  const [item] = files.splice(Number(button.dataset.index),1);
  if (item.url) URL.revokeObjectURL(item.url);
  renderFiles();
};
$('#draft').addEventListener('keydown', e => {
  if (e.target === $('#title') && e.key === 'Enter' && !e.isComposing) {
    e.preventDefault();
    $('#brief').focus();
  }
});
$('#draft').onsubmit = async e => {
  e.preventDefault();
  if (saving || !snapshot?.allowAdd || !token) return;
  const data = {title:field('title'), brief:field('brief'), paths:owned(), scope:field('scope'),
    files:files.map(({file}) => ({name:file.name,size:file.size}))};
  if (!data.title.trim()) { $('#error').textContent = '请填写任务标题'; return }
  const body = new Blob([JSON.stringify(data)+'\n', ...files.map(f => f.file)],{type:'application/octet-stream'});
  submission ??= [...crypto.getRandomValues(new Uint8Array(16))].map(v => v.toString(16).padStart(2,'0')).join('');
  const submit = $('#draft .primary');
  saving = true;
  $('#error').textContent = '';
  submit.textContent = '正在提交…';
  for (const input of $('#draft').elements) input.disabled = true;
  try {
    const r = await request('/api/tasks',{method:'POST',headers:{'Idempotency-Key':submission},body});
    const result = await r.json();
    if (!token) return;
    if (!r.ok) { $('#error').textContent = result.error; return }
    editor.close();
    for (const item of files) if (item.url) URL.revokeObjectURL(item.url);
    files = [];
    renderFiles();
    $('#draft').reset();
    $('#paths').oninput();
    if (pending) await pending;
    if (!token) return;
    filter = '全部';
    selected = result.id;
    etag = null;
    notice(result.id+' 已加入任务队列');
    await refresh();
    scrollTo(0,0);
  } catch {
    $('#error').textContent = '未收到回执，请先核对任务列表。原样重试会复用本次提交编号。';
  } finally {
    saving = false;
    submit.textContent = '加入任务队列';
    for (const input of $('#draft').elements) input.disabled = false;
  }
};
refresh();
