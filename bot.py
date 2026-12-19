# -*- coding: utf-8 -*-
"""Roblox Presence Monitor - Discord bot with a permanent control panel."""
import asyncio
import logging
import os
import sqlite3
import time
from pathlib import Path

import aiohttp
import discord
from discord import app_commands

# ---------------------------------------------------------------- config
TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
DB_PATH = DATA_DIR / "monitor.db"
CHECK_INTERVAL = max(10, int(os.getenv("CHECK_INTERVAL", "15")))      # วินาที ต่อ 1 รอบเช็คทุกบัญชี
DISPLAY_HEARTBEAT = max(15, int(os.getenv("DISPLAY_HEARTBEAT", "30")))  # วินาที: รีเฟรชหน้าแสดงสถานะแม้ไม่มีอะไรเปลี่ยน
RECHECK_DELAY = 10          # วินาที: เจอออฟไลน์แล้วเช็คซ้ำก่อนแจ้ง
FAIL_ALERT_AFTER = 3        # เช็คล้มเหลวติดกันกี่รอบถึงแจ้งว่าบอทมีปัญหา
MAX_ACCOUNTS = 25           # จำกัดตาม dropdown ของ Discord
ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_USER_IDS", "").replace(" ", "").split(",")
    if x.isdigit()
}

PRESENCE_URL = "https://presence.roblox.com/v1/presence/users"
USERS_URL = "https://users.roblox.com/v1/users/{}"
USERNAMES_URL = "https://users.roblox.com/v1/usernames/users"
# (ไม่บังคับ ปิดไว้เป็นค่าเริ่มต้น) โดเมนตัวกลางสำรองกรณี Roblox ตอบ 401/403 เช่น ROBLOX_FALLBACK_DOMAIN=roproxy.com
FALLBACK_DOMAIN = os.getenv("ROBLOX_FALLBACK_DOMAIN", "").strip()
# cookie .ROBLOSECURITY ของ "บัญชีเช็ค" (บัญชี Roblox แยกต่างหาก ห้ามใช้บัญชีหลัก)
# ตั้งใน Railway Variables เท่านั้น ห้ามใส่ในโค้ด/GitHub  ส่งไปเฉพาะ roblox.com ไม่ส่งให้ตัวกลาง
_cookie = os.getenv("ROBLOX_COOKIE", "").strip().strip('"').strip("'")
if _cookie.upper().startswith(".ROBLOSECURITY="):
    _cookie = _cookie.split("=", 1)[1]
ROBLOX_COOKIE = _cookie

STATUS = {
    0: ("🔴", "ออฟไลน์"),
    1: ("🟡", "ออนไลน์"),
    2: ("🟢", "กำลังเล่นเกม"),
    3: ("🔵", "Roblox Studio"),
}
COLORS = {0: 0xED4245, 1: 0xFEE75C, 2: 0x57F287, 3: 0x5865F2}

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("rpm")


def friendly_error(err):
    t = str(err)
    if ("401" in t or "403" in t) and not ROBLOX_COOKIE:
        return ("Roblox ต้องล็อกอินก่อนถึงเช็คสถานะได้ → ตั้ง ROBLOX_COOKIE "
                "ใน Railway Variables (ดู README)")
    if "401" in t:
        return "cookie ของบัญชีเช็คใช้ไม่ได้หรือหมดอายุ → ตั้ง ROBLOX_COOKIE ใหม่"
    if "403" in t:
        return "Roblox ปฏิเสธ (403) → ตรวจว่า cookie ถูกต้อง และบัญชีเช็คไม่ถูกจำกัด"
    return t


def fmt_dur(seconds):
    seconds = int(seconds)
    h, m = seconds // 3600, (seconds % 3600) // 60
    if h:
        return f"{h} ชม. {m} นาที"
    if m:
        return f"{m} นาที"
    return "ไม่ถึง 1 นาที"


def status_text(kind):
    emoji, label = STATUS.get(kind, ("⚪", f"ไม่ทราบ ({kind})"))
    return emoji, label


# -------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    roblox_id    INTEGER PRIMARY KEY,
    username     TEXT NOT NULL,
    nickname     TEXT NOT NULL,
    owner_id     INTEGER,
    notify       INTEGER NOT NULL DEFAULT 1,
    status       INTEGER,
    location     TEXT NOT NULL DEFAULT '',
    status_since REAL,
    online_since REAL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS displays (
    channel_id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL
);
"""
FIELDS = {
    "nickname", "owner_id", "notify", "status",
    "location", "status_since", "online_since",
}


class DB:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(str(path), check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        self.c.commit()

    def get_setting(self, key):
        row = self.c.execute(
            "SELECT value FROM settings WHERE key=?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_setting(self, key, value):
        if value is None:
            self.c.execute("DELETE FROM settings WHERE key=?", (key,))
        else:
            self.c.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
        self.c.commit()

    def accounts(self):
        return self.c.execute(
            "SELECT * FROM accounts ORDER BY nickname COLLATE NOCASE"
        ).fetchall()

    def account(self, rid):
        return self.c.execute(
            "SELECT * FROM accounts WHERE roblox_id=?", (rid,)
        ).fetchone()

    def add_account(self, rid, username, nickname, owner_id, status, location):
        now = time.time()
        self.c.execute(
            "INSERT INTO accounts(roblox_id,username,nickname,owner_id,"
            "status,location,status_since,online_since) VALUES(?,?,?,?,?,?,?,?)",
            (
                rid, username, nickname, owner_id, status, location,
                now if status is not None else None,
                now if status else None,
            ),
        )
        self.c.commit()

    def update(self, rid, **kw):
        assert set(kw) <= FIELDS
        if not kw:
            return
        sets = ", ".join(f"{k}=?" for k in kw)
        self.c.execute(
            f"UPDATE accounts SET {sets} WHERE roblox_id=?",
            (*kw.values(), rid),
        )
        self.c.commit()

    def delete(self, rid):
        self.c.execute("DELETE FROM accounts WHERE roblox_id=?", (rid,))
        self.c.commit()

    # หน้าแสดงสถานะ (live display)
    def displays(self):
        return self.c.execute("SELECT * FROM displays").fetchall()

    def set_display(self, channel_id, message_id):
        self.c.execute(
            "INSERT INTO displays(channel_id,message_id) VALUES(?,?) "
            "ON CONFLICT(channel_id) DO UPDATE SET message_id=excluded.message_id",
            (channel_id, message_id),
        )
        self.c.commit()

    def delete_display(self, channel_id):
        self.c.execute("DELETE FROM displays WHERE channel_id=?", (channel_id,))
        self.c.commit()


# ---------------------------------------------------------- roblox client
def _fallback_url(url):
    if FALLBACK_DOMAIN and "roblox.com/" in url:
        return url.replace("roblox.com/", f"{FALLBACK_DOMAIN}/", 1)
    return None


class RobloxError(Exception):
    pass


class Roblox:
    def __init__(self, session):
        self.session = session
        self.fallback_until = 0.0
        self.csrf = None

    @property
    def using_fallback(self):
        return time.time() < self.fallback_until

    async def _request(self, method, url, **kw):
        last = "ไม่ทราบสาเหตุ"
        for _ in range(5):
            target = url
            if self.using_fallback:
                target = _fallback_url(url) or url
            headers = {}
            if self.csrf and target == url:
                headers["x-csrf-token"] = self.csrf
            if ROBLOX_COOKIE and target == url:
                headers["Cookie"] = f".ROBLOSECURITY={ROBLOX_COOKIE}"
            async with self.session.request(
                method, target, headers=headers,
                timeout=aiohttp.ClientTimeout(total=15), **kw
            ) as r:
                if r.status == 429:
                    wait = min(int(r.headers.get("Retry-After", "5") or 5), 60)
                    log.warning("Roblox rate limit, รอ %s วินาที", wait)
                    await asyncio.sleep(wait)
                    last = "HTTP 429 (โดน rate limit)"
                    continue
                token = r.headers.get("x-csrf-token")
                if r.status == 403 and token and target == url and token != self.csrf:
                    # Roblox ขอ CSRF token สำหรับ POST -> ลองใหม่พร้อม token
                    self.csrf = token
                    continue
                if (r.status in (401, 403) and target == url and _fallback_url(url)
                        and not ROBLOX_COOKIE):
                    if not self.using_fallback:
                        log.warning(
                            "Roblox ตอบ HTTP %s สลับไปใช้ตัวกลางสำรอง (%s) 10 นาที",
                            r.status, FALLBACK_DOMAIN,
                        )
                    self.fallback_until = time.time() + 600
                    last = f"HTTP {r.status}"
                    continue
                if r.status == 404:
                    return None
                if r.status >= 400:
                    body = (await r.text())[:120].replace("\n", " ")
                    raise RobloxError(f"HTTP {r.status} {body}".strip())
                return await r.json()
        raise RobloxError(last)

    async def presences(self, ids):
        result = {}
        ids = list(ids)
        for i in range(0, len(ids), 50):
            data = await self._request(
                "POST", PRESENCE_URL, json={"userIds": ids[i:i + 50]}
            )
            for p in (data or {}).get("userPresences", []):
                try:
                    result[int(p["userId"])] = p
                except (KeyError, TypeError, ValueError):
                    continue
        if ids and not result:
            raise RobloxError("Roblox ไม่ส่งข้อมูลสถานะกลับมา")
        return result

    async def resolve(self, text):
        """รับ username หรือ User ID คืนค่า (id, username) หรือ None"""
        text = text.strip().lstrip("@")
        if not text:
            return None
        if text.isdigit():
            data = await self._request("GET", USERS_URL.format(int(text)))
            if data and "id" in data:
                return int(data["id"]), data.get("name", text)
        data = await self._request(
            "POST", USERNAMES_URL,
            json={"usernames": [text], "excludeBannedUsers": True},
        )
        found = (data or {}).get("data") or []
        if found:
            return int(found[0]["id"]), found[0]["name"]
        return None


# -------------------------------------------------------------------- bot
class MonitorBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.db = DB(DB_PATH)
        self.fail_count = 0
        self.fail_alerted = False
        self.panel_sig = None
        self.panel_lock = asyncio.Lock()
        self.display_sigs = {}
        self.health_ok = None
        self.last_check_ts = 0.0
        self.display_edit_at = {}
        self.health_err = ""
        self.session = None
        self.roblox = None
        self.loop_task = None

    async def setup_hook(self):
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": "RobloxPresenceBot/3.0"}
        )
        self.roblox = Roblox(self.session)
        self.add_view(PanelView())   # ให้ปุ่มทำงานต่อหลังบอทรีสตาร์ท
        await self.tree.sync()
        self.loop_task = asyncio.create_task(self.monitor_loop())

    async def close(self):
        if self.loop_task:
            self.loop_task.cancel()
        if self.session:
            await self.session.close()
        await super().close()

    async def on_ready(self):
        log.info("เข้าสู่ระบบเป็น %s", self.user)

    # ------------------------------------------------------------ channels
    async def get_channel_safe(self, cid):
        if not cid:
            return None
        try:
            cid = int(cid)
            return self.get_channel(cid) or await self.fetch_channel(cid)
        except (discord.HTTPException, ValueError):
            return None

    async def alert_channel(self):
        cid = self.db.get_setting("alert_channel") or self.db.get_setting(
            "panel_channel"
        )
        return await self.get_channel_safe(cid)

    async def send_alert(self, content=None, embed=None, silent=False,
                         mention_id=None):
        ch = await self.alert_channel()
        if ch is None:
            log.warning("ยังไม่มีห้องแจ้งเตือน ข้ามการส่ง")
            return False
        users = [discord.Object(id=mention_id)] if mention_id else False
        try:
            await ch.send(
                content=content, embed=embed, silent=silent,
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, users=users
                ),
            )
            return True
        except discord.HTTPException as e:
            log.warning("ส่งแจ้งเตือนไม่สำเร็จ: %s", e)
            return False

    # --------------------------------------------------------------- panel
    def panel_embed(self):
        rows = self.db.accounts()
        e = discord.Embed(title="🎮 Roblox Presence Monitor", color=0x5865F2)
        if not rows:
            e.description = "ยังไม่มีบัญชี กด **➕ เพิ่มบัญชี** เพื่อเริ่มใช้งาน"
        else:
            lines = []
            for r in rows:
                if r["status"] is None:
                    emoji, label = "⚪", "รอตรวจรอบแรก"
                else:
                    emoji, label = status_text(r["status"])
                loc = f" · {r['location']}" if r["location"] and r["status"] else ""
                mute = " 🔕" if not r["notify"] else ""
                tag = f" · tag <@{r['owner_id']}>" if r["owner_id"] else " · ⚠️ ยังไม่ได้ตั้งคนที่ให้ tag"
                lines.append(f"{emoji} **{r['nickname']}** — {label}{loc}{tag}{mute}")
            e.description = "\n".join(lines)
        alert = self.db.get_setting("alert_channel")
        e.add_field(
            name="ห้องแจ้งเตือน",
            value=f"<#{alert}>" if alert else "ยังไม่ได้ตั้ง (ใช้ห้องนี้ไปก่อน)",
            inline=True,
        )
        e.add_field(name="ตรวจทุก", value=f"{CHECK_INTERVAL} วินาที", inline=True)
        if self.health_ok is None:
            health = "⏳ รอรอบตรวจแรก"
        elif self.health_ok:
            health = "✅ ปกติ" + (" · ล็อกอินด้วยบัญชีเช็ค 🔐" if ROBLOX_COOKIE else "")
        else:
            health = f"❌ เช็คไม่ได้: {self.health_err}"
        e.add_field(name="การเช็คสถานะ Roblox", value=health[:1000], inline=False)
        via = ""
        if self.roblox is not None and self.roblox.using_fallback:
            via = " · ใช้ตัวกลางสำรอง"
        e.set_footer(text="แผงนี้อัปเดตเองเมื่อสถานะเปลี่ยน" + via)
        return e

    async def refresh_panel(self):
        async with self.panel_lock:
            ch = await self.get_channel_safe(self.db.get_setting("panel_channel"))
            mid = self.db.get_setting("panel_message")
            if ch is None or not mid:
                return
            embed = self.panel_embed()
            sig = str(embed.to_dict())
            if sig == self.panel_sig:
                return
            try:
                msg = ch.get_partial_message(int(mid))
                await msg.edit(embed=embed)
                self.panel_sig = sig
            except discord.NotFound:
                self.db.set_setting("panel_message", None)
            except discord.HTTPException as e:
                log.warning("อัปเดตแผงไม่สำเร็จ: %s", e)

    # ------------------------------------------------- live status display
    def display_embed(self):
        rows = self.db.accounts()
        e = discord.Embed(title="📺 สถานะบัญชี Roblox", color=0x5865F2)
        if not rows:
            e.description = "ยังไม่มีบัญชีให้แสดง"
        else:
            counts = {}
            lines = []
            for r in rows:
                if r["status"] is None:
                    emoji, label = "⚪", "รอตรวจรอบแรก"
                else:
                    emoji, label = status_text(r["status"])
                    counts[r["status"]] = counts.get(r["status"], 0) + 1
                since = f" · <t:{int(r['status_since'])}:R>" if r["status_since"] else ""
                loc = f"\n　└ {r['location']}" if r["location"] and r["status"] else ""
                lines.append(f"{emoji} **{r['nickname']}** — {label}{since}{loc}")
            summary = (
                f"🟢 เล่นเกม {counts.get(2, 0)} · 🟡 ออนไลน์ {counts.get(1, 0)} · "
                f"🔵 Studio {counts.get(3, 0)} · 🔴 ออฟไลน์ {counts.get(0, 0)}"
            )
            e.description = summary + "\n\n" + "\n".join(lines)
        if self.last_check_ts:
            e.add_field(name="ตรวจล่าสุด", value=f"<t:{int(self.last_check_ts)}:T>", inline=True)
        if self.health_ok is False:
            e.add_field(
                name="⚠️ เช็คไม่ได้ชั่วคราว",
                value="ข้อมูลด้านบนอาจไม่ล่าสุด บอทกำลังลองใหม่",
                inline=False,
            )
        e.set_footer(text=f"อัปเดตอัตโนมัติ · ตรวจทุก {CHECK_INTERVAL} วินาที · เวลาด้านขวาคือการเปลี่ยนสถานะล่าสุด")
        e.timestamp = discord.utils.utcnow()
        return e

    def _mark_display(self, cid, sig):
        self.display_sigs[cid] = sig
        self.display_edit_at[cid] = time.time()

    async def refresh_displays(self):
        embed = self.display_embed()
        sig = f"{embed.description}|{self.health_ok}"
        for d in self.db.displays():
            cid = d["channel_id"]
            stale = time.time() - self.display_edit_at.get(cid, 0) >= DISPLAY_HEARTBEAT
            if self.display_sigs.get(cid) == sig and not stale:
                continue
            ch = await self.get_channel_safe(cid)
            if ch is None:
                continue
            try:
                await ch.get_partial_message(d["message_id"]).edit(embed=embed)
                self._mark_display(cid, sig)
            except discord.NotFound:  # ข้อความโดนลบ -> โพสต์ใหม่ให้เอง
                try:
                    msg = await ch.send(embed=embed)
                    self.db.set_display(cid, msg.id)
                    self._mark_display(cid, sig)
                except discord.HTTPException as e:
                    log.warning("โพสต์หน้าแสดงสถานะใหม่ไม่สำเร็จ: %s", e)
            except discord.HTTPException as e:
                log.warning("อัปเดตหน้าแสดงสถานะไม่สำเร็จ: %s", e)

    async def set_health(self, ok, err=""):
        err = err[:150]
        if (ok, err) == (self.health_ok, self.health_err):
            return
        self.health_ok, self.health_err = ok, err
        await self.refresh_panel()
        await self.refresh_displays()

    async def refresh_all(self):
        await self.refresh_panel()
        await self.refresh_displays()

    # ------------------------------------------------------------- monitor
    async def monitor_loop(self):
        await self.wait_until_ready()
        backoff = 0
        while not self.is_closed():
            try:
                await self.check_once()
                await self.on_check_ok()
                self.last_check_ts = time.time()
                await self.set_health(True)
                await self.refresh_displays()
                backoff = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("เช็คสถานะล้มเหลว: %s: %s", type(e).__name__, e)
                await self.on_check_fail(e)
                await self.set_health(False, friendly_error(e))
                backoff = min(max(backoff * 2, 15), 240)
            await asyncio.sleep(CHECK_INTERVAL + backoff)

    async def check_once(self):
        rows = self.db.accounts()
        if not rows:
            return
        pres = await self.roblox.presences([r["roblox_id"] for r in rows])

        def kind(rid):
            p = pres.get(rid)
            return None if p is None else int(p.get("userPresenceType", 0))

        # เจอออฟไลน์ครั้งแรก -> เช็คซ้ำเร็วๆ ก่อนแจ้ง กันสถานะกระพริบ
        suspects = [
            r["roblox_id"] for r in rows
            if (r["status"] not in (None, 0) and kind(r["roblox_id"]) == 0)
            or (r["status"] == 2 and kind(r["roblox_id"]) in (0, 1))
        ]
        if suspects:
            await asyncio.sleep(RECHECK_DELAY)
            pres.update(await self.roblox.presences(suspects))

        changed = False
        for r in rows:
            p = pres.get(r["roblox_id"])
            if p is None:
                continue
            new = int(p.get("userPresenceType", 0))
            loc = str(p.get("lastLocation") or "").strip()
            old = r["status"]
            now = time.time()
            if old is None:  # บัญชีใหม่ บันทึกสถานะเริ่มต้นแบบเงียบ
                self.db.update(
                    r["roblox_id"], status=new, location=loc,
                    status_since=now, online_since=now if new else None,
                )
                changed = True
            elif new != old:
                await self.handle_change(r, new, loc)
                changed = True
            elif loc != r["location"]:
                self.db.update(r["roblox_id"], location=loc)
                changed = True
        if changed:
            await self.refresh_all()

    async def handle_change(self, r, new, loc):
        now = time.time()
        old = r["status"]
        online_since = r["online_since"]
        if new == 0:
            self.db.update(
                r["roblox_id"], status=0, location="",
                status_since=now, online_since=None,
            )
        else:
            if old == 0 or online_since is None:
                online_since = now
            self.db.update(
                r["roblox_id"], status=new, location=loc,
                status_since=now, online_since=online_since,
            )
        if not r["notify"]:
            return

        name = r["nickname"]
        link = f"https://www.roblox.com/users/{r['roblox_id']}/profile"
        if new == 0:
            what = "หลุดจากเกมและออฟไลน์" if old == 2 else "หลุด"
            desc = f"🔴 **{name}** {what}ตอน <t:{int(now)}:t>"
            if online_since:
                desc += f"\nออนไลน์มา {fmt_dur(now - online_since)}"
            embed = discord.Embed(description=desc, color=COLORS[0])
            embed.set_footer(text=f"@{r['username']}")
            embed.title = None
            embed.url = None
            embed.add_field(name="โปรไฟล์", value=f"[เปิด]({link})")
            tag = f"<@{r['owner_id']}>" if r["owner_id"] else None
            await self.send_alert(
                content=tag, embed=embed, mention_id=r["owner_id"]
            )
        elif old == 2 and new == 1:
            embed = discord.Embed(
                description=(
                    f"🟠 **{name}** หลุดจากเกมตอน <t:{int(now)}:t>\n"
                    "(ยังออนไลน์อยู่ แต่ไม่ได้อยู่ในเกมแล้ว)"
                ),
                color=0xFAA61A,
            )
            embed.set_footer(text=f"@{r['username']}")
            tag = f"<@{r['owner_id']}>" if r["owner_id"] else None
            await self.send_alert(
                content=tag, embed=embed, mention_id=r["owner_id"]
            )
        else:
            if new == 2:
                text = f"🟢 **{name}** เข้าเกม" + (f": {loc}" if loc else "")
            elif new == 3:
                text = f"🔵 **{name}** เปิด Roblox Studio"
            elif old in (2, 3):
                text = f"🟡 **{name}** ออกจากเกม (ยังออนไลน์อยู่)"
            else:
                text = f"🟡 **{name}** ออนไลน์แล้ว"
            # แจ้งเงียบ ไม่ tag
            await self.send_alert(
                embed=discord.Embed(description=text, color=COLORS[new]),
                silent=True,
            )

    async def on_check_ok(self):
        if self.fail_alerted:
            await self.send_alert(
                embed=discord.Embed(
                    description="✅ บอทกลับมาเช็คสถานะ Roblox ได้แล้ว",
                    color=0x57F287,
                )
            )
        self.fail_count = 0
        self.fail_alerted = False

    async def on_check_fail(self, err):
        self.fail_count += 1
        if self.fail_count >= FAIL_ALERT_AFTER and not self.fail_alerted:
            self.fail_alerted = True
            await self.send_alert(
                embed=discord.Embed(
                    title="⚠️ บอทเช็คสถานะ Roblox ไม่ได้",
                    description=(
                        f"ล้มเหลวติดกัน {self.fail_count} รอบ ({friendly_error(err)})\n"
                        "ระหว่างนี้จะ**ไม่มีการแจ้งหลุด** บอทจะลองใหม่เอง"
                    ),
                    color=0xFAA61A,
                )
            )


bot = MonitorBot()


# ---------------------------------------------------------------- helpers
def is_admin(i: discord.Interaction):
    if i.user.id in ADMIN_IDS:
        return True
    return isinstance(i.user, discord.Member) and i.user.guild_permissions.manage_guild


async def deny(i: discord.Interaction):
    await i.response.send_message(
        "⛔ ต้องมีสิทธิ์ **Manage Server** ถึงจะใช้ปุ่มนี้ได้", ephemeral=True
    )


def short(text, n=100):
    return text if len(text) <= n else text[: n - 1] + "…"


# ------------------------------------------------------------------ views
class OwnerSelectView(discord.ui.View):
    def __init__(self, rid):
        super().__init__(timeout=300)
        self.rid = rid

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="เลือกคนที่ให้ tag เมื่อบัญชีนี้หลุด",
    )
    async def pick(self, i: discord.Interaction, select: discord.ui.UserSelect):
        user = select.values[0]
        bot.db.update(self.rid, owner_id=user.id)
        await i.response.send_message(f"✅ ตั้งให้ tag {user.mention} แล้ว", ephemeral=True)


class RenameModal(discord.ui.Modal, title="แก้ไขชื่อเล่น"):
    nickname = discord.ui.TextInput(label="ชื่อเล่น", max_length=40)

    def __init__(self, rid, current):
        super().__init__()
        self.rid = rid
        self.nickname.default = current

    async def on_submit(self, i: discord.Interaction):
        bot.db.update(self.rid, nickname=str(self.nickname).strip())
        await i.response.send_message("✅ เปลี่ยนชื่อเล่นแล้ว", ephemeral=True)
        await bot.refresh_all()


class ManageView(discord.ui.View):
    def __init__(self, rid):
        super().__init__(timeout=300)
        self.rid = rid

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="เปลี่ยนคนที่ให้ tag",
        row=0,
    )
    async def owner(self, i: discord.Interaction, select: discord.ui.UserSelect):
        user = select.values[0]
        bot.db.update(self.rid, owner_id=user.id)
        await i.response.send_message(f"✅ ตั้งให้ tag {user.mention} แล้ว", ephemeral=True)

    @discord.ui.button(label="เปลี่ยนชื่อเล่น", emoji="✏️", row=1)
    async def rename(self, i: discord.Interaction, _):
        acc = bot.db.account(self.rid)
        if not acc:
            return await i.response.send_message("ไม่พบบัญชีนี้แล้ว", ephemeral=True)
        await i.response.send_modal(RenameModal(self.rid, acc["nickname"]))

    @discord.ui.button(label="เปิด/ปิดแจ้งเตือน", emoji="🔔", row=1)
    async def toggle(self, i: discord.Interaction, _):
        acc = bot.db.account(self.rid)
        if not acc:
            return await i.response.send_message("ไม่พบบัญชีนี้แล้ว", ephemeral=True)
        new = 0 if acc["notify"] else 1
        bot.db.update(self.rid, notify=new)
        await i.response.send_message(
            f"{'🔔 เปิด' if new else '🔕 ปิด'}แจ้งเตือนของ **{acc['nickname']}** แล้ว",
            ephemeral=True,
        )
        await bot.refresh_all()


class ConfirmDeleteView(discord.ui.View):
    def __init__(self, rid):
        super().__init__(timeout=60)
        self.rid = rid

    @discord.ui.button(label="ยืนยันลบ", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def yes(self, i: discord.Interaction, _):
        bot.db.delete(self.rid)
        await i.response.edit_message(content="🗑️ ลบบัญชีแล้ว", view=None)
        await bot.refresh_all()

    @discord.ui.button(label="ยกเลิก", style=discord.ButtonStyle.secondary)
    async def no(self, i: discord.Interaction, _):
        await i.response.edit_message(content="ยกเลิกแล้ว", view=None)


class AccountPicker(discord.ui.View):
    def __init__(self, mode):
        super().__init__(timeout=120)
        self.mode = mode
        options = []
        for r in bot.db.accounts()[:MAX_ACCOUNTS]:
            _, label = status_text(r["status"]) if r["status"] is not None else ("", "รอตรวจ")
            options.append(
                discord.SelectOption(
                    label=short(r["nickname"]),
                    description=short(f"@{r['username']} · {label}"),
                    value=str(r["roblox_id"]),
                )
            )
        sel = discord.ui.Select(placeholder="เลือกบัญชี", options=options)
        sel.callback = self.on_pick
        self.add_item(sel)

    async def on_pick(self, i: discord.Interaction):
        rid = int(i.data["values"][0])
        acc = bot.db.account(rid)
        if not acc:
            return await i.response.edit_message(content="ไม่พบบัญชีนี้แล้ว", view=None)
        if self.mode == "edit":
            await i.response.edit_message(
                content=f"จัดการ **{acc['nickname']}** (@{acc['username']})",
                view=ManageView(rid),
            )
        elif self.mode == "delete":
            await i.response.edit_message(
                content=f"ลบ **{acc['nickname']}** (@{acc['username']}) ใช่ไหม?",
                view=ConfirmDeleteView(rid),
            )
        else:  # toggle
            new = 0 if acc["notify"] else 1
            bot.db.update(rid, notify=new)
            await i.response.edit_message(
                content=f"{'🔔 เปิด' if new else '🔕 ปิด'}แจ้งเตือนของ **{acc['nickname']}** แล้ว",
                view=None,
            )
            await bot.refresh_all()


class ChannelPickView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="เลือกห้องสำหรับแจ้งเตือน",
    )
    async def pick(self, i: discord.Interaction, select: discord.ui.ChannelSelect):
        ch = i.guild.get_channel(select.values[0].id)
        if ch is None:
            return await i.response.edit_message(content="ไม่พบห้องนี้", view=None)
        perms = ch.permissions_for(i.guild.me)
        missing = [
            n for n, ok in (
                ("View Channel", perms.view_channel),
                ("Send Messages", perms.send_messages),
                ("Embed Links", perms.embed_links),
            ) if not ok
        ]
        if missing:
            return await i.response.edit_message(
                content=f"❌ บอทยังขาดสิทธิ์ในห้อง {ch.mention}: {', '.join(missing)}",
                view=None,
            )
        bot.db.set_setting("alert_channel", ch.id)
        await i.response.edit_message(
            content=f"✅ ตั้งห้องแจ้งเตือนเป็น {ch.mention} แล้ว", view=None
        )
        await bot.refresh_all()


class DisplayChannelPickView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="เลือกห้องสำหรับหน้าแสดงสถานะ",
    )
    async def pick(self, i: discord.Interaction, select: discord.ui.ChannelSelect):
        ch = i.guild.get_channel(select.values[0].id)
        if ch is None:
            return await i.response.edit_message(content="ไม่พบห้องนี้", view=None)
        perms = ch.permissions_for(i.guild.me)
        missing = [
            n for n, ok in (
                ("View Channel", perms.view_channel),
                ("Send Messages", perms.send_messages),
                ("Embed Links", perms.embed_links),
            ) if not ok
        ]
        if missing:
            return await i.response.edit_message(
                content=f"❌ บอทยังขาดสิทธิ์ในห้อง {ch.mention}: {', '.join(missing)}",
                view=None,
            )
        await i.response.edit_message(content="⏳ กำลังสร้างหน้าแสดงสถานะ...", view=None)
        for d in bot.db.displays():  # ถ้าห้องนี้มีอยู่แล้ว ลบอันเก่าก่อน
            if d["channel_id"] == ch.id:
                try:
                    await ch.get_partial_message(d["message_id"]).delete()
                except discord.HTTPException:
                    pass
        embed = bot.display_embed()
        try:
            msg = await ch.send(embed=embed)
        except discord.HTTPException as e:
            return await i.edit_original_response(content=f"❌ ส่งไม่สำเร็จ ({e})")
        bot.db.set_display(ch.id, msg.id)
        bot._mark_display(ch.id, f"{embed.description}|{bot.health_ok}")
        await i.edit_original_response(
            content=f"✅ สร้างหน้าแสดงสถานะใน {ch.mention} แล้ว จะอัปเดตเองเมื่อสถานะเปลี่ยน"
        )


class RemoveDisplayView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)
        options = []
        for d in bot.db.displays()[:25]:
            ch = bot.get_channel(d["channel_id"])
            name = f"#{ch.name}" if ch else f"ห้อง {d['channel_id']}"
            options.append(
                discord.SelectOption(label=short(name), value=str(d["channel_id"]))
            )
        sel = discord.ui.Select(placeholder="เลือกห้องที่จะลบหน้าแสดงสถานะ", options=options)
        sel.callback = self.on_pick
        self.add_item(sel)

    async def on_pick(self, i: discord.Interaction):
        cid = int(i.data["values"][0])
        for d in bot.db.displays():
            if d["channel_id"] == cid:
                ch = await bot.get_channel_safe(cid)
                if ch:
                    try:
                        await ch.get_partial_message(d["message_id"]).delete()
                    except discord.HTTPException:
                        pass
        bot.db.delete_display(cid)
        bot.display_sigs.pop(cid, None)
        await i.response.edit_message(content="🧹 ลบหน้าแสดงสถานะแล้ว", view=None)


class AddModal(discord.ui.Modal, title="เพิ่มบัญชี Roblox"):
    nickname = discord.ui.TextInput(label="ชื่อเล่น", max_length=40)
    roblox = discord.ui.TextInput(
        label="Roblox Username หรือ User ID", max_length=50
    )

    async def on_submit(self, i: discord.Interaction):
        await i.response.defer(ephemeral=True, thinking=True)
        if len(bot.db.accounts()) >= MAX_ACCOUNTS:
            return await i.followup.send(
                f"❌ เพิ่มได้สูงสุด {MAX_ACCOUNTS} บัญชี", ephemeral=True
            )
        try:
            found = await bot.roblox.resolve(str(self.roblox))
        except Exception as e:  # noqa: BLE001
            return await i.followup.send(
                f"❌ ติดต่อ Roblox ไม่ได้ ลองใหม่อีกครั้ง ({e})", ephemeral=True
            )
        if not found:
            return await i.followup.send(
                "❌ ไม่พบบัญชีนี้ ตรวจ username / ID อีกครั้ง", ephemeral=True
            )
        rid, username = found
        if bot.db.account(rid):
            return await i.followup.send("⚠️ บัญชีนี้มีอยู่แล้ว", ephemeral=True)

        status, loc = None, ""
        try:
            p = (await bot.roblox.presences([rid])).get(rid)
            if p:
                status = int(p.get("userPresenceType", 0))
                loc = str(p.get("lastLocation") or "").strip()
        except Exception:  # noqa: BLE001
            pass  # รอบเช็คถัดไปจะบันทึกสถานะเริ่มต้นให้เอง

        bot.db.add_account(
            rid, username, str(self.nickname).strip(), i.user.id, status, loc
        )
        await bot.refresh_all()
        await i.followup.send(
            f"✅ เพิ่ม **{self.nickname}** (@{username}) แล้ว\n"
            f"ตอนนี้จะ tag {i.user.mention} ถ้าอยากเปลี่ยนคน เลือกด้านล่าง",
            view=OwnerSelectView(rid),
            ephemeral=True,
        )


class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="เพิ่มบัญชี", emoji="➕", style=discord.ButtonStyle.success,
                       custom_id="rpm:add", row=0)
    async def add(self, i: discord.Interaction, _):
        if not is_admin(i):
            return await deny(i)
        await i.response.send_modal(AddModal())

    @discord.ui.button(label="ดูบัญชีทั้งหมด", emoji="📋", style=discord.ButtonStyle.primary,
                       custom_id="rpm:list", row=0)
    async def list_all(self, i: discord.Interaction, _):
        rows = bot.db.accounts()
        if not rows:
            return await i.response.send_message("ยังไม่มีบัญชี", ephemeral=True)
        e = discord.Embed(title="📋 บัญชีทั้งหมด", color=0x5865F2)
        for r in rows:
            if r["status"] is None:
                emoji, label = "⚪", "รอตรวจรอบแรก"
            else:
                emoji, label = status_text(r["status"])
            since = f" · ตั้งแต่ <t:{int(r['status_since'])}:R>" if r["status_since"] else ""
            loc = f"\nสถานที่: {r['location']}" if r["location"] and r["status"] else ""
            owner = f"<@{r['owner_id']}>" if r["owner_id"] else "ไม่ได้กำหนด"
            e.add_field(
                name=r["nickname"],
                value=(
                    f"{emoji} {label}{since}{loc}\n"
                    f"[@{r['username']}](https://www.roblox.com/users/{r['roblox_id']}/profile)"
                    f" · ID `{r['roblox_id']}`\n"
                    f"tag: {owner} · แจ้งเตือน: {'เปิด' if r['notify'] else 'ปิด'}"
                ),
                inline=False,
            )
        await i.response.send_message(
            embed=e, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _picker(self, i, mode, text):
        if not is_admin(i):
            return await deny(i)
        if not bot.db.accounts():
            return await i.response.send_message("ยังไม่มีบัญชี", ephemeral=True)
        await i.response.send_message(text, view=AccountPicker(mode), ephemeral=True)

    @discord.ui.button(label="แก้ไข", emoji="✏️", style=discord.ButtonStyle.secondary,
                       custom_id="rpm:edit", row=0)
    async def edit(self, i: discord.Interaction, _):
        await self._picker(i, "edit", "เลือกบัญชีที่จะแก้ไข")

    @discord.ui.button(label="เปิด/ปิดแจ้งเตือน", emoji="🔔", style=discord.ButtonStyle.secondary,
                       custom_id="rpm:toggle", row=0)
    async def toggle(self, i: discord.Interaction, _):
        await self._picker(i, "toggle", "เลือกบัญชีที่จะเปิด/ปิดแจ้งเตือน")

    @discord.ui.button(label="ลบ", emoji="🗑️", style=discord.ButtonStyle.danger,
                       custom_id="rpm:delete", row=0)
    async def delete(self, i: discord.Interaction, _):
        await self._picker(i, "delete", "เลือกบัญชีที่จะลบ")

    @discord.ui.button(label="ตั้งห้องแจ้งเตือน", emoji="📢", style=discord.ButtonStyle.secondary,
                       custom_id="rpm:channel", row=1)
    async def channel(self, i: discord.Interaction, _):
        if not is_admin(i):
            return await deny(i)
        await i.response.send_message(
            "เลือกห้องที่ให้บอทส่งแจ้งเตือน", view=ChannelPickView(), ephemeral=True
        )

    @discord.ui.button(label="ทดสอบแจ้งเตือน", emoji="🧪", style=discord.ButtonStyle.secondary,
                       custom_id="rpm:test", row=1)
    async def test(self, i: discord.Interaction, _):
        if not is_admin(i):
            return await deny(i)
        await i.response.defer(ephemeral=True)
        ok = await bot.send_alert(
            embed=discord.Embed(
                description="🧪 ข้อความทดสอบ ถ้าเห็นข้อความนี้แปลว่าตั้งห้องถูกต้อง",
                color=0x5865F2,
            ),
            silent=True,
        )
        await i.followup.send(
            "✅ ส่งทดสอบแล้ว" if ok else "❌ ส่งไม่สำเร็จ ตรวจห้องและสิทธิ์ของบอท",
            ephemeral=True,
        )


    @discord.ui.button(label="สร้างหน้าแสดงสถานะ", emoji="📺", style=discord.ButtonStyle.primary,
                       custom_id="rpm:display", row=1)
    async def display(self, i: discord.Interaction, _):
        if not is_admin(i):
            return await deny(i)
        await i.response.send_message(
            "เลือกห้องที่จะแสดงสถานะสดๆ ห้องนั้นจะมีแค่ข้อความสถานะ ไม่มีปุ่ม",
            view=DisplayChannelPickView(), ephemeral=True,
        )

    @discord.ui.button(label="ลบหน้าแสดงสถานะ", emoji="🧹", style=discord.ButtonStyle.secondary,
                       custom_id="rpm:undisplay", row=1)
    async def undisplay(self, i: discord.Interaction, _):
        if not is_admin(i):
            return await deny(i)
        if not bot.db.displays():
            return await i.response.send_message(
                "ยังไม่มีหน้าแสดงสถานะ", ephemeral=True
            )
        await i.response.send_message(
            "เลือกห้องที่จะลบหน้าแสดงสถานะ", view=RemoveDisplayView(), ephemeral=True
        )


# --------------------------------------------------------------- command
@bot.tree.command(name="panel", description="สร้างแผงควบคุม Roblox Presence Monitor ในห้องนี้")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def panel(i: discord.Interaction):
    if not is_admin(i):
        return await deny(i)
    await i.response.defer(ephemeral=True)

    old_ch = await bot.get_channel_safe(bot.db.get_setting("panel_channel"))
    old_id = bot.db.get_setting("panel_message")
    if old_ch and old_id:
        try:
            await old_ch.get_partial_message(int(old_id)).delete()
        except discord.HTTPException:
            pass

    try:
        msg = await i.channel.send(embed=bot.panel_embed(), view=PanelView())
    except discord.HTTPException as e:
        return await i.followup.send(
            f"❌ ส่งแผงในห้องนี้ไม่ได้ ตรวจสิทธิ์ของบอท ({e})", ephemeral=True
        )
    bot.db.set_setting("panel_channel", i.channel.id)
    bot.db.set_setting("panel_message", msg.id)
    bot.panel_sig = str(bot.panel_embed().to_dict())
    await i.followup.send("✅ สร้างแผงควบคุมแล้ว", ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        names = sorted(
            k for k in os.environ
            if not k.startswith("RAILWAY_") and k not in (
                "PATH", "HOME", "PWD", "LANG", "SHLVL", "HOSTNAME", "_"
            )
        )
        print("ตัวแปรที่โค้ดมองเห็น (เฉพาะชื่อ):", [repr(n) for n in names])
        raise SystemExit(
            "ไม่พบ DISCORD_BOT_TOKEN → ใส่ที่ Railway > service > Variables "
            "(ชื่อ DISCORD_BOT_TOKEN ค่า = โทเคนบอทล้วนๆ) แล้วกด Deploy"
        )
    log.info(
        "DATA_DIR=%s | ตรวจทุก %s วินาที | cookie บัญชีเช็ค: %s",
        DATA_DIR, CHECK_INTERVAL, "ตั้งแล้ว" if ROBLOX_COOKIE else "ยังไม่ตั้ง",
    )
    if not ROBLOX_COOKIE:
        log.warning(
            "ยังไม่ได้ตั้ง ROBLOX_COOKIE: Roblox มักไม่ให้เช็คสถานะโดยไม่ล็อกอิน (ดู README)"
        )
    bot.run(TOKEN, log_handler=None)
