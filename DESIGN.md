# 机器人搬箱测试台 · 工业级界面设计规范（DESIGN.md）

> 适用版本：`box_test_recorder-ubuntu/box_test_recorder`（零构建原生 HTML/CSS/JS，离线内网，严格 CSP）
> 视觉方向：**方案 1 · 浅色工业灰（精密仪表台风）** · Operate 模式（精确、克制、高频高效）

---

## 1. 设计令牌（Design Tokens）

所有颜色必须在 `static/style.css` 的 `:root` 中定义，`:root` 之外禁止出现硬编码十六进制色值。

### 1.1 中性钢灰阶（10 级）
- `--bg-canvas`: `#f3f5f8`（主画布）
- `--bg-surface`: `#ffffff`（卡片/面板/表格底）
- `--bg-subtle`: `#f8fafc`（次级工具栏/表头/步骤区底）
- `--bg-inset`: `#edf1f6`（分段控件槽/图片预览底）
- `--border-subtle`: `#e4eaf1`（表格行分隔线）
- `--border-default`: `#d2dbe6`（面板/输入控件边框）
- `--border-strong`: `#9fb0c4`（控件悬停边框）
- `--text-primary`: `#111827`（主文案/主数字）
- `--text-secondary`: `#475569`（标签/次级说明）
- `--text-muted`: `#64748b`（辅助信息/0 值降噪）

### 1.2 顶栏（48px 精密指令条）
- `--topbar-bg`: `#161e2e`
- `--topbar-surface`: `#202b3f`
- `--topbar-border`: `#28354d`
- `--topbar-fg`: `#f8fafc`
- `--topbar-muted`: `#94a3b8`

### 1.3 单主色（信号蓝）
- `--accent`: `#2563eb`
- `--accent-hover`: `#1d4ed8`
- `--accent-fg`: `#ffffff`
- `--accent-surface`: `#eff6ff`
- `--accent-border`: `#bfdbfe`
- `--accent-text`: `#1e40af`

### 1.4 语义状态色（4 组 × bg / fg / border / dot）
- **到位 / 正常 (`ok`)**：`#ecfdf3` / `#067647` / `#abefc6` / `#10b981`
- **未到位 / 失败 (`fail`)**：`#fef3f2` / `#b42318` / `#fecdca` / `#ef4444`
- **执行异常 / 警告 (`warn`)**：`#fffaeb` / `#b54708` / `#fedf89` / `#f59e0b`
- **待确认 / 调试 (`pend`)**：`#f2f4f7` / `#475467` / `#d0d5dd` / `#94a3b8`

### 1.5 排版与刻度
- **正文字体**：`"Microsoft YaHei UI", "PingFang SC", "Noto Sans CJK SC", "Segoe UI", sans-serif`
- **等宽字体**：`"Cascadia Mono", "JetBrains Mono", Consolas, "DejaVu Sans Mono", monospace`（用于时间、格位、IP、序号、KPI 数值）
- **字号（≤ 6 级）**：`--fs-xs: 12px` / `--fs-sm: 13px` / `--fs-md: 14px` / `--fs-lg: 16px` / `--fs-xl: 20px` / `--fs-kpi: 26px`
- **字重（3 级）**：`--fw-regular: 400` / `--fw-medium: 500` / `--fw-semibold: 600`
- **圆角（2 级 + 圆形）**：`--radius-sm: 6px` / `--radius-md: 8px` / `--radius-pill: 999px`
- **间距（4px 基准）**：`--sp-1: 4px` ~ `--sp-6: 24px`
- **表格行高**：默认舒适 `--row-py: 9px`（约 40px 行高），紧凑模式 `body[data-density="compact"]` 使用 `--row-py: 5px`（约 32px 行高），持久化至 `localStorage`。

---

## 2. 信息架构与交互规范

1. **48px 单行指令顶栏**：精修 4 格方块 Logo + 标题 + 三视图标签内联 + 右侧机器人连接状态药丸 + 共享模式账号区。
2. **紧凑上下文栏（~44px）**：日期选择 + 当前阶段 + **阶段范围选择**（直接影响 KPI）+ 阶段说明 / 新建阶段操作。
3. **分组 KPI 条**：
   - 左侧主指标：正式测试放置到位率 + 判定分母 + 细进度条；
   - 中间样本口径组：总记录 / 正式测试 / 未纳入；
   - 右侧结果分布组：待确认 / 到位 / 未到位 / 执行异常（非 0 显示语义色，0 值降为中性灰）。
4. **表格工具栏 + 快捷筛选 + 折叠高级筛选**：
   - 快捷结果分段（全部 / 待确认 / 执行异常 / 放置未到位 / 放置到位）+ 常用下拉（记录用途 / 任务序号）+ `<details>`「更多筛选 (n)」折叠次高频下拉；
   - 舒适 / 紧凑密度切换按钮；
   - 表格去掉斑马纹，使用 1px 细线，等宽时间/格位，日志状态带语义圆点，待确认行左侧琥珀标记，「确认」常显主色描边，「编辑」悬停/聚焦显现。
5. **非侵入式反馈**：成功类 `notice` 在右下角浮动轻提示并 3 秒自动淡出；错误类保留在页面内明确提示。
6. **弹窗与排查体验**：
   - 编辑记录弹窗以右侧滑出抽屉样式呈现（保留原生 `<dialog>` 键盘与焦点管理），统一区块样式；
   - 机器人排查图片采用宽屏三区布局（左侧分类 / 中间缩略图网格 / 右侧大图预览），支持 `←`/`→` 切换、`Space` 勾选、`Enter` 加入。

---

## 3. 硬性工程约束

- 仅通过 `/style.css` 和 `/app.js` 提供静态资源；图标全部使用内联 `<svg>`。
- 严格遵循 CSP `default-src 'self'; img-src 'self' blob:`：零内联 `style=""`、零 `<style>`、零 CSS `data:` URI。
- 1 秒轮询会重建 KPI 与 `tbody`：KPI 和表格行禁止添加入场 `@keyframes`；展开/密度等状态放在不被 `render()` 重建的 DOM 中。
- 保留 `app.js` 依赖的全部 DOM `id` 与关键 class，由 `verify_ui.py` 持续回归守护。
