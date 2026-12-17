// Keep parsing and object allocation for the complete API response off the UI
// thread. Small messages also bound the per-task cost of structured cloning.
self.onmessage = async ({data:{etag}}) => {
  try {
    const response=await fetch('/api/secondary-bond-picker/data',{
      cache:'no-store',headers:etag ? {'If-None-Match':etag} : {}
    });
    if (response.status===304) return postMessage({unchanged:true});
    if (!response.ok) throw Error(response.status);
    const {bonds,meta,version}=await response.json();
    const movers=meta.ofr_movers||[];
    delete meta.ofr_movers;
    for(let i=0;i<movers.length;i+=500) postMessage({movers:movers.slice(i,i+500)});
    for(let i=0;i<bonds.length;i+=750) postMessage({rows:bonds.slice(i,i+750)});
    postMessage({meta,etag:response.headers.get('ETag')||'"'+version+'"'});
  } catch(error) {
    postMessage({error:String(error)});
  }
};
