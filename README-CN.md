# CDP Buddy

CDP Buddy 是一个本地 Chrome DevTools Protocol 自动化框架：**40 个语义化 MCP 工具 + Vue 3 开发面板**。MCP server 是核心产品，面板是可选的开发辅助工具。

- **AI / 自动化调用方**：通过 stdio MCP server 操作多 tab 浏览器——观察网络与控制台、查询 DOM、可信输入、场景编排、cookie 管理。装完包即可使用，不需要面板；
- **开发者**：可选安装 `panel` extra 后，通过本地 Web 面板（Elements / Console / Network）检查页面，或把 `cdp_buddy` 作为 Python 库组合自己的自动化流程。

当前版本：`0.7.2`（唯一版本源为 `src/cdp_buddy/version.py`，发布时只改该值；Hatchling 从它动态生成分发包版本，Python API、CLI、MCP、Panel 读取同一值）。

> 安全前提：Chrome 调试端口等价于对浏览器实例的完全控制，不要把调试端口暴露到局域网或公网；本项目所有默认值都绑定 `127.0.0.1`。

**Obscura 下载指引**（可选 E2E 引擎，仅真实引擎测试需要，日常运行不需要）：

- Windows：从 [Obscura Releases](https://github.com/h4ckf0r0day/obscura/releases) 下载 `obscura-x86_64-windows.zip`，解压后保持运行时 DLL 与 `obscura` / `obscura-worker` 在同一目录；Linux / macOS 从同一 Releases 页下载对应 `x86_64` / `aarch64` tar.gz；
- 手动获取 Chromium 构建内核时，使用 Playwright 构建镜像：`https://playwright.azureedge.net/builds/chromium/<revision>/<文件名>.zip`；备用域名将 `playwright.azureedge.net` 替换为 `https://playwright-verizon.azureedge.net` 或 `https://playwright.dev`；revision 与文件名对照见 Playwright [browsers.json](https://github.com/microsoft/playwright/blob/main/packages/playwright-core/browsers.json)。

---

## 架构

MCP server 与 panel 共享同一个 core，但入口和生命周期完全独立：

```text
MCP client ── stdio ── mcp/ ── core/ ── cdp/ ── Chrome (CDP WebSocket)
                                              ↑
app-fe/ (Vue 3) ── HTTP+WS ── panel/ [可选] ──┘
```

- `cdp/` 只关心协议与 WebSocket 传输，不理解 tab、cookie、DOM 语义；
- `core/` 把 CDP domain 组合成可复用能力（tabs / page / cookies / dom_query / observe / input / scenario / chrome_discovery），公共 API 先冻结 DTO 再实现；
- `mcp/` 只通过 core 公共方法包装 MCP tools，不依赖 panel 的任何代码；
- `panel/`（可选）是 Bee ASGI 服务，依赖 core 提供页面观察与会话管理；
- 后端不透传任意 CDP 命令（唯一保留的调试逃生门是 `send_tab_command`），只暴露语义化工具；
- 框架不承载调用方业务流程。选 tab、填表、断言、组织测试步骤是调用方的事。

---

## 安装

```powershell
# 只用 MCP server（核心安装）
python -m pip install .

# 需要开发面板时，追加 [panel] extra（引入 bee-asgi）；开发测试用 [test]
python -m pip install -e ".[panel,test]"
```

依赖边界：`websockets>=14` 是核心直接依赖（连接 Chrome target 的出站 WebSocket client，不可省略）；`bee-asgi` 仅在 `[panel]` extra 中（面板自身的入站 HTTP/WebSocket 服务），MCP-only 安装不引入它。

---

## 功能

### MCP server（核心，40 个工具）

stdio transport，默认连接 `http://127.0.0.1:9222`，用浏览器级 Target flat session 管理多 tab，事件按 `sessionId` 归属到 target。`launch_chrome` 默认绑定 loopback，显式 `bind="all"` 才绑 `0.0.0.0`。

- **服务与浏览器生命周期（6）**：`server_info`、`find_chrome`、`launch_chrome`、`stop_chrome`、`browser_status`、`connect_browser`；
- **Tab 管理（6）**：`list_tabs`、`create_tab`、`activate_tab`、`close_tab`、`attach_tab`、`list_tab_events`（有界内存事件日志）；
- **观察与网络（3）**：`observe_tab` / `stop_observing_tab` 按需启用 network / page / runtime / log 观察；`list_network_requests` 对请求生命周期做 requestId 级聚合，只返回摘要；
- **DOM 与语义提取（8）**：`query_dom`、`search_dom`、`list_links`、`list_forms`、`extract_text_summary`、`capture_accessibility_tree`、`extract_list`、`capture_pdf`，均基于受控快照或指定 domain，不做无界提取；
- **页面驱动（5）**：`navigate_tab`、`evaluate_tab_script`、`wait_for_expression`、`wait_for_selector`、`capture_screenshot`（解码后上限 5 MiB）；
- **交互输入（4）**：`click_element`、`type_text`、`press_key`、`scroll_tab`，均为 trusted Input domain 事件；
- **场景编排（4）**：`page_digest`、`run_steps`（navigate / click / type / press / scroll / wait，支持 digest diff）、`fill_form`、`click_and_wait`。`fill_form` 是替换语义：文本框先精确全选再输入、空值清空，select / 标量按值设置并触发事件；默认在提交前整体校验实际值，失败阻止提交；
- **Cookie 管理（3）**：`list_cookies`（默认脱敏）、`set_cookies`（字段白名单）、`delete_cookies`（必须 `confirm=true` 且限定 domain）；
- **调试逃生门（1）**：`send_tab_command`，无白名单，业务链路不应依赖。

### 开发面板（可选，需 `[panel]` extra）

Bee ASGI 服务，默认 `127.0.0.1:8622`，内置静态产物，前端开发模式跑 `app-fe`（dev 8623，`/api` 代理到后端）。面板能力：

- **Elements**：DOM 树、Overlay 高亮、Computed Styles、selector / XPath 搜索、属性编辑；
- **Console**：console / exception / log 汇聚、表达式执行、过滤与历史；
- **Network**：请求生命周期、过滤、headers 与响应体读取、WebSocket 帧数据已保存。
