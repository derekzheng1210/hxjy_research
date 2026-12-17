importScripts('secondary_quotes.js?v=20261217');

// Keep the decoded quotes in this page's worker. A new selection supersedes
// the previous one, including while the shared day request is in flight.
const cache=new Map(), byCode=new Map();
let universe, active, running=false;
self.onmessage=({data})=>{
  if(data.universe){
    universe=data.universe.map(([code,ytm],i)=>({code,ytm,offset:i*2}));
    return;
  }
  if(data.cancel){
    active=null;
    return;
  }
  const {id,indices,times}=data;
  const selected=Array.from(indices,i=>universe[i] || {ytm:null});
  const pending=new Map(), points=[];
  for(const at of times){
    const point={at,stats:[]};
    points.push(point);
    const cached=cache.get(at);
    if(cached) point.stats=[quoteMath.describe(selected,cached.snapshot),cached.market];
    else {
      const day=at.slice(0,10);
      if(!pending.has(day)) pending.set(day,[]);
      pending.get(day).push(point);
    }
  }
  active={id,points,selected,pending,failed:false};
  publish();
  if(!running) loadDays();
};

function publish(){
  const {id,points,failed,pending}=active;
  postMessage({id,points,failed,loading:pending.size>0});
}

async function loadDays(){
  running=true;
  try {
    while(active?.pending.size){
      const day=Array.from(active.pending.keys()).pop();
      try {
        const response=await fetch('/api/secondary-bond-picker/quotes/'+day);
        if(!response.ok) throw Error(response.status);
        const data=await response.json();
        if(!active?.pending.has(day)) continue;
        for(const point of active.pending.get(day)){
          const rows=data[point.at];
          if(!rows){active.failed=true;continue}
          const entry=quoteMath.indexQuotes(rows,universe,byCode);
          cache.set(point.at,entry);
          point.stats=[quoteMath.describe(active.selected,entry.snapshot),entry.market];
        }
      } catch(_) {
        if(!active?.pending.has(day)) continue;
        active.failed=true;
      }
      active.pending.delete(day);
      publish();
    }
  } finally {
    running=false;
  }
}
