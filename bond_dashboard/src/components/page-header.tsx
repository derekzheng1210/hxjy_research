export function PageHeader({
  title,
  description,
  children,
}: {
  title: string;
  description?: string;
  children?: React.ReactNode;
}) {
  // sm 以上：标题区 flex-1 且最小宽度 = min-content（标题 nowrap，即标题本身宽度）——
  // 空间不够时先让描述文字折行，控件组保持整体不拆；连标题+控件组都放不下时，控件组整组换到标题下方。
  // 控件容器自身 flex-wrap，供手机竖排（容器被拉伸满宽）时内部换行。
  return (
    <div className="mb-6 flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-end sm:justify-between">
      <div className="sm:min-w-min sm:flex-1">
        <h1 className="whitespace-nowrap text-2xl font-bold tracking-tight">{title}</h1>
        {description && <p className="mt-1 text-sm text-muted-foreground">{description}</p>}
      </div>
      {children && <div className="flex flex-wrap items-center gap-2">{children}</div>}
    </div>
  );
}
