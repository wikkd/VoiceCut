/*
 * ESP32 定时开机脉冲（VoiceCut 夜间链配套）—— 单板最简版
 *
 * 硬件：只需要这一块 ESP32 + 两根杜邦线 + 一颗 10kΩ 电阻
 *   - 供电：机箱 USB 口（+5VSB，S5 关机后仍带电）
 *   - 触发：GPIO26 配置为【开漏输出】直接接主板 F_PANEL 的 PWR_BTN 任一针：
 *       高电平/初始化 = 高阻（等效「没按」）
 *       拉低 150ms   = 对地短路（等效「按下电源键」）
 *     （PWR_BTN 回路是 3.3VSB 上拉的干接点，开漏直驱电气安全；想加保险可串 1kΩ）
 *   - 状态检测：GPIO27 ← PWR_LED+ 经 10kΩ 串阻（防反灌；PWR_LED 亮=已开机）
 *
 * 防呆铁律：开机状态下按 PWR_BTN = 软关机！所以 PWR_LED 亮时永不脉冲。
 *
 * 行为：WiFi+NTP 对时 → 每天 06:30（错过则白天补）检查 PWR_LED：
 *   未开机 → 拉低 150ms 脉冲开机；已开机 → 跳过。上电 60s 冷却期给 BIOS
 *   来电自启让路。串口 115200 打日志。
 */
#include <WiFi.h>
#include <time.h>

const char* WIFI_SSID = "你的WiFi名";
const char* WIFI_PASS = "你的WiFi密码";

const char* NTP1 = "ntp.aliyun.com";
const char* NTP2 = "cn.pool.ntp.org";
const long  GMT_OFFSET = 8 * 3600;   // 北京时间

const int TRIG_PIN = 26;   // 开漏输出 → PWR_BTN
const int PWRLED_PIN = 27; // ← PWR_LED+（经 10kΩ）

const int TRIG_HOUR = 6, TRIG_MIN = 30;
const unsigned long COOLDOWN_MS = 60UL * 1000;
const unsigned long PULSE_MS = 150;

bool fired_today = false;
int last_fired_day = -1;

void setup() {
  Serial.begin(115200);
  // 开漏模式：HIGH=高阻（不按），LOW=接地（按下）。上电默认先高阻。
  pinMode(TRIG_PIN, OUTPUT_OPEN_DRAIN);
  digitalWrite(TRIG_PIN, HIGH);
  pinMode(PWRLED_PIN, INPUT_PULLDOWN);
  delay(COOLDOWN_MS);

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  for (int i = 0; i < 40 && WiFi.status() != WL_CONNECTED; i++) delay(500);
  if (WiFi.status() == WL_CONNECTED) {
    configTime(GMT_OFFSET, 0, NTP1, NTP2);
    struct tm t;
    for (int i = 0; i < 20 && !getLocalTime(&t); i++) delay(500);
  }
}

bool system_powered() {
  for (int i = 0; i < 10; i++) {
    if (digitalRead(PWRLED_PIN) != HIGH) return false;
    delay(5);
  }
  return true;
}

void press_power() {
  Serial.println("[wake] PWR_BTN pulse (open-drain low 150ms)");
  digitalWrite(TRIG_PIN, LOW);   // 拉低 = 按下
  delay(PULSE_MS);
  digitalWrite(TRIG_PIN, HIGH);  // 释放 = 松开
  Serial.println("[wake] pulse done");
}

void loop() {
  time_t now = time(nullptr);
  struct tm t;
  localtime_r(&now, &t);

  if (t.tm_year > 100) {
    int day = t.tm_yday;
    if (day != last_fired_day &&
        (t.tm_hour > TRIG_HOUR || (t.tm_hour == TRIG_HOUR && t.tm_min >= TRIG_MIN)) &&
        t.tm_hour < 23) {
      last_fired_day = day;
      if (system_powered()) {
        Serial.println("[wake] already powered, skip");
      } else {
        press_power();
      }
    }
  }
  delay(10000);
}
