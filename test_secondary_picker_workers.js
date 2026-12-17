const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
function worker(name,fetch){
  const messages=[];
  const context=vm.createContext({fetch,postMessage:data=>messages.push(structuredClone(data))});
  const run=file=>vm.runInContext(fs.readFileSync('static/'+file.split('?')[0],'utf8'),context);
  context.importScripts=run;
  context.self=context;
  run(name);
  return {messages,send:data=>context.onmessage({data})};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
  const data=worker('secondary_data_worker.js',async(url,options)=>{
    assert.equal(url,'/api/secondary-bond-picker/data');
    if(options.headers['If-None-Match']==='W/"1"')return {status:304};
    return {ok:true,headers:{get:()=>'W/"1"'},json:async()=>({
      bonds:Array.from({length:1600},(_,i)=>[String(i)]),meta:{ofr_movers:[{code:'1'}]},version:'1'
    })};
  });
  await data.send({});
  assert.equal(data.messages[0].movers[0].code,'1');
  assert.deepEqual(data.messages.slice(1,-1).map(d=>d.rows.length),[750,750,100]);
  assert.equal(data.messages.at(-1).etag,'W/"1"');
  await data.send({etag:'W/"1"'});
  assert.deepEqual(data.messages.at(-1),{unchanged:true});

  const times=['2026-12-07 09:00:00','2026-12-08 10:30:00'];
  const requests=[];
  const replay=worker('secondary_history_worker.js',url=>new Promise(resolve=>{
    requests.push({url,reply:json=>resolve({ok:true,json:async()=>json})});
  }));
  replay.send({universe:[['1.IB',2],['2.IB',2]]});
  replay.send({id:1,times,indices:[0]});
  replay.send({id:2,times,indices:[1,-1]});
  assert.equal(requests.length,1);
  assert.equal(requests[0].url,'/api/secondary-bond-picker/quotes/2026-12-08');
  requests[0].reply({[times[1]]:[['1.IB',2.02,2],['2.IB',2,1.96]]});
  await tick();
  const partial=replay.messages.at(-1);
  assert.equal(partial.id,2);
  assert.equal(partial.loading,true);
  assert.equal(partial.points[1].stats[0].value,-2);
  assert.equal(partial.points[1].stats[0].coverage,50);
  requests[1].reply({[times[0]]:null});
  await tick();
  assert.equal(replay.messages.at(-1).failed,true);
  replay.send({id:3,times,indices:[0]});
  assert.equal(requests.length,3);
  assert.equal(requests[2].url,'/api/secondary-bond-picker/quotes/2026-12-07');
  replay.send({id:4,cancel:true});
  const count=replay.messages.length;
  requests[2].reply({});
  await tick();
  assert.equal(replay.messages.length,count);
  console.log('secondary picker workers: ok');
})().catch(error=>{console.error(error);process.exitCode=1});
