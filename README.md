# Jetson Wi-Fi Policy

在 NVIDIA Jetson 上通过 NetworkManager 自动切换已保存的 Wi-Fi。脚本提前扫描备用网络，同时观察网卡信号和无线网关的响应。当前网络变差或掉线后重连卡住时，脚本会尝试符合条件的备用网络，并在切换失败时回滚。

## 安装与试运行

以下命令适用于使用 NetworkManager 的 Ubuntu 或 Jetson Linux。切换验证需要 Wi-Fi 提供 IPv4 默认网关，且网关可以响应 ICMP。

```bash
sudo apt install git network-manager python3-dbus iproute2 iputils-ping iw
git clone https://github.com/qitiandi2003/Jetson-wifi-policy.git
cd Jetson-wifi-policy

nmcli device status
nmcli -f NAME,TYPE,AUTOCONNECT,DEVICE connection show
```

先通过系统 Wi-Fi 设置保存要使用的网络，并开启自动连接。将下例的无线接口和两个 SSID 换成实际值，网络名区分大小写。每个 `--ssid` 添加一个允许自动切换的网络。

```bash
wifi_iface=wlP7p1s0
wifi_primary='Office Wi-Fi'
wifi_backup='Office Wi-Fi 5G'

# 只读查看当前连接和近期扫描到的候选
/usr/bin/python3 wifi-roam.py --interface "$wifi_iface" \
  --ssid "$wifi_primary" --ssid "$wifi_backup"

# 在前台启用自动切换，Ctrl+C 退出
sudo /usr/bin/python3 wifi-roam.py --apply --interface "$wifi_iface" \
  --ssid "$wifi_primary" --ssid "$wifi_backup"
```

## 开机自启

结束前台试运行，并让同一无线接口只由一个切网服务管理。安装脚本后，将下面的单元写入 `/etc/systemd/system/jetson-wifi-roam.service`，把 `ExecStart` 中的接口和 SSID 换成实际值。

```bash
sudo install -D -m 0755 wifi-roam.py /usr/local/libexec/jetson-wifi-roam.py
```

```ini
[Unit]
Description=Jetson Wi-Fi roaming policy
Wants=NetworkManager.service
After=NetworkManager.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/libexec/jetson-wifi-roam.py --apply --interface wlP7p1s0 --ssid "Office Wi-Fi" --ssid "Office Wi-Fi 5G"
Restart=on-failure
RestartSec=15s
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now jetson-wifi-roam.service
systemctl status jetson-wifi-roam.service
journalctl -u jetson-wifi-roam.service -f
```

停止服务并关闭开机自启可使用 `sudo systemctl disable --now jetson-wifi-roam.service`。

## 默认策略

| 环节 | 默认行为 |
| --- | --- |
| 发现候选 | 链路正常时约每 20 秒请求扫描，链路变差时缩短到约 10 秒。候选使用最近 35 秒的扫描结果，信号至少为 65/100。 |
| 弱信号切换 | 每秒检查一次，连续两次不高于 60/100，或一次不高于 30/100 时尝试切换。备用网络需至少强 15 点。 |
| 网关响应变差 | 无线网关连续两次探测丢包或往返延迟至少 150 ms，可尝试切换。备用网络仍需满足最低信号要求。 |
| 掉线恢复 | 旧网络重连卡在等待密钥约 1 秒、关联约 8 秒，或仍标记已连接但丢失接入点约 3 秒时，尝试已扫描到的合格备用网络。 |
| 验证和回滚 | 无线激活命令等待上限为 12 秒。激活后检查连接和接入点是否符合预期，并验证 IPv4 网关。失败时通过 NetworkManager 回滚，暂停尝试失败的接入点 5 分钟。 |

已有合格候选时，脚本可以在数秒内发起切换。完整恢复时间还受候选可见性、无线认证和地址配置影响，跨 SSID 切换期间可能短暂断网。同一 SSID 下的接入点漫游由系统无线组件处理。

## 常见排查

- **看不到备用网**。核对 `--ssid`、NetworkManager 保存的连接和自动连接设置。只读模式使用近期扫描结果。
- **切换后回滚**。在服务日志里查 `Switch to`、`rollback` 或网关超时，并确认目标 Wi-Fi 有可达的 IPv4 网关。
- **找不到无线接口**。用 `nmcli device status` 确认设备名称和管理状态，再修改 `--interface`。
