# LYWSD03MMC 任务栏温湿度状态条

Windows 10 底部任务栏显示米家蓝牙温湿度计 2（LYWSD03MMC）的温湿度、电压与数据新鲜度。官方固件本地 BLE 直读，不刷机、不要 bindkey、不登小米账号，米家 App 不受影响。

## 特性

- 单次连接读取 5 字节当前值（温度 int16 LE ×0.01℃ / 湿度 uint8 % / 电压 uint16 LE ×0.001V），随即断开
- 默认每 5 分钟轮询；左键单击或右键菜单「立即刷新」手动取数
- 全屏程序在前台时自动隐藏；点击托盘箭头导致 z 序被压时 250ms 内恢复置顶
- 真透明顶层窗口，只显示文字和状态圆点；按文字实际宽度紧凑排布
- 圆点：绿 = 新鲜，黄 = 读取中或偏旧，红 = 失败（保留旧值并标「读取失败」）
- 单实例互斥、pythonw 静默启动、异常落盘日志、主循环意外结束原地重建

## 依赖

- Windows 10/11，Python 3.10+（需 tkinter）
- `python -m pip install -r requirements.txt`（bleak、Pillow）

## 用法

1. 扫描确认设备：`py -3 probe_scan.py 20`
2. 把 `read_sensor.py` 中的 `DEFAULT_MAC` 改为自己的设备地址（或用 `--mac` 指定）
3. 单次读取：`py -3 read_sensor.py`（支持 `--json`、`--csv`、`--loop`）
4. 启动状态条：`py -3 status_bar.py`，或双击 `start_status_bar.bat`
5. 可选参数：`--interval 180`、`--pill`、`--float`、`--fullscreen show`、`--selftest`

完整排错记录、GATT 结构与三条技术路线对比见 `LYWSD03MMC-本地直读-方案.md`。
