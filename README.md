# PR评论导出工具

针对 AtomGit 开源仓库的 PR 评论意见进行导出汇总统计，支持 Excel 导出和 Web 交互式分析。

## 功能

- **精准采集**: 只采集 PR"文件改动"页签下的 **行内评审意见**（`diff_comment` 类型），自动过滤 bot 通知、流水线结果等噪声评论
- **目标文件**: 筛选涉及 README.md 和 docs/ 目录下 .md 文件的 PR
- **字段完整**: 仓库名、MD文件路径/名称、PR名称/编号/状态/链接、评论类型（行内评审意见/评审回复）、评论位置（行号）、评论上下文（diff代码片段）、评论内容、评论人、是否已解决/解决人、回复数、评论时间
- **Excel 导出**: 3 个 Sheet（总览统计 + 评论明细 + 按仓库分类），支持筛选和颜色标记
- **Web 界面**: 交互式表格，支持按仓库/评论人/类型/状态/关键词筛选，统计图表

## 快速开始

### 1. 配置

编辑 `config.txt`，填入仓库列表（和可选 Token）：

```
token: your-atomgit-token
orgs: boostkit, kunpengcompute
web_user: prviewer
web_pass: your-access-password
```

#### 远程访问口令（安全）

本机（127.0.0.1）访问 Web 免鉴权；**其他人远程访问必须配置 `web_user:`/`web_pass:`**，
否则服务对所有远程请求返回 403。配置后访问者通过浏览器打开
`http://<服务机IP>:8080`，按提示输入用户名/口令（HTTP Basic Auth）。

口令建议：与个人账号口令不同、定期更换、仅分享给授权人员。

### 2. 运行

```bash
# 采集 + 导出Excel + 启动Web界面
python main.py

# 仅导出Excel
python main.py --excel-only

# 限制每个仓库扫描的PR数量（快速测试）
python main.py --excel-only --max-prs 20

# 同时采集PR通用评论（bot通知/流水线结果等）
python main.py --include-pr-comments

# 仅启动Web界面（使用已有缓存数据）
python main.py --web-only

# 指定端口
python main.py --port 9090
```

### 3. 输出

- Excel 文件: `output/PR评论导出_YYYYMMDD_HHMMSS.xlsx`
- 数据缓存: `output/data_cache.json`
- Web 界面: `http://127.0.0.1:8080`

## 采集逻辑

| 评论类型 | API字段 | 说明 | 默认采集 |
|---------|---------|------|---------|
| 行内评审意见 | `diff_comment` | PR"文件改动"页签下的行内评审评论，含文件行号、解决状态 | ✅ 是 |
| 评审回复 | `diff_comment.reply` | 对行内评审意见的回复讨论 | ✅ 是 |
| PR通用评论 | `pr_comment` | bot通知、流水线结果、/lgtm指令等 | ❌ 否（用 `--include-pr-comments` 开启） |

## Excel 文件结构

### Sheet 1: 总览
- 整体统计: 仓库数、MD文件数、PR数、评论数、已解决/未解决
- 按仓库明细: 每个仓库的 MD文件数、PR数、评论数、评论密度
- 按评论人统计: 每个评论人的评论数、已解决、未解决、解决率

### Sheet 2: 评论明细
全部评论数据，支持 Excel 自动筛选:
- 仓库名、MD文件路径、MD文件名称、PR名称、PR编号、PR状态
- 评论类型（行内评审意见/评审回复/PR整体评论）
- 评论位置（行号）、评论上下文（diff代码片段）、评论内容
- 评论人、是否已解决、解决人、回复数、评论时间、PR地址

### Sheet 3: 按仓库分类
按仓库分组的评论明细，便于逐仓审查

## 文件路径提取

AtomGit API 的 `diff_comment` 不直接包含文件路径，工具采用以下策略推断:
1. **优先从回复 URL 提取**: 评审回复中通常包含 `filePath=` 参数的链接
2. **单文件推断**: 若 PR 只变更了 1 个 md 文件，直接使用该文件路径
3. **多文件列出**: 若 PR 变更了多个 md 文件，列出所有变更的 md 文件

## 目录结构

```
pr-comment-tool/
├── main.py              # 主入口
├── atomgit_client.py    # AtomGit API 客户端
├── data_collector.py    # 数据采集与处理
├── excel_exporter.py    # Excel 导出
├── web_app.py           # FastAPI Web 应用
├── config.txt           # 配置文件（仓库列表 + Token，不入库）
├── build_static.py      # 由缓存生成 docs/data.json（静态站数据）
├── test_static.js       # 静态页数据层测试（node test_static.js）
├── templates/
│   └── index.html       # Web 界面（FastAPI 版）
├── docs/                # GitHub Pages 静态站点（本目录发布为在线看板）
│   ├── index.html       # 纯静态页，浏览器本地完成全部筛选/统计
│   └── data.json        # 数据快照（由 build_static.py 生成）
├── output/              # 输出目录
│   ├── *.xlsx           # Excel 文件
│   └── auto_cache.json  # 增量采集缓存（静态站数据来源）
└── README.md            # 本文件
```

## GitHub Pages 静态看板

`docs/` 目录部署为 GitHub Pages 纯静态站点（无后端依赖），功能包括统计看板、
评论明细（筛选/分页/列设置/表头筛选）、CSV 导出，数据来自 `data.json` 快照。

### 更新线上数据

三种方式：

| 方式 | 操作 | 说明 |
|------|------|------|
| 自动 | 无需操作 | Windows 计划任务"PR评论看板每日同步"每天 12:00 自动执行，数据无变化则跳过，错过时段（关机）开机后补跑 |
| 手动 | 双击 `update_site.bat` | 交互式一键更新 |
| 命令行 | `python build_static.py` + `git push` | 等效于脚本内部逻辑 |

计划任务管理（管理员 PowerShell）：

```powershell
# 查看状态/手动触发
Get-ScheduledTaskInfo -TaskName 'PR评论看板每日同步'
Start-ScheduledTask -TaskName 'PR评论看板每日同步'
# 修改时间 / 禁用 / 删除
Set-ScheduledTask -TaskName 'PR评论看板每日同步' -Trigger (New-ScheduledTaskTrigger -Daily -At '18:00')
Disable-ScheduledTask -TaskName 'PR评论看板每日同步'
Unregister-ScheduledTask -TaskName 'PR评论看板每日同步'
```

同步脚本 `sync_site_task.bat`（计划任务调用）每次运行的日志在 `output/sync_task.log`，
只提交 `docs/data.json` 和 `output/auto_cache.json` 两个数据文件，不影响工作区其他改动；
注意它只负责"把已有缓存推上 GitHub"，数据采集本身仍由本地 FastAPI 服务完成。

说明：
- 筛选/统计逻辑在浏览器内由 JS 实现，与 FastAPI 版语义一致（多选、模糊匹配、级联候选值）
- `config.txt`（含访问口令）已被 `.gitignore` 排除，不会入库
- 本地自测：`python -m http.server 8123 --directory docs` 后访问 http://127.0.0.1:8123/

