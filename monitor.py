#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
酒店房态监控引擎（云端配置 + 多酒店 + 多入住日期）
====================================================
用途：定时抓取日本「予約番」(489ban.net) 等酒店预订页的房态，
      与上次快照对比，发现"新增可订房间"时推送到企业微信群机器人。

配置来源（优先级从高到低）：
  1) 云数据库 monitor_configs 表（网页配置面板保存的整份配置）——真正联动
  2) 本地 config.json（离线兜底）
只要网页保存配置，下一轮（默认 15 分钟）抓取自动使用新配置，无需改文件。

配置结构（多酒店）：
  {
    "global": { "page_timeout_ms":60000, "wait_ms":6000, "interval_minutes":15 },
    "hotels": [
      {
        "id": "suizantei",              # 唯一标识，用于分开存快照
        "hotel_name": "...", "base_url": "...", "locale": "ja-JP",
        "guests": {...}, "room_count":1, "guest_desc":"...",
        "meal_condition":0, "watch_room_types":[],
        "wecom_webhook": "...",          # 该酒店专属企微 webhook（可多家共用）
        "enabled": true,
        "stays": [ {"checkin":"2027-01-05","checkout":"2027-01-06"}, ... ]
      }, ...
    ]
  }
  兼容旧的单酒店扁平结构和旧 state.json。

运行模式：--probe 探测 / --once 单次 / 无参数 循环
依赖：pip install playwright beautifulsoup4 requests ; playwright install chromium
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
PROBE_HTML = BASE_DIR / "probe_page.html"
PROBE_TEXT = BASE_DIR / "probe_text.txt"
LOG_PATH = BASE_DIR / "monitor.log"

# 云服务公开配置（publishableKey 设计上可公开，写在前端网页里；endpoint 为应用保留域名）
CLOUD_ENDPOINT = os.environ.get("WB_CLOUD_ENDPOINT", "https://suizantei-room-watch-10715.app.workbuddy.host")
CLOUD_KEY = os.environ.get("WB_CLOUD_KEY", "wbpk_DGX0t6AE5vrMAG4cA6FeTx_7ke3GmHzDskkZj4lbNCH2r1ayj2wbKSR")


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# ---------------------------------------------------------------------------
# 配置：云端优先，本地兜底；统一规范成 (全局设置, 酒店列表)
# ---------------------------------------------------------------------------
def _fetch_cloud_config():
    """从云数据库读取网页保存的整份配置。成功返回 dict，失败返回 None。"""
    url = f"{CLOUD_ENDPOINT}/.cloud/database/rest/monitor_configs"
    params = {"select": "config_json", "config_key": "eq.current"}
    try:
        r = requests.get(url, params=params, headers={"x-wb-webapp-access-key": CLOUD_KEY}, timeout=25)
        if r.status_code != 200:
            log(f"云端配置读取返回 {r.status_code}，将回退本地配置")
            return None
        rows = r.json()
        if isinstance(rows, list) and rows and rows[0].get("config_json"):
            cfg = rows[0]["config_json"]
            if isinstance(cfg, dict):
                return cfg
        log("云端暂无配置，将回退本地配置")
    except Exception as e:
        log(f"云端配置读取失败（{e}），将回退本地配置")
    return None


def load_config():
    cfg = _fetch_cloud_config()
    source = "云端"
    if cfg is None:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        source = "本地"

    # webhook 统一从环境变量读取（GitHub Secrets / 本地环境变量），彻底不落明文。
    # 无论配置来自云端还是本地，只要环境变量存在，就覆盖所有酒店的 webhook。
    env_webhook = os.environ.get("WECOM_WEBHOOK", "").strip()
    if env_webhook:
        cfg["wecom_webhook"] = env_webhook
        for h in cfg.get("hotels", []) if isinstance(cfg.get("hotels"), list) else []:
            if isinstance(h, dict):
                h["wecom_webhook"] = env_webhook
        log("webhook 已从环境变量载入（Secret）")
    nh = len(cfg.get("hotels", [])) if isinstance(cfg.get("hotels", []), list) else 1
    log(f"配置来源：{source}（{nh} 家酒店）")
    return cfg


def normalize_config(cfg):
    """返回 (global_cfg, [hotel_cfg, ...])。兼容多酒店新结构与旧单酒店结构。"""
    defaults = {"page_timeout_ms": 60000, "wait_ms": 6000, "interval_minutes": 15}
    if isinstance(cfg.get("hotels"), list) and cfg["hotels"]:
        g = dict(defaults)
        g.update(cfg.get("global", {}) or {})
        hotels = []
        for h in cfg["hotels"]:
            if not isinstance(h, dict) or not h.get("enabled", True):
                continue
            merged = dict(g)
            merged.update(h)
            hotels.append(merged)
        return g, hotels
    # 旧单酒店扁平结构
    g = dict(defaults)
    g.update(cfg)
    return g, [dict(cfg)]


def get_stays(hotel):
    """返回 [(checkin, checkout), ...]；兼容 stays 数组与旧单日期字段。"""
    stays = hotel.get("stays")
    if isinstance(stays, list) and stays:
        return [(s["checkin"], s["checkout"]) for s in stays if s.get("checkin") and s.get("checkout")]
    if hotel.get("checkin") and hotel.get("checkout"):
        return [(hotel["checkin"], hotel["checkout"])]
    return []


def hotel_id(hotel):
    return str(hotel.get("id") or hotel.get("hotel_name") or "default")


def detect_provider(cfg):
    """按预订系统域名自动识别参数与解析规则；也可用 cfg['provider'] 显式覆盖。"""
    explicit = str(cfg.get("provider", "")).strip().lower()
    if explicit:
        return explicit
    base = str(cfg.get("base_url", ""))
    if "hpdsp.net" in base:
        return "hpdsp"
    return "489ban"


def _build_hpdsp_url(cfg, checkin, checkout):
    """hpdsp.net（如ワイズホテル旭川駅前）使用 stayYear/stayMonth/stayDay 等参数。"""
    parts = urlsplit(cfg["base_url"])
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    guests = cfg.get("guests", {})
    adult = 0
    children = 0
    for val in guests.values() if isinstance(guests, dict) else []:
        if not isinstance(val, dict):
            continue
        adult += int(val.get("adult", 0) or 0)
        children += int(val.get("children", 0) or 0)
    year, month, day = [int(x) for x in checkin.split("-")]
    nights = (datetime.strptime(checkout, "%Y-%m-%d") - datetime.strptime(checkin, "%Y-%m-%d")).days
    params.update({
        "screenId": "HWW3101",
        "processId": "",
        "adultNum": str(adult),
        "child1Num": str(children) if children > 0 else "",
        "child2Num": "",
        "child3Num": "",
        "child4Num": "",
        "child5Num": "",
        "roomCrack": "200000",
        "stayYear": str(year),
        "stayMonth": str(month),
        "stayDay": str(day),
        "dateUndecided": "0",
        "stayCount": str(nights),
        "pageNum": "1",
        "roomSingle": "1",
        "roomTwin": "1",
        "roomCount": str(cfg.get("room_count", 1)),
    })
    # 避免配置里残留 489ban 参数干扰新系统。
    for key in ["checkout", "date", "meal_condition", "searchTagMode", "priceMin", "priceMax"]:
        params.pop(key, None)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), ""))


def build_url(cfg, checkin=None, checkout=None):
    """根据预订系统自动拼出搜索 URL。"""
    checkin = checkin or cfg["checkin"]
    checkout = checkout or cfg["checkout"]
    if detect_provider(cfg) == "hpdsp":
        return _build_hpdsp_url(cfg, checkin, checkout)
    guests = cfg.get("guests", {})
    parts = []
    for key, val in guests.items():
        if "adult" in val:
            parts.append(f"guests%5B{key}%5D%5Badult%5D={val['adult']}")
        if "children" in val:
            parts.append(f"guests%5B{key}%5D%5Bchildren%5D={val['children']}")
    guest_qs = "&".join(parts)
    return (
        f"{cfg['base_url']}?checkout={checkout}&date={checkin}"
        f"&roomCount={cfg.get('room_count', 1)}&{guest_qs}"
        f"&meal_condition={cfg.get('meal_condition', 0)}"
        f"&searchTagMode=0&priceMin=0&priceMax=99999999"
    )


# ---------------------------------------------------------------------------
# 抓取：用 Playwright 打开页面，拿到渲染后的 HTML 和纯文本
# ---------------------------------------------------------------------------
def fetch_page(url, cfg):
    from playwright.sync_api import sync_playwright

    html = ""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale=cfg.get("locale", "ja-JP"),
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(HTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()
        log(f"打开页面：{url}")
        page.goto(url, wait_until="domcontentloaded", timeout=cfg.get("page_timeout_ms", 60000))
        page.wait_for_timeout(cfg.get("wait_ms", 5000))
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        html = page.content()
        for sel in cfg.get("click_selectors_before_read", []):
            try:
                page.click(sel, timeout=5000)
                page.wait_for_timeout(cfg.get("wait_ms", 5000))
                html = page.content()
                log(f"已点击：{sel}")
            except Exception as e:
                log(f"点击失败（可忽略）：{sel} -> {e}")
        browser.close()
    return html


def html_to_text(html):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text(separator="\n")
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


# ---------------------------------------------------------------------------
# 解析：从 HTML 里提取房型卡片（已按 489ban 真实 DOM 校准）
# ---------------------------------------------------------------------------
PRICE_RE = re.compile(r"[¥￥]?\s*([0-9][0-9,]{2,})\s*(?:円|jen|JPY)?")
UNAVAILABLE_WORDS = ["満室", "完売", "予約受付終了", "在庫なし", "sold out", " unavailable"]
AVAILABLE_WORDS = ["予約する", "空室", "予約へ", "在庫あり", "○", "available", " BOOK"]


def _date_status(day_div, target_date):
    """解析某个房型日历中目标日期那一格：返回 (是否可订, 当日价格, 房间数)。"""
    if day_div is None:
        return False, None, None
    link = day_div.select_one("a.calendar-date")
    if link is None:
        return False, None, None
    price_node = day_div.select_one(".calendar_price")
    price = None
    if price_node:
        m = PRICE_RE.search(price_node.get_text(" ", strip=True))
        if m:
            price = int(m.group(1).replace(",", ""))
    text = day_div.get_text(" ", strip=True)
    rooms_m = re.search(r"([0-9]+)\s*室", text)
    rooms = int(rooms_m.group(1)) if rooms_m else None
    return True, price, rooms


def extract_plans_hpdsp(html, cfg, checkin=None, checkout=None):
    """解析 hpdsp.net 方案列表：.plan_list=方案卡，.plan_list-detail_link=可订房型。"""
    soup = BeautifulSoup(html, "html.parser")
    target = checkin or cfg.get("checkin", "")
    checkout = checkout or cfg.get("checkout", "")
    plans = []
    page_text = soup.get_text(" ", strip=True)
    no_plan_words = [
        "設定された条件でご利用できるプランがないか、予約受付を停止中",
        "ご利用できるプランがないか、予約受付を停止中",
        "プランがございません",
    ]
    if soup.select_one(".plan_list-not_founded") or any(w in page_text for w in no_plan_words):
        log(f"[{target}] 目标日期当前无可订方案（页面明示无房/暂停预约，属正常）")
        return plans

    cards = soup.select(".plan_list")
    if not cards:
        log(f"[{target}] 未找到 hpdsp .plan_list 方案卡片，且页面无非房提示——页面结构可能已变，请复核")
        return plans

    for card in cards:
        head = card.select_one(".plan_list-head")
        title = card.select_one(".plan_list-title")
        plan_name = head.get_text(" ", strip=True) if head else ""
        title_text = title.get_text(" ", strip=True) if title else ""
        links = card.select(".plan_list-detail_link")
        prices = card.select(".plan_list-price")
        for idx, link in enumerate(links):
            link_text = link.get_text(" ", strip=True)
            # 链接文本形如「ツイン ★ツインルーム... 大人１名 ...」；截到人数前作为房型名。
            room_name = re.split(r"大人\s*[０-９0-9]+\s*名", link_text)[0].strip()
            if not room_name:
                room_name = title_text
            price_node = prices[idx] if idx < len(prices) else (prices[0] if prices else None)
            price_text = price_node.get_text(" ", strip=True) if price_node else link_text
            price = None
            m = re.search(r"大人\s*[０-９0-9]+\s*名.*?[¥￥]\s*([0-9][0-9,]*)", price_text)
            if not m:
                m = re.search(r"[¥￥]\s*([0-9][0-9,]*)", price_text)
            if m:
                price = int(m.group(1).replace(",", ""))
            rooms_m = re.search(r"あと\s*([0-9]+)\s*部屋", price_text)
            rooms = int(rooms_m.group(1)) if rooms_m else None
            bookable = bool(link.get("href")) and "予約へ進む" in card.get_text(" ", strip=True)
            full_name = f"{plan_name} ｜ {room_name}" if plan_name else room_name
            raw_bits = [full_name]
            if rooms is not None:
                raw_bits.append(f"剩{rooms}室")
            raw = " | ".join(raw_bits)
            plans.append({
                "name": full_name,
                "price": price,
                "status": "可订" if bookable else "满室/不可订",
                "restrictions": [],
                "rooms": rooms,
                "date": target,
                "checkout": checkout,
                "raw": raw,
            })
    return plans


def extract_plans(html, cfg, checkin=None, checkout=None):
    """
    489ban: section.plan-list=套餐 / h2.webc_box_head=套餐名 / dl.planRoom_*=房型。
    hpdsp: .plan_list=方案卡 / .plan_list-detail_link=可订房型。
    """
    if detect_provider(cfg) == "hpdsp":
        return extract_plans_hpdsp(html, cfg, checkin, checkout)
    soup = BeautifulSoup(html, "html.parser")
    target = checkin or cfg.get("checkin", "")
    checkout = checkout or cfg.get("checkout", "")
    plans = []
    date_missing_logged = False

    plan_sections = soup.select(".plan-list")
    if not plan_sections:
        page_text = soup.get_text(" ", strip=True)
        if "プランがございません" in page_text or "ご予約いただけるプランがございません" in page_text:
            log(f"[{target}] 目标日期当前无可订方案（页面明示满室/无房，属正常）")
        else:
            log(f"[{target}] 未找到 .plan-list 套餐区块，且页面无非房提示——页面结构可能已变，请复核")
        return plans

    for sec in plan_sections:
        head = sec.select_one("h2.webc_box_head, .webc_box_head")
        plan_name = head.get_text(" ", strip=True) if head else ""
        restrictions = []
        for dl in sec.select(".webc_detail dl")[:6]:
            dt = dl.find("dt")
            dd = dl.find("dd")
            if dt and dd:
                k = dt.get_text(" ", strip=True)
                v = dd.get_text(" ", strip=True)
                if k and v and len(v) < 40:
                    restrictions.append(f"{k}:{v}")

        for room in sec.select("dl.plan_room, [class*=planRoom_]"):
            name_node = room.select("dt > span")
            room_name = name_node[0].get_text(" ", strip=True) if name_node else room.get_text(" ", strip=True)[:60]
            cal = room.select_one(".weeklyCalendar")
            if cal is None:
                continue
            day_div = cal.select_one(f"div.date_{target}")
            if day_div is None and not date_missing_logged:
                cal_dates = sorted({c.split("date_", 1)[1] for d in cal.select("[class*=date_]") for c in d.get("class", []) if c.startswith("date_")})
                rng = f"{cal_dates[0]} ~ {cal_dates[-1]}" if cal_dates else "空"
                log(f"[{target}] 警告：目标日期不在页面日历范围内（日历可见 {rng}），无法判断房态，请确认该日期是否开放预订")
                date_missing_logged = True
                continue
            bookable, price, rooms = _date_status(day_div, target)

            full_name = f"{plan_name} ｜ {room_name}" if plan_name else room_name
            raw_bits = [full_name]
            if rooms:
                raw_bits.append(f"剩{rooms}室")
            raw_bits += restrictions
            raw = " | ".join(raw_bits)

            plans.append({
                "name": full_name,
                "price": price,
                "status": "可订" if bookable else "满室/不可订",
                "restrictions": restrictions,
                "rooms": rooms,
                "date": target,
                "checkout": checkout,
                "raw": raw,
            })

    return plans


def match_watch(plan, cfg):
    """房型多选过滤：watch_room_types 为空表示全部关注。"""
    watch = cfg.get("watch_room_types", [])
    if not watch:
        return True
    text = plan["raw"].lower()
    return any(w.lower() in text for w in watch)


# ---------------------------------------------------------------------------
# 对比：找出"新增可订"的房间
# ---------------------------------------------------------------------------
def find_new(plans, prev_state, cfg):
    new_items = []
    cur_keys = set()
    for plan in plans:
        key = plan["name"]
        cur_keys.add(key)
        is_bookable = plan["status"] == "可订"
        if not is_bookable or not match_watch(plan, cfg):
            continue
        if key not in prev_state or prev_state[key].get("status") != "可订":
            new_items.append(plan)
    return new_items, cur_keys


# ---------------------------------------------------------------------------
# 推送：企业微信群机器人（按 webhook 分组，每酒店每日期一行汇总）
# ---------------------------------------------------------------------------
def push_wecom(new_items, cfg):
    # 按 webhook -> (酒店名, 入住, 离店) 汇总数量与最低价
    by_webhook = {}
    fallback_webhook = cfg.get("wecom_webhook", "")
    for it in new_items:
        wh = it.get("_webhook") or fallback_webhook
        hname = it.get("_hotel_name") or cfg.get("hotel_name", "酒店")
        d = it.get("date", "")
        c = it.get("checkout", "")
        g = by_webhook.setdefault(wh, {}).setdefault((hname, d, c), {"count": 0, "min_price": None})
        g["count"] += 1
        p = it.get("price")
        if p and (g["min_price"] is None or p < g["min_price"]):
            g["min_price"] = p

    ok = True
    for wh, groups in by_webhook.items():
        if not wh or "KEY" in wh:
            log("未配置有效的企业微信 Webhook，跳过推送（消息已在日志中打印）")
            ok = False
            continue
        lines = ["## 🏨 有房提醒", ""]
        for (hname, d, c), g in groups.items():
            price_txt = f"，最低 ¥{g['min_price']:,}/人" if g["min_price"] else ""
            date_txt = f"入住 **{d}** → 离店 **{c}**" if d else ""
            lines.append(f"✅ **{hname}**　{date_txt}：有房（新增 {g['count']} 个房型{price_txt}）")
        lines += ["", "请尽快查看预订。"]
        content = "\n".join(lines)
        payload = {"msgtype": "markdown", "markdown": {"content": content}}
        try:
            r = requests.post(wh, json=payload, timeout=15)
            log(f"企业微信推送返回：{r.status_code} {r.text[:160]}（{len(content.encode('utf-8'))} 字节）")
            if not (r.status_code == 200 and '"errcode":0' in r.text.replace(" ", "")):
                ok = False
        except Exception as e:
            log(f"企业微信推送失败：{e}")
            ok = False
    return ok


# ---------------------------------------------------------------------------
# 快照：按酒店 -> 日期 分组，兼容旧结构
# ---------------------------------------------------------------------------
def load_state():
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _legacy_to_hotels(state):
    """把旧 state 的顶层 stays/rooms 迁移到 hotels['default']。"""
    out = {}
    old_stays = state.get("stays") or {}
    old_rooms = state.get("rooms") or {}
    if old_stays:
        out["default"] = old_stays
    elif old_rooms:
        out["default"] = {"__legacy__": {"rooms": old_rooms}}
    return out


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def run_probe(cfg):
    g, hotels = normalize_config(cfg)
    if not hotels:
        log("没有启用的酒店，探测中止")
        return
    hotel = hotels[0]
    checkin, checkout = get_stays(hotel)[0]
    url = build_url(hotel, checkin, checkout)
    html = fetch_page(url, hotel)
    text = html_to_text(html)
    PROBE_HTML.write_text(html, encoding="utf-8")
    PROBE_TEXT.write_text(text, encoding="utf-8")
    log(f"探测完成：HTML {len(html)} 字节，纯文本 {len(text)} 字节")
    log(f"已保存：{PROBE_HTML}")
    log(f"已保存：{PROBE_TEXT}")
    plans = extract_plans(html, hotel, checkin, checkout)
    log(f"[{hotel.get('hotel_name')}] {checkin}→{checkout} 初步解析出 {len(plans)} 个候选房态：")
    for p in plans[:30]:
        log(f"  - [{p['status']}] {p['name']} | ¥{p['price']}")
    print("\n===== 页面纯文本（前 4000 字）=====")
    print(text[:4000])


def run_once(cfg):
    g, hotels = normalize_config(cfg)
    log(f"本轮共 {len(hotels)} 家酒店：" + (", ".join(h.get("hotel_name", "?") for h in hotels) or "无"))
    if not hotels:
        log("没有启用的酒店，跳过")
        return

    state = load_state()
    saved_hotels = state.get("hotels")
    if not isinstance(saved_hotels, dict):
        saved_hotels = _legacy_to_hotels(state)  # 兼容旧快照

    all_new = []
    new_state = {"updated_at": datetime.now().isoformat(), "hotels": dict(saved_hotels)}

    for hotel in hotels:
        hid = hotel_id(hotel)
        stays = get_stays(hotel)
        log(f"[{hotel.get('hotel_name', hid)}] 监控 {len(stays)} 个入住日期")
        prev_by_date = saved_hotels.get(hid, {})
        cur_by_date = {}
        for checkin, checkout in stays:
            # 单个日期抓取失败不能拖垮整轮：记录异常并跳过该日期，保留上次快照
            try:
                url = build_url(hotel, checkin, checkout)
                html = fetch_page(url, hotel)
                plans = extract_plans(html, hotel, checkin, checkout)
                log(f"[{hotel.get('hotel_name', hid)}] {checkin}→{checkout} 本次解析房态 {len(plans)} 条")

                prev_rooms = prev_by_date.get(checkin, {}).get("rooms", {})
                if hid == "default" and checkin == "__legacy__":
                    prev_rooms = prev_by_date.get("__legacy__", {}).get("rooms", {})
                new_items, cur_keys = find_new(plans, prev_rooms, hotel)
                for it in new_items:
                    it["date"] = checkin
                    it["checkout"] = checkout
                    it["_hotel_name"] = hotel.get("hotel_name", hid)
                    it["_webhook"] = hotel.get("wecom_webhook", "")
                all_new.extend(new_items)

                cur_by_date[checkin] = {
                    "checkout": checkout,
                    "rooms": {
                        p["name"]: {"status": p["status"], "price": p["price"], "seen_at": datetime.now().isoformat()}
                        for p in plans
                    },
                }
            except Exception as e:
                log(f"[{hotel.get('hotel_name', hid)}] {checkin}→{checkout} 抓取异常（已跳过该日期）：{type(e).__name__}: {e}")
                # 失败日期沿用上次快照，避免误判为"全部满室"导致下次重复推送
                if checkin in prev_by_date:
                    cur_by_date[checkin] = prev_by_date[checkin]
        if cur_by_date:
            new_state["hotels"][hid] = cur_by_date

    if all_new:
        log(f"发现 {len(all_new)} 个新增可订房间，准备推送")
        push_wecom(all_new, g)
    else:
        log("无新增可订房间")

    STATE_PATH.write_text(json.dumps(new_state, ensure_ascii=False, indent=2), encoding="utf-8")
    log("快照已更新")


def main():
    ap = argparse.ArgumentParser(description="酒店房态监控引擎")
    ap.add_argument("--probe", action="store_true", help="探测模式：抓页面并保存，用于校准")
    ap.add_argument("--once", action="store_true", help="单次抓取+对比+推送")
    args = ap.parse_args()

    cfg = load_config()
    if args.probe:
        run_probe(cfg)
    elif args.once:
        run_once(cfg)
    else:
        interval = normalize_config(cfg)[0].get("interval_minutes", 15)
        log(f"进入循环模式，每 {interval} 分钟检查一次。Ctrl+C 退出。")
        while True:
            try:
                run_once(cfg)
            except Exception as e:
                log(f"本轮异常：{e}")
            time.sleep(interval * 60)


if __name__ == "__main__":
    main()
