# 查询入口

调用插件工具 `agents_ask` 时传入 `{"name":"gemini-4-neon"}`。回包给出调用所需字段、该名称的待核说明及 GitHub 原文行号。来源链接固定到查询时的提交，可取回整行和上下文。

```sh
python3 "$SKILL/scripts/agents-query.py" ask "gemini-4-neon"
python3 "$SKILL/scripts/agents-query.py" resolve "gemini4-carbon" --json [--live] [--source remote|local] [--refresh] [--timeout 5]
python3 "$SKILL/scripts/agents-query.py" show gateway
python3 "$SKILL/scripts/check-drift.py" [--local-dir DIR] [--live] [--json]
```

`ask` 与 MCP 查询使用相同的匹配规则，按入口表第一列标记的名称匹配，忽略大小写、空格和连字符的写法差异。待核说明按「待核」节的名称匹配。仅有待核说明、无匹配或别名有歧义时，CLI 退出码为 1。读取失败时退出码为 2。

`resolve` 默认从云端 `DearCaat/agents-local` `origin/main` 同一提交读取 `local/targets.json` 与 `local/api-routes.tsv`，缓存 **5 分钟（300 秒）**（`$AGENTS_CACHE_DIR/targets.json`，默认 `~/.cache/agents/targets.json`）；远端不可用时回退上一份可用缓存并在 stderr 标注 `STALE cache`（无有效缓存退出 2）。仅当显式设置非空 `AGENTS_LOCAL_ROOT` 时默认改读该本地目录（严格校验，缺失或不可用直接退出 2）；`--source remote` 强制读云端（忽略 `AGENTS_LOCAL_ROOT`），`--source local` 强制读本地目录（依次取 `AGENTS_LOCAL_ROOT`、数据根 `local/`、`references/local/`），`--refresh` 绕过 300 秒缓存强制拉取最新 `origin/main`。`resolve` 按 `id` 和 `aliases` 归一化匹配并合并路由字段；`--live` 仅对 `cpa-tool` 探测 `GET <tool_base_url>/models` 核对模型参数。未命中、有歧义或 `state != "available"` 时退出码为 1（`--json` 仍输出结构化字段与 `replacement`/`source`）；读取或解析失败退出码为 2。

`show` 读取整份参考，接受 `entries`、`routes`、`harnesses`、`gateway` 或 `targets`。正文写到 stdout，来源提交写到 stderr。

`check-drift.py` 对本机清单目录执行机械一致性检查（`targets.json` schema 与 `api-routes.tsv` 交叉引用、已退役端口 URL 残留、相对 Markdown 链接；加 `--live` 时核对在线 `/models` 与 `/tool/`）。无 error 退出 0，有 error 退出 1，参数或文件解析失败退出 2。

查询通过 Git 访问 `DearCaat/agents-local`，先 SSH、不通再 https，需要私库读取权限（与网关的 bearer 凭据是两项配置）。可用 `GIT_SSH_COMMAND` 指定现有认证方式。已经配置数据根的机器可复用该 Git 仓库的 `core.sshCommand`；`ask` 与 `show` 始终实时取自远端 `main`，`resolve` 默认也以远端 `main` 为真源（300 秒缓存；传 `--source remote` 忽略 `AGENTS_LOCAL_ROOT`，传 `--source local` 读本机目录，加 `--refresh` 绕过缓存）。
