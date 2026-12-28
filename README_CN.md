# creator-mcp

**面向 B 站、抖音、小红书、微信视频号的四平台创作者运营 MCP 服务器（并发 CDP 大视频直传 + 复核门禁）**

[![CI](https://github.com/pxqczxxx/creator-mcp-oss/actions/workflows/ci.yml/badge.svg)](https://github.com/pxqczxxx/creator-mcp-oss/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12%2B-161b22?style=flat-square&logo=python&logoColor=ff7b72)
![License: MIT](https://img.shields.io/badge/License-MIT-161b22?style=flat-square)
![MCP Tools](https://img.shields.io/badge/MCP_Tools-19-161b22?style=flat-square&logoColor=79c0ff)

[English README](./README.md) · [配置模板 (config.example.yaml)](./config.example.yaml) · [CI 工作流](./.github/workflows/ci.yml)

---

## 核心特性

- **19 个 FastMCP 工具覆盖四大创作者后台**：统一 Stdio MCP 协议接入 **B 站、抖音、小红书、微信视频号**，涵盖发布填表、数据回采、评论互动、违禁词与 `ffprobe` 体检、台账原子备份同步。
- **默认复核门禁（`mode="review"` + `concurrent`）**：
  - 默认停在最终「发布/投稿」按钮前并截屏，只有同时显式传入 `mode="publish"` **且** `confirm_publish=True` 才允许执行最终发布；
  - 默认 `upload_cover=False`（避免封面裁切弹窗阻塞），四平台 `asyncio.gather` 并发开四标签页后台上传同时填表。
- **原生 CDP 绕过 50 MB 大视频限制**：直接调用 `DOM.setFileInputFiles`，支持百 MB 至 GB 级视频无感注入上传。
- **零反爬 / 零验证码绕过**：遇到登录过期、扫码页或滑块验证时截屏并返回 `auth_required` / `captcha_required`，交由人工在可视化浏览器完成。
- **内置平台规则校验与实战适配**：
  - **B 站**：标题 `<= 80` 字、标签 `<= 10` 个、分区映射、章节时间轴、Cookie API + Playwright DOM 降级；
  - **抖音**：标题 `<= 30` 字、话题 `<= 5` 个且强制尾随空格、进度条章节、保护新版 `mention-wrapper` 编辑器不被误清；
  - **小红书**：标题 `<= 20` 字、默认仅放行视频笔记、`#话题` 下拉稳定回车转蓝标；
  - **微信视频号**：短标题 `6–16` 字、超 15 分钟/长片自动跳过（可显式强制）、独立采集喜欢/赞/转发、自动解包 `shortTitle` 字典数组。
- **配置便携与隐私隔离**：所有登录态 `profiles/`、数据库 `data/creator.db`、截图与本地 `config.yaml` 均被 `.gitignore` 屏蔽，支持通过环境变量 `CREATOR_MCP_*` 或 `config.yaml` 跨平台配置。

---

## 快速开始

```bash
# 1. 安装依赖（含开发与测试工具）
pip install -e ".[dev]"

# 2. 复制并按需修改本地配置（config.yaml 已被 .gitignore 忽略）
cp config.example.yaml config.yaml

# 3. Windows 下启动带 CDP 调试端口的隔离浏览器，手动扫码登录一次四平台
launch_browser_cdp.cmd main 9322

# 4. 本地自检（规范检查 + 隐私审计 + 全量合成测试）
ruff check src tests
python scripts/audit_privacy.py
pytest -v
```

### MCP 客户端配置示例

```json
{
  "mcpServers": {
    "creator-mcp": {
      "command": "python",
      "args": ["-m", "creator_mcp"],
      "env": {
        "CREATOR_MCP_PROJECT_ROOT": "/path/to/creator-mcp",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

---

## 开源许可

基于 MIT License 开源（[`LICENSE`](./LICENSE)）。本仓库仅包含纯合成测试样例，不含任何真实账号、Cookie、数据库或个人运营数据。
