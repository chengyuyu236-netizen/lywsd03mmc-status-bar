"""读取米家蓝牙温湿度计 2（LYWSD03MMC）当前温湿度 —— 官方固件，不刷机、不拆机、不要 bindkey。

用法:
    python read_sensor.py                      # 读一次
    python read_sensor.py --loop 60            # 每 60 秒读一次，Ctrl+C 退出
    python read_sensor.py --csv data.csv       # 追加写入 CSV（首次自动写表头）
    python read_sensor.py --json               # 输出 JSON（方便被别的程序消费）
    python read_sensor.py --mac A4:C1:38:XX:XX:XX

依赖: python -m pip install bleak

实测结论（2026-12-02，本机 LYWSD03MMC / 官方固件 / CR2032 3.16V）:
  · 特征 ebe0ccc1 一次 read 即返回 5 字节当前值，**不需要订阅**，最省电最稳
  · 8edfffef 布局完全相同，读数可能稍旧（不同采样时刻），作备用
  · ebe0ccbb / ebe0ccbc 是历史记录流（14 字节/帧，逐小时），**千万别订阅**，会把当前值淹掉
  · 5 字节格式: 温度 int16 LE ×0.01℃ | 湿度 uint8 % | 电压 uint16 LE ×0.001V
"""

import argparse
import asyncio
import csv
import json
import os
import struct
import sys
from datetime import datetime

from bleak import BleakClient

DEFAULT_MAC = "A4:C1:38:XX:XX:XX"  # 换成你自己的设备 MAC，或用 --mac 指定
CH_PRIMARY = "ebe0ccc1-7a0a-4b0c-8a1a-6ff2997da3a6"
CH_FALLBACK = "8edfffef-3d1b-9c37-4623-ad7265f14076"

CSV_FIELDS = ["time", "temperature_c", "humidity_pct", "voltage_v", "battery_pct", "raw"]


def parse(buf: bytes) -> dict:
    """5 字节明文 → 温湿度电压。设备只报电压，电量是换算出来的估值。"""
    if len(buf) < 5:
        raise ValueError(f"数据长度异常: {len(buf)} 字节")
    temp = struct.unpack_from("<h", buf, 0)[0] / 100.0
    hum = buf[2]
    volt = struct.unpack_from("<H", buf, 3)[0] / 1000.0
    pct = max(0.0, min(100.0, (volt - 2.1) / 0.9 * 100))
    return {
        "temperature_c": round(temp, 2),
        "humidity_pct": hum,
        "voltage_v": round(volt, 3),
        "battery_pct": round(pct),
        "raw": buf.hex(" ").upper(),
    }


async def read_once(mac: str, tries: int = 3, timeout: float = 20.0) -> dict:
    """连上去读一次就断开。低功耗设备偶发连不上属正常，重试即可。

    timeout 是单次连接的超时秒数。实测 WinRT 连这台设备要 20~25 秒
    （设备约 10 秒才广播一次），所以卡在 20 秒会偶发 "Device not found"，
    长期跑的调用方应放宽到 30 秒。
    """
    last_err = None
    for attempt in range(1, tries + 1):
        try:
            async with BleakClient(mac, timeout=timeout) as client:
                for uuid in (CH_PRIMARY, CH_FALLBACK):
                    try:
                        buf = await client.read_gatt_char(uuid)
                    except Exception as exc:
                        last_err = exc
                        continue
                    if buf and len(buf) >= 5:
                        data = parse(bytes(buf))
                        data["source"] = uuid[:8]
                        return data
        except Exception as exc:  # 连接失败 / 超时 / 设备被占
            last_err = exc
        if attempt < tries:
            await asyncio.sleep(2)
    raise RuntimeError(f"读取失败（共尝试 {tries} 次）: {last_err}")


def emit(data: dict, as_json: bool) -> None:
    data["time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if as_json:
        print(json.dumps(data, ensure_ascii=False))
    else:
        print(
            f"{data['time']}  {data['temperature_c']:>6.2f} ℃  "
            f"{data['humidity_pct']:>3} %RH  {data['voltage_v']:.3f} V  "
            f"电量≈{data['battery_pct']:>3}%  [{data['source']}] {data['raw']}",
            flush=True,
        )


def to_csv(path: str, data: dict) -> None:
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(data)


async def main() -> int:
    ap = argparse.ArgumentParser(description="读取 LYWSD03MMC 温湿度（官方固件直读）")
    ap.add_argument("--mac", default=DEFAULT_MAC, help=f"设备地址，默认 {DEFAULT_MAC}")
    ap.add_argument("--loop", type=float, metavar="秒", help="循环采样的间隔秒数")
    ap.add_argument("--csv", metavar="路径", help="追加写入 CSV 文件")
    ap.add_argument("--json", action="store_true", help="以 JSON 行输出")
    ap.add_argument("--tries", type=int, default=3, help="单次采集的重试次数，默认 3")
    args = ap.parse_args()

    if not args.loop:
        try:
            data = await read_once(args.mac, args.tries)
        except Exception as exc:
            print(f"[失败] {exc}", file=sys.stderr)
            return 1
        emit(data, args.json)
        if args.csv:
            to_csv(args.csv, data)
        return 0

    print(f"每 {args.loop:g} 秒采集一次，Ctrl+C 停止。", flush=True)
    try:
        while True:
            started = asyncio.get_event_loop().time()
            try:
                data = await read_once(args.mac, args.tries)
                if args.csv:
                    to_csv(args.csv, data)
                emit(data, args.json)
            except Exception as exc:
                print(f"{datetime.now():%H:%M:%S}  [失败] {exc}", file=sys.stderr, flush=True)
            spent = asyncio.get_event_loop().time() - started
            await asyncio.sleep(max(0.0, args.loop - spent))
    except KeyboardInterrupt:
        print("\n已停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
