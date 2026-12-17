// Shared by the current snapshot on the page and historical replay in a worker.
const quoteMath = (() => {
  const rate = (count, pool) => pool && count != null ? count * 100 / pool : null;
  const round = x => Math.round(x * 1e8) / 1e8;
  function summary(pool,count,bid,ofr,value,width) {
    return {pool,count,bid,ofr,value,width,coverage:rate(count,pool),
      bidRate:rate(bid,pool),ofrRate:rate(ofr,pool)};
  }
  function describe(rows, snapshot) {
    let count=0, bid=0, ofr=0, sum=0, spread=0;
    for (const b of rows) {
      if (b.ytm === null) continue;
      const offset=snapshot && b.offset;
      const buy = snapshot ? snapshot[offset] || null : b.bid;
      const sell = snapshot ? snapshot[offset+1] || null : b.ofr;
      if (buy != null) bid++;
      if (sell != null) ofr++;
      if (buy == null || sell == null) continue;
      count++;
      sum += ((buy+sell)/2 - b.ytm)*100;
      spread += (buy-sell)*100;
    }
    return summary(rows.length,count,bid,ofr,count ? round(sum/count) : null,count ? round(spread/count) : null);
  }

  // Match the full-code / first bare-code fallback and the independent
  // 30bp side cleaning in broker_market.storage.merge_bond_rows.
  function indexQuotes(rows, BONDS, byCode) {
    if (!byCode.size) {
      for (const [i,b] of BONDS.entries()) {
        const code=b.code.split('.')[0];
        if (!byCode.has(code)) byCode.set(code,[]);
        byCode.get(code).push(i);
      }
    }
    // Two yield slots per row keep multi-day replay bounded. Zero is missing.
    const snapshot=new Float64Array(BONDS.length*2);
    const seen=new Uint8Array(BONDS.length);
    for (const [code,bid,ofr] of rows) {
      for (const i of byCode.get(code.split('.')[0])||[]) {
        const b=BONDS[i];
        if (code!==b.code && seen[i]) continue;
        seen[i]=1;
        const clean=v=>v>0 && Math.abs((v-b.ytm)*100)<30 ? v : null;
        snapshot[i*2]=clean(bid);
        snapshot[i*2+1]=clean(ofr);
      }
    }
    return {snapshot,market:describe(BONDS,snapshot)};
  }
  return {summary, describe, round, indexQuotes};
})();
