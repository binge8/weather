#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
青岛明日天气 → 企业微信应用推送（单张图片）
数据源：和风天气 API v1（JWT / EdDSA）。
文案与走势图合成一张 PNG，只发一条图片消息；出不了图时退回纯文字。
"""

import io
import logging
import math
import os
import re
import sys
import time

import jwt
import matplotlib

matplotlib.use("Agg")                      # CI 无显示器
import matplotlib.patheffects as pe
import matplotlib.pyplot as plt
import requests
from matplotlib.patches import Ellipse, Rectangle

logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)

CITY_NAME = "青岛"
LAT, LON = 36.06, 120.38
TIMEOUT, CONNECT_TIMEOUT = 15, 5
WECOM_OFFICIAL = "qyapi.weixin.qq.com"

COMPASS_CN = {
    "n": "北", "nne": "东北偏北", "ne": "东北", "ene": "东北偏东",
    "e": "东", "ese": "东南偏东", "se": "东南", "sse": "东南偏南",
    "s": "南", "ssw": "西南偏南", "sw": "西南", "wsw": "西南偏西",
    "w": "西", "wnw": "西北偏西", "nw": "西北", "nnw": "西北偏北",
}
ALERT_COLOR_CN = {"white": "白色", "gray": "灰色", "green": "绿色", "blue": "蓝色",
                  "yellow": "黄色", "amber": "橙色", "orange": "橙色",
                  "red": "红色", "purple": "紫色", "black": "黑色"}
ALERT_RANK = {"red": 4, "orange": 3, "amber": 3, "yellow": 2, "blue": 1}
C_SUN, C_CLOUD, C_RAIN, C_SNOW, C_FOG = "#FFB300", "#90A4AE", "#4A90E2", "#64B5F6", "#B0BEC5"
C_TITLE, C_TEXT, C_WARN, C_ALERT = "#2C3E50", "#5D6D7E", "#E67E22", "#D32F2F"
FONT_STACK = ["Noto Sans CJK SC", "WenQuanYi Zen Hei", "SimHei",
              "Microsoft YaHei", "DejaVu Sans"]


# ================= 小工具 =================
def env(name: str) -> str:
    val = (os.environ.get(name) or "").strip()
    if not val:
        raise ValueError(f"缺少环境变量：{name}")
    return val


def _val(v):
    """兼容 {"value": x} 与裸值。"""
    return v.get("value") if isinstance(v, dict) else v


def _num(v, default=0.0) -> float:
    try:
        return float(_val(v))
    except (TypeError, ValueError):
        return default


def _pct(v):
    """湿度统一成百分数：0~1 视为比例；缺失返回 None。"""
    if _val(v) is None:
        return None
    n = _num(v)
    return round(n * 100, 1) if 0 < n <= 1.0 else round(n, 1)


# ================= 配置 =================
class Config:
    def __init__(self):
        self.corpid = env("WECOM_CORPID")
        self.corpsecret = env("WECOM_CORPSECRET")
        self.agentid = int(env("WECOM_AGENTID"))
        self.touser = (os.environ.get("WECOM_TOUSER") or "").strip() or "@all"
        self.wecom_base = (os.environ.get("WECOM_BASE_URL") or f"https://{WECOM_OFFICIAL}").rstrip("/")
        self.proxy_token = (os.environ.get("WECOM_PROXY_TOKEN") or "").strip()
        self.key_id = env("QWEATHER_KEY_ID")
        self.project_id = env("QWEATHER_PROJECT_ID")
        self.developer_id = env("QWEATHER_DEVELOPER_ID")
        self.api_host = re.sub(r"^https?://", "", env("QWEATHER_API_HOST")).strip("/")
        self.private_key = self._format_key(env("QWEATHER_PRIVATE_KEY"))

    @property
    def proxy_mode(self) -> bool:
        """基址不是腾讯官方域名，说明走自建出口。"""
        return not self.wecom_base.endswith(WECOM_OFFICIAL)

    @property
    def proxy_headers(self) -> dict:
        if not self.proxy_mode:
            return {}
        if not self.proxy_token:
            raise ValueError("WECOM_BASE_URL 指向自建出口，但 WECOM_PROXY_TOKEN 为空"
                             "（服务器：cat /opt/nginx/wecom-api.token）")
        return {"X-Proxy-Token": self.proxy_token}

    @staticmethod
    def _format_key(key: str) -> str:
        """Secret 里常带引号 / 字面量 \\n / 多余头尾，统一整理成合法 PEM。"""
        key = key.replace("PrivateKey: ", "").strip().strip('"').strip("'").replace("\\n", "\n")
        m = re.search(r"-----BEGIN PRIVATE KEY-----(.*?)-----END PRIVATE KEY-----", key, re.S)
        body = re.sub(r"[^a-zA-Z0-9+/=]", "", m.group(1) if m else key)
        if len(body) < 60:
            raise ValueError("QWEATHER_PRIVATE_KEY 不是有效的 PEM 私钥")
        return f"-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\n"


# ================= 企业微信 =================
HINT = {
    "token_missing": "（请求头 X-Proxy-Token 没送到：检查头名拼写、值是否为空）",
    "token_mismatch": "（令牌与服务器不一致：检查是否 48 位、是否带换行）",
}


def new_session(cfg: Config) -> requests.Session:
    """复用连接；令牌放默认头，重试和重定向都不会把它弄丢。"""
    sess = requests.Session()
    sess.headers.update({"User-Agent": "qingdao-weather/1.0", **cfg.proxy_headers})
    return sess


def _call(sess, method: str, url: str, action: str, retries: int = 2, **kw):
    """只对网络异常和 5xx 重试；4xx（含令牌 403）立刻返回，重试没意义。"""
    kw.setdefault("timeout", (CONNECT_TIMEOUT, TIMEOUT))
    last = None
    for attempt in range(1, retries + 1):
        try:
            resp = sess.request(method, url, **kw)
        except requests.RequestException as exc:
            last = f"网络异常：{exc}"
        else:
            if resp.status_code < 500:
                return resp
            last = f"HTTP {resp.status_code}：{resp.text[:200]}"
        if attempt < retries:
            time.sleep(2)
    raise RuntimeError(f"{action}失败（重试 {retries} 次）：{last}")


def _gate(resp) -> str:
    """被自己的网关拦下时返回原因，否则空串。"""
    gate = resp.headers.get("X-Proxy-Gate") or ""
    return f"{gate}{HINT.get(gate, '')}" if gate else ""


def _json(resp, action: str):
    """企微 HTTP 200 也可能是失败，统一看 errcode。"""
    if (bad := _gate(resp)):
        raise RuntimeError(f"{action}被 API 出口拒绝：{bad}")
    try:
        body = resp.json()
    except ValueError:
        raise RuntimeError(f"{action}返回非 JSON（HTTP {resp.status_code}）：{resp.text[:300]}")
    if body.get("errcode") != 0:
        raise RuntimeError(f"{action}失败：errcode={body.get('errcode')} errmsg={body.get('errmsg')}")
    return body


def preflight(cfg: Config, sess) -> None:
    """出口令牌预检：不碰腾讯、不耗配额。老网关没这个端点（404）就跳过。"""
    if not cfg.proxy_mode:
        return
    resp = _call(sess, "GET", f"{cfg.wecom_base}/wecom/gateway-check", "出口自检", retries=1)
    if resp.status_code == 404:
        return
    if (bad := _gate(resp)):
        raise RuntimeError(f"出口自检未通过：{bad}")
    if resp.status_code != 200:
        raise RuntimeError(f"出口自检未通过：HTTP {resp.status_code} {resp.text[:200]}")
    print("✅ 出口令牌自检通过", flush=True)


def get_wecom_token(cfg: Config, sess) -> str:
    resp = _call(sess, "GET", f"{cfg.wecom_base}/cgi-bin/gettoken", "获取企业微信 Token",
                 params={"corpid": cfg.corpid, "corpsecret": cfg.corpsecret})
    token = _json(resp, "获取企业微信 Token").get("access_token")
    if not token:
        raise RuntimeError("获取企业微信 Token 失败：返回体里没有 access_token")
    return token


def send_text(cfg: Config, sess, token: str, content: str) -> None:
    resp = _call(sess, "POST", f"{cfg.wecom_base}/cgi-bin/message/send", "发送文本",
                 params={"access_token": token},
                 json={"touser": cfg.touser, "msgtype": "text",
                       "agentid": cfg.agentid, "text": {"content": content}})
    _json(resp, "发送文本")


def send_image(cfg: Config, sess, token: str, image: io.BytesIO) -> None:
    image.seek(0)                          # 指针停在末尾会传 0 字节，企微报 40004
    resp = _call(sess, "POST", f"{cfg.wecom_base}/cgi-bin/media/upload", "上传图片",
                 params={"access_token": token, "type": "image"},
                 files={"media": ("weather.png", image, "image/png")},
                 timeout=(CONNECT_TIMEOUT, 30))
    media_id = _json(resp, "上传图片").get("media_id")
    if not media_id:
        raise RuntimeError("上传图片失败：返回体里没有 media_id")

    resp = _call(sess, "POST", f"{cfg.wecom_base}/cgi-bin/message/send", "发送图片",
                 params={"access_token": token},
                 json={"touser": cfg.touser, "msgtype": "image",
                       "agentid": cfg.agentid, "image": {"media_id": media_id}})
    _json(resp, "发送图片")


# ================= 和风天气 =================
def make_token(cfg: Config) -> str:
    now = int(time.time())
    payload = {"iss": cfg.developer_id, "sub": cfg.project_id, "iat": now - 30, "exp": now + 900}
    token = jwt.encode(payload, cfg.private_key, algorithm="EdDSA", headers={"kid": cfg.key_id})
    return token.decode() if isinstance(token, bytes) else token


def _api_get(cfg: Config, path: str, params: dict, label: str):
    """4xx 直接抛（重试没用），401 附带排查清单。"""
    url = f"https://{cfg.api_host}{path}"
    headers = {"Authorization": f"Bearer {make_token(cfg)}"}
    last = None
    for attempt in (1, 2):
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=TIMEOUT)
        except requests.RequestException as exc:
            last = f"网络异常：{exc}"
        else:
            if resp.status_code == 401:
                raise RuntimeError(f"{label}认证失败 401：依次检查 ①QWEATHER_DEVELOPER_ID "
                                   "②QWEATHER_API_HOST 是否为控制台专属域名 ③公钥是否与私钥配对 "
                                   "④runner 时间是否准确")
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    raise RuntimeError(f"{label}返回非 JSON：{resp.text[:300]}")
            last = f"HTTP {resp.status_code}：{resp.text[:300]}"
            if resp.status_code < 500:
                break
        if attempt == 1:
            time.sleep(2)
    raise RuntimeError(f"{label}请求失败：{last}")


def fetch_weather_data(cfg: Config):
    # localTime=true：否则时间字段是 UTC，按日期切「明天」会偏 8 小时
    daily = _api_get(cfg, f"/weather/v1/daily/{LAT}/{LON}", {"days": 2, "localTime": "true"}, "每日预报")
    hourly = _api_get(cfg, f"/weather/v1/hourly/{LAT}/{LON}", {"hours": 72, "localTime": "true"}, "逐小时预报")
    return daily, hourly


def fetch_alerts(cfg: Config) -> list:
    """预警是加分项：接口异常就当没有，不影响出图。"""
    try:
        body = _api_get(cfg, f"/weatheralert/v1/current/{LAT}/{LON}",
                        {"localTime": "true", "lang": "zh"}, "天气预警")
    except Exception as exc:
        print(f"⚠️ 预警查询失败（按无预警处理）：{exc}", file=sys.stderr)
        return []
    if not isinstance(body, dict):
        return []
    out = []
    for a in body.get("alerts") or []:
        code = str((a.get("messageType") or {}).get("code") or "").lower()
        text = f"{a.get('headline') or ''}{a.get('description') or ''}"
        if code == "cancel" or "解除" in text:      # 已取消 / 已解除的不算
            continue
        out.append(a)
    return out


def alert_line(alerts: list) -> str:
    """取最重要的一两条拼成「大风蓝色预警、寒潮黄色预警」。

    同一场天气和风会同时挂「大风」和「海上大风」，照直拼会重复又占满一行，
    所以同色且名字互相包含的只留更具体的那个。
    """
    if not alerts:
        return ""

    def key(a):
        code = str((a.get("color") or {}).get("code") or "").lower()
        name = str((a.get("eventType") or {}).get("name") or "").strip()
        return -ALERT_RANK.get(code, 0), -len(name)     # 等级高的在前，同级优先更具体

    labels, picked = [], []
    for a in sorted(alerts, key=key):
        name = str((a.get("eventType") or {}).get("name") or "").strip()
        color = ALERT_COLOR_CN.get(str((a.get("color") or {}).get("code") or "").lower(), "")
        if any(name and color == c and (name in n or n in name) for n, c in picked):
            continue
        picked.append((name, color))
        labels.append(f"{name}{color}预警" if name else str(a.get("headline") or "天气预警")[:20])
        if len(labels) == 2:
            break
    return "、".join(labels)


def _extract_day(day: dict) -> dict:
    part = day.get("daytime") or {}
    wind = part.get("wind") or {}
    compass = str((wind.get("direction") or {}).get("compass") or "").lower()
    scale = _val(wind.get("scale"))
    return {
        "tmax": _num(day.get("temperatureMax")),
        "tmin": _num(day.get("temperatureMin")),
        "hum": _pct(part.get("humidity")),
        "code": str((part.get("condition") or {}).get("code") or "999"),
        "text": (part.get("condition") or {}).get("text") or "",
        "wind_dir": COMPASS_CN.get(compass, ""),
        "wind_scale": f"{scale}级" if scale not in (None, "") else "",
    }


def parse_data(daily: dict, hourly: dict) -> dict:
    days = daily.get("days") or []
    if len(days) < 2:
        raise ValueError(f"每日预报不足 2 天（实际 {len(days)} 天）")
    today_date = str(days[0].get("forecastStartTime") or "")[:10]
    tomorrow_date = str(days[1].get("forecastStartTime") or "")[:10]
    if not (today_date and tomorrow_date):
        raise ValueError("每日预报缺少 forecastStartTime，无法定位今日/明日")

    points = []
    for h in hourly.get("hours") or []:
        ts = str(h.get("forecastTime") or "")       # 逐小时用的是 forecastTime
        if not ts.startswith(tomorrow_date):
            continue
        try:
            hour = int(ts[11:13])
        except ValueError:
            continue
        points.append((hour, _num(h.get("temperature")), _pct(h.get("humidity"))))
    points.sort()

    return {"today": _extract_day(days[0]), "tomorrow": _extract_day(days[1]),
            "today_date": today_date, "tomorrow_date": tomorrow_date,
            "hours": [p[0] for p in points], "temps": [p[1] for p in points],
            "hums": [p[2] for p in points], "alert": ""}


def summarize(fc: dict) -> dict:
    """文案与卡片共用同一套结论，避免两处各算一遍说法不一致。"""
    t, m = fc["today"], fc["tomorrow"]
    diff = ((m["tmax"] + m["tmin"]) - (t["tmax"] + t["tmin"])) / 2
    trend = "气温和今天一样" if abs(diff) < 0.3 else ("比今天热" if diff > 0 else "比今天冷")
    return {
        "diff": diff, "trend": trend,
        "wind": f"{m['wind_dir']}风 {m['wind_scale']}".strip() if m["wind_dir"] else "风向未知",
        "hum": "—" if m["hum"] is None else f"{m['hum']:.0f}%",
        "advice": "注意添衣" if diff < -1.5 else ("适当减衣" if diff > 1.5 else ""),
        "alert": fc.get("alert") or "",
    }


# ================= 天气图标 =================
def _draw_icon(ax, code: str, cx: float, cy: float, sx: float, sy: float):
    """文字块是 0~10 坐标但不是等比，直接画圆会变椭圆；按英寸换算回数据坐标。"""
    def xy(u, v):
        return cx + u / sx, cy + v / sy

    def disc(u, v, r, color):
        ax.add_patch(Ellipse(xy(u, v), 2 * r / sx, 2 * r / sy, color=color, zorder=3))

    def band(u1, v1, u2, v2, color, lw):
        p1, p2 = xy(u1, v1), xy(u2, v2)
        ax.plot([p1[0], p2[0]], [p1[1], p2[1]], color=color, linewidth=lw,
                solid_capstyle="round", zorder=3)

    def box(u, v, w, h, color):
        x0, y0 = xy(u - w / 2, v - h / 2)
        ax.add_patch(Rectangle((x0, y0), w / sx, h / sy, color=color, zorder=3))

    def cloud(u, v):
        """三个圆坐同一条底边，再用矩形补齐，避免凸出碎块。"""
        y0 = v - 0.20
        box(u, y0 + 0.15, 1.24, 0.30, C_CLOUD)
        disc(u - 0.32, y0 + 0.30, 0.26, C_CLOUD)
        disc(u, y0 + 0.40, 0.34, C_CLOUD)
        disc(u + 0.36, y0 + 0.28, 0.24, C_CLOUD)

    def rays(u, v, r0, r1, step, lw):
        for ang in range(0, 360, step):
            rad = math.radians(ang)
            dx, dy = math.cos(rad), math.sin(rad)
            band(u + r0 * dx, v + r0 * dy, u + r1 * dx, v + r1 * dy, C_SUN, lw)

    if code.startswith("5"):                                # 雾 / 霾
        for dv in (0.22, 0.0, -0.22):
            band(-0.55, dv, 0.55, dv, C_FOG, 5)
    elif code.startswith("4"):                              # 雪
        cloud(0, 0.30)
        for du in (-0.34, 0.0, 0.34):
            p = xy(du, -0.28)
            ax.plot(p[0], p[1], marker="*", markersize=14, color=C_SNOW, zorder=3)
    elif code.startswith("3"):                              # 雨
        cloud(0, 0.30)
        for du in (-0.34, 0.0, 0.34):
            band(du + 0.05, -0.02, du - 0.10, -0.40, C_RAIN, 3.5)
    elif code in {"104", "150", "151", "152", "153"}:       # 阴
        cloud(0, 0.05)
    elif code in {"101", "102", "103"}:                     # 多云：太阳露一角
        disc(-0.26, 0.30, 0.26, C_SUN)
        rays(-0.26, 0.30, 0.40, 0.52, 45, 2)
        cloud(0.16, -0.05)
    else:                                                   # 晴（未知码也按晴处理）
        disc(0, 0, 0.45, C_SUN)
        rays(0, 0, 0.60, 0.80, 45, 2.5)


# ================= 图文卡片 =================
def render_card(fc: dict):
    """文案 + 走势图合成一张 PNG；温湿度都不足两个点时返回 None。"""
    s = summarize(fc)
    hours = fc["hours"]
    temps = [float(x) for x in fc["temps"]]
    hums = [None if h is None else float(h) for h in fc["hums"]]
    good_hum = [h for h in hums if h is not None]
    has_t, has_h = len(temps) >= 2, len(good_hum) >= 2
    if not has_t and not has_h:
        return None

    plt.rcParams["font.sans-serif"] = FONT_STACK
    plt.rcParams["axes.unicode_minus"] = False

    kinds = [k for k, ok in (("t", has_t), ("h", has_h)) if ok]
    # 文字块占比：两张曲线给 2.30，只剩一张收回 1.95，否则字块吃掉半张图
    ratios = [2.30 if len(kinds) == 2 else 1.95] + [1.5 if k == "t" else 1.25 for k in kinds]
    fig_w, fig_h = 8, 2.9 + 2.4 * (len(ratios) - 1)
    fig = plt.figure(figsize=(fig_w, fig_h), dpi=110)
    gs = fig.add_gridspec(len(ratios), 1, height_ratios=ratios, hspace=0.28,
                          left=0.11, right=0.97, top=0.97, bottom=0.09)

    # ---------- 文字块 ----------
    ax0 = fig.add_subplot(gs[0])
    ax0.set_xlim(0, 10)
    ax0.set_ylim(0, 10)
    ax0.axis("off")
    pos = ax0.get_position()               # 每数据单位多少英寸：只能问画布要真实尺寸
    sx, sy = pos.width * fig_w / 10.0, pos.height * fig_h / 10.0
    m, t = fc["tomorrow"], fc["today"]

    _draw_icon(ax0, m["code"], cx=0.99, cy=4.0, sx=sx, sy=sy)

    ax0.text(0, 9.9, f"【{CITY_NAME}明日】{s['trend']}", fontsize=26, color=C_TITLE,
             ha="left", va="top")
    for y, line in ((6.90, m["text"] or "未知"),
                    (5.25, f"明日 {m['tmax']:.1f} / {m['tmin']:.1f}℃"),
                    (3.60, f"今日 {t['tmax']:.1f} / {t['tmin']:.1f}℃ ｜ 较今日 {s['diff']:+.1f}℃"),
                    (1.95, f"平均湿度 {s['hum']} ｜ {s['wind']}")):
        ax0.text(2.35, y, line, fontsize=19, color=C_TEXT, ha="left", va="center")

    # 预警用 ▲ 不用 ⚠️：文泉驿正黑没有 emoji 字形，会渲染成豆腐块压住后面的字
    trail = s["alert"] or s["advice"]
    if s["alert"] and s["advice"] and "、" not in s["alert"]:
        trail = f"{s['alert']} ｜ {s['advice']}"      # 两条预警并列时太长，就不再拼提示
    if trail and s["alert"]:
        ax0.text(2.35, 0.55, f"▲ {trail}", fontsize=19, color=C_ALERT, ha="left", va="center",
                 fontweight="bold", path_effects=[pe.withStroke(linewidth=0.6, foreground=C_ALERT)])
    elif trail:
        ax0.text(2.35, 0.55, trail, fontsize=19, color=C_WARN, ha="left", va="center")

    # ---------- 走势图 ----------
    charts = []
    if has_t:
        ax = fig.add_subplot(gs[1])
        ax.plot(hours, temps, marker="o", color="#FF7F50", linewidth=2, markersize=4)
        ax.fill_between(hours, temps, min(temps) - 2, alpha=0.18, color="#FF7F50")
        ax.set_ylim(min(temps) - 2, max(temps) + 2)
        ax.set_ylabel("温度 (℃)", fontsize=14)
        ax.grid(True, linestyle="--", alpha=0.5)
        charts.append(ax)
    if has_h:
        lo, hi = max(min(good_hum) - 5, 0), min(max(good_hum) + 5, 100)
        hum_plot = [float("nan") if h is None else h for h in hums]   # 缺测点留空，别拿 None 喂 mpl
        ax = fig.add_subplot(gs[len(charts) + 1])
        ax.plot(hours, hum_plot, marker="s", color=C_RAIN, linewidth=2, markersize=4)
        ax.fill_between(hours, hum_plot, lo, alpha=0.18, color=C_RAIN)
        ax.set_ylim(lo, hi)
        ax.set_ylabel("湿度 (%)", fontsize=14)
        ax.grid(True, linestyle="--", alpha=0.5)
        charts.append(ax)

    # 两张图共用同一套小时刻度，只有最后一张显示标签
    step = 3 if len(hours) > 8 else 1
    ticks = [h for h in hours if h % step == 0] or hours[::max(1, len(hours) // 6)]
    for ax in charts:
        ax.set_xticks(ticks)
    for ax in charts[:-1]:
        ax.tick_params(labelbottom=False)
    charts[-1].set_xticklabels([f"{h}:00" for h in ticks])
    charts[-1].set_xlabel(f"{fc['tomorrow_date']}（小时）", fontsize=13, color=C_TEXT)

    fig.text(0.975, 0.020, f"出图 {fc['today_date']}", ha="right", va="bottom",
             fontsize=11, color="0.55")

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110, bbox_inches="tight", pad_inches=0.25)
    plt.close(fig)
    buf.seek(0)
    return buf


# ================= 纯文字兜底 =================
def build_message(fc: dict) -> str:
    s = summarize(fc)
    t, m = fc["today"], fc["tomorrow"]
    lines = [f"【{CITY_NAME}明日】{s['trend']}", m["text"] or "未知",
             f"今日：{t['tmax']:.1f} / {t['tmin']:.1f}℃",
             f"明日：{m['tmax']:.1f} / {m['tmin']:.1f}℃",
             f"日平均气温变化：{s['diff']:+.1f}℃",
             f"平均湿度：{s['hum']}", s["wind"]]
    if s["alert"]:
        lines.append(f"⚠️ {s['alert']}")
    if s["advice"]:
        lines.append(f"👉 {s['advice']}（较今日 {s['diff']:+.1f}℃）")
    return "\n".join(lines)


# ================= 主流程 =================
def main(cfg: Config) -> None:
    sess = new_session(cfg)
    mode = f"自建出口，令牌 {len(cfg.proxy_token)} 位" if cfg.proxy_mode else "直连腾讯"
    print(f"🔗 企业微信入口：{cfg.wecom_base}（{mode}）", flush=True)

    preflight(cfg, sess)

    print("⏳ 获取天气数据...", flush=True)
    fc = parse_data(*fetch_weather_data(cfg))
    print(f"逐小时数据点：{len(fc['temps'])} 个（{fc['tomorrow_date']}）", flush=True)
    fc["alert"] = alert_line(fetch_alerts(cfg))
    if fc["alert"]:
        print(f"⚠️ 生效预警：{fc['alert']}", flush=True)

    token = get_wecom_token(cfg, sess)
    try:
        card = render_card(fc)
    except Exception as exc:
        print(f"⚠️ 绘图失败：{exc}", file=sys.stderr)
        card = None
    if card:
        print("⏳ 推送图片...", flush=True)
        send_image(cfg, sess, token, card)
    else:
        print("⚠️ 无法出图，退回纯文字推送", flush=True)
        send_text(cfg, sess, token, build_message(fc))
    print("✅ 推送完成", flush=True)


if __name__ == "__main__":
    try:
        main(Config())
    except Exception as exc:
        err = f"原因：{exc}"
        print(f"❌ 天气脚本运行失败\n{err}", file=sys.stderr)
        # 留给工作流的「失败推送」步骤统一发出，避免两条重复消息
        try:
            with open("/tmp/wx_reason.txt", "w", encoding="utf-8") as f:
                f.write(err)
        except OSError:
            pass
        sys.exit(1)
