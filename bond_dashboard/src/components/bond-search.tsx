"use client";

import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";

/**
 * 关键词包含匹配（不区分大小写）：query 去首尾空白，任一字段包含即命中，空 query 恒为 true。
 * 各页标题栏搜索框共用的过滤口径（主体 / 债券简称）。
 */
export function keywordMatches(query: string, ...fields: (string | null | undefined)[]): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  return fields.some((f) => (f ?? "").toLowerCase().includes(q));
}

/** 标题栏债券搜索框：按主体 / 债券简称即时过滤当前页表格（纯前端，不请求服务端） */
export function BondSearchInput({
  value,
  onChange,
  className,
}: {
  value: string;
  onChange: (value: string) => void;
  className?: string;
}) {
  return (
    <Input
      type="search"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      placeholder="搜索主体 / 债券"
      aria-label="搜索主体 / 债券"
      className={cn("h-9 w-44", className)}
    />
  );
}
