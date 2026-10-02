# ESP32 定时开机 06:30 —— 单板最简版

只需要你现有的这一块 ESP32 + 2 根杜邦线 + 1 颗 10kΩ 电阻。

## 接线（3 根线，都在机箱内侧）
```
ESP32 GPIO26 ────────────▶ 主板 F_PANEL 的 PWR_BTN 任一针（开漏直驱，无需光耦/继电器）
主板 PWR_LED+ ──10kΩ──▶ ESP32 GPIO27（检测「已开机」，防把开机按成关机）
ESP32 GND ───────────────▶ 主板任意 GND（机箱地已共地；不接也行——USB 口本身共地）
ESP32 供电：机箱 USB 口（+5VSB，关机后仍带电，你已确认）
```
- PWR_BTN / PWR_LED 针位在主板右下角 F_PANEL 排针区，丝印旁有标（说明书第 1-5 页）。
- 想加保险：GPIO26 串一颗 1kΩ 再到 PWR_BTN（非必需）。

## 为什么这样就够
- PWR_BTN 回路是 3.3VSB 上拉的干接点：按下=对地短路。ESP32 开漏输出拉低=完美模拟。
- GPIO26 非 strapping 引脚，ESP32 上电/复位时呈高阻，不会误按。
- BIOS 零设置（不用开 WOL/RTC；电源键是硬件通路）。

## 烧录
Arduino IDE → 开发板选 ESP32 Dev Module → 打开 .ino → 填 WiFi 名/密码 → 烧录。
（当前这块板的 CP2102 没枚举出 COM 口——插上 USB 线再烧。烧完继续插在机箱 USB 口上。）

## 与 Windows 侧链路的分工
| 环节 | 谁负责 |
|---|---|
| 06:30 给主板上电 | **ESP32 脉冲** |
| 自动登录 / 熄屏(8点前) / VoiceCut 服务 / 看门狗 | vc_boot.cmd（既有） |
| OCR 复核 → LLM 审查 → 训练 | night_ocr_then_train.py（VoiceCut_Wake_0630 计划任务在登录后触发） |
| 无任务自动关机（<8:00） | win_boot_watchdog.py（既有） |

## 校园网红线
ESP32 只 STA 出站连 WiFi + NTP 对时；不开 SoftAP、不做 NAT/转发。
