#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
酒店房态监控引擎（支持多入住日期）
==================================
用途：定时抓取日本「予約番」(489ban.net) 酒店预订页的房态，
      与上次快照对比，发现"新增可订房间"时推送到企业微信群机器人。

三种运行模式：
  --probe   探测模式：只打开页面、保存 HTML 和纯文本，不做对比/推送。
  --once    单次模式：抓一次 -> 对比 -> 有新房间则推送 -> 更新快照。
  (无参数)  循环模式：按 config.json 的 interval_minutes 周期执行 --once。

多日期：config.json 里用 stays 数组列出多组 {checkin, checkout}，
        程序依次抓取，每组独立存快照，推送时标明入住/离店日期。
        未配置 stays 时回退到旧的 checkin/checkout 单日期字段。

依赖安装：
  pip install playwright beautifulsoup4 requests
  playwright install chromium
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
PROBE_HTML = BASE_DIR / "probe_page.html"
PROBE_TEXT = BASE_DIR / "probe_text.txt"
LOG_PATH = BASE_DIR / "monitor.log"


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    # GitHub 版：webhook 从环境变量读取（存 GitHub Secrets，避免明文进仓库）
    env_webhook = os.environ.get("WECOM_WEBHOOK", "").strip()
    if env_webhook:
        cfg["wecom_webhook"] = env_webhook
    return cfg


def get_stays(cfg):
    """返回 [(checkin, checkout), ...]；兼容旧的单日期配置。"""
    stays = cfg.get("stays")
    if stays:
        return [(s["checkin"], s["checkout"]) for s in stays]
    return [(cfg["checkin"], cfg["checkout"])]


def build_url(cfg, checkin=None, checkout=None):
    """根据配置拼出搜索 URL。adult/children 等人数参数需按目标站实际字段填写。"""
    checkin = checkin or cfg["checkin"]
    checkout = checkout or cfg["checkout"]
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
        # 等动态房态加载
        page.wait_for_timeout(cfg.get("wait_ms", 5000))
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        html = page.content()
        # 若配置了"展开全部/搜索"按钮，尝试点击以触发房态加载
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
# 解析：从 HTML 里提取房型卡片。多策略，结果去重。
# ---------------------------------------------------------------------------
PRICE_RE = re.compile(r"[¥￥]?\s*([0-9][0-9,]{2,})\s*(?:円|jen|JPY)?")
UNAVAILABLE_WORDS = ["満室", "完売", "予約受付終了", "在庫なし", "sold out", " unavailable"]
AVAILABLE_WORDS = ["予約する", "空室", "予約へ", "在庫あり", "○", "available", " BOOK"]


def _date_status(day_div, target_date):
    """解析某个房型日历中目标日期那一格：返回 (是否可订, 当日价格, 房间数)。"""
    if day_div is None:
        return False, None, None
    # 有房的标志：存在 calendar-date 链接（无房时是 fa-xmark 叉号）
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


def extract_plans(html, cfg, checkin=None, checkout=None):
    """
    针对「予約番」(489ban) 页面结构的精确解析：
      section.plan-list     = 一个套餐(plan)
        h2.webc_box_head    = 套餐名
        dl.planRoom_XXX     = 该套餐下的一个房型
          .weeklyCalendar   = 该房型未来一周逐日房态/价格
        .webc_detail dl     = 预订限制(餐食/支付/宿泊期间等)
    只保留目标入住日(checkin)当天"可订"的房型，供新增对比使用。
    """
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
        # 套餐级预订限制（餐食、支付方式等）
        restrictions = []
        for dl in sec.select(".webc_detail dl")[:6]:
            dt = dl.find("dt")
            dd = dl.find("dd")
            if dt and dd:
                k = dt.get_text(" ", strip=True)
                v = dd.get_text(" ", strip=True)
                if k and v and len(v) < 40:
                    restrictions.append(f"{k}:{v}")

        # 遍历该套餐下的每个房型
        for room in sec.select("dl.plan_room, [class*=planRoom_]"):
            name_node = room.select("dt > span")
            room_name = name_node[0].get_text(" ", strip=True) if name_node else room.get_text(" ", strip=True)[:60]
            cal = room.select_one(".weeklyCalendar")
            if cal is None:
                continue
            # 定位目标日期那一格 div.date_YYYY-MM-DD
            day_div = cal.select_one(f"div.date_{target}")
            if day_div is None and not date_missing_logged:
                # 目标日期不在页面日历范围内（如日期太远）——必须显式提示，
                # 否则会被误当成"没房"，导致长期漏报。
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
# 推送：企业微信群机器人 Webhook
# ---------------------------------------------------------------------------
def _short(text, limit=42):
    """截短过长的房型名，避免单条消息超长。"""
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "…"


def _byte_len(s):
    return len(s.encode("utf-8"))


def push_wecom(new_items, cfg):
    webhook = cfg.get("wecom_webhook", "")
    if not webhook or "KEY" in webhook:
        log("未配置有效的企业微信 Webhook，跳过推送（消息已在日志中打印）")
        return False

    stays = get_stays(cfg)
    if len(stays) > 1:
        date_summary = "　|　".join(f"{a}→{b}" for a, b in stays)
        header = f"> 监控入住日：{date_summary}"
    else:
        header = f"> 入住 **{cfg['checkin']}** → 离店 **{cfg['checkout']}**"

    def item_line(it):
        price_txt = f"¥{it['price']:,}" if it["price"] else "价格见页面"
        rooms_txt = f"（剩{it['rooms']}室）" if it.get("rooms") else ""
        date = it.get("date", cfg["checkin"])
        checkout = it.get("checkout", cfg["checkout"])
        restr = "、".join(it["restrictions"]) if it["restrictions"] else "无特殊限制"
        return (
            f"- **{date}→{checkout}**　<font color=\"warning\">{price_txt}/人{rooms_txt}</font>\n"
            f"  {_short(it['name'])}\n"
            f"  限制：{_short(restr, 30)}"
        )

    # 企微 markdown 内容上限 4096 字节，按字节分批，留足安全余量
    MAX_BYTES = 3600
    batches = []
    cur_lines = [
        f"## 🏨 {cfg['hotel_name']} · 发现新增可订房间",
        f"{header}　|　人数：{cfg.get('guest_desc','')}",
        "",
    ]
    for it in new_items:
        line = item_line(it)
        if _byte_len("\n".join(cur_lines)) + _byte_len(line) + 20 > MAX_BYTES:
            batches.append(cur_lines)
            cur_lines = [f"## 🏨 {cfg['hotel_name']} · 新增房间（续）", ""]
        cur_lines.append(line)
    batches.append(cur_lines)
    for i, b in enumerate(batches):
        b.append(f"\n共 {len(new_items)} 个新增可订房型" + (f"，第 {i+1}/{len(batches)} 条" if len(batches) > 1 else "") + "，请尽快预订。")

    ok = True
    for i, b in enumerate(batches):
        content = "\n".join(b)
        payload = {"msgtype": "markdown", "markdown": {"content": content}}
        try:
            r = requests.post(webhook, json=payload, timeout=15)
            log(f"企业微信推送[{i+1}/{len(batches)}] 返回：{r.status_code} {r.text[:160]}")
            if not (r.status_code == 200 and '"errcode":0' in r.text.replace(" ", "")):
                ok = False
        except Exception as e:
            log(f"企业微信推送失败[{i+1}/{len(batches)}]：{e}")
            ok = False
    return ok


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def run_probe(cfg):
    checkin, checkout = get_stays(cfg)[0]
    url = build_url(cfg, checkin, checkout)
    html = fetch_page(url, cfg)
    text = html_to_text(html)
    PROBE_HTML.write_text(html, encoding="utf-8")
    PROBE_TEXT.write_text(text, encoding="utf-8")
    log(f"探测完成：HTML {len(html)} 字节，纯文本 {len(text)} 字节")
    log(f"已保存：{PROBE_HTML}")
    log(f"已保存：{PROBE_TEXT}")
    plans = extract_plans(html, cfg, checkin, checkout)
    log(f"[{checkin}→{checkout}] 初步解析出 {len(plans)} 个候选房态：")
    for p in plans[:30]:
        log(f"  - [{p['status']}] {p['name']} | ¥{p['price']}")
    print("\n===== 页面纯文本（前 4000 字）=====")
    print(text[:4000])


def run_once(cfg):
    stays = get_stays(cfg)
    log(f"本轮监控 {len(stays)} 个入住日期：{', '.join(a + '→' + b for a, b in stays)}")

    state = {}
    if STATE_PATH.exists():
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    saved_stays = state.get("stays", {})
    legacy_rooms = state.get("rooms", {})  # 兼容旧单日期快照

    all_new = []
    new_state = {"updated_at": datetime.now().isoformat(), "stays": {}}

    for checkin, checkout in stays:
        url = build_url(cfg, checkin, checkout)
        html = fetch_page(url, cfg)
        plans = extract_plans(html, cfg, checkin, checkout)
        log(f"[{checkin}→{checkout}] 本次解析房态 {len(plans)} 条")

        prev_rooms = saved_stays.get(checkin, {}).get("rooms", {})
        if not saved_stays and checkin == cfg.get("checkin") and legacy_rooms:
            prev_rooms = legacy_rooms

        new_items, cur_keys = find_new(plans, prev_rooms, cfg)
        for it in new_items:
            it["date"] = checkin
            it["checkout"] = checkout
        all_new.extend(new_items)

        new_state["stays"][checkin] = {
            "checkout": checkout,
            "rooms": {
                p["name"]: {"status": p["status"], "price": p["price"], "seen_at": datetime.now().isoformat()}
                for p in plans
            },
        }

    if all_new:
        log(f"发现 {len(all_new)} 个新增可订房间，准备推送")
        push_wecom(all_new, cfg)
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
        interval = cfg.get("interval_minutes", 30)
        log(f"进入循环模式，每 {interval} 分钟检查一次。Ctrl+C 退出。")
        while True:
            try:
                run_once(cfg)
            except Exception as e:
                log(f"本轮异常：{e}")
            time.sleep(interval * 60)


if __name__ == "__main__":
    main()
