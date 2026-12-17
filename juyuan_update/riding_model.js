// Yields and returns in decimals internally. Source curves use percent; shocks and costs use bp.
const Riding = (() => {
  const bp = 1e-4, day = 86400000;
  const defaults = {
    duration:4, months:6, mode:'ladder', cost:1, cash:1.4, minLeg:5, longMax:30,
    aaMax:100, subMax:100, creditMin:0, pool:'all', order:'net', benchmark:'aaa',
    shocks:[
      ['曲线不变',0,0,0,0], ['平行下行',-10,-10,-10,0], ['平行上行',10,10,10,0],
      ['牛平',-5,-15,-20,0], ['熊陡',5,15,25,0], ['超长端调整',0,0,20,0],
      ['信用利差走阔',0,0,0,20], ['信用利差压缩',0,0,0,-10]
    ]
  };
  // Individual tests always keep the unshocked base. The original basket is unchanged.
  const scenarios=[...defaults.shocks,['利率与利差双升',10,10,10,20]];
  const presets=[
    {name:'综合压力',rows:defaults.shocks},
    ...['平行上行','熊陡','超长端调整','信用利差走阔','利率与利差双升'].map(name=>({
      name,rows:[scenarios[0],scenarios.find(row=>row[0]===name)]
    }))
  ];
  function month(date,n) {
    const d=new Date(date), y=d.getUTCFullYear(), m=d.getUTCMonth()+n;
    const last=new Date(Date.UTC(y,m+1,0)).getUTCDate();
    return new Date(Date.UTC(y,m,Math.min(last,d.getUTCDate()))).toISOString().slice(0,10);
  }
  function elapsed(start,date) {
    const end=month(start,12);
    return (Date.parse(date)-Date.parse(start))/(Date.parse(end)-Date.parse(start));
  }
  const nodes = new WeakMap();
  function yieldAt(curve,t) {
    if(!curve || t<0) return null;
    if(curve[t]>0) return curve[t]/100;
    let keys=nodes.get(curve);
    if(!keys) {
      keys=Object.keys(curve).map(Number).filter(k=>curve[k]>0).sort((a,b)=>a-b);
      nodes.set(curve,keys);
    }
    const i=keys.findIndex(k=>k>t);
    if(i<1) return null; // never extend beyond observed data
    const a=keys[i-1], b=keys[i];
    return (curve[a]+(curve[b]-curve[a])*(t-a)/(b-a))/100;
  }
  // Annual-coupon synthetic par bond. Dirty value plus coupons already received.
  function value(b,h,y) {
    if(h>=b.t) return 1+b.c*b.t;
    if(y==null || y<=-1) return null;
    const k=Math.floor(h), n=b.t-k, q=1+y;
    const p=Math.abs(y)<1e-10 ? 1+n*b.c : 1+(b.c-y)*(1-Math.pow(q,-n))/y;
    return k*b.c + p*Math.pow(q,h-k);
  }
  function bond(v,t,c) {
    const b={v,t,c,key:v+' '+t+'Y',credit:v!=='国债'&&v!=='国开债',long:t>=20};
    const up=value(b,0,c+bp), down=value(b,0,c-bp);
    b.d=(down-up)/(2*bp);
    b.cx=(down+up-2)/(bp*bp);
    return b;
  }
  function mark(b,curves,h,shock=0) {
    const y=yieldAt(curves[b.v],b.t-h);
    return value(b,h,y==null?null:y+shock*bp);
  }
  function project(b,curves,o) {
    const h=o.months/12, rem=b.t-h;
    b.y=yieldAt(curves[b.v],rem);
    if(rem>0 && b.y==null) return null;
    b.carry=value(b,h,b.c)-1;
    b.gross=value(b,h,b.y)-1;
    b.roll=b.gross-b.carry;
    b.net=b.gross-2*o.cost*bp;
    b.stress=o.shocks.map(([,short,long,ultra,spread])=>{
      const delta=(b.long?ultra:b.t>3?long:short)+(b.credit?spread:0);
      return value(b,h,b.y+delta*bp)-1-2*o.cost*bp;
    });
    return b;
  }
  function universe(curves,o) {
    const list=[];
    for(const v of o.names) for(const t of o.tenors) {
      const y=curves[v]?.[t];
      if(!(y>0)) continue;
      const b=project(bond(v,t,y/100),curves,o);
      if(b) list.push(b);
    }
    return list;
  }
  function combine(a,b,w) {
    const z=1-w, mix=key=>w*a[key]+z*b[key];
    const stress=a.stress.map((x,i)=>w*x+z*b.stress[i]);
    return {a,b,w,z,legs:z?[[a,w],[b,z]]:[[a,1]],d:mix('d'),cx:mix('cx'),
      credit:mix('credit'),long:mix('long'),net:mix('net'),roll:mix('roll'),carry:mix('carry'),
      stress,worst:Math.min(...stress)};
  }
  function feasible(a,b,w,o) {
    const z=1-w, share=f=>100*(w*Number(f(a))+z*Number(f(b)));
    if(z && Math.min(w,z)*100+1e-8<o.minLeg) return false;
    const credit=share(x=>x.credit), long=share(x=>x.long);
    if(long>o.longMax+1e-8 || credit+1e-8<o.creditMin ||
      share(x=>x.v==='AA+信用债')>o.aaMax+1e-8 ||
      share(x=>x.v.includes('二级'))>o.subMax+1e-8) return false;
    return {all:true,credit:a.credit&&b.credit,rates:!a.credit&&!b.credit,
      mixed:a.credit!==b.credit,ultra:long>0,normal:!long}[o.pool];
  }
  function breakeven(p,o) {
    if(p.be!==undefined) return p.be;
    const h=o.months/12;
    const f=s=>p.w*value(p.a,h,p.a.y+s*bp)+p.z*value(p.b,h,p.b.y+s*bp)-1-2*o.cost*bp;
    let lo=-1000,hi=10000;
    if(f(hi)>=0) return p.be=Infinity;
    if(f(lo)<0) return p.be=-Infinity;
    for(let i=0;i<22;i++) {
      const m=(hi+lo)/2;
      if(f(m)>0) lo=m; else hi=m;
    }
    return p.be=(lo+hi)/2;
  }
  function rank(curves,o) {
    const bonds=universe(curves,o), rows=[];
    for(let i=0;i<bonds.length;i++) {
      const a=bonds[i];
      if(Math.abs(a.d-o.duration)<=0.15 && feasible(a,a,1,o)) rows.push(combine(a,a,1));
      for(let j=i+1;j<bonds.length;j++) {
        const b=bonds[j];
        if(Math.abs(b.d-a.d)<1e-8) continue;
        const w=(b.d-o.duration)/(b.d-a.d);
        if(w>1e-8 && w<1-1e-8 && feasible(a,b,w,o)) rows.push(combine(a,b,w));
      }
    }
    // At fixed duration & date the benchmark is common to all candidates.
    const score=p=>o.order==='be'?breakeven(p,o):o.order==='excess'?p.net:p[o.order];
    return rows.sort((a,b)=>score(b)-score(a)||b.net-a.net||Math.abs(a.d-o.duration)-Math.abs(b.d-o.duration));
  }
  function benchmark(curves,v,o) {
    // Local bullet proxy: bracket the duration with the nearest observed nodes.
    const list=universe(curves,{...o,names:[v],tenors:o.allTenors}).sort((a,b)=>a.d-b.d);
    const i=list.findIndex(b=>b.d>=o.duration);
    if(i>0) {
      const a=list[i-1],b=list[i];
      return combine(a,b,(b.d-o.duration)/(b.d-a.d));
    }
    const a=i===0?list[0]:list.at(-1);
    return a && Math.abs(a.d-o.duration)<=0.15 ? combine(a,a,1) : null;
  }
  function describe(p) {
    return p?p.legs.map(([b,w])=>(w*100).toFixed(1)+'% '+b.key).join(' ＋ '):'现金';
  }


  // Rebalance dates are anchored to the first execution date, avoiding calendar drift.
  function schedule(dates,months) {
    const entries=[];
    for(let m=0,i=1;i<dates.length;m++) {
      const due=month(dates[1],m);
      while(i<dates.length && dates[i]<due) i++;
      if(i>=dates.length) break;
      entries.push({i,m,end:month(dates[1],m+months)});
    }
    return entries;
  }
  function trade(p,curves) {
    if(!p) return null;
    const legs=p.legs.map(([b,w])=>{
      const price=mark(b,curves,0);
      return {b,w,price,last:price};
    });
    return legs.every(l=>l.price>0)?legs:null;
  }
  function realized(p,prices) {
    if(!p) return null;
    let r=0;
    for(const [b,w] of p.legs) {
      const v=prices.get(b.key);
      if(v==null) return null;
      r+=w*v;
    }
    return r;
  }
  function decisions(data,o,dates) {
    const records=[];
    for(const {i,m,end} of schedule(dates,o.months)) {
      const signal=dates[i-1],start=dates[i],c=data[signal];
      const rows=rank(c,o), pick=rows[0]||null;
      const aaa=benchmark(c,'AAA信用债',o), gov=benchmark(c,'国债',o);
      const rec={i,m,signal,start,pick,aaa,gov,count:rows.length,chosen:o.mode==='ladder'||m%o.months===0};
      records.push(rec);
      const stop=dates.find((d,j)=>j>i&&d>=end);
      if(!stop) continue;
      rec.stop=stop;
      const h=elapsed(start,stop),prices=new Map();
      for(const p of [...rows,aaa,gov]) if(p) for(const [b] of p.legs) {
        if(prices.has(b.key)) continue;
        const entry=mark(b,data[start],0),exit=mark(b,data[stop],h);
        prices.set(b.key,entry>0 && exit!=null?exit/entry-1-2*o.cost*bp:null);
      }
      rec.ret=realized(pick,prices);
      rec.aaaRet=realized(aaa,prices);
      rec.govRet=realized(gov,prices);
      if(rec.ret!=null) {
        const results=rows.map(p=>realized(p,prices)).filter(x=>x!=null);
        rec.total=results.length;
        rec.rank=1+results.filter(r=>r>rec.ret+1e-12).length;
        rec.pct=rec.rank/rec.total;
      }
    }
    return records;
  }
  function simulate(data,dates,records,key,o) {
    const trades=new Map(records.filter(r=>r.chosen).map(r=>[r.i,r]));
    const n=o.mode==='ladder'?o.months:1;
    const slots=Array.from({length:n},()=>({cash:1/n}));
    const nav=[],holdings=[],events=[],durations=[];
    let stale=0,missing=0,turnover=0,valid=true;
    for(let i=0;i<dates.length;i++) {
      const date=dates[i],curves=data[date],r=trades.get(i);
      const cashGrowth=i>1?Math.pow(1+o.cash/100,(Date.parse(date)-Date.parse(dates[i-1]))/day/365):1;
      const weights={},cost=o.cost*bp;
      let total=0,dur=0;
      for(let j=0;j<n;j++) {
        const s=slots[j],due=r&&j===r.m%n;
        if(s.legs) {
          const h=elapsed(s.start,date);
          let multiple=0;
          for(const l of s.legs) {
            const price=mark(l.b,curves,h);
            if(price==null) stale++; else l.last=price;
            multiple+=l.w*l.last/l.price;
          }
          s.cash=s.base*(multiple-cost);
          if(due) {
            s.cash-=s.base*cost;
            turnover+=s.cash/(nav.at(-1)||1);
            s.legs=null;
          }
        } else s.cash*=cashGrowth;
        if(due) {
          const p=r[key];
          s.legs=trade(p,curves);
          if(s.legs) {
            s.base=s.cash;
            s.start=date;
            turnover+=s.base/(nav.at(-1)||1);
            s.cash-=s.base*cost;
          } else {
            missing++;
            if(key!=='pick') valid=false;
          }
          events.push({date,record:r,filled:!!s.legs,entry:s.legs?.map(l=>l.price*100)});
        }
        total+=s.cash;
        if(s.legs) {
          const h=elapsed(s.start,date);
          for(const l of s.legs) {
            const b=l.b,capital=s.base*l.w,amt=capital*(l.last/l.price-cost);
            weights[b.v]=(weights[b.v]||0)+amt;
            const y=yieldAt(curves[b.v],b.t-h);
            if(y!=null) dur+=capital*(value(b,h,y-bp)-value(b,h,y+bp))/(2*bp*l.price);
          }
        } else weights['现金']=(weights['现金']||0)+s.cash;
      }
      nav.push(valid?total:null);
      durations.push(dur/total);
      for(const name in weights) weights[name]/=total;
      holdings.push(weights);
    }
    return {nav,holdings,events,durations,turnover,stale,missing};
  }
  function drawdown(nav) {
    let peak=1;
    return nav.map(x=>x==null?null:x/(peak=Math.max(peak,x))-1);
  }
  function stats(nav,ref,dates,cash) {
    const changes=[],active=[];
    for(let i=1;i<nav.length;i++) {
      if(!(nav[i]>0&&nav[i-1]>0)) continue;
      const r=nav[i]/nav[i-1]-1;
      changes.push(r);
      if(ref[i]>0&&ref[i-1]>0) active.push(r-(ref[i]/ref[i-1]-1));
    }
    const mean=a=>a.reduce((s,x)=>s+x,0)/a.length;
    const sd=a=>Math.sqrt(a.reduce((s,x)=>s+x*x,0)/(a.length-1)-a.length*mean(a)**2/(a.length-1));
    const years=(Date.parse(dates.at(-1))-Date.parse(dates[1]))/day/365;
    const ann=years>0?nav.at(-1)**(1/years)-1:null,vol=sd(changes)*Math.sqrt(252);
    return {ann,vol,dd:Math.min(...drawdown(nav)),sharpe:vol&&ann!=null?(ann-cash/100)/vol:null,
      ir:sd(active)>1e-12?mean(active)/sd(active)*Math.sqrt(252):null};
  }
  function backtest(data,fund,o) {
    const dates=Object.keys(data).sort();
    if(dates.length<2) throw Error('交易日不足');
    const records=decisions(data,o,dates);
    const strategy=simulate(data,dates,records,'pick',o);
    const aaa=simulate(data,dates,records,'aaa',o),gov=simulate(data,dates,records,'gov',o);
    const index=new Map(fund.map(r=>[r.date,r.close]));
    let base=null;
    const fundNav=dates.map((d,i)=>{
      const close=index.get(d);
      if(!i||!close) return null;
      if(!base) base=close;
      return close/base;
    });
    for(const r of records) {
      if(index.has(r.stop)&&index.has(r.start)) r.fundRet=index.get(r.stop)/index.get(r.start)-1;
      const x=r[o.benchmark+'Ret'];
      r.excess=r.ret==null||x==null?null:r.ret-x;
    }
    const navs={pick:strategy.nav,aaa:aaa.nav,gov:gov.nav,fund:fundNav};
    const ref=navs[o.benchmark];
    const metrics=stats(strategy.nav,ref,dates,o.cash);
    const samples=records.filter(r=>r.excess!=null);
    metrics.win=samples.length?samples.filter(r=>r.excess>0).length/samples.length:null;
    return {dates,records,navs,strategy,metrics,aaa,gov};
  }
  return {defaults,scenarios,presets,month,elapsed,yieldAt,value,bond,mark,universe,rank,benchmark,describe,breakeven,backtest,drawdown};
})();
if(typeof module!=='undefined'&&module.exports) module.exports=Riding;
