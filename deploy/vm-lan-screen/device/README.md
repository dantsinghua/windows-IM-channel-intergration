# VM-LAN 企点设备

设备名为 `qtrade-vmlan-qd01`。三份 systemd 单元管理这个 Android 容器、专用回环 ADB 和开机后的前台恢复。设备侧通过 Android 标准启动入口打开企点，首次启动会停在用户协议和隐私政策页。网页服务使用同机的 `/usr/bin/adb -H 127.0.0.1 -P 16000 -s 127.0.0.1:16001`。

| 资产 | 实测版本与摘要 |
|---|---|
| reDroid | `linux/amd64`，`docker.io/redroid/redroid@sha256:d1ca0815eb68139a43d25a835e374559e9d18f5d5cea1a4288d4657c0074fb8d` |
| 腾讯企点 APK | `com.tencent.qidian`，6.9.7（6907），`arm64-v8a`，SHA-256 `2cb9564cbeaed5050b2ff03837f514e33594c76773f08fa067523adeb5641ab2` |

## 新站复用

在 x86-64 Linux、可用 binderfs 和 Docker 的机器上，先核对数据路径、容器名、网络名、单元名以及回环端口均空闲。下面为本次新实例所用参数，在空机一次性创建。Android 数据独立保存在主机本地文件系统。

```sh
docker network create --driver bridge --label com.qtrade.station=qtrade-vmlan-qd01 \
  --opt com.docker.network.bridge.host_binding_ipv4=127.0.0.1 qtrade-vmlan-qd01
sudo install -d -m 0700 /var/lib/qtrade-vmlan-qd01 /var/lib/qtrade-vmlan-qd01/data
docker create --name qtrade-vmlan-qd01 \
  --label com.qtrade.station=qtrade-vmlan-qd01 --label com.qtrade.slot=qd01 \
  --network qtrade-vmlan-qd01 --hostname qtrade-qd01 --platform linux/amd64 \
  --privileged --ulimit core=0 --memory 3584m --memory-swap 4096m --cpus 2 \
  --log-driver json-file --log-opt max-size=10m --log-opt max-file=3 --restart=no \
  --mount type=bind,source=/var/lib/qtrade-vmlan-qd01/data,target=/data \
  -p 127.0.0.1:16001:5555/tcp \
  redroid/redroid@sha256:d1ca0815eb68139a43d25a835e374559e9d18f5d5cea1a4288d4657c0074fb8d \
  androidboot.redroid_width=720 androidboot.redroid_height=1280 androidboot.redroid_dpi=320 \
  androidboot.redroid_gpu_mode=guest androidboot.use_memfd=true \
  ro.enable.native.bridge.exec=1 ro.dalvik.vm.native.bridge=libnb.so
```

将三份单元安装到 `/etc/systemd/system/`，把同目录就绪脚本安装到 `/usr/local/libexec/qtrade-vmlan-qd01-device-ready`，权限 0755。启用 `qtrade-vmlan-qd01-device-ready.service`，然后启用并启动 `qtrade-vmlan-qd01-redroid.service`。后者自动拉起 ADB 和就绪服务。就绪脚本等待 Android 开机，企点已安装时调用其 launcher。首次部署时，核对 APK 摘要后，以指定的回环 serial 用 `adb install` 安装，再单独重启就绪单元打开欢迎页。

```sh
systemctl is-active qtrade-vmlan-qd01-redroid qtrade-vmlan-qd01-adb qtrade-vmlan-qd01-device-ready
adb -H 127.0.0.1 -P 16000 -s 127.0.0.1:16001 get-state
adb -H 127.0.0.1 -P 16000 -s 127.0.0.1:16001 shell getprop sys.boot_completed
journalctl -u qtrade-vmlan-qd01-device-ready.service
```

VM 上 ADB 28.0.2-debian 默认监听本地地址，服务用 `-P 16000` 指定专用端口，实际从 `ss` 核对为 `127.0.0.1:16000`。客体的 5555 端口也仅发布至主机回环。网页与采集 API 的安装、认证和真实账号交接分别由对应服务管理。
