const assert=require('node:assert/strict');
const test=require('node:test');
const R=require('./juyuan_update/riding_model');
const close=(x,y,eps=1e-9)=>assert.ok(Math.abs(x-y)<eps, x+' vs '+y);
const tenors=[1,2,3,4,5,6,7,8,9,10,15,20,30];
const names=['国债','国开债','AAA信用债','AA+信用债','大行二级资本债','股份行二级资本债'];
const opt={...R.defaults,names,tenors,allTenors:tenors};
function curve(move=0) {
  return Object.fromEntries(names.map((v,i)=>[v,Object.fromEntries(
    Array.from({length:i<2?31:16},(_,t)=>[t,1.5+0.15*i+0.03*t+move]))]));
}
const dates=['2024-01-30','2024-01-31','2024-02-14','2024-02-29','2024-03-29','2024-04-01','2024-04-30','2024-05-31','2024-06-28','2024-07-01','2024-07-31','2024-08-30','2024-09-02'];
const snapshot=()=>Object.fromEntries(dates.map(d=>[d,curve()]));
test('annual coupon, convexity, interpolation and no extrapolation or return caps',()=>{
  const b=R.bond('国债',30,.03);
  close(R.value(b,0,.03),1);
  close(R.value(b,.5,.03),Math.sqrt(1.03));
  close(R.value(b,1,.03),1.03);
  close(b.d,(1-1.03**-30)/.03,0.00005);
  assert.ok(b.cx>0 && R.value(b,0,.04)<.90);
  assert.equal(R.yieldAt({10:2,15:2.5},20),null);
  close(R.yieldAt({10:2,15:2.5},14),.024);
  close(R.value(R.bond('国债',1,.02),1.01,null),1.02);
  assert.equal(R.month('2024-01-31',1),'2024-02-29');
});
test('only eligible observed nodes and valid market weights enter the ranking',()=>{
  const c=curve(),o={...opt,creditMin:70,aaMax:0,subMax:0,pool:'ultra'};
  const rows=R.rank(c,o);
  assert.ok(rows.length>0);
  for(const p of rows) {
    close(p.d,4);
    assert.ok(p.long<=.30&&p.long>=.05&&p.credit>=.70);
    assert.ok(p.legs.every(([b])=>!b.credit||b.v==='AAA信用债'));
    close(p.net,p.carry+p.roll-2e-4);
    close(p.net,p.stress[0]);
  }
  assert.equal(R.rank(c,{...o,longMax:0}).length,0);
  assert.equal(R.benchmark(c,'AAA信用债',{...o,duration:20}),null);
  assert.ok(R.rank(c,{...opt,duration:20,longMax:100}).length);
  assert.equal(R.universe(c,opt).filter(b=>b.t===30).length,2);
});
test('future curves cannot influence selected weights, including filtered runs',()=>{
  for(const pool of ['all','mixed']) {
    const c=snapshot(),o={...opt,pool};
    const a=R.backtest(c,[],o);
    const changed=snapshot();
    changed[dates[10]]=curve(1);
    const b=R.backtest(changed,[],o);
    assert.deepEqual(a.records[0].pick,b.records[0].pick);
    assert.deepEqual(a.records[0].pick,R.rank(c[dates[0]],o)[0]);
    assert.deepEqual(a.strategy.nav.slice(0,10),b.strategy.nav.slice(0,10));
    assert.notEqual(a.records[0].ret,b.records[0].ret);
    assert.equal(a.records[0].start,dates[1]);
    assert.equal(a.records[0].stop,dates[10]);
    assert.ok(a.records[0].rank>=1&&a.records[0].pct<=1);
  }
});
test('daily mark captures interim shock, no lookahead, full account reconciles to ledger',()=>{
  const c=snapshot(),o={...opt,mode:'full'};
  const a=R.backtest(c,[],o);
  c[dates[2]]=curve(1);
  const b=R.backtest(c,[],o);
  assert.ok(b.strategy.nav[2]<a.strategy.nav[2]-.02);
  close(a.strategy.nav[3],b.strategy.nav[3]);
  close(a.strategy.nav[1],1-o.cost/10000);
  close(a.strategy.nav[10],(1+a.records[0].ret)*(1-o.cost/10000));
  assert.equal(b.strategy.events.length,2);
  assert.ok(a.strategy.nav.at(-1)!==a.strategy.nav[10]);
});
test('ladder starts with cash, missing benchmarks stop, fund does not truncate strategy',()=>{
  const c=snapshot(),fund=dates.slice(1,6).map((date,i)=>({date,close:100+i}));
  const a=R.backtest(c,fund,opt);
  close(a.strategy.nav[1],1-.0001/6);
  assert.equal(a.navs.fund.at(-1),null);
  assert.equal(a.navs.pick.length,dates.length);
  for(const w of a.strategy.holdings)close(Object.values(w).reduce((x,y)=>x+y,0),1);
  const b=R.backtest(c,[],{...opt,duration:20,longMax:100});
  assert.equal(b.navs.aaa.at(-1),null);
  assert.equal(b.metrics.win,null);
  assert.equal(b.strategy.missing,0);
});
test('all five orderings, cost and break-even sensitivity',()=>{
  const c=curve();
  for(const order of ['net','roll','be','worst','excess']) {
    const o={...opt,order};
    const rows=R.rank(c,o),score=p=>order==='be'?R.breakeven(p,o):order==='excess'?p.net:p[order];
    assert.ok(rows.every((p,i)=>!i||score(rows[i-1])>=score(p)));
  }
  const p=R.rank(c,opt)[0],s=R.breakeven(p,opt);
  close(p.legs.reduce((v,[b,w])=>v+w*(R.mark(b,c,.5,s)-1),0),.0002,1e-6);
  close(p.net-R.rank(c,{...opt,cost:2})[0].net,.0002);
});

test('stress shortcuts keep base, default basket, and additive credit + rate shocks',()=>{
  assert.deepEqual(R.presets[0].rows,R.defaults.shocks);
  assert.equal(R.presets.length,6);
  for(const {rows} of R.presets.slice(1)) {
    assert.equal(rows.length,2);
    assert.deepEqual(rows[0],['曲线不变',0,0,0,0]);
    assert.equal(rows[1].length,5);
  }
  const c=curve(),o={...opt,shocks:R.presets.at(-1).rows};
  for(const b of R.universe(c,o)) {
    close(b.stress[0],b.net);
    close(b.stress[1],R.mark(b,c,.5,b.credit?30:10)-1-2*o.cost/10000);
  }
  const a=R.backtest(snapshot(),[],opt);
  const b=R.backtest(snapshot(),[],o);
  assert.deepEqual(a.navs.pick,b.navs.pick);
});
