# Zeta 2.1 中转服务（Linux 为主，含 Windows 备选）

把 Zed 的编辑预测（`prompt_format: zeta2_1`）转成 `deepseek-flash` 的 chat 请求，
再把结果修补回 Zeta 的 marker span。适配器只用 Python 标准库（>= 3.8）。

```text
Zed ──Zeta 2.1 prompt──▶ zeta-adapter ──chat──▶ 192.168.6.233:18080 (deepseek-flash)
  ▲                          │
  └────marker span 补全──────┘
```

## 当前部署（soft02 / 192.168.6.205）

| 项 | 值 |
|---|---|
| 目录 | `~/zeta-adapter` = `/mnt/data/lixiaotao/zeta-adapter` |
| 监听 | `0.0.0.0:8765` |
| 运行方式 | `nohup setsid` 后台进程（**不使用 systemd**） |
| 入口 | `http://192.168.6.205:8765/v1/completions` |
| 上游 | `http://192.168.6.233:18080/v1/chat/completions` |
| 模型 | `deepseek-flash`（`reasoning_effort: none`） |
| 配置 | `~/zeta-adapter/zeta-adapter.env`（`chmod 600`） |
| 健康检查 | `curl http://192.168.6.205:8765/health` |

Zed 端（Windows `%APPDATA%\Zed\settings.json`，Linux `~/.config/zed/settings.json`）：

```json
"edit_predictions": {
    "provider": "open_ai_compatible_api",
    "open_ai_compatible_api": {
        "api_url": "http://192.168.6.205:8765/v1/completions",
        "model": "zeta2.1",
        "prompt_format": "zeta2_1",
        "max_output_tokens": 128,
        "prediction_debounce": 200
    }
}
```

> 适配器不校验 Zed 传来的 API Key；Zed 对自定义 `api_url` 也不需要配 Key。
> 但 Zed 的 Key 是按 URL 绑定的，改回硅基直连时需要重新填一次。

## 文件

```text
zeta_adapter.py           适配器本体
zeta-adapter.env          实际配置（含 Key，600 权限，不要提交/外传）
zeta-adapter.env.example  配置模板
run_zeta_adapter.sh       启动脚本（自动读取 .env / zeta-adapter.env / ~/.config/zeta-adapter.env）
README-linux.md           本文档
adapter.log               nohup 的 stdout/stderr（启动信息、异常栈）
zeta_adapter.jsonl        请求日志（默认不生成，见“日志与调试”）
```

## 配置项（zeta-adapter.env）

```ini
ZETA_UPSTREAM=http://192.168.6.233:18080/v1/chat/completions
ZETA_MODEL=deepseek-flash
ZETA_API_KEY=sk-...            # 或改用 ZETA_API_KEY_FILE
ZETA_LISTEN_HOST=0.0.0.0       # 127.0.0.1 = 仅本机；0.0.0.0 = 局域网
ZETA_LISTEN_PORT=8765
ZETA_TIMEOUT=90
ZETA_TEMPERATURE=0.2
ZETA_LOG=off                   # off | meta | full
#ZETA_LOG_PATH=/var/log/zeta-adapter/zeta_adapter.jsonl
#ZETA_API_KEY_FILE=/etc/zeta-adapter.key
```

- `ZETA_API_KEY_FILE`：从文件读 Key，避免出现在进程环境里；
- `ZETA_LOG`：见下节；
- 改完配置必须重启适配器。

## 启动 / 停止（不用 systemd）

**后台启动（当前方式）**

```bash
cd ~/zeta-adapter
nohup setsid ./run_zeta_adapter.sh > adapter.log 2>&1 < /dev/null &
```

**前台启动（调试，Ctrl-C 停止）**

```bash
cd ~/zeta-adapter
./run_zeta_adapter.sh
```

**状态 / 健康**

```bash
pgrep -af "python3 -u zeta_adapter.py"
curl -sS http://127.0.0.1:8765/health
ss -lnt | grep 8765
```

**停止**

```bash
pkill -f "python3 -u zeta_adapter.py"
```

**重启**

```bash
pkill -f "python3 -u zeta_adapter.py"
cd ~/zeta-adapter
nohup setsid ./run_zeta_adapter.sh > adapter.log 2>&1 < /dev/null &
```

**用 tmux 挂一个会话（可选）**

```bash
tmux new -d -s zeta-adapter 'cd ~/zeta-adapter && ./run_zeta_adapter.sh'
tmux attach -t zeta-adapter     # 查看；Ctrl-b d 退出
```

> 本机**不使用 systemd**。如果之前装过 unit，按下面清理：
>
> ```bash
> systemctl --user disable --now zeta-adapter 2>/dev/null
> rm -f ~/.config/systemd/user/zeta-adapter.service
> systemctl --user daemon-reload
> ```
>
> 重启机器后不会自动启动，需要手动执行上面的后台启动命令。

## 日志与调试

`ZETA_LOG` 控制请求日志（默认关闭）：

| 值 | 行为 |
|---|---|
| `off`（默认） | 不写 `zeta_adapter.jsonl` |
| `meta` | 时间、耗时、`outcome`、`span`、`markers`、`error`，不含代码 |
| `full` | 完整 prompt、模型原始输出、最终输出（含源码） |

`/health` 会显示当前级别：

```json
{"ok": true, "model": "deepseek-flash", "log": "off"}
```

临时打开调试：

```bash
vi ~/zeta-adapter/zeta-adapter.env     # ZETA_LOG=meta 或 full
pkill -f "python3 -u zeta_adapter.py"
cd ~/zeta-adapter && nohup setsid ./run_zeta_adapter.sh > adapter.log 2>&1 < /dev/null &

tail -f ~/zeta-adapter/zeta_adapter.jsonl
```

调试完改回 `ZETA_LOG=off` 再重启。`full` 里有源码，注意不要外传。
旧日志可以直接清空：`: > ~/zeta-adapter/zeta_adapter.jsonl`。

`zeta_adapter.jsonl` 关键字段：

- `is_zeta`：是否识别为 Zeta prompt（正常应为 true）；
- `is_raw_fim`：是否走了 FIM 兜底；
- `outcome`：`ok` / `no_edit` / `fim_ok` / `fim_no_edit` / `error`；
- `span`：本次光标所在块；`markers`：文件内全部块；
- `latency_ms`、`error`。

> `no_edit` 是正常结果：模型判断当前不需要改动，不是故障。

## 行为说明

- 适配器按 Zeta 2.1（`V0318SeedMultiRegions`）解析 prompt；
- 默认做 **next-edit**：允许模型跳到其它块，例如改名后更新调用点；
- 会自己扫描“旧调用名 vs 新定义名”并把候选告诉模型，减少随机 `no_edit`；
- 只会在 Zed 提供的可编辑区域内产生修改，**没有**云端 Zeta 的跨文件 jump；
- 输入框的 `<|user_cursor|>` 会被放到第一处修改行，接受建议后光标会跟过去；
- 模型仍可能出错（例如改错名字），接受前看一眼。

## 部署 / 升级

在本地（Windows 工程目录）执行：

```bash
scp zeta_adapter.py run_zeta_adapter.sh zeta-adapter.env.example README-linux.md \
    lixiaotao@192.168.6.205:~/zeta-adapter/
```

服务器上**必须**把 Windows 换行转成 LF，否则 `./run_zeta_adapter.sh` 会报
`/usr/bin/env: 'sh\r': No such file or directory`：

```bash
cd ~/zeta-adapter
sed -i 's/\r$//' *.py *.sh *.service *.env *.md 2>/dev/null
chmod +x run_zeta_adapter.sh
```

然后重启：

```bash
pkill -f "python3 -u zeta_adapter.py"
nohup setsid ./run_zeta_adapter.sh > adapter.log 2>&1 < /dev/null &
curl -sS http://127.0.0.1:8765/health
```

不要用 scp 覆盖 `zeta-adapter.env`（里面是实际 Key）。

## 首次部署

```bash
ssh lixiaotao@192.168.6.205
mkdir -p ~/zeta-adapter

# 拷贝文件后：
cd ~/zeta-adapter
cp zeta-adapter.env.example zeta-adapter.env
chmod 600 zeta-adapter.env
vi zeta-adapter.env                  # 填 Key、确认 UPSTREAM / LISTEN_HOST
sed -i 's/\r$//' *.py *.sh *.env* *.md
chmod +x run_zeta_adapter.sh

nohup setsid ./run_zeta_adapter.sh > adapter.log 2>&1 < /dev/null &
curl -sS http://127.0.0.1:8765/health
```

确认服务器能访问上游：

```bash
curl -sS -m 5 http://192.168.6.233:18080/v1/models \
  -H "Authorization: Bearer $ZETA_API_KEY" | head -c 200
```

## Zed 端切换

- 适配器和 Zed 在同一台机器：`api_url: http://127.0.0.1:8765/v1/completions`
- 适配器在 Linux、Zed 在 Windows：`api_url: http://192.168.6.205:8765/v1/completions`
  （需要 `ZETA_LISTEN_HOST=0.0.0.0` 且防火墙放行 8765）

改完 `settings.json` 一般热生效；不生效就重启 Zed。

## 常见问题

**完全没有补全**

1. `curl /health` 是否正常；`pgrep -af "python3 -u zeta_adapter.py"` 是否有进程；
2. `tail -50 ~/zeta-adapter/adapter.log` 是否有异常；
3. `ZETA_LOG=meta` 后看 `zeta_adapter.jsonl` 是否有新记录：
   - 没有记录 → Zed 没把请求发过来（检查 `api_url`、Zed 是否重载配置）；
   - 有记录但 `outcome: error` → 看 `error`（网关 401/超时/地址错误）；
   - `outcome: no_edit` → 模型认为不需要改，换个位置或再触发一次。

**`Address already in use`**

```bash
ss -lntp | grep 8765
pkill -f "python3 -u zeta_adapter.py"
```

**`/usr/bin/env: 'sh\r': No such file or directory`**

Windows 换行没转，执行 `sed -i 's/\r$//' run_zeta_adapter.sh`。

**日志文件不存在**

默认 `ZETA_LOG=off`，不写日志；需要调试时设成 `meta`/`full` 再重启。

**上游 401 / 403**

`ZETA_API_KEY` 或网关地址不对；确认服务器能访问 `192.168.6.233:18080`，
并且 Key 未过期。Key 轮换后只改 env 并重启即可。

**0.0.0.0 的安全问题**

监听 `0.0.0.0` 时，局域网内能访问 8765 的人都能使用你的网关额度。建议用防火墙
限定来源网段，例如：

```bash
sudo ufw allow from 192.168.6.0/24 to any port 8765 proto tcp
# 或 firewalld
sudo firewall-cmd --add-port=8765/tcp --permanent && sudo firewall-cmd --reload
```

## Windows 本地备选

如果不想用 Linux 服务，Windows 侧仍可运行同一份 `zeta_adapter.py`：

```powershell
.\start_zeta_adapter.ps1     # 后台启动，默认日志关闭
```

Zed 的 `api_url` 改成 `http://127.0.0.1:8765/v1/completions` 即可。
调日志在脚本里取消注释：

```powershell
$env:ZETA_LOG = "meta"   # 或 "full"
```
