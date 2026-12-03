#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日天气对比 → 企业微信应用推送（Nginx Header Token）
数据源：和风天气 (QWeather,qwx + JWT 认证)
"""

import os
import sys
import time
import requests
import qwx
from qwx.v1.weather import WeatherService

# ================= 基础配置 =================
CITY_NAME = "青岛"
LATITUDE, LONGITUDE = 36.06, 120.38  # 青岛经纬度

def _require_env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        print(f"❌ 缺少环境变量：{name}")
        sys.exit(1)
    return val

CORPID = _require_env("WECOM_CORPID")
CORPSECRET = _require_env("WECOM_CORPSECRET")
AGENTID_INT = int(_require_env("WECOM_AGENTID"))

OFFICIAL_BASE_URL = "https://qyapi.weixin.qq.com"
WECOM_BASE_URL = (os.environ.get("WECOM_BASE_URL") or OFFICIAL_BASE_URL).rstrip("/")
WECOM_PROXY_TOKEN = os.environ.get("WECOM_PROXY_TOKEN") or ""
if WECOM_BASE_URL != OFFICIAL_BASE_URL and not WECOM_PROXY_TOKEN:
    print("❌ 使用自定义 WECOM_BASE_URL 时必须提供 WECOM_PROXY_TOKEN")
    sys.exit(1)

QWEATHER_PRIVATE_KEY = _require_env("QWEATHER_PRIVATE_KEY").strip()
QWEATHER_KEY_ID = _require_env("QWEATHER_KEY_ID")
QWEATHER_PROJECT_ID = _require_env("QWEATHER_PROJECT_ID")
QWEATHER_DEVELOPER_ID = _require_env("QWEATHER_DEVELOPER_ID")
QWEATHER_API_HOST = _require_env("QWEATHER_API_HOST").rstrip("/").replace("https://", "")

# ================= 天气代码映射 =================
QW_RAIN = {"300","301","302","303","304","305","306","307","308","309","310","311","312","313","314","315","316","317","318","399"}
QW_SNOW = {"400","401","402","403","404","405","406","407","408","409","410","499"}

EMOJI_MAP = {
    "100": ("☀️", "晴"), "101": ("⛅", "多云"), "102": ("🌤️", "少云"), "103": ("⛅", "晴间多云"), "104": ("☁️", "阴"),
    "300": ("🌦️", "阵雨"), "301": ("🌧️", "强阵雨"), "302": ("⛈️", "雷阵雨"), "303": ("⛈️", "强雷阵雨"),
    "304": ("⛈️", "雷阵雨伴冰雹"), "305": ("🌧️", "小雨"), "306": ("🌧️", "中雨"), "307": ("🌧️", "大雨"),
    "308": ("🌧️", "极端降雨"), "309": ("🌦️", "毛毛雨/细雨"), "310": ("⛈️", "暴雨"), "311": ("⛈️", "大暴雨"),
    "312": ("⛈️", "特大暴雨"), "313": ("🌧️", "冻雨"), "314": ("🌧️", "小到中雨"), "315": ("🌧️", "中到大雨"),
    "316": ("🌧️", "大到暴雨"), "317": ("⛈️", "暴雨到大暴雨"), "318": ("⛈️", "大暴雨到特大暴雨"), "399": ("🌧️", "雨"),
    "400": ("🌨️", "小雪"), "401": ("🌨️", "中雪"), "402": ("🌨️", "大雪"), "403": ("🌨️", "暴雪"),
    "404": ("🌨️", "雨夹雪"), "405": ("🌨️", "雨雪天气"), "406": ("🌨️", "阵雨夹雪"), "407": ("🌨️", "阵雪"),
    "408": ("🌨️", "小到中雪"), "409": ("🌨️", "中到大雪"), "410": ("🌨️", "大到暴雪"), "499": ("🌨️", "雪"),
    "500": ("🌫️", "薄雾"), "501": ("🌫️", "雾"), "502": ("😷", "霾"), "503": ("🌪️", "扬沙"),
    "504": ("🌫️", "浮尘"), "507": ("🌪️", "沙尘暴"), "508": ("🌪️", "强沙尘暴"), "509": ("🌫️", "浓雾"),
    "510": ("🌫️", "强浓雾"), "511": ("😷", "中度霾"), "512": ("😷", "重度霾"), "513": ("😷", "严重霾"),
    "514": ("🌫️", "大雾"), "515": ("🌫️", "特强浓雾"), "900": ("🔥", "热"), "901": ("🥶", "冷")
}

def _proxy_headers(): return {"X-Proxy-Token": WECOM_PROXY_TOKEN} if WECOM_PROXY_TOKEN else {}

def degrees_to_dir(deg):
    return ["北风", "东北风", "东风", "东南风", "南风", "西南风", "西风", "西北风"][int(float(deg) / 45 + 0.5) % 8] if deg is not None else "风向未知"

def kmh_to_level(speed):
    if speed is None: return "风力未知"
    for level, threshold in enumerate([1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118]):
        if speed < threshold: return f"{level}级"
    return "12级"

# ================= 核心逻辑 =================
def get_qweather_daily():
    try:
        auth = qwx.JWTAuth(private_key_pem=QWEATHER_PRIVATE_KEY, key_id=QWEATHER_KEY_ID,
                           project_id=QWEATHER_PROJECT_ID, developer_id=QWEATHER_DEVELOPER_ID)
        with qwx.Client(auth, QWEATHER_API_HOST) as client:
            result = WeatherService(client).daily(qwx.Location(lat=LATITUDE, lon=LONGITUDE), days=3)

        if not result or not getattr(result, "days", None) or len(result.days) < 2:
            print("❌ 未获取到充足的两天预报数据")
            return None

        def parse_day(i):
            d = result.days[i]
            dump = d.model_dump() if hasattr(d, "model_dump") else d.dict()

            def get_val(node):
                if node is None: return None
                if isinstance(node, dict): return node.get("value")
                return getattr(node, "value", node)

            def get_dict(obj, key):
                v = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
                return v if isinstance(v, dict) else {}

            tmax = get_val(dump.get("temperature_max") or dump.get("temp_max"))
            tmin = get_val(dump.get("temperature_min") or dump.get("temp_min"))
            if tmax is None or tmin is None:
                print(f"⚠️ 第 {i} 天温度缺失，可用字段: {list(dump.keys())}")
                return None
                
            daytime = get_dict(dump, "daytime")
            
            # 湿度处理
            hum_raw = get_val(daytime.get("humidity") or dump.get("humidity"))
            hum = None
            if hum_raw is not None:
                try:
                    f_hum = float(hum_raw)
                    hum = round(f_hum * 100) if f_hum <= 1.0 else round(f_hum)
                except ValueError: pass

            # 天气代码
            cond = get_dict(daytime, "condition")
            wcode = str(cond.get("code") or dump.get("icon_day") or "")
            
            # 风向风力
            wind = get_dict(daytime, "wind")
            dir_raw = get_dict(wind, "direction")
            wind_dir = dir_raw.get("text") or (degrees_to_dir(dir_raw.get("degree")) if dir_raw.get("degree") is not None else "风向未知")
            
            scale = get_dict(wind, "scale")
            if scale.get("value"):
                wind_scale = f"{scale['value']}级"
            else:
                speed_val = get_val(wind.get("speed")) or 0
                wind_scale = kmh_to_level(float(speed_val))

            return {
                "tmax": float(tmax), "tmin": float(tmin), "wcode": wcode, "hum": hum,
                "wind_dir": wind_dir or "风向未知", "wind_scale": wind_scale or "风力未知"
            }

        today, tomorrow = parse_day(0), parse_day(1)
        if not today or not tomorrow: return None
        return {"today": today, "tomorrow": tomorrow}
    except Exception as e:
        print(f"❌ 天气获取失败: {e}")
        return None

def build_message(forecast):
    t, m = forecast["today"], forecast["tomorrow"]
    diff = ((m["tmax"] + m["tmin"]) - (t["tmax"] + t["tmin"])) / 2
    trend = "温度和今天持平" if abs(diff) < 0.3 else ("比今天热" if diff > 0 else "比今天冷")
    precip = "有雨" if m["wcode"] in QW_RAIN else "有雪" if m["wcode"] in QW_SNOW else "无雨雪"
    emoji, desc = EMOJI_MAP.get(m["wcode"], ("🌡️", "未知"))

    lines = [
        f"【{CITY_NAME}明日】{trend}",
        f"{precip}",
		"",
        f"{emoji}  {desc}",
        "",
        f"今日：{t['tmax']:.1f}°C / {t['tmin']:.1f}°C",
        f"明日：{m['tmax']:.1f}°C / {m['tmin']:.1f}°C",
        f"日平均温变化：{diff:+.1f}°C",
        f"湿度 {m['hum']}%" if m["hum"] is not None else "湿度未知",
        f"{m['wind_dir']} {m['wind_scale']}"
    ]
    if diff < -1.5: lines.append("⚠️ 明日明显偏冷，注意添衣。")
    elif diff > 1.5: lines.append("☀️ 明日明显偏热，适当减衣。")
    return "\n".join(lines)

# ================= 企业微信推送 =================
def push_wecom(content, retries=3):
    url_token = f"{WECOM_BASE_URL}/cgi-bin/gettoken"
    url_send = f"{WECOM_BASE_URL}/cgi-bin/message/send"
    payload = {"touser": "@all", "msgtype": "text", "agentid": AGENTID_INT, "text": {"content": content}}
    
    token = None
    for attempt in range(retries):
        try:
            if not token:
                r = requests.get(url_token, params={"corpid": CORPID, "corpsecret": CORPSECRET}, headers=_proxy_headers(), timeout=10)
                r.raise_for_status()
                token = r.json().get("access_token")
                if not token:
                    print(f"⚠️ 获取 Token 失败: {r.text}")
                    time.sleep(2 ** attempt)
                    continue
            
            r = requests.post(url_send, params={"access_token": token}, json=payload, headers=_proxy_headers(), timeout=10)
            r.raise_for_status()
            res = r.json()
            
            if res.get("errcode") == 0:
                print("✅ 企业微信推送成功")
                return True
                
            if res.get("errcode") in (40014, 42001):  # Token 过期自动重试
                token = None
                continue
                
            print(f"⚠️ 推送失败: {res}")
            
        except requests.exceptions.JSONDecodeError:
            print("⚠️ 接口返回了非 JSON 内容，请检查 Nginx 代理是否正常。")
        except requests.RequestException as e:
            print(f"⚠️ 网络请求异常: {e}")
            
        if attempt < retries - 1:
            time.sleep(2 ** attempt)
            
    print("❌ 企业微信推送最终失败")
    return False

if __name__ == "__main__":
    print("⏳ 正在获取和风天气数据...")
    data = get_qweather_daily()
    if data:
        msg = build_message(data)
        print("=" * 40 + f"\n{msg}\n" + "=" * 40)
        if not push_wecom(msg): sys.exit(1)
    else:
        sys.exit(1)
