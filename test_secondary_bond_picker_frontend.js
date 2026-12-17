const assert = require('assert');
const fs = require('fs');

const source = fs.readFileSync('templates/secondary_bond_picker.html', 'utf8');
const script = source.slice(source.lastIndexOf('<script>') + 8, source.lastIndexOf('</script>'))
  .replace(/let RAW=.*?const INITIAL_VERSION=.*?;/s, 'let RAW=[];let META={};const INITIAL_VERSION="test";');
new Function(script);
function functionSource(name, nextName) {
  const start = source.indexOf(`function ${name}`);
  const end = source.indexOf(`function ${nextName}`, start);
  assert(start >= 0 && end > start, `missing ${name}`);
  return source.slice(start, end);
}

const DEFAULT_SETTINGS = {min_yield:1.65,max_yield:3,min_offer_volume:1000,bbb_minus_max_term:3,require_better_than_market:true};
const state = {settings:{...DEFAULT_SETTINGS},moverSettings:{threshold_bp:2,direction:'both'}};
const META = {emotion:{value:-2}};
const n = value => value === null || value === '' || value === undefined ? null : Number(value);
eval(functionSource('marketStatusSummary', 'renderStatus'));
let status = marketStatusSummary({broker_state:'running',broker_attempt:1,valuation_state:'success'});
assert.strictEqual(status.tone, 'warn');
assert(status.text.includes('正在更新：DM经纪商挂盘'));
assert(status.text.includes('第 1 次尝试'));
status = marketStatusSummary({broker_state:'success',valuation_state:'retrying',valuation_attempt:2});
assert(status.text.includes('正在重试：每日数据更新'));
assert(status.text.includes('第 2 次尝试'));
status = marketStatusSummary({broker_state:'success',valuation_state:'success'});
assert.strictEqual(status.text, '行情正常');
eval(functionSource('ratingEligible', 'recommendationEligible'));
eval(functionSource('recommendationEligible', 'computeRecommendations'));

const base = {ir:'BBB+',term:5,ytm:2.1,hasOfr:true,ofr:2.1,ofrVol:1000,counterpartyLimit:2,rating630:'ok'};
assert(ratingEligible(base));
assert(!ratingEligible({...base,ir:'BBB',term:5}));
assert(ratingEligible({...base,ir:'BBB',term:4.99}));
assert(!ratingEligible({...base,ir:'BBB-',term:5}));
assert(ratingEligible({...base,ir:'BBB-',term:3}));
assert(!ratingEligible({...base,ir:'BBB-',term:3.01}));
assert(!ratingEligible({...base,ir:''}));
assert(!ratingEligible({...base,ir:'无内评'}));
assert(!ratingEligible({...base,ir:'BB+'}));
assert(recommendationEligible(base));
assert(!recommendationEligible({...base,ofrVol:999}));
assert(!recommendationEligible({...base,ytm:1.64}));
assert(!recommendationEligible({...base,ofr:2.07}));
assert(!recommendationEligible({...base,counterpartyLimit:1}));
assert(!recommendationEligible({...base,counterpartyLimit:null}));

// 合规630跟踪评级：必须已校验且满足（ok）才可推荐
assert(!recommendationEligible({...base,rating630:'fail'}));
assert(recommendationEligible({...base,rating630:'ok'}));
assert(!recommendationEligible({...base,rating630:'unknown'}));
assert(!recommendationEligible({...base,rating630:undefined}));

eval(functionSource('moverEligible', 'moverRuleText'));
assert(moverEligible({mover:{delta_bp:2,direction:'up'}}, {moverDirection:'both'}));
assert(moverEligible({mover:{delta_bp:-2,direction:'down'}}, {moverDirection:'down'}));
assert(!moverEligible({mover:{delta_bp:1.99,direction:'up'}}, {moverDirection:'both'}));
assert(!moverEligible({mover:{delta_bp:2,direction:'up'}}, {moverDirection:'down'}));

eval(functionSource('rating630Dot', 'computeRecommendations'));
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
assert.strictEqual(rating630Dot({rating630:'ok',rating630Note:''}), '');
assert(rating630Dot({rating630:'fail',rating630Note:''}).includes('rating-dot'));
const dotHtml = rating630Dot({rating630:'fail',rating630Note:'缺少2026年1月1日-6月30日的主体跟踪评级'});
assert(dotHtml.includes('可能不满足合规630评级要求，投前请务必确认'));
assert(dotHtml.includes('缺少2026年1月1日-6月30日'));
assert(rating630Dot({rating630:'unknown',rating630Note:'暂无评级数据，未校验'}).includes('rating-dot'));

eval(source.match(/const F=\{[^}]+\};/)[0] + ';' + functionSource('toBond', 'esc').split('let BONDS=')[0]);
const row = new Array(29).fill(null);
row[28] = ['fail', '缺少2026年1月1日-6月30日的主体跟踪评级'];
const bond = toBond(row);
assert.strictEqual(bond.rating630, 'fail');
assert.strictEqual(bond.rating630Note, '缺少2026年1月1日-6月30日的主体跟踪评级');
assert.strictEqual(toBond(new Array(28).fill(null)).rating630, 'unknown');

// ---- 内评归一：全量池展示后，无内评券统一为「无内评」标签，可被内评筛选命中 ----
assert(source.includes("ir:a[F.IR]||'无内评'"));
const unratedRow = new Array(32).fill(null);
unratedRow[10] = '';
assert.strictEqual(toBond(unratedRow).ir, '无内评');
const ratedRow = new Array(32).fill(null);
ratedRow[10] = 'BB+';
assert.strictEqual(toBond(ratedRow).ir, 'BB+');

const pickerCollator=new Intl.Collator('zh',{numeric:true});
eval(functionSource('compareSort', 'sortBy'));
assert.strictEqual(compareSort(null, 1, 'asc'), 1);
assert.strictEqual(compareSort(null, 1, 'desc'), 1);
assert(compareSort(1, 2, 'asc') < 0);
assert(compareSort(1, 2, 'desc') > 0);

// 情绪图纵坐标自适应：刻度取 1/2/5×10^n 的整档
eval(functionSource('niceStep', 'drawEmotionChart'));
assert.strictEqual(niceStep(0.8), 0.2);
assert.strictEqual(niceStep(2), 0.5);
assert.strictEqual(niceStep(3), 0.5);
assert.strictEqual(niceStep(8), 2);
assert.strictEqual(niceStep(20), 5);
assert.strictEqual(niceStep(40), 10);

assert(source.includes('中债-Ofr（BP）'));
assert(!source.includes('Bid-Ofr'));
assert(source.includes('id="viewAll"'));
assert(source.includes('id="viewRecommended"'));
assert(source.includes('id="viewMovers"'));
assert(source.includes('id="moverDirection"'));
assert(source.includes('id="msRating"'));
assert(source.includes('id="msIR"'));
assert(source.includes('id="msEntity"'));
assert(source.includes("rating:getMSValues('msRating')"));
assert(source.includes("ir:getMSValues('msIR')"));
assert(source.includes("entity:getMSValues('msEntity')"));
assert(source.includes('Ofr异动设置'));
assert(source.includes('上一期（不限当日）'));
assert(source.includes('当日日初'));
assert(source.includes('上日日终'));
assert(source.includes('上日日初'));
assert(source.includes('id="setMoverCustomBaseline"'));
assert(source.includes('DEFAULT_MOVER_SETTINGS={threshold_bp:2'));
assert(source.includes('data.meta.ofr_movers=movers'));
assert(source.includes('Ofr变动'));
assert(!source.includes('absDeltaBp'));
assert(!source.includes('|变动|'));
// 仅看有授信 / 仅看630合规：默认勾选，恢复默认时同样保持勾选
assert(source.includes('id="onlyCredit" type="checkbox" checked'));
assert(source.includes('id="only630Ok" type="checkbox" checked'));
assert(source.includes("onlyCredit&&(b.counterpartyLimit===null||b.counterpartyLimit<=0)"));
assert(source.includes("only630Ok&&b.rating630!=='ok'"));
assert(source.includes("['onlyCredit','only630Ok'].forEach(id=>document.getElementById(id).checked=true)"));
assert(source.includes("base:moverView?'二级择券Ofr异动债券'")); // 2026-11-20 起 CSV/Excel 共用 buildExportData，文件名由 base 拼后缀
assert(source.includes('id="tier2EmotionValue"'));
const chart = fs.readFileSync('static/secondary_emotion.js','utf8');
new Function(chart);
assert(source.includes('secondary_emotion.js'));
assert(chart.includes('archived(p.tier2_capital)'));
assert(chart.includes('function drawEmotionDaySeparators'));
assert(chart.includes('stroke-dasharray="3 3"'));
assert(chart.includes('day.slice(5)'));
assert(chart.includes("addEventListener('pointermove'"));
const samples = [
  {code:'1.IB',ytm:2,bid:2.02,ofr:1.96,term:1,rating:'AAA'},
  {code:'2.IB',ytm:2,bid:null,ofr:1.98,term:3,rating:'AAA'},
  {code:'3.IB',ytm:2,bid:2.03,ofr:null,term:3,rating:'AA+'},
  {code:'4.IB',ytm:2,bid:null,ofr:null,term:4,rating:'AA+'}
];
// Run the page's actual aggregation and filtering functions in isolation.
const mathSource = fs.readFileSync('static/secondary_quotes.js','utf8');
samples.forEach((b,i)=>b.offset=i*2);
const model = new Function('BONDS','n','window', mathSource+chart.replace(
  'return {init,sync,reset,draw};',
  'return {describe,archived,indexQuotes:rows=>quoteMath.indexQuotes(rows,BONDS,new Map()),filter(f){facets=f;return restrict(BONDS)}};'
) + ';return window.pickerEmotion;')(samples,n,{});
const stats = model.describe(samples);
assert.deepStrictEqual(stats,{pool:4,count:1,bid:2,ofr:2,value:-1,width:6,coverage:25,bidRate:50,ofrRate:50});
assert.equal(model.describe([]).coverage,null);
assert.equal(model.describe(samples.slice(1)).value,null);
assert.equal(model.describe(samples.slice(1)).coverage,0);
assert.deepStrictEqual(model.filter({rating:'AAA',term:'1-3Y'}),[samples[1]]);
assert.deepStrictEqual(model.filter({term:'≤1Y'}),[samples[0]]);
assert.equal(model.archived({count:2,value:-1}).coverage,null);
assert.equal(model.archived({count:4,value:1,breakdown:{implied_rating:[
  {count:1,width:8,pool:5},{count:3,width:4,pool:7}]}}).width,5);
const past=model.indexQuotes([['1',2.1,2.05],['1.IB',2.5,1.99],['2',2.02,1.98]]);
assert.equal(past.market.count,1);
assert.equal(past.market.coverage,25);
assert.equal(past.market.width,4);
assert.equal(model.describe([samples[0]],past.snapshot).value,null);
assert.equal(model.describe([samples[0]],past.snapshot).ofrRate,100);
assert(source.includes('window.setInterval(checkUpdate,10000)'));
assert(!source.includes('id="recommendList"'));
assert(!source.includes('共享筛选预设'));
assert(!source.includes('id="preset"'));
assert(source.includes('最新可用对手限额'));
// 单券持仓占比列 + 收窄后的对手限额表头
assert(source.includes("tableHeader('对手限额','counterpartyLimit'"));
assert(source.includes("tableHeader('持仓占比','holdingRatio'"));
assert(source.includes('单券持仓占比(%)'));
assert(source.includes('id="ratingPill"'));
assert(source.includes('function renderRatingPill'));
assert(source.includes("if(b.rating630!=='ok')return false"));
assert(source.includes("tableHeader('中债估值','ytm'"));
assert(source.includes('table-layout:fixed'));
assert(source.includes('.sort-mark{display:inline-block;width:10px'));
assert(source.includes(":'&nbsp;';return `<span class=\"sort-mark\">"));

// ---- 交易场所筛选：由代码后缀派生（.IB=银行间，.SH/.SZ/.BJ=交易所） ----
// 行字段下标：0=CODE 29=HOLDING 30=OUTSTANDING 31=HOLDING_RATIO（F 在 eval 内作用域拿不到）
const holdingRow = new Array(32).fill(null);
holdingRow[0] = '102280342.IB';
holdingRow[29] = 2.0;
holdingRow[30] = 15;
holdingRow[31] = 13.33;
const holdingBond = toBond(holdingRow);
assert.strictEqual(holdingBond.market, '银行间');
assert.strictEqual(holdingBond.holding, 2.0);
assert.strictEqual(holdingBond.outstanding, 15);
assert.strictEqual(holdingBond.holdingRatio, 13.33);
const exchangeRow = new Array(32).fill(null);
exchangeRow[0] = '245902.SH';
assert.strictEqual(toBond(exchangeRow).market, '交易所');
assert.strictEqual(toBond(new Array(32).fill(null)).holdingRatio, null);

eval(functionSource('matches', 'sortValue'));
const noFilter = {
  search: '', ct: '', market: '', rating: [], ir: [], entity: [], sub: '',
  minTerm: null, maxTerm: null, minYield: null, maxYield: null,
  minOfferVolume: null, maxValOfr: null, hasOffer: false, twoSided: false,
  favoritesOnly: false, offerAboveVal: false, onlyCredit: false, only630Ok: false,
};
const ibBond = { code: '102280342.IB', market: '银行间', name: '', issuer: '', ct: '', rating: '', ir: '', entity: '', sub: '', term: 1, ytm: 2 };
assert(matches(ibBond, noFilter));
assert(matches(ibBond, { ...noFilter, market: '银行间' }));
assert(!matches(ibBond, { ...noFilter, market: '交易所' }));
const shBond = { ...ibBond, code: '245902.SH', market: '交易所' };
assert(matches(shBond, { ...noFilter, market: '交易所' }));
assert(!matches(shBond, { ...noFilter, market: '银行间' }));
// 无内评券：勾选「无内评」可见，勾选具体内评档位时排除
const unratedBond = { ...ibBond, ir: '无内评' };
assert(matches(unratedBond, { ...noFilter, ir: ['无内评'] }));
assert(!matches(unratedBond, { ...noFilter, ir: ['BBB+'] }));
assert(matches({ ...ibBond, ir: 'BB+' }, { ...noFilter, ir: ['BB+', 'BBB-'] }));

// ---- 单券持仓占比展示：占比文本与悬停明细 ----
eval(functionSource('holdingTitle', 'renderMoverTable'));
assert.strictEqual(holdingText({ holding: 2.0, outstanding: 15, holdingRatio: 13.33 }), '13.3%');
assert.strictEqual(holdingText({ holding: null, outstanding: 5, holdingRatio: null }), '-');
assert(holdingTitle({ holding: null }).includes('无此券持仓'));
assert(holdingTitle({ holding: 2.0, outstanding: 15, holdingRatio: 13.33 }).includes('持仓 2.0亿'));
assert(holdingTitle({ holding: 2.0, outstanding: 15, holdingRatio: 13.33 }).includes('债券余额 15.0亿'));
assert(holdingTitle({ holding: 0.5, outstanding: null, holdingRatio: null }).includes('债券余额缺失'));

// ---- 列宽重排：新增持仓占比后整表仍能在常规屏内放下（无横向滚动） ----
const widthMatch = source.match(/min-width:(\d+)px;width:max\(100%,(\d+)px\)/);
assert(widthMatch, 'table min-width rule missing');
// 2026-11-20 中债-Bid 列移入持仓视图专属，主表宽度回到 1299
assert(Number(widthMatch[1]) <= 1300, `table too wide: ${widthMatch[1]}px`);
assert(source.includes('id="market"'));
assert(source.includes("['ct','sub','market'].forEach"));

// ---- 中债-Bid 列：(中债估值 − Bid) × 100，与中债-Ofr 同口径（负值=Bid高于估值=便宜） ----
const fMatch = source.match(/const F=\{[^}]*\}/);
assert(fMatch, 'F index map missing');
// const 声明不会从 direct eval 外泄，换 var 使命名进入函数作用域
eval(fMatch[0].replace('const F=', 'var F='));
// 顶部已有同语义的 const n，直接复用；toBond 与 moverMap 之间夹着顶层 let BONDS 行，用其作终点
const toBondStart = source.indexOf('function toBond');
const toBondEnd = source.indexOf('let BONDS=', toBondStart);
assert(toBondStart > 0 && toBondEnd > toBondStart, 'missing toBond');
eval(source.slice(toBondStart, toBondEnd));
const rawBidRow = [];
rawBidRow[F.CODE] = '250210.IB';
rawBidRow[F.NAME] = '25测试MTN001';
rawBidRow[F.TERM] = 2.5;
rawBidRow[F.YTM] = 2.5;
rawBidRow[F.BID] = 2.4;
rawBidRow[F.OFR] = 2.6;
rawBidRow[F.VAL_OFR] = -10.0;
const bondBid = toBond(rawBidRow);
assert.strictEqual(bondBid.valBid, 10.0); // (2.5-2.4)*100
assert.strictEqual(bondBid.valOfr, -10.0);
const rawNoBid = [...rawBidRow];
rawNoBid[F.BID] = null;
assert.strictEqual(toBond(rawNoBid).valBid, null); // Bid 缺失不算
const rawRounding = [...rawBidRow];
rawRounding[F.BID] = 2.4444;
assert.strictEqual(toBond(rawRounding).valBid, 5.56); // 保留两位（与服务端 valOfr 同口径）
// 表头顺序：中债-Bid 位于 中债-Ofr 之前，且仅持仓视图渲染（personal 条件）
assert(source.includes("(personal?tableHeader('中债-Bid','valBid'"), '中债-Bid must be holdings-only');
const bidHeaderAt = source.indexOf("tableHeader('中债-Bid','valBid'");
const ofrHeaderAt = source.indexOf("tableHeader('中债-Ofr','valOfr'");
assert(bidHeaderAt > 0 && bidHeaderAt < ofrHeaderAt, '中债-Bid must precede 中债-Ofr');
// 导出：CSV 与 Excel 共用 buildExportData，中债-Bid(BP) 仅持仓视图导出
assert(source.includes('function buildExportData'), 'buildExportData missing');
assert(source.includes("'中债-Bid(BP)'"), 'export header missing 中债-Bid(BP)');
assert(source.includes("...(state.view==='holdings'?[b.valBid]:[]),b.valOfr"), 'export valBid must be holdings-only');
// 侧栏宽度统一：持仓视图不再压缩侧栏（删掉 holdings-workspace 的 204px/190px 覆盖）
assert(!source.includes('.holdings-workspace{grid-template-columns'), 'holdings sidebar width override must be gone');
assert(source.includes('id="exportDrop"'), '导出下拉菜单 missing');
assert(source.includes('closeExportMenu();exportCSV()'), 'CSV menu item missing');
assert(source.includes('closeExportMenu();exportXlsx()'), 'Excel menu item missing');
assert(source.includes('/api/export/table-xlsx'), 'xlsx endpoint wiring missing');
console.log('secondary bond picker frontend logic: ok');
