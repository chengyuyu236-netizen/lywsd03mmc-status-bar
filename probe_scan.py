"""扫描本机 BLE 广播，挑出米家温湿度计日常用的那几款。

用法:
    python probe_scan.py            # 默认扫 20 秒
    python probe_scan.py 30         # 扫 30 秒

依赖: python -m pip install bleak
说明: 纯只读，不连接任何设备，不改设备状态。
"""

import asyncio
import sys

from bleak import BleakScanner

# 米家温湿度计常见广播名 / MAC 前缀
NAME_HINTS = ("LYWSD", "MJWSD", "ATC_", "MHO-", "CGG", "MJ_HT")
MAC_PREFIX = "A4:C1:38"  # 小米设备 OUI


def hx(data) -> str:
    return data.hex(" ").upper() if data else "-"


def classify(svc_data: dict, mfr_data: dict) -> str:
    """根据广播里挂了哪些 UUID 猜固件类型。"""
    uuids = " ".join(str(k).upper() for k in list(svc_data) + list(mfr_data))
    if "FE95" in uuids:
        return "MiBeacon（官方固件，加密广播）"
    if "181A" in uuids:
        return "0x181A（明文温湿度，ATC/Custom 固件）"
    if "FCD2" in uuids:
        return "BTHome v1/v2（自定义固件）"
    return "未知格式"


async def main() -> None:
    sec = float(sys.argv[1]) if len(sys.argv) > 1 else 20.0
    print(f"开始扫描 {sec:g} 秒…… （LYWSD03MMC 没有按键，无需唤醒；扫不到就检查电池是否装好/绝缘片是否抽掉）\n")

    try:
        found = await BleakScanner.discover(timeout=sec, return_adv=True)
    except Exception as exc:  # 适配器没开 / 权限问题
        print(f"[错误] 扫描失败：{exc}")
        print("检查：蓝牙是否开启、设备管理器里有无 BLE 适配器、本机是否为 Win10 1809+")
        return

    if not found:
        print("一台设备都没扫到。适配器可能只支持经典蓝牙，或蓝牙被系统关了。")
        return

    cands, others = [], []
    for addr, (dev, adv) in found.items():
        name = dev.name or adv.local_name or ""
        is_cand = (
            any(h in name.upper() for h in NAME_HINTS)
            or addr.upper().startswith(MAC_PREFIX)
            or any(u in " ".join(str(k).upper() for k in adv.service_data) for u in ("FE95", "181A"))
        )
        (cands if is_cand else others).append((addr, name, adv))

    print(f"共发现 {len(found)} 台，其中疑似米家温湿度计 {len(cands)} 台。\n")
    print("=" * 78)

    for tag, group in (("候选设备", cands), ("其它设备（排查用）", others)):
        if not group:
            continue
        print(f"\n【{tag}】")
        for addr, name, adv in group:
            print(f"  地址   : {addr}")
            print(f"  名称   : {name or '(空)'}")
            print(f"  RSSI   : {adv.rssi} dBm")
            print(f"  判定   : {classify(adv.service_data, adv.manufacturer_data)}")
            for uuid, data in (adv.service_data or {}).items():
                print(f"  svc    : {uuid} = {hx(data)}")
            for cid, data in (adv.manufacturer_data or {}).items():
                print(f"  mfr    : 0x{cid:04X} = {hx(data)}")
            print(f"  uuids  : {' '.join(adv.service_uuids) if adv.service_uuids else '-'}")
            print("-" * 78)

    print("\n下一步：拿上面的地址跑")
    print("    python probe_gatt.py <地址> 30")
    print("注意：这里显示的地址不一定等于米家 App「关于」里的 MAC，两边都留一份。")


if __name__ == "__main__":
    asyncio.run(main())
