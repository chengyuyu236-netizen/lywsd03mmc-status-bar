"""连接米家蓝牙温湿度计，枚举 GATT，订阅所有 notify 特征并打印原始帧。

用法:
    python probe_gatt.py A4:C1:38:XX:XX:XX          # 监听 25 秒
    python probe_gatt.py A4:C1:38:XX:XX:XX 60       # 监听 60 秒
    python probe_gatt.py LYWSD03MMC                 # 也可以按广播名匹配

依赖: python -m pip install bleak
说明: 只读探测。连上去、订阅通知、打印字节，不写任何特征，不改设备状态。

判读要点:
  · 官方固件常见 5 字节帧: 温度 int16 LE ×0.01℃ | 湿度 uint8 % | 电压 uint16 LE ×0.001V
  · 只报 3 字节时，通常是 温度 + 湿度，没有电压
  · 读到值与机身屏幕比对，差 0.x 属正常

注意（实测踩过）:
  本脚本会订阅"所有" notify 特征，其中 ebe0ccbb / ebe0ccbc 是历史记录流
  （14 字节/帧、逐小时、连接后狂推，25 秒能推 315 帧），会淹没当前值。
  要拿当前值别用本脚本，用 read_sensor.py 直接 read ebe0ccc1。

"""

import asyncio
import struct
import sys

from bleak import BleakClient, BleakScanner

FRAME_WAIT = 15.0  # 单次连接等帧超时


def decode(payload: bytes) -> str:
    """尽力解码，不保证对——错了就看原始 hex。"""
    if len(payload) >= 5:
        t = struct.unpack_from("<h", payload, 0)[0] / 100.0
        h = payload[2]
        v = struct.unpack_from("<H", payload, 3)[0] / 1000.0
        pct = max(0.0, min(100.0, (v - 2.1) / 0.9 * 100))  # 电压→电量粗估，仅参考
        return f"{t:+.2f}℃  {h}%RH  {v:.3f}V  (粗估电量 {pct:.0f}%)"
    if len(payload) == 3:
        t = struct.unpack_from("<h", payload, 0)[0] / 100.0
        return f"{t:+.2f}℃  {payload[2]}%RH  (无电压字段)"
    return "长度不匹配 5/3 字节，需按厂商文档手解"


def resolve_target(arg: str) -> str:
    return arg.strip()


async def find_by_name(name: str) -> str | None:
    print(f"按名称扫描 {name} ……")
    found = await BleakScanner.discover(timeout=15.0, return_adv=True)
    for addr, (dev, adv) in found.items():
        n = (dev.name or adv.local_name or "").upper()
        if name.upper() in n:
            print(f"命中 {n or '(空)'} → {addr}")
            return addr
    return None


async def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        return

    target = resolve_target(sys.argv[1])
    listen = float(sys.argv[2]) if len(sys.argv) > 2 else 25.0

    # 不像 MAC 就按名字找
    if target.count(":") != 5:
        addr = await find_by_name(target)
        if not addr:
            print("没找到同名设备，先跑 probe_scan.py 看看广播名。")
            return
        target = addr

    print(f"\n连接 {target} ……")
    frames = 0

    def on_notify(char, data: bytearray) -> None:
        nonlocal frames
        frames += 1
        print(f"  [+{frames:03d}] {char.uuid[-12:]}  len={len(data):<2}  {data.hex(' ').upper()}")
        print(f"        → {decode(bytes(data))}")

    try:
        async with BleakClient(target, timeout=25.0) as client:
            print(f"已连接: {client.address}\n")

            print("=== GATT 结构 ===")
            for svc in client.services:
                print(f"[服务] {svc.uuid}  {svc.description or ''}")
                for ch in svc.characteristics:
                    props = ",".join(ch.properties)
                    print(f"   [特征] {ch.uuid}  ({props})")
                    for d in ch.descriptors:
                        print(f"       [描述符] {d.uuid}")

            notifiers = [
                ch
                for svc in client.services
                for ch in svc.characteristics
                if "notify" in ch.properties or "indicate" in ch.properties
            ]
            if not notifiers:
                print("\n没有可订阅的特征——可能配对/加密没放开，或该批次 GATT 不同。")
                return

            print(f"\n=== 订阅 {len(notifiers)} 个 notify 特征，监听 {listen:g} 秒 ===")
            for ch in notifiers:
                try:
                    await client.start_notify(ch, on_notify)
                except Exception as exc:
                    print(f"  跳过 {ch.uuid}: {exc}")

            # 有些固件要写一次触发才推数据
            for svc in client.services:
                for ch in svc.characteristics:
                    if "read" in ch.properties:
                        try:
                            val = await client.read_gatt_char(ch)
                            if val:
                                print(f"  [read] {ch.uuid[-12:]} = {val.hex(' ').upper()}")
                        except Exception:
                            pass

            deadline = listen
            while deadline > 0 and frames == 0:
                await asyncio.sleep(1)
                deadline -= 1

            if frames == 0:
                print("  15 秒内没收到 notify。取出电池重装（本型号无按键）再试，或改用被动监听方案。")
            else:
                await asyncio.sleep(max(0.0, deadline))

            for ch in notifiers:
                try:
                    await client.stop_notify(ch)
                except Exception:
                    pass

    except Exception as exc:
        print(f"[错误] 连接/通信失败: {type(exc).__name__}: {exc}")
        print("排查：1) 设备是否已被别的程序占着（米家 App 蓝牙）  2) 靠近一点  3) 换 20 秒后重试")
        return

    print(f"\n共收到 {frames} 帧。把上面的 hex 和屏幕数字对一次，对得上就可以写采集脚本了。")


if __name__ == "__main__":
    asyncio.run(main())
