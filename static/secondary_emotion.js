// Page-only state. Neither portfolio codes nor facet selections leave the browser.
window.pickerEmotion = (() => {
  const $ = id => document.getElementById(id);
  const metrics = {
    value: ['挂盘情绪','bp'], width: ['双边价差','bp'], coverage: ['双边覆盖','%'],
    bidRate: ['买盘覆盖','%'], ofrRate: ['卖盘覆盖','%']
  };
  const colors = {market:'#1677ee',tier2:'#dc6028',held:'#008373',screen:'#8053cf'};
  const termOrder = ['≤1Y','1-3Y','3-5Y','5-7Y','>7Y','期限未知'];
  const dimensions = {
    rating: ['隐含评级', b => b.rating || '未评级'],
    ir: ['参考内评', b => b.ir || '无内评'],
    term: ['剩余期限', b => termOrder[b.term === null ? 5 : b.term <= 1 ? 0 :
      b.term <= 3 ? 1 : b.term <= 5 ? 2 : b.term <= 7 ? 3 : 4]]
  };
  let scope = 'market', metric = 'value', facets = {}, lastFilter, lastView = 'all';
  let pools, names, selected, series = [], timeline = [], geometry, hover = -1;
  let source, offsets, worker, chartSize, requestId=0;
  const {summary,describe,round}=quoteMath;
  // Use a single exhaustive breakdown to reconstruct aggregate liquidity.
  // Older snapshots have only sentiment and count, not a pool denominator.
  function archived(point) {
    if (!point) return null;
    const groups = point.breakdown?.implied_rating || [];
    const count = point.count;
    if (!groups.length || groups.some(g => g.pool == null))
      return summary(null,count,null,null,n(point.value),null);
    const total = key => groups.every(g => g[key] != null) ?
      groups.reduce((sum,g) => sum + g[key],0) : null;
    const width = count && groups.every(g => !g.count || g.width != null) ?
      groups.reduce((sum,g) => sum + (g.width || 0)*g.count,0)/count : null;
    return summary(total('pool'),count,total('bid_n'),total('ofr_n'),n(point.value),width);
  }
  function format(value, key = metric, change = false) {
    if (value == null) return '—';
    const percent = metrics[key][1] === '%';
    const sign = (change || key === 'value') && value > 0 ? '+' : '';
    return sign + value.toFixed(percent ? 1 : 2) + (percent && change ? '个百分点' : metrics[key][1]);
  }
  function restrict(rows, except) {
    const keys = Object.keys(facets).filter(k => k !== except);
    return keys.length ? rows.filter(b => keys.every(k => dimensions[k][1](b) === facets[k])) : rows;
  }
  function reset() {
    scope='market'; facets={}; lastFilter=undefined; lastView='all';
  }
  function sync(f) {
    $('marketError').title=$('marketError').textContent;
    const {pageSize,...conditions} = f;
    const signature = JSON.stringify(conditions);
    if (lastView !== state.view || (lastFilter !== undefined && lastFilter !== signature)) {
      scope = state.view === 'holdings' && lastView !== state.view ? 'held' :
        lastView !== state.view && state.view === 'all' ? 'market' : 'screen';
      facets = {};
    }
    lastView=state.view;
    lastFilter=signature;
    if (source !== BONDS) {
      // Scheduler status and trades can refresh independently of the valuation
      // universe. Reuse fixed-base history only for the same ordered universe.
      const unchanged=source && source.length===BONDS.length &&
        BONDS.every((b,i)=>b.code===source[i].code && b.ytm===source[i].ytm);
      source=BONDS;
      offsets=new Map(BONDS.map((b,i)=>[b,i]));
      if (!unchanged) {
        worker?.terminate();
        worker=null;
      }
    }
    const personal = state.view === 'holdings';
    names={market:'全市场',tier2:'二级资本债',held:personal?'个人持仓':'持仓',screen:'当前筛选'};
    pools={
      market:BONDS,
      tier2:BONDS.filter(b => b.name.replace(/\s/g,'').includes('二级资本债')),
      held:personal ? personalBondList().filter(personalBondEligible) : BONDS.filter(b => b.holding !== null),
      screen:state.filtered
    };
    refresh();
  }
  function renderScores() {
    for (const button of $('emotionScores').children) {
      const key=button.dataset.scope, data=describe(pools[key]);
      const waiting=state.view==='holdings' && ['held','screen'].includes(key) && personalHoldings.status!=='ready';
      button.setAttribute('aria-pressed',String(scope===key));
      button.querySelector('span').textContent=names[key];
      const number=button.querySelector('strong');
      number.className=emotionTone(data.value);
      number.innerHTML=format(data.value,'value')+(data.value==null?'':'<em>'+emotionText(data.value)+'</em>');
      button.querySelector('small').textContent=waiting?'待载入持仓':!data.pool?'暂无样本':
        '双边 '+data.count.toLocaleString()+' / '+data.pool.toLocaleString()+' 只';
      button.title=waiting?'待登录':'双边覆盖 '+format(data.coverage,'coverage');
    }
  }
  function refresh() {
    if (!pools) return;
    selected=restrict(pools[scope]);
    renderScores();
    const hasFacets=Object.keys(facets).length>0;
    const focus=hasFacets?'细分':names[scope];
    series=[{title:focus,color:hasFacets?colors.screen:colors[scope]}];
    if (scope==='market' && !hasFacets) series.push({title:names.tier2,color:colors.tier2});
    else series.push({title:names.market,color:colors.market});
    $('emotionLegend').innerHTML=series.map(s => '<span class="legend-item"><i class="legend-line" style="background:'+s.color+'"></i>'+s.title+'</span>').join('');
    const current=describe(selected);
    $('emotionMetrics').innerHTML=Object.entries(metrics).map(([key,[label]]) =>
      '<button data-metric="'+key+'" aria-pressed="'+(key===metric)+'">'+label+'<b>'+format(current[key],key)+'</b></button>').join('');
    $('rangeToolbar').innerHTML=[1,2,3,4,5,10].map(d =>
      '<button data-days="'+d+'" aria-pressed="'+(state.range===d)+'">'+d+'D</button>').join('');
    renderDetails(current);
    updateHistory(current,hasFacets);
  }

  function renderDetails(current) {
    if (!$('emotionDetails').classList.contains('open')) {
      $('emotionDetails').replaceChildren();
      return;
    }
    const html = Object.entries(dimensions).map(([key,[label,get]]) => {
      const groups=new Map();
      for (const b of restrict(pools[scope],key)) {
        const value=get(b);
        if (!groups.has(value)) groups.set(value,[]);
        groups.get(value).push(b);
      }
      if (facets[key] && !groups.has(facets[key])) groups.set(facets[key],[]);
      const labels=[...groups.keys()].sort(key==='term'?(a,b)=>termOrder.indexOf(a)-termOrder.indexOf(b):ratingSort);
      const chips=labels.map(value => {
        const data=describe(groups.get(value));
        const tone=metric==='value'?emotionTone(data.value):'';
        return '<button class="detail-chip" data-key="'+key+'" data-label="'+esc(value)+'" aria-pressed="'+
          (facets[key]===value)+'">'+esc(value)+' <b class="'+tone+'">'+format(data[metric])+'</b> '+data.count+'/'+data.pool+'</button>';
      }).join('');
      return '<div class="detail-group"><div class="detail-title">'+label+'</div><div class="detail-list">'+(chips||'暂无样本')+'</div></div>';
    }).join('');
    const watch=selected.filter(b=>b.ytm!==null && b.bid===null && b.ofr!==null)
      .sort((a,b)=>(b.ofrVol||0)-(a.ofrVol||0));
    const links=watch.slice(0,5).map(b=>'<a href="/bond-detail?code='+encodeURIComponent(b.code)+
      '" title="'+esc(b.code)+' · 卖量 '+esc(b.ofrVolText||b.ofrVol||'—')+'">'+esc(b.name||b.code)+'</a>').join('');
    $('emotionDetails').innerHTML=html+
      '<div class="emotion-watch"><b>仅卖盘 '+watch.length+' 只</b>'+(links?'卖量前列 '+links:'')+
      '<span class="muted">仅买盘 '+(current.bid-current.count)+' 只 · 无有效报价 '+(current.pool-current.bid-current.ofr+current.count)+' 只</span></div>';
  }

  function updateHistory(current,hasFacets) {
    const at=META.broker_snapshot_at || '';
    const custom=hasFacets || scope==='held' || scope==='screen';
    const benchmark=series[1].title===names.market?'market':'tier2';
    const latest={at,stats:[current,describe(pools[benchmark])]};
    const archive=custom ? [] : (META.emotion_history||[]).filter(p=>(p.observed_at||p.scheduled_for)<at);
    const times=custom ? (META.ofr_mover_available_baselines||[]).map(p=>p.at).filter(t=>t<at)
      : archive.map(p=>p.observed_at||p.scheduled_for);
    const days=[...new Set([at,...times.slice().reverse()].filter(Boolean).map(t=>t.slice(0,10)))].slice(0,state.range);
    const keep=t=>days.includes(t.slice(0,10));
    const id=++requestId;
    if (!custom) {
      worker?.postMessage({id,cancel:true});
      timeline=archive.filter(p=>keep(p.observed_at||p.scheduled_for)).map(p=>{
        const all=archived(p), tier=archived(p.tier2_capital);
        return {at:p.observed_at||p.scheduled_for,stats:scope==='market'?[all,tier]:[tier,all]};
      });
      timeline.push(latest);
      return renderTrend(current,false);
    }
    const wanted=times.filter(keep);
    timeline=[latest];
    if (!selected.length || !wanted.length) {
      worker?.postMessage({id,cancel:true});
      return renderTrend(current,true);
    }
    renderTrend(current,true,true);
    if (!worker) {
      worker=new Worker('/static/secondary_history_worker.js?v=20261217');
      worker.postMessage({universe:BONDS.map(b=>[b.code,b.ytm])});
    }
    worker.onerror=()=>{
      worker.terminate();
      worker=null;
      if (id===requestId) renderTrend(current,true,false,true);
    };
    worker.onmessage=({data})=>{
      if (data.id!==requestId) return;
      timeline=data.points.concat(latest);
      renderTrend(current,true,data.loading,data.failed);
    };
    // Only integer offsets are sent to the local worker. Off-pool positions
    // count in the denominator but never contribute a quote.
    const indices=Int32Array.from(selected,b=>offsets.get(b)??-1);
    worker.postMessage({id,indices,times:wanted},[indices.buffer]);
  }
  function renderTrend(current,custom,loading=false,failed=false) {
    const context=$('emotionContext');
    const details=Object.values(facets).map(esc).join(' · ');
    const first=timeline[0]?.stats[0]?.[metric];
    const change=first!=null && current[metric]!=null && timeline.length>1 ?
      '较期初 '+format(round(current[metric]-first),metric,true):'';
    context.innerHTML='<strong>'+names[scope]+(details?' · '+details:'')+'</strong>'+
      (details?'<button data-clear>清除细分 ×</button>':'')+
      (details?'<span>双边 '+current.count+'/'+current.pool+'</span>':'')+
      (change?'<span>'+change+'</span>':'')+
      (custom?'<span>· 固定估值</span>':'')+
      (current.pool && current[metric]==null?'<span>· 当前无有效双边</span>':'')+
      (!loading && timeline.length===1?'<span>· 1 个时点</span>':'')+
      (loading?'<span>· 载入历史中…</span>':failed?'<button data-retry>部分历史缺失 · 重试</button>':'');
    draw();
  }

  function hideTip() {
    hover=-1;
    $('emotionCursor').hidden=$('emotionTip').hidden=true;
    $('emotionTip').replaceChildren();
  }
  function showTip(i) {
    if (!geometry) return;
    hover=Math.max(0,Math.min(timeline.length-1,i));
    const point=timeline[hover], tip=$('emotionTip'), cursor=$('emotionCursor');
    const px=geometry.x(hover);
    cursor.hidden=tip.hidden=false;
    cursor.style.left=px+'px';
    tip.innerHTML='<b>'+esc(point.at)+'</b> · '+metrics[metric][0]+series.map((s,j)=>{
      const d=point.stats[j];
      return '<div class="legend-item"><i class="legend-line" style="background:'+s.color+'"></i>'+
        s.title+' <b>'+format(d?.[metric])+'</b> '+(d?'双边 '+d.count+(d.pool!=null?'/'+d.pool:'')+' 只':'缺少快照')+'</div>';
    }).join('');
    const w=tip.offsetWidth;
    tip.style.left=Math.max(0,px+10+w<geometry.width?px+10:px-w-10)+'px';
  }
  function axisText(label,x,y,anchor='start') {
    return '<text x="'+x+'" y="'+y+'" text-anchor="'+anchor+'">'+esc(label)+'</text>';
  }
  function drawEmotionDaySeparators(x,h,w) {
    if(state.range<=1)return '';
    let last=0, svg='';
    timeline.forEach((p,i)=>{
      const day=p.at.slice(0,10);
      if (!i || day===timeline[i-1].at.slice(0,10)) return;
      const divider=(x(i-1)+x(i))/2;
      svg+='<path stroke="#b4c0d0" stroke-dasharray="3 3" d="M'+divider+' 10V'+(h-19)+'"/>';
      if (divider>last+36 && divider<w-40) {
        svg+=axisText(day.slice(5),divider+3,10);
        last=divider;
      }
    });
    return svg;
  }
  function draw() {
    const chart=$('emotionChart');
    const {width:w,height:h}=chartSize || chart.getBoundingClientRect();
    hideTip();
    geometry=null;
    if (!w || !h || !timeline.length) return;
    const values=timeline.flatMap(p=>p.stats.map(d=>d?.[metric])).filter(Number.isFinite);
    if (!values.length || !selected.length) {
      chart.innerHTML=axisText(!selected.length?'当前范围暂无样本':'暂无有效报价',16,h/2);
      return;
    }
    const min=Math.min(...values),max=Math.max(...values);
    const step=niceStep(Math.max(.4,max-min)*1.8);
    let lo=Math.floor(min/step)*step,hi=Math.ceil(max/step)*step;
    if (hi===lo) {lo-=step;hi+=step}
    if (metrics[metric][1]==='%') {lo=Math.max(0,lo);hi=Math.min(100,hi)}
    const last=timeline.length-1, left=40, right=w-10;
    const x=i=>last?left+(right-left)*i/last:(left+right)/2;
    const y=v=>14+(h-35)*(hi-v)/(hi-lo);
    geometry={width:w,x,index:px=>last?Math.round(last*(px-left)/(right-left)):0};
    let svg='';
    for(let tick=lo;tick<=hi+step*.001;tick+=step) {
      const yy=y(tick);
      const stroke=Math.abs(tick)<step*.01?'#acbbcf':'#e4ebf4';
      svg+='<path stroke="'+stroke+'" d="M'+left+' '+yy+'H'+right+'"/>';
      svg+=axisText(round(tick).toFixed(step<1?1:0)+(metrics[metric][1]==='%'?'%':''),1,yy+3);
    }
    svg+=drawEmotionDaySeparators(x,h,w);
    for (const j of [1,0]) {
      let path='',dots='',op='M';
      timeline.forEach((point,i)=>{
        const v=point.stats[j]?.[metric];
        if (v==null) {op='M';return}
        const xy=x(i).toFixed(2)+' '+y(v).toFixed(2);
        path+=op+xy;
        dots+='M'+xy+'h0';
        op='L';
      });
      svg+='<g fill="none" stroke="'+series[j].color+'" stroke-linejoin="round">'+
        '<path stroke-width="'+(j?1.6:2.2)+'" d="'+path+'"/>'+
        '<path stroke-linecap="round" stroke-width="'+(last>60?3.2:5.2)+'" d="'+dots+'"/></g>';
    }
    const interval=Math.max(1,Math.ceil(last/Math.max(1,Math.floor((right-left)/(state.range>1?95:55)))));
    timeline.forEach((p,i)=>{
      if (i && i!==last && (i%interval || last-i<interval*.65)) return;
      const label=p.at.slice(state.range>1?5:11,16);
      const anchor=!last?'middle':!i?'start':i===last?'end':'middle';
      svg+=axisText(label,x(i),h-3,anchor);
    });
    chart.innerHTML=svg;
  }

  function init() {
    $('emotionPanel').addEventListener('click',event=>{
      const button=event.target.closest('button');
      if (!button) return;
      const {scope:next,key,label,days,metric:measure,clear,retry}=button.dataset;
      if (next) {scope=next;facets={}}
      else if (days) state.range=Number(days);
      else if (measure) metric=measure;
      else if (key) {
        if (facets[key]===label) delete facets[key]; else facets[key]=label;
      } else if (clear!==undefined) facets={};
      else if (retry!==undefined) return refresh();
      else if (button.id==='emotionToggle') {
        const open=$('emotionDetails').classList.toggle('open');
        button.textContent=open?'收起细分':'展开细分';
        button.setAttribute('aria-expanded',String(open));
        if (selected) renderDetails(describe(selected));
        return;
      } else return;
      refresh();
    });
    const chart=$('emotionChart');
    const inspect=event=>{if (geometry) showTip(geometry.index(event.clientX-chart.getBoundingClientRect().left))};
    chart.addEventListener('pointermove',inspect);
    chart.addEventListener('pointerdown',inspect);
    chart.addEventListener('pointerleave',hideTip);
    chart.addEventListener('blur',hideTip);
    chart.addEventListener('keydown',event=>{
      if (event.key==='Escape') hideTip();
      if (event.key==='ArrowLeft'||event.key==='ArrowRight') {
        event.preventDefault();
        showTip(hover<0?timeline.length-1:hover+(event.key==='ArrowLeft'?-1:1));
      }
    });
    if (window.ResizeObserver) new ResizeObserver(([entry])=>{
      chartSize=entry.contentRect;
      draw();
    }).observe(chart);
  }
  return {init,sync,reset,draw};
})();
