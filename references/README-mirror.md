# mirror 服务端搭建要点（README-mirror）

链路 B 的服务端：`assets/mirror/mirror_server.py`，默认只绑 `127.0.0.1:8899`，
打开 `http://127.0.0.1:8899/?k=<~/.mirror/token>` 就是双端操作台。

## 本机搭建

`scripts/mirror_bootstrap.py install` 一条命令装完（服务端、起停命令、
`~/.mirror/mirror.env`、launchd 守护），装完跑 `restart-mirror` 启动。
完整步骤、依赖表、mirror.env 键表见 `references/mirror-setup.md`。

## 跨机访问

服务端只听本机回环地址，不直接对外暴露。要在别的机器上打开操作台，
用 SSH 端口转发或组网工具进来，例如：

```bash
ssh -L 8899:127.0.0.1:8899 <这台 Mac>
```

然后在那台机器上打开 `http://127.0.0.1:8899/?k=<token>`。
token 在 `~/.mirror/token`（0600），等同密码，不要进聊天、不要进仓库。
