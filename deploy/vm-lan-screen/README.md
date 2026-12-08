# 企点远程工作台

在浏览器打开 `https://infra.greydan.xin/qtrade/`，使用分配的站点账号登录。页面提供企点 Android 设备的实时画面、触摸、滚动、返回、主屏幕、最近应用和文字输入。设备登录由操作者在企点界面完成。关闭页面会释放控制权。

## 运行位置

| 组件 | 现场位置 | 用途 |
|---|---|---|
| 公网入口 | `infra.greydan.xin`，Nginx 的 `qtrade-public.conf` | HTTPS Basic 登录，验证页面、静态资源和 WebSocket |
| VM 路由 | `vm-lan`，Nginx 的 `qtrade-device.conf` | 复用已有的 `www.greydan.xin /linchat` 转发，把专用子路径送至回环服务 |
| 视频应用 | `/opt/qtrade-screen`，`qtrade-screen.service` | 固定设备的 H.264 视频和 scrcpy 控制，监听 `127.0.0.1:18088` |
| Android | `qtrade-vmlan-qd01` | 独立数据目录 `/var/lib/qtrade-vmlan-qd01/data`，专用 ADB 服务 `127.0.0.1:16000`，设备序列 `127.0.0.1:16001` |

公网用户表在 `/etc/nginx/qtrade-screen/users`，使用加盐口令摘要。VM 的 `/etc/qtrade-screen/edge` 与公网 Nginx 的 `/etc/nginx/qtrade-screen/device-header.conf` 使用同一个随机站点凭据，均由 root 管理。入口覆盖客户端传入的同名头，并移除发往上游的用户认证头。边缘凭据轮换时需要同步两端，公网侧通过 Nginx 配置检查后平滑重载。

## 维护与核验

- `app/` 为线上应用文件。`dependencies.lock.json` 记录 scrcpy、WebSocket 依赖的版本、摘要与许可；`app/SHA256SUMS` 用于比对部署目录。
- `device/` 保存设备服务、启动就绪检查、镜像与 APK 摘要。
- `systemd/` 包含视频服务单元。它通过 systemd 的 `LoadCredential` 取得边缘凭据；服务进程仅能连接回环地址。
- `nginx/` 包含两个站点片段。公网片段放在 `infra.greydan.xin` 的 HTTPS server，VM 片段放在原有监听 8080 的 HTTP server。两个站点分别执行 `nginx -t` 并对本机 Nginx 执行 `systemctl reload nginx`。
- 单站媒体会话只允许一位操作者。网页断线后尝试重连；也可用「重新连接」重新打开当前设备。
- 维护后检查 `systemctl status qtrade-screen qtrade-vmlan-qd01-redroid qtrade-vmlan-qd01-adb`，再从 Windows 浏览器登录。使用系统设置搜索框或最近任务页验证输入和画面变化，结束时恢复原页面。
- 开发者回归入口为 `tests/developer_check.py`。它在临时目录生成测试用的证书和合成视频，在回环测试登录后的页面和控制协议。现场回归还需通过实际 HTTPS 入口验证真机画面、输入及断线恢复。

网页账号与企点账号分别登录。此页面独立于 ITS 收发和采集端账号占用。

## 2026-12-05 现场验收

Windows Chrome 通过公网取得 720×1280 的真机视频。在 390 像素宽的窗口切到最近任务并返回企点，两轮中文输入均在 Android 系统搜索框逐字匹配且成功清空。单独重启新设备服务后约 60 秒恢复，原欢迎页截图摘要一致。首个窗口保持控制期间，第二窗收到 4410；首窗关闭后，第二窗可重新取图。现场结束时设备停在首次启动的隐私提示页。

## 与空闲核号协调

VM 上的屏幕服务在监听期间持有共享机制的 `screen-ready.lock`。每个已认证设备会话在开始读取真机画面前登记前台意图，并在设备会话清理完成后释放。查看或操控设备期间，后台核号不能抢占屏幕。正常静态页面和登录路由保持原路径。
