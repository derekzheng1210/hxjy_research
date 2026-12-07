"use client";

import { useCallback, useState } from "react";
import { PageHeader } from "@/components/page-header";
import { BondSearchInput } from "@/components/bond-search";
import { BidList } from "@/components/bid-list";
import { BidFormDialog } from "@/components/bid-form";

export default function WonPage() {
  const [refreshKey, setRefreshKey] = useState(0);
  // 标题栏搜索：主体 / 债券简称包含匹配（状态放在页面，记录增删重挂 BidList 后搜索不丢）
  const [search, setSearch] = useState("");
  const onSaved = useCallback(() => setRefreshKey((k) => k + 1), []);

  return (
    <>
      <PageHeader
        title="中标个券"
        description="管理中标个券记录，上市提醒将基于此数据自动计算"
      >
        <BondSearchInput value={search} onChange={setSearch} />
        <BidFormDialog defaultType="won" onSaved={onSaved} />
      </PageHeader>
      <div key={refreshKey}>
        <BidList type="won" search={search} />
      </div>
    </>
  );
}
