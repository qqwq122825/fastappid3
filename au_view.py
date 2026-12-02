"""Credential-free, paginated AU inspection UI; no extra authentication requests."""
from collections import Counter

AU_STATES = {'missing', 'null', 'non_string', 'blank', 'present', 'no_response'}


def _integer(value, default=None):
    return value if type(value) is int else default


def _event(value):
    value = value if isinstance(value, dict) else {}
    state = value.get('state')
    return {'stage': value.get('stage') if value.get('stage') in ('init', 'complete') else '',
            'state': state if state in AU_STATES else 'unknown',
            'au': value['au'][:128] if isinstance(value.get('au'), str) else None,
            'ec': _integer(value.get('ec')), 'hsc': _integer(value.get('hsc')),
            'http': _integer(value.get('http')), 'spd_present': value.get('spd_present') is True}


def public_au_page(page):
    """Only allow public protocol facts. Never pass through email/password/payloads."""
    page = page if isinstance(page, dict) else {}
    rows = []
    counts = Counter()
    for index, raw in enumerate((page.get('rows') or [])[:100]):
        if not isinstance(raw, dict):
            continue
        state = raw.get('gsa_au_state')
        stage = str(raw.get('stage') or '')
        stage = 'complete' if stage == 'comp' else stage if stage in ('init', 'complete') else ''
        item = {'source_row_id': _integer(raw.get('source_row_id'), index),
                'status': str(raw.get('status') or '')[:32], 'stage': stage,
                'gsa_au_state': state if state in AU_STATES else 'unknown',
                'gsa_au': raw['gsa_au'][:128] if isinstance(raw.get('gsa_au'), str) else None,
                'attempts': max(1, _integer(raw.get('attempts'), 1)),
                'web_attempts': max(0, _integer(raw.get('web_attempts'), 0)),
                'spd_ut': _integer(raw.get('spd_ut')),
                'spd_authmode': _integer(raw.get('spd_authmode')),
                'gsa_au_events': [_event(e) for e in (raw.get('gsa_au_events') or [])[-2:] if isinstance(e, dict)]}
        rows.append(item)
        events = item['gsa_au_events'] or [{'stage': stage, 'state': item['gsa_au_state'], 'au': item['gsa_au']}]
        for event in events:
            counts[(event['stage'], event['state'], event['au'])] += 1
    result = {k: page[k] for k in ('total', 'page', 'pages', 'has_prev', 'has_next', 'task_id', 'revision', 'error', 'need_login') if k in page}
    result.update(rows=rows, summary=[{'stage': k[0], 'state': k[1], 'au': k[2], 'count': v}
                                    for k, v in counts.items()],
                  scope_note='仅统计当前结果页中最后一次 GSA 尝试的 init/complete；前几次重试不重复统计。旧记录不补猜。')
    return result


AU_PAGE = r'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AU 查看</title>
<style>body{font:14px system-ui,sans-serif;background:#f5f7fb;color:#172033;margin:24px}main{max-width:1350px;margin:auto}h1{font-size:24px;margin:0}header{display:flex;justify-content:space-between;align-items:center}.card{background:white;border:1px solid #dde3ee;border-radius:14px;padding:20px;margin-top:18px}.hint{color:#68758d;line-height:1.7}button,input{border:1px solid #d5ddea;border-radius:8px;padding:9px;background:white}button{cursor:pointer}input{width:260px}table{border-collapse:collapse;width:100%;white-space:nowrap}th,td{padding:12px;text-align:left;border-bottom:1px solid #e8edf5}th{background:#f8faff;color:#64718a}code,.mono{font-family:ui-monospace,monospace}#summary{display:flex;gap:8px;flex-wrap:wrap}.tag{background:#eef3ff;border-radius:7px;padding:7px 10px}.scroll{overflow:auto}.tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.note{background:#fff8db;padding:10px;border-radius:8px;margin-top:12px}</style></head>
<body><main><header><h1>AU 查看</h1><a href="/">返回结果页</a></header>
<section class="card"><b>AU 不是 complete 专属，也不能仅凭存在 AU 就判断双重验证</b>
<p class="hint">当前观察到：<code>iForgotAppleIdLocked</code>（init 锁定提示）、<code>repair</code>、<code>secondaryAuth</code>、<code>trustedDeviceSecondaryAuth</code>，以及字段缺失。这里只列已观察值，不是 Apple 完整枚举。</p>
<div class="note">明确区分：字段缺失、空白、null、真实字符串 <code>none</code>、未收到响应、旧记录未采集。分类顺序：已验证 SPD 优先；init 的 au=iForgotAppleIdLocked 直接判锁定；通过 init 后在 complete 返回 ec=-20970 的记录先换 IP 重试，重试耗尽仍相同则归入“可疑”；其他情况再按原因兜底；可选 Web 仍为最终结论。</div></section>
<section class="card"><div class="tools"><input id="query" placeholder="搜索账号（仅用于筛选，不在此页展示）"><button id="search">查询</button><button id="refresh">刷新</button><span id="info" class="hint"></span></div>
<p id="scope" class="hint"></p><div id="summary"></div></section>
<section class="card"><div class="scroll"><table><thead><tr><th>结果行</th><th>阶段</th><th>原始 AU</th><th>EC</th><th>HSC</th><th>HTTP</th><th>SPD</th><th>ut / authmode</th><th>GSA 尝试 / Web 尝试</th><th>最终分类</th></tr></thead><tbody id="rows"></tbody></table></div>
<div class="tools" style="margin-top:16px"><button id="prev">上一页</button><span id="page"></span><button id="next">下一页</button></div></section></main>
<script>
const $=id=>document.getElementById(id);const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;').replaceAll("'",'&#39;');
const labels={missing:'（字段缺失）',blank:'（空白值）',null:'（null）',non_string:'（非字符串）',no_response:'（无该阶段响应）'};
function auLabel(state,value){return state==='present'?String(value??''):(labels[state]||'（旧记录未采集）');}
function render(data){
 $('scope').textContent=data.scope_note||'';
 $('info').textContent=`共 ${Number(data.total||0).toLocaleString()} 条结果；本页 ${data.rows.length} 条`;
 $('page').textContent=`第 ${data.page||1} / ${data.pages||1} 页`;$('prev').disabled=!data.has_prev;$('next').disabled=!data.has_next;
 $('summary').innerHTML=(data.summary||[]).map(x=>`<span class="tag"><b>${esc(x.stage||'--')}</b> · ${esc(auLabel(x.state,x.au))} × ${esc(x.count)}</span>`).join('')||'<span class="hint">本页暂无 AU 记录</span>';
 const html=[];
 for(const row of data.rows){
  const events=row.gsa_au_events.length?row.gsa_au_events:[{stage:row.stage,state:row.gsa_au_state,au:row.gsa_au}];
  for(const e of events){
   const spd=e.spd_present===true?'有':e.spd_present===false?'无':'--';
   const ut=e.stage==='complete'?`${row.spd_ut??'--'} / ${row.spd_authmode??'--'}`:'--';
   html.push(`<tr><td>${esc(row.source_row_id)}</td><td class="mono">${esc(e.stage||'--')}</td><td class="mono">${esc(auLabel(e.state,e.au))}</td><td>${esc(e.ec??'--')}</td><td>${esc(e.hsc??'--')}</td><td>${esc(e.http??'--')}</td><td>${esc(spd)}</td><td>${esc(ut)}</td><td>${esc(row.attempts)} / ${esc(row.web_attempts)}</td><td>${esc(row.status)}</td></tr>`);
  }
 }
 $('rows').innerHTML=html.join('')||'<tr><td colspan="10" class="hint">暂无结果。新版本写入后才有明确的分阶段 AU；旧记录不会推测。</td></tr>';
}
let page=1,busy=false;const initial=new URLSearchParams(location.search);$('query').value=initial.get('query')||'';
async function load(){if(busy)return;busy=true;try{const q=new URLSearchParams({limit:'100',page:String(page),query:$('query').value});if(initial.get('task_id'))q.set('task_id',initial.get('task_id'));const data=await(await fetch('/api/au-results?'+q)).json();if(data.need_login){$('scope').textContent='请先返回主页登录';return;}if(data.error)throw Error(data.error);render(data);}catch(e){$('scope').textContent='读取失败：'+e.message;}finally{busy=false;}}
$('search').onclick=()=>{page=1;load();};$('query').onkeydown=e=>{if(e.key==='Enter'){page=1;load();}};$('refresh').onclick=load;$('prev').onclick=()=>{page=Math.max(1,page-1);load();};$('next').onclick=()=>{page++;load();};load();
</script></body></html>'''
