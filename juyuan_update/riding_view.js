(() => {
  'use strict';
  const $=id=>document.getElementById(id), all=q=>Array.from(document.querySelectorAll(q));
  const R=Riding, {curves,names,tenors}=SNAPSHOT,dates=Object.keys(curves).sort(),last=dates.at(-1);
  const colors=['#1e60d1','#0c9684','#ce7924','#9862c8','#d15058','#439cc9','#98a9bf'];
  const labels={pick:'骑乘策略',aaa:'同久期 AAA',gov:'同久期国债',fund:'纯债基金指数'};
  const f=(x,n=2)=>Number.isFinite(x)?x.toFixed(n):'—';
  const pct=(x,n=2)=>Number.isFinite(x)?f(x*100,n)+'%':'—';
  const bps=x=>Number.isFinite(x)?f(1e4*x,1):'—';
  const fmtBE=x=>x===Infinity?'＞10000':x===-Infinity?'＜-1000':f(x,1);
  const num=x=>x==null?'—':f(x,4);
  const dot=i=>'<i class="dot" style="background:'+colors[i]+'"></i>';
  const table=(id,head,body)=>$(id).innerHTML='<table><thead><tr>'+head.map(h=>'<th>'+h+'</th>').join('')+'</tr></thead><tbody>'+body.map(row=>'<tr>'+row.map(x=>'<td>'+x+'</td>').join('')+'</tr>').join('')+'</tbody></table>';
  let tab=0,o,rows=[],base,chosen=[],focus=0,sortKey='',direction=-1,annual=1;
  const charts=new Map();
  function chart(id,options) {
    const el=$(id);
    if(!charts.has(id)) charts.set(id,echarts.init(el));
    const instance=charts.get(id);
    instance.resize();
    instance.setOption({
      animation:false,color:colors,textStyle:{fontFamily:'Microsoft YaHei, sans-serif',color:'#52657b'},
      tooltip:{trigger:'axis',confine:true},legend:{type:'scroll',top:3,itemWidth:16,itemHeight:9},
      grid:{left:15,right:26,top:58,bottom:20,containLabel:true},
      xAxis:{type:'category',axisLine:{lineStyle:{color:'#cdd6e2'}},axisLabel:{color:'#51657c'}},
      yAxis:{type:'value',scale:true,splitLine:{lineStyle:{color:'#eef2f7'}}},
      ...options
    },true);
    return instance;
  }
  function resize(){for(const [id,c] of charts) if($(id).offsetWidth)c.resize();}
  window.addEventListener('resize',resize);
  const limits={longMax:['超长债上限 %',0,100],minLeg:['单腿下限 %',0,50],creditMin:['信用下限 %',0,100],
    aaMax:['AA+ 上限 %',0,100],subMax:['二级资本债上限 %',0,100],cost:['单边成本 bp',0,100],cash:['现金年利率 %',0,30]};
  let activePreset=0,manualRows=null;
  const activeShocks=()=>activePreset<0?manualRows:R.presets[activePreset].rows;
  function shockNote() {
    const shocks=activeShocks();
    const signed=x=>(x>0?'+':'')+x;
    const desc=shocks.length===2
      ? ['1–3年','4–15年','20年及以上','信用利差'].map((name,i)=>name+' '+signed(shocks[1][i+1])+' bp').join('　')
      : '';
    $('shockNote').hidden=!desc;
    $('shockNote').textContent=desc;
  }
  function editShocks(open) {
    $('manual').hidden=!open;
    $('editShock').setAttribute('aria-expanded',String(open));
    $('editShock').textContent=open?'收起手调 ▴':'手工调整 ▾';
  }
  function shockForm() {
    const selected=activeShocks();
    const choices=R.presets.map((preset,i)=>[i,preset.name]);
    if(manualRows) choices.push([-1,'我的手调']);
    $('presets').innerHTML=choices.map(([i,name])=>'<button data-preset="'+i+'" aria-pressed="'+(i===activePreset)+'">'+name+'</button>').join('');
    const headers=['1–3年','4–15年','20年及以上','信用利差'];
    const body=R.scenarios.map(([name,...vals],i)=>{
      const row=selected.find(s=>s[0]===name);
      const cells=(row?row.slice(1):vals).map((v,k)=>'<input aria-label="'+name+' '+headers[k]+' bp" type="number" min="-500" max="500" step="any" required value="'+v+'" '+(!i?'disabled':'')+'>');
      return ['<label><input type="checkbox" '+(row?'checked ':'')+(!i?'disabled':'')+'>'+name+'</label>',...cells];
    });
    table('shockTable',['参与测试',...headers.map(h=>h+' (bp)')],body);
    $('shockStatus').textContent='';
    shockNote();
  }
  function usePreset(index) {
    activePreset=index;
    scenarioName='';
    shockForm();
    render(true);
  }
  $('presets').onclick=e=>{
    if(e.target.dataset.preset!==undefined) usePreset(+e.target.dataset.preset);
  };
  $('editShock').onclick=()=>editShocks($('manual').hidden);
  $('shockTable').oninput=e=>{
    if(e.target.type==='number') e.target.closest('tr').querySelector('input[type=checkbox]').checked=true;
    $('shockStatus').textContent='修改尚未应用';
  };
  $('reprice').onclick=()=>{
    const next=[];
    for(const [i,tr] of all('#shockTable tbody tr').entries()) {
      if(!tr.querySelector('input[type=checkbox]').checked) continue;
      const fields=Array.from(tr.querySelectorAll('input[type=number]'));
      const invalid=fields.find(el=>!el.checkValidity());
      if(invalid) {invalid.reportValidity();return;}
      next.push([R.scenarios[i][0],...fields.map(el=>+el.value)]);
    }
    if(next.length<2) {$('shockStatus').textContent='请至少勾选一种压力情景。';return;}
    manualRows=next;
    usePreset(-1);
    $('shockStatus').textContent='已应用';
  };
  $('restore').onclick=()=>usePreset(0);
  function controls() {
    const select=(id,list,suffix='')=>$(id).innerHTML=list.map(v=>'<option value="'+v+'">'+v+suffix+'</option>').join('');
    select('duration',[1,2,3,4,5,6,7,8,9,10,12,15,20],' 年');
    select('months',[1,3,6,12],' 个月');
    select('asof',dates.slice().reverse());
    for(const [key,list] of Object.entries({names,tenors})) {
      $(key).innerHTML=(key==='names'?'品种':'期限')+list.map(v=>'<label><input type="checkbox" checked value="'+v+'">'+v+(key==='names'?'':'Y')+'</label>').join('')+'<button class="toggle">全选 / 清空</button>';
      $(key).querySelector('button').onclick=()=>{
        const boxes=all('#'+key+' input'),state=boxes.some(x=>!x.checked);
        boxes.forEach(x=>x.checked=state);
      };
    }
    $('limits').innerHTML=Object.entries(limits).map(([k,[label,min,max]])=>'<label>'+label+'<input required type="number" step="any" id="'+k+'" min="'+min+'" max="'+max+'"></label>').join('');
    for(const k of ['duration','months','pool','mode','order','benchmark',...Object.keys(limits)]) $(k).value=R.defaults[k];
    $('unit').value='period';
    activePreset=0;
    scenarioName='';
    editShocks(false);
    shockForm();
  }
  function read() {
    const invalid=all('#limits input[type=number]').find(el=>!el.checkValidity());
    if(invalid) {invalid.closest('details').open=true;invalid.reportValidity();return false;}
    const checked=id=>all('#'+id+' input:checked').map(el=>el.value);
    o={allTenors:tenors,names:checked('names'),tenors:checked('tenors').map(Number)};
    for(const k of ['mode','order','pool','benchmark']) o[k]=$(k).value;
    for(const k of ['duration','months',...Object.keys(limits)]) o[k]=+$(k).value;
    o.shocks=activeShocks();
    shockNote();
    annual=$('unit').value==='year'?12/o.months:1;
    $('summary').textContent=o.names.length+' 个品种 · '+o.tenors.length+' 个期限'+(tab>=2?' · 单边成本 '+o.cost+' bp · 超长债上限 '+o.longMax+'%':'');
    return true;
  }
  function curvesView(c) {
    const series=o.names.map(v=>({name:v,type:'line',symbolSize:6,data:o.tenors.map(t=>[t,c[v]?.[t]??null])}));
    chart('curve',{xAxis:{type:'value',name:'年',min:0,max:Math.max(...o.tenors),minInterval:1},
      yAxis:{type:'value',name:'收益率 (%)',scale:true},series});
    table('quotes',['品种',...o.tenors.map(t=>t+'Y')],o.names.map((v,i)=>[dot(i)+v,...o.tenors.map(t=>num(c[v]?.[t]))]));
  }
  function rollingView(c) {
    const list=R.universe(c,o);
    chart('rollChart',{xAxis:{type:'category',data:o.tenors.map(t=>t+'Y')},yAxis:{type:'value',name:'总收益 (%)'},
      series:o.names.map(v=>({type:'bar',name:v,data:o.tenors.map(t=>{
        const b=list.find(b=>b.v===v&&b.t===t);
        return b?+(b.gross*100).toFixed(4):null;
      })}))});
    const heat=list.map(b=>[o.tenors.indexOf(b.t),o.names.indexOf(b.v),+bps(b.roll)]);
    chart('heat',{
      grid:{left:10,top:18,right:10,bottom:65,containLabel:true},
      xAxis:{type:'category',data:o.tenors.map(t=>t+'Y')},
      yAxis:{type:'category',inverse:true,data:o.names},
      tooltip:{trigger:'item',confine:true,formatter:({data:[x,y,v]})=>o.names[y]+' '+o.tenors[x]+'Y　'+v+' bp'},
      visualMap:{min:Math.min(0,...heat.map(d=>d[2])),max:Math.max(1,...heat.map(d=>d[2])),
        orient:'horizontal',left:'center',bottom:6,inRange:{color:['#fbe5cc','#f5f9fc','#a5daca','#228b85']}},
      series:[{type:'heatmap',data:heat,itemStyle:{borderColor:'#fff',borderWidth:2},
        label:{show:window.innerWidth>700||o.tenors.length<6,formatter:({data:d})=>d[2]}}]
    });
    table('bonds',['品种及期限','到期收益率','修正久期','凸性','期末收益率','静态收益','骑乘增厚 bp','持有总收益','净收益'],
      list.sort((a,b)=>b.roll-a.roll).map(b=>[b.key,pct(b.c,4),f(b.d),f(b.cx),pct(b.y,4),pct(b.carry,4),bps(b.roll),pct(b.gross,4),pct(b.net,4)]));
    if(!list.length) $('notice').textContent='所选品种和期限没有可估值节点。';
  }
  const excess=p=>base?p.net-base.net:null;
  let scenarioName='',scenarioIndex=0,scenarioIds=[],scenarioRanks=[],baseRanks=[];
  const scenarioReturn=p=>scenarioIndex<0?p.worst:p.stress[scenarioIndex];
  function ideas() {
    const best=key=>rows.reduce((a,b)=>!a||b[key]>a[key]?b:a,null);
    const picks=[best('net'),best('roll'),best('worst'),rows.filter(p=>p.long>0).sort((a,b)=>b.net-a.net)[0]];
    $('ideas').innerHTML=['净收益最高','骑乘增厚最高','防御性最强','超长债增强'].map((title,i)=>{
      const p=picks[i];
      if(!p)return '<div class="tile"><em>'+title+'</em><strong>—</strong><span>无可行组合</span></div>';
      return '<button class="tile" data-pick="'+rows.indexOf(p)+'"><em>'+title+'</em><strong>'+pct(p.net*annual,3)+'</strong><small>预期净收益 · '+(annual===1?'持有期':'年化')+'</small>'+
        p.legs.map(([b,w])=>'<span>'+b.key+'　'+pct(w,1)+'</span>').join('')+
        '<small>骑乘 '+bps(p.roll*annual)+' bp　超额 '+(base?bps(excess(p)*annual):'—')+' bp<br>压力最低收益 '+pct(p.worst*annual,3)+'</small></button>';
    }).join('');
    all('[data-pick]').forEach(el=>el.onclick=()=>select(+el.dataset.pick));
  }
  function updateScenario() {
    const choices=o.shocks.map(s=>s[0]);
    if(choices.length>2) choices.push('各情景最低');
    if(!choices.includes(scenarioName)) scenarioName=choices[choices.length===2?1:0];
    scenarioIndex=o.shocks.findIndex(s=>s[0]===scenarioName);
    $('rankShock').innerHTML=choices.map(name=>'<option>'+name+'</option>').join('');
    $('rankShock').value=scenarioName;
    // Compare the same universe in both scenarios before any display-only folding.
    const ids=rows.map((_,i)=>i);
    const rankBy=score=>{
      const order=ids.slice().sort((a,b)=>score(rows[b])-score(rows[a])||rows[b].net-rows[a].net||a-b);
      const ranks=[];
      order.forEach((id,i)=>{
        ranks[id]=i&&Math.abs(score(rows[id])-score(rows[order[i-1]]))<1e-12?ranks[order[i-1]]:i+1;
      });
      return {order,ranks};
    };
    baseRanks=rankBy(p=>p.net).ranks;
    const result=rankBy(scenarioReturn);
    scenarioIds=result.order;
    scenarioRanks=result.ranks;
    drawLeaders();
  }
  function drawLeaders() {
    const isBase=scenarioIndex===0;
    const top=scenarioIds.slice(0,+$('topN').value);
    const values=top.flatMap(i=>[rows[i].net,scenarioReturn(rows[i])]);
    const lo=Math.min(0,...values),hi=Math.max(0,...values);
    const pos=x=>100*(x-lo)/(hi-lo||1);
    const unit=$('unit').value==='year'?'年化净收益':'持有期净收益';
    $('rankLegend').innerHTML=rows.length+' 个组合'+(isBase?'':'　<i></i> 曲线不变');
    $('rankBars').classList.toggle('base',isBase);
    const head='<div class="rankLine rankHead"><span>排名</span><span class="comb">组合及权重</span><span class="barLabel"></span><span>'+unit+'</span><span class="delta">变动 bp</span><span class="delta shift">名次变化</span></div>';
    $('rankBars').innerHTML=head+top.map(i=>{
      const p=rows[i],r=scenarioReturn(p),diff=(r-p.net)*annual,shift=baseRanks[i]-scenarioRanks[i];
      const amount=Math.abs(diff)<0.000005?'0.0':(diff>0?'+':'')+bps(diff);
      const combination=p.legs.map(([b,w])=>'<span>'+b.key+'<b>'+pct(w,1)+'</b></span>').join('<span class="sep">　＋　</span>');
      const title=R.describe(p)+' · 曲线不变 '+pct(p.net*annual,4)+' · '+scenarioName+' '+pct(r*annual,4);
      return '<button class="rankLine" data-leader="'+i+'" title="'+title+'">'+
        '<span class="place">'+scenarioRanks[i]+'</span><span class="comb">'+combination+'</span>'+
        '<span class="barTrack"><em class="'+(r<0?'neg':'')+'" style="left:'+Math.min(pos(0),pos(r))+'%;width:'+Math.abs(pos(r)-pos(0))+'%"></em>'+
        (lo<0?'<b style="left:'+pos(0)+'%"></b>':'')+(isBase?'':'<i style="left:'+pos(p.net)+'%"></i>')+'</span>'+
        '<strong>'+pct(r*annual,4)+'</strong><span class="delta '+(diff>0?'good':diff<0?'bad':'')+'">'+amount+'</span>'+
        '<span class="delta shift '+(shift>0?'good':shift<0?'bad':'')+'">'+(shift>0?'↑ '+shift:shift<0?'↓ '+(-shift):'—')+'</span></button>';
    }).join('');
    all('[data-leader]').forEach(el=>el.onclick=()=>{
      select(+el.dataset.leader);
      $('picked').parentElement.scrollIntoView({block:'center',behavior:'smooth'});
    });
    highlightLeader();
  }
  function highlightLeader() {
    all('[data-leader]').forEach(el=>el.classList.toggle('selected',chosen.length?chosen.includes(+el.dataset.leader):+el.dataset.leader===focus));
  }
  $('topN').onchange=drawLeaders;
  $('rankShock').onchange=()=>{
    scenarioName=$('rankShock').value;
    updateScenario();
    sortKey='position';direction=1;
    $('ranking').scrollTop=0;
    select(chosen.length?focus:scenarioIds[0],false);
  };

  function ranking() {
    const cols=[['d','久期'],['cx','凸性'],['carry','静态收益'],['roll','骑乘 bp'],['net','净收益'],['excess','超额 bp'],['be','盈亏平衡 bp'],['worst','压力最低收益'],['long','超长仓位']];
    if(scenarioIndex!==0) cols.unshift(['scenario',scenarioName+'净收益']);
    cols.unshift(['position','情景排名']);
    const val=(p,k)=>k==='scenario'?scenarioReturn(p):k==='be'?R.breakeven(p,o):k==='excess'?excess(p):p[k];
    const ids=sortKey==='scenario'?scenarioIds.slice():rows.map((_,i)=>i);
    if(sortKey==='position') ids.sort((a,b)=>direction*(scenarioRanks[a]-scenarioRanks[b]));
    else if(sortKey==='strategy') ids.sort((a,b)=>direction*(a-b));
    else if(sortKey==='scenario'&&direction>0) ids.reverse();
    else if(sortKey&&sortKey!=='scenario') ids.sort((a,b)=>direction*(val(rows[a],sortKey)-val(rows[b],sortKey)));
    const seen=new Set();
    const lines=[];
    for(const i of ids) {
      const p=rows[i];
      const key=p.legs.map(([b,w])=>b.v+'-'+(b.t<=3?3:b.t<=5?5:b.t<=10?10:b.t)+'/'+Math.round(w*10)).sort().join(',');
      if($('fold').checked&&seen.has(key)&&!chosen.includes(i)&&i!==focus) continue;
      seen.add(key);
      const cells=[f(p.d,3),f(p.cx),pct(p.carry*annual,3),bps(p.roll*annual),pct(p.net*annual,4),base?bps(excess(p)*annual):'—',fmtBE(R.breakeven(p,o)),pct(p.worst*annual,3),pct(p.long,1)];
      if(scenarioIndex!==0) cells.unshift(pct(scenarioReturn(p)*annual,4));
      cells.unshift(scenarioRanks[i]);
      lines.push('<tr data-id="'+i+'" class="'+(i===focus?'focus':'')+'"><td><input aria-label="比较第'+(i+1)+'名" type="checkbox" '+(chosen.includes(i)?'checked':'')+'>　'+(i+1)+'</td><td>'+R.describe(p)+'</td>'+cells.map(s=>'<td>'+s+'</td>').join('')+'</tr>');
    }
    $('ranking').innerHTML='<table><thead><tr><th data-key="strategy">比较 / 策略排名 '+(sortKey==='strategy'?(direction>0?' ↑':' ↓'):' ↕')+'</th><th>组合及权重</th>'+cols.map(([k,title])=>'<th data-key="'+k+'">'+title+(sortKey===k?(direction>0?' ↑':' ↓'):' ↕')+'</th>').join('')+'</tr></thead><tbody>'+lines.join('')+'</tbody></table>';
    $('count').textContent=rows.length+' 个可行组合 · 明细显示 '+lines.length+' 个';
    all('#ranking th[data-key]').forEach(th=>th.onclick=()=>{
      direction=sortKey===th.dataset.key?-direction:['position','strategy'].includes(th.dataset.key)?1:-1;sortKey=th.dataset.key;ranking();
    });
    all('#ranking tr[data-id]').forEach(tr=>tr.onclick=e=>{
      const i=+tr.dataset.id;
      if(e.target.type==='checkbox') {
        if(e.target.checked&&chosen.length>=5) {e.target.checked=false;alert('最多比较 5 个组合');return;}
        chosen=e.target.checked?[...chosen,i]:chosen.filter(x=>x!==i);
        select(i,false);
      } else select(i);
    });
  }
  function select(i,reset=true) {
    if(reset) chosen=[];
    focus=i;
    highlightLeader();
    all('[data-pick]').forEach(el=>el.classList.toggle('active',+el.dataset.pick===i));
    ranking();
    const ids=chosen.length?chosen:[i];
    $('picked').textContent=ids.map(k=>'策略 #'+(k+1)+'　'+R.describe(rows[k])).join('　/　');
    table('compare',['组合','久期','凸性','静态收益','骑乘 bp','双边成本 bp','净收益',...o.shocks.map(s=>s[0])],ids.map(k=>{
      const p=rows[k];
      return ['#'+(k+1),f(p.d,3),f(p.cx),pct(p.carry*annual,3),bps(p.roll*annual),f(2*o.cost*annual,1),pct(p.net*annual,3),...p.stress.map(x=>pct(x*annual,3))];
    }));
    chart('stress',{xAxis:{type:'category',data:o.shocks.map(s=>s[0]),axisLabel:{interval:0,rotate:window.innerWidth<800?35:0}},
      yAxis:{type:'value',name:'净收益 (%)'},series:ids.map(k=>({type:'bar',name:'#'+(k+1),data:rows[k].stress.map(x=>+(100*x*annual).toFixed(4))}))});
  }
  function portfolio(preserve=false) {
    // Ranks can change under a different stress set. Retain the actual legs.
    const identity=p=>p.legs.map(([b])=>b.key).join('|');
    const saved=preserve&&rows.length?chosen.map(i=>identity(rows[i])):[];
    const previous=preserve&&rows[focus]?identity(rows[focus]):null;
    rows=R.rank(curves[last],o);
    base=R.benchmark(curves[last],o.benchmark==='gov'?'国债':'AAA信用债',o);
    sortKey='';chosen=[];focus=0;
    if(!rows.length) {
      $('pane2').hidden=true;
      $('notice').textContent='没有可行组合。请检查目标久期、超长债上限、单腿下限及品种期限选择。';
      return;
    }
    if(!base) $('notice').textContent='基准无法匹配目标久期，超额留空，超额排序采用净收益。';
    if(saved.length) chosen=saved.map(key=>rows.findIndex(p=>identity(p)===key)).filter(i=>i>=0);
    const pos=previous?rows.findIndex(p=>identity(p)===previous):-1;
    ideas();updateScenario();
    sortKey='position';direction=1;
    $('ranking').scrollTop=0;
    select(pos>=0?pos:scenarioIds[0],false);
  }
  function history() {
    const bt=R.backtest(curves,FUND_PRICES,o);
    const {dates,metrics:m,strategy:s,navs,records}=bt,ref=navs[o.benchmark];
    const namesByKey=Object.keys(navs).filter(k=>navs[k].some((x,i)=>i>0&&x!=null));
    if(!s.events.some(e=>e.filled)) {
      $('pane3').hidden=true;
      $('notice').textContent='回测期内没有可建仓的组合，请放宽筛选条件或调整目标久期。';
      return;
    }
    const warnings=[];
    if(s.missing) warnings.push(s.missing+' 批无可用组合或成交估值，持有现金');
    if(bt.aaa.missing||bt.gov.missing) warnings.push('部分基准无法匹配久期，净值在缺口处停止');
    if(s.stale||bt.gov.stale||bt.aaa.stale) warnings.push('缺失估值沿用上次全价，策略 '+s.stale+' 次，基准 '+(bt.aaa.stale+bt.gov.stale)+' 次');
    $('notice').textContent=warnings.join('。');
    const cards=[['累计收益',pct(s.nav.at(-1)-1)],['年化收益',pct(m.ann)],['年化波动',pct(m.vol)],['最大回撤',pct(m.dd)],
      ['夏普比率',f(m.sharpe)],['信息比率',f(m.ir)],['滚动超额胜率',pct(m.win,1)],['累计换手率',pct(s.turnover/2,1)]];
    $('metrics').innerHTML=cards.map(([label,v])=>'<div class="tile"><span>'+label+'</span><strong>'+v+'</strong></div>').join('');
    const events=new Map(s.events.map(e=>[e.date,e]));
    const line=(k,data)=>({name:labels[k],type:'line',showSymbol:false,smooth:false,data,
      color:colors[Object.keys(navs).indexOf(k)],lineStyle:{width:k==='pick'?2.4:1.7,type:k==='fund'?'dashed':'solid'}});
    function plot(id,x,series,title,extra={}) {
      chart(id,{xAxis:{type:'category',data:x,boundaryGap:false,axisLabel:{hideOverlap:true,formatter:d=>d.slice(0,7)}},
        yAxis:{type:'value',name:title,scale:true},series,
        grid:{left:12,right:26,top:60,bottom:53,containLabel:true},
        dataZoom:[{type:'slider',height:18,bottom:10,showDetail:false}],...extra});
    }
    const series=namesByKey.map(k=>line(k,navs[k]));
    series[0].markPoint={symbol:'circle',symbolSize:7,label:{show:false},silent:true,
      data:s.events.map(e=>({coord:[e.date,s.nav[e.record.i]]}))};
    plot('nav',dates,series,'单位净值',{tooltip:{trigger:'axis',confine:true,formatter:items=>{
      if(!items.length) return '';
      const d=items[0].axisValue,e=events.get(d);
      let msg=d+items.map(x=>'<br>'+x.marker+x.seriesName+'　'+num(x.value)).join('');
      if(e)msg+='<br>调仓　'+(e.filled?R.describe(e.record.pick):'现金')+'<br>期初预期 '+pct(e.record.pick?.net,3)+'　到期实现 '+pct(e.record.ret,3);
      return msg;
    }}});
    const pc=a=>a.map(x=>x==null?null:+(100*x).toFixed(4));
    plot('relative',dates,[{...line('pick',pc(s.nav.map((x,i)=>ref[i]==null?null:x-ref[i]))),name:'累计超额 · 相对'+labels[o.benchmark],areaStyle:{opacity:0.08}}],'超额 (百分点)');
    plot('dd',dates,namesByKey.map(k=>line(k,pc(R.drawdown(navs[k])))),'回撤 (%)');
    const periods=records.filter(r=>r.stop);
    const end=periods.map(r=>r.stop);
    plot('rolling',end,[{type:'bar',name:'相对'+labels[o.benchmark],data:periods.map(r=>r.excess==null?null:{value:+bps(r.excess),itemStyle:{color:r.excess>=0?'#0a9681':'#d3634d'}})}],'超额 (bp)');
    plot('percentile',end,[{type:'line',name:'实际排名分位',data:pc(periods.map(r=>r.pct)),symbolSize:5}],'排名 (%)',{yAxis:{type:'value',inverse:true,min:0,max:100,name:'排名 (%)'}});
    const alloc=[...names,'现金'].map(v=>({type:'line',showSymbol:false,stack:'w',areaStyle:{opacity:0.65},name:v,data:pc(s.holdings.map(w=>w[v]||0))}));
    alloc.push({type:'line',showSymbol:false,name:'组合久期',color:'#142640',data:s.durations.map(x=>+f(x,3)),yAxisIndex:1});
    plot('alloc',dates,alloc,'仓位 (%)',{yAxis:[{type:'value',name:'仓位 (%)',max:100,min:0},{type:'value',name:'久期 (年)',splitLine:{show:false}}]});
    for(const id of ['nav','relative','dd','alloc']) charts.get(id).group='riding-daily';
    echarts.connect('riding-daily');
    $('btNotes').textContent='回测 '+dates[0]+' 至 '+last+' · '+s.events.length+' 次调仓 · '+periods.filter(r=>r.excess!=null).length+' 个滚动样本';
    table('ledger',['信号日','建仓日','平仓日','实际配置','建仓全价 / 百元','预期净收益','实现净收益','超额 bp','事后排名'],s.events.slice().reverse().map(e=>{
      const r=e.record;
      return [r.signal,r.start,r.stop||'持有中',e.filled?R.describe(r.pick):'现金',e.entry?.map(num).join(' / ')||'—',pct(r.pick?.net,3),pct(r.ret,3),bps(r.excess),r.rank?r.rank+' / '+r.total:'—'];
    }));
  }
  function render(preserve=false) {
    if(!read()) return;
    $('notice').textContent='';
    for(let i=0;i<4;i++) $('pane'+i).hidden=i!==tab;
    if(!o.names.length||!o.tenors.length) {
      $('pane'+tab).hidden=true;
      $('notice').textContent='请至少选择一个品种和一个期限。';
      return;
    }
    const c=curves[$('asof').value];
    if(tab===0) curvesView(c);
    else if(tab===1) rollingView(c);
    else if(tab===2) {
      portfolio(preserve===true);
      if(preserve?.target?.id==='order' && rows.length) {
        sortKey='strategy';direction=1;select(0);
      }
    } else history();
    resize();
  }
  function go(i) {
    tab=i;
    all('#tabs button').forEach((el,k)=>el.classList.toggle('active',k===i));
    for(const [key,visible] of Object.entries({portfolio:i>=2,holding:i>0,rank:i===2,bt:i===3,curves:i<2})) all('.'+key).forEach(el=>el.hidden=!visible);
    $('fundOpt').disabled=i!==3;
    if(i===2&&$('benchmark').value==='fund') $('benchmark').value='aaa';
    render();
  }
  $('meta').textContent='曲线日期 '+last+'　｜　'+dates.length+' 个交易日　｜　基金指数截至 '+FUND_PRICES.at(-1).date;
  controls();
  all('#tabs button').forEach((el,i)=>el.onclick=()=>go(i));
  all('#params select').forEach(el=>el.onchange=render);
  $('apply').onclick=render;
  $('reset').onclick=()=>{controls();go(tab);};
  $('clear').onclick=()=>select(focus);
  $('fold').onchange=ranking;
  if(typeof echarts==='undefined') $('notice').textContent='图表组件未加载，请检查本地 ECharts 文件。';
  else go(0);
})();
