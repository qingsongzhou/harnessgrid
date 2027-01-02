# Desktop integrations · 桌面接入

Already ran `python3 install.py codex` or `python3 install.py antigravity`? Skip manual setup and go to **First run** below. Keep `~/.local/share/harnessgrid/offline` in place. No activation is needed.

已用一条命令安装插件的用户，可跳过手动配置，直接看下方「首次运行」。请保留安装目录，无需激活虚拟环境。

### Check installed copies · 核对安装副本

Run `hgrid doctor --smoke` after an update. It compares the CLI files with a managed Antigravity plugin that pins its runtime and with the enabled local Codex marketplace and its matching cache version. Add `--json` to inspect `plugin_runtimes`. A warning leaves the smoke test exit code unchanged. Reopen the host after updating a plugin to reload its code.

更新后运行 `hgrid doctor --smoke`，加 `--json` 可查看 `plugin_runtimes` 中的相对文件名。即使版本号相同，文件不同也会显示 `different`。先核对 CLI 与插件的安装来源，再按下方步骤更新相应副本并重新打开宿主。`missing` 表示缺少文件或目录，`unverified` 表示无法从本地配置确定运行路径。检查只读，不启动模型。结果反映磁盘文件，已打开的会话可能还在使用旧进程。退出码仍由原有冒烟测试决定。

### Manual setup only · 仅限手动安装

Start from a source checkout with the README environment activated. Keep its Python interpreter in place while the plugin is installed. Use a fresh profile to test. Avoid registering the same server twice.

先按中文首页安装，保持虚拟环境已激活。插件引用当前 Python 路径，卸载前请保留该环境。优先使用干净配置，避免全局 MCP 和本地插件重复注册。

## Codex

```bash
python scripts/build_codex_plugin.py "$HOME/.local/share/harnessgrid/market-0.2.2rc4"
codex plugin marketplace add "$HOME/.local/share/harnessgrid/market-0.2.2rc4"
codex plugin add harnessgrid@harnessgrid-local
```

Alternatively, after registering the marketplace, install from Plugins → HarnessGrid Local → HarnessGrid. Restart if the catalog is stale and open a new local chat. If a previous marketplace is registered, check `codex plugin marketplace list` before changing it. The builder requires a new directory. Keep the generated marketplace local as its manifest uses an absolute interpreter path.

第三条命令也可用插件栏目中的安装按钮代替。看不到市场时重启并新建本地对话。已有旧版时先核对市场和安装来源，按下方步骤卸载旧版，再用新目录构建。构建产物含本机解释器路径，不要直接分发。

Remove / 卸载

```bash
codex plugin remove harnessgrid@harnessgrid-local
codex plugin marketplace remove harnessgrid-local
```

## Antigravity

```bash
hgrid connect --target antigravity-plugin --dry-run
hgrid connect --target antigravity-plugin
```

Reload the host and open a new chat. The plugin installs in `~/.gemini/config/plugins/harnessgrid`. Check its MCP server and skill. If a universal skill already exists, the plugin reuses it. Remove with `hgrid connect --target antigravity-plugin --uninstall`.

Updates and removal save the previous plugin files under `~/.harnessgrid/plugin-backups/`. The action reports the backup directory. After an interruption, close the host and retry, or restore the saved files (including the hidden marker) to the plugin directory. Additional files stay in place. Move them to a safe location before reinstalling into a leftover unmanaged directory.

更新与卸载前会把原插件文件保存到 `~/.harnessgrid/plugin-backups/`，操作结果会列出备份路径。中断后关闭宿主并重试，或将备份内容连同隐藏标记恢复到插件目录。额外文件会保留在原位置。若卸载后仍有未纳管目录，重新安装前先将其移到安全位置。

重启宿主后新建对话。插件优先复用已有通用技能。如目标目录由其他工具管理，请先备份核对，避免覆盖。卸载前保存自己修改的文件。单独安装的通用技能需另行用 `hgrid connect --target skills --uninstall` 卸载。

## Removing a source install · 卸载一键安装

After removing plugins, check `ls -l ~/.local/bin/hgrid`. Only remove this link if it points to `~/.local/share/harnessgrid/offline/bin/hgrid`. Then remove the installer-created `offline` and, if present, `offline-market` directories under `~/.local/share/harnessgrid/`. Keep other data.

先移除插件，再用 `ls -l ~/.local/bin/hgrid` 核对链接。仅当它指向上述路径时删除该链接，再移除安装器创建的 `offline` 和可能存在的 `offline-market` 目录，保留其他数据。

## Upgrade and restore · 升级与恢复

For `install.py` installs, finish active tasks and back up configuration, runs and the previous source archive. Remove host integrations as described above. Verify the CLI link as for removal. Stop if it belongs to another installer. Move `offline` and any `offline-market` under `~/.local/share/harnessgrid/` into a fresh backup directory. Leave the matching link in place. From the new source run `python3 install.py`, then `~/.local/bin/hgrid demo --council` and `~/.local/bin/hgrid demo`. Reinstall your host plugin and reload. Repeating setup alone cannot upgrade a different runtime.

To roll back, remove the new integrations, move the new installation directories aside and restore the old ones to their original paths. Reinstall integrations from the matching old source and repeat the demos. Keep newer run data separate.

使用源码安装时，先结束任务，备份配置、运行记录及旧源码，按上文卸载插件并核对命令链接。若链接不匹配，请停止。保留匹配的链接，将上述两个安装目录（如存在）移到新的备份目录。从新源码重新安装，跑通两个离线演示后再接入插件并重启宿主。回退时先卸载新插件、移走新版目录、原位恢复旧目录，再从旧源码接入并复测。保留新版运行数据，避免混用。

## First run · 首次运行

1. Run `hgrid doctor --json`. If no routes appear, check the CLI login, executable search path and `~/.config/harnessgrid/config.toml`. Compare with [the example](../examples/harnessgrid.example.toml). Keep credentials out of prompts and reports.
2. Ask for `hgrid_plan` with `council_decision` in a disposable project. A card should appear. Inspect the selected providers and charges before clicking **Confirm roster and run**.
3. Missing card? Check MCP Apps support, reopen the chat and check for duplicate servers. The standalone command is `hgrid mcp`. A text-only host can preview a plan, but its direct run tool does not enforce card approval.

没有渠道先检查 CLI 登录、桌面端 PATH 和配置。没有卡片先核对 MCP Apps 支持和重复配置。纯文本宿主可按明确授权直接执行默认订阅方案，已确认的排班无需重复确认，直接运行接口不会强制等待卡片。安装时若提示找不到 Python，使用新环境重建插件。
