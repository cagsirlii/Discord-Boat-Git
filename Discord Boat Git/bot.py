from discord import ui, app_commands, TextStyle
from discord.ext import commands, tasks
import discord
import asyncio
import io
from datetime import datetime, timedelta, timezone
import json
import os
import re

# === YAPILANDIRMA DOSYASI YÜKLEME ===
try:
    with open("config.json", "r") as f:
        config = json.load(f)
except FileNotFoundError:
    print("Hata: config.json dosyası bulunamadı. Lütfen bir tane oluşturun.")
    exit()

GUILD_ID = config["GUILD_ID"]
MODMAIL_CATEGORY_ID = config["MODMAIL_CATEGORY_ID"]
LOG_CHANNEL_ID = config["LOG_CHANNEL_ID"]
STAFF_ROLES = config["STAFF_ROLES"]
PANEL_CHANNEL_ID = config["PANEL_CHANNEL_ID"]

# === KALICI VERİLER ===
TICKETS_FILE = "tickets.json"
BLACKLIST_FILE = "blacklist.json"
STATE_FILE = "state.json"
RATINGS_FILE = "ratings.json"

if not os.path.exists(RATINGS_FILE):
    with open(RATINGS_FILE, "w") as f:
        json.dump({}, f)

# BOT AYARLARI
intents = discord.Intents.all()
bot = commands.Bot(command_prefix="/", intents=intents)

STATUS = {
    "open": "📩 Beklemede",
    "reviewing": "🔎 İnceleniyor",
    "answered": "✅ Yanıtlandı",
    "closed": "🔒 Talep"
}

# === DEĞERLENDİRME SİSTEMİ ===
async def save_rating(staff_id: int, rating: int):
    with open(RATINGS_FILE, "r") as f:
        ratings = json.load(f)
    if str(staff_id) not in ratings:
        ratings[str(staff_id)] = []
    ratings[str(staff_id)].append(rating)
    with open(RATINGS_FILE, "w") as f:
        json.dump(ratings, f, indent=4)

async def get_staff_averages():
    with open(RATINGS_FILE, "r") as f:
        ratings = json.load(f)
    averages = {}
    for staff_id, values in ratings.items():
        if values:
            averages[int(staff_id)] = sum(values) / len(values)
    return averages

# === YETKİLİ DURUMU KOMUTU ===
@bot.tree.command(name="yetkilidurumu", description="Yetkililerin ortalama değerlendirmelerini gösterir.")
async def yetkilidurumu(interaction: discord.Interaction):
    averages = await get_staff_averages()
    if not averages:
        await interaction.response.send_message("❌ Henüz herhangi bir değerlendirme yapılmamış.", ephemeral=True)
        return

    embed = discord.Embed(
        title="📊 Yetkili Değerlendirmeleri",
        color=discord.Color.gold(),
        timestamp=datetime.utcnow()
    )

    for staff_id, avg in averages.items():
        member = interaction.guild.get_member(staff_id)
        name = member.display_name if member else f"Yetkili {staff_id}"
        embed.add_field(
            name=name,
            value=f"⭐ Ortalama Puan: **{avg:.2f} / 5**",
            inline=False
        )

    await interaction.response.send_message(embed=embed, ephemeral=False)

# in-memory caches (kept in files too)
if os.path.exists(TICKETS_FILE):
    with open(TICKETS_FILE, "r") as f:
        TICKETS = json.load(f)
else:
    TICKETS = {}

if os.path.exists(BLACKLIST_FILE):
    with open(BLACKLIST_FILE, "r") as f:
        BLACKLIST = json.load(f)
else:
    BLACKLIST = {}

if os.path.exists(STATE_FILE):
    with open(STATE_FILE, "r") as f:
        STATE = json.load(f)
else:
    STATE = {"last_id": 1000}

# helper functions for persistence
def save_tickets():
    with open(TICKETS_FILE, "w") as f:
        json.dump(TICKETS, f, default=str, indent=2)

def save_blacklist():
    with open("blacklist.json", "w") as f:
        json.dump(BLACKLIST, f, indent=2)


def save_state():
    with open(STATE_FILE, "w") as f:
        json.dump(STATE, f)

# RATE LIMIT: one ticket per hour per user
RATE_LIMIT_SECONDS = 3600

# ticket inactivity auto-close (1 hour of no messages inside ticket)
INACTIVITY_SECONDS = 3600

# --- UI: Ticket Modal & Views ---
class TicketModal(ui.Modal, title='Destek Talebi'):
    def __init__(self, category_name: str):
        super().__init__()
        self.category_name = category_name
        self.problem_title = ui.TextInput(label="Sorununuzun Başlığı", style=TextStyle.short)
        self.description = ui.TextInput(
            label="Detaylı Açıklama",
            placeholder="Sorununuzu detaylıca açıklayın.",
            style=TextStyle.long,
            min_length=20
        )
        self.add_item(self.problem_title)
        self.add_item(self.description)

    async def on_submit(self, interaction: discord.Interaction):
        user = interaction.user
        # check blacklist
        if str(user.id) in BLACKLIST:
            info = BLACKLIST[str(user.id)]
            if info.get("expires_at") and info["expires_at"] != 'inf':
                expires = datetime.fromisoformat(info["expires_at"]) if info.get("expires_at") else None
                if expires and datetime.utcnow() < expires:
                    await interaction.response.send_message("🚫 Kara listedesiniz: " + info.get("reason","Belirtilmemiş"), ephemeral=True)
                    return
            elif info.get("expires_at") == 'inf':
                await interaction.response.send_message("🚫 Kalıcı olarak kara listedesiniz: " + info.get("reason","Belirtilmemiş"), ephemeral=True)
                return

        # rate limit
        now_ts = datetime.utcnow().timestamp()
        last = TICKETS.get("rate_limits", {}).get(str(user.id))
        if last:
            if now_ts - float(last) < RATE_LIMIT_SECONDS:
                remain = int(RATE_LIMIT_SECONDS - (now_ts - float(last)))
                await interaction.response.send_message(f"⏳ Çok hızlısınız. Yeni ticket açmak için {remain} saniye bekleyin.", ephemeral=True)
                return

        guild = bot.get_guild(GUILD_ID)
        category = guild.get_channel(MODMAIL_CATEGORY_ID)

        # new ticket id
        STATE["last_id"] += 1
        ticket_num = STATE["last_id"]
        save_state()
        ticket_tag = f"#${ticket_num}"  # will display as #1001 in embed

        # create channel
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(read_messages=False),
            user: discord.PermissionOverwrite(read_messages=True, send_messages=True)
        }
        for role_name in STAFF_ROLES:
            role = discord.utils.get(guild.roles, name=role_name)
            if role:
                overwrites[role] = discord.PermissionOverwrite(read_messages=True, send_messages=True)

        channel_name = f"ticket-{ticket_num}-{user.id}"
        channel = await category.create_text_channel(channel_name, overwrites=overwrites)

        # store ticket in TICKETS
        TICKETS[str(ticket_num)] = {
            "id": ticket_num,
            "user_id": user.id,
            "channel_id": channel.id,
            "title": self.problem_title.value,
            "description": self.description.value,
            "created_at": datetime.utcnow().isoformat(),
            "status": "open",
            "last_activity": datetime.utcnow().isoformat(),
            "assigned_to": None,
            "internal_notes": [],
            "messages": [],
            "feedback": None
        }
        # update rate limit
        if "rate_limits" not in TICKETS:
            TICKETS["rate_limits"] = {}
        TICKETS["rate_limits"][str(user.id)] = now_ts
        save_tickets()

        # embed
        embed = discord.Embed(
            title=f"{ticket_tag} | {self.problem_title.value}",
            description=f"**Kategori:** `{self.category_name.capitalize()}`\n**Açıklama:**\n{self.description.value}",
            color=discord.Color.blue(),
            timestamp=datetime.utcnow()
        )
        embed.set_author(name=user.display_name, icon_url=user.avatar.url if user.avatar else None)
        embed.add_field(name="Başlatılma", value=TICKETS[str(ticket_num)]["created_at"], inline=True)
        embed.add_field(name="Kategori", value=self.category_name.capitalize(), inline=True)
        embed.set_footer(text=f"Ticket ID: {ticket_num}")

        staff_mentions = " ".join([f"<@&{role.id}>" for role in guild.roles if role.name in STAFF_ROLES])

        await channel.send(f"{STATUS['open']} Yeni destek talebi: {user.mention} {staff_mentions}", embed=embed, view=TicketControlView(ticket_num))
        await interaction.response.send_message("🎫 Ticket oluşturuldu. Yetkililer size yakında ulaşacak.", ephemeral=True)
        try:
            await user.send(f"📨 Talebiniz alındı. Ticket ID: {ticket_num}")
        except discord.Forbidden:
            pass

        log_channel = guild.get_channel(LOG_CHANNEL_ID)
        if log_channel:
            await log_channel.send(f"[LOG] {user.mention} yeni destek talebi açtı. Kanal: {channel.mention} | ID: {ticket_num}")

        # ensure watcher task is running
        if not inactivity_watcher.is_running():
            inactivity_watcher.start()


class TicketCategorySelect(ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="Teknik Destek", value="teknik", emoji="💻"),
            discord.SelectOption(label="Ödeme Sorunu", value="odeme", emoji="💰"),
            discord.SelectOption(label="Diğer", value="diger", emoji="❓"),
        ]
        super().__init__(placeholder="📂 Kategori Seçin", options=options, custom_id="ticket_category")

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(TicketModal(self.values[0]))

class TicketOpenView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(TicketCategorySelect())

# --- Ticket Control View (for staff) ---
class StatusSelect(ui.Select):
    def __init__(self, ticket_id):
        options = [
            discord.SelectOption(label="Beklemede", value="open", emoji="📩"),
            discord.SelectOption(label="İnceleniyor", value="reviewing", emoji="🔎"),
            discord.SelectOption(label="Yanıtlandı", value="answered", emoji="✅"),
            discord.SelectOption(label="Kapat", value="closed", emoji="🔒"),
        ]
        super().__init__(placeholder="Durum güncelle", options=options, custom_id=f"status_select_{ticket_id}")
        self.ticket_id = ticket_id

    async def callback(self, interaction: discord.Interaction):
        if not any(role.name in STAFF_ROLES for role in interaction.user.roles):
            await interaction.response.send_message("🚫 Bu işlemi yapamazsınız.", ephemeral=True)
            return
        new_status = self.values[0]
        ticket = TICKETS.get(str(self.ticket_id))
        if not ticket:
            await interaction.response.send_message("❌ Ticket bulunamadı.", ephemeral=True)
            return
        ticket["status"] = new_status
        ticket["last_activity"] = datetime.utcnow().isoformat()
        save_tickets()
        await interaction.response.send_message(f"Durum güncellendi: {STATUS[new_status]}")

class AddInternalNote(ui.Button):
    def __init__(self, ticket_id):
        super().__init__(label="📎 Dahili Not Ekle", style=discord.ButtonStyle.secondary, custom_id=f"add_note_{ticket_id}")
        self.ticket_id = ticket_id

    async def callback(self, interaction: discord.Interaction):
        if not any(role.name in STAFF_ROLES for role in interaction.user.roles):
            await interaction.response.send_message("🚫 Bu işlemi yapamazsınız.", ephemeral=True)
            return
        await interaction.response.send_modal(InternalNoteModal(self.ticket_id))

class InternalNoteModal(ui.Modal, title='Dahili Not Ekle'):
    def __init__(self, ticket_id):
        super().__init__()
        self.ticket_id = ticket_id
        self.note = ui.TextInput(label="Notunuz", style=TextStyle.long, min_length=1)
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction):
        ticket = TICKETS.get(str(self.ticket_id))
        if not ticket:
            await interaction.response.send_message("❌ Ticket bulunamadı.", ephemeral=True)
            return
        note_obj = {
            "author": interaction.user.id,
            "author_name": interaction.user.display_name,
            "content": self.note.value,
            "created_at": datetime.utcnow().isoformat()
        }
        ticket.setdefault("internal_notes", []).append(note_obj)
        ticket["last_activity"] = datetime.utcnow().isoformat()
        save_tickets()
        await interaction.response.send_message("✅ Dahili not eklendi.", ephemeral=True)

class ClaimButton(ui.Button):
    def __init__(self, ticket_id):
        super().__init__(label="✍️ Üstlen", style=discord.ButtonStyle.primary, custom_id=f"claim_{ticket_id}")
        self.ticket_id = ticket_id

    async def callback(self, interaction: discord.Interaction):
        if not any(role.name in STAFF_ROLES for role in interaction.user.roles):
            await interaction.response.send_message("🚫 Bu işlemi yapamazsınız.", ephemeral=True)
            return
        ticket = TICKETS.get(str(self.ticket_id))
        if ticket.get("assigned_to"):
            await interaction.response.send_message("⚠️ Bu ticket zaten birine atanmış.", ephemeral=True)
            return
        ticket["assigned_to"] = interaction.user.id
        ticket["last_activity"] = datetime.utcnow().isoformat()
        save_tickets()
        await interaction.response.send_message(f"✍️ {interaction.user.mention} bu talebi üstlendi.")

class CloseButton(ui.Button):
    def __init__(self, ticket_id):
        super().__init__(label="🔒 Kapat", style=discord.ButtonStyle.danger, custom_id=f"close_{ticket_id}")
        self.ticket_id = ticket_id

    async def callback(self, interaction: discord.Interaction):
        if not any(role.name in STAFF_ROLES for role in interaction.user.roles):
            await interaction.response.send_message("🚫 Bu işlemi yapamazsınız.", ephemeral=True)
            return
        await close_ticket_procedure(interaction, self.ticket_id, closed_by=interaction.user)

class TransferButton(ui.Button):
    def __init__(self, ticket_id):
        super().__init__(label="🔁 Devret", style=discord.ButtonStyle.secondary, custom_id=f"transfer_{ticket_id}")
        self.ticket_id = ticket_id

    async def callback(self, interaction: discord.Interaction):
        if not any(role.name in STAFF_ROLES for role in interaction.user.roles):
            await interaction.response.send_message("🚫 Bu işlemi yapamazsınız.", ephemeral=True)
            return
        await interaction.response.send_modal(TransferModal(self.ticket_id))

class TransferModal(ui.Modal, title='Ticket Devret'):
    def __init__(self, ticket_id):
        super().__init__()
        self.ticket_id = ticket_id
        self.user_id = ui.TextInput(label="Yetkili ID (devretmek istediğiniz yetkili) - ID girin", style=TextStyle.short)
        self.add_item(self.user_id)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            target_id = int(self.user_id.value)
        except ValueError:
            await interaction.response.send_message("🚫 Geçersiz ID.", ephemeral=True)
            return
        guild = bot.get_guild(GUILD_ID)
        member = guild.get_member(target_id)
        if not member or not any(role.name in STAFF_ROLES for role in member.roles):
            await interaction.response.send_message("🚫 Hedef yetkili bulunamadı veya yetkili değil.", ephemeral=True)
            return
        ticket = TICKETS.get(str(self.ticket_id))
        old = ticket.get("assigned_to")
        ticket["assigned_to"] = target_id
        ticket["last_activity"] = datetime.utcnow().isoformat()
        save_tickets()
        await interaction.response.send_message(f"✅ Ticket devredildi: {member.mention}")

class TicketControlView(ui.View):
    def __init__(self, ticket_id):
        super().__init__(timeout=None)
        self.ticket_id = ticket_id
        self.add_item(StatusSelect(ticket_id))
        self.add_item(ClaimButton(ticket_id))
        self.add_item(TransferButton(ticket_id))
        self.add_item(AddInternalNote(ticket_id))
        self.add_item(CloseButton(ticket_id))

# --- Close procedure ---
async def close_ticket_procedure(interaction: discord.Interaction, ticket_id: int, closed_by: discord.Member = None, auto=False):
    ticket = TICKETS.get(str(ticket_id))
    if not ticket:
        await interaction.response.send_message("❌ Ticket bulunamadı.", ephemeral=True)
        return
    channel = interaction.guild.get_channel(ticket["channel_id"]) if interaction.guild else bot.get_channel(ticket["channel_id"])
    user = await bot.fetch_user(ticket["user_id"])

    ticket["status"] = "closed"
    ticket["closed_at"] = datetime.utcnow().isoformat()
    ticket["closed_by"] = closed_by.id if closed_by else None
    save_tickets()

    # build transcript
    messages = [msg async for msg in channel.history(limit=None, oldest_first=True)]
    log_text = f"Transcript | Kanal: {channel.name} | Tarih: {datetime.utcnow()}\n\n"
    for msg in messages:
        author = msg.author
        content = msg.content
        log_text += f"[{msg.created_at.strftime('%Y-%m-%d %H:%M:%S')}] {author}: {content}\n"

    transcript_file = discord.File(io.StringIO(log_text), filename=f"{channel.name}-transcript.txt")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"📄 Ticket transcript ({channel.name}) - ID: {ticket_id}", file=transcript_file)

    # summary embed to user and log
    embed = discord.Embed(title=f"Ticket Özet | ID: {ticket_id}", color=discord.Color.green(), timestamp=datetime.utcnow())
    embed.add_field(name="Başlık", value=ticket.get("title"), inline=False)
    embed.add_field(name="Açıklama", value=ticket.get("description")[:1000] if ticket.get("description") else "-", inline=False)
    embed.add_field(name="Açan", value=f"<@{ticket.get('user_id')}>", inline=True)
    closer_name = closed_by.display_name if closed_by else (str(ticket.get("closed_by")) if ticket.get("closed_by") else "-")
    embed.add_field(name="Kapatıldı / Yanıtlayan", value=closer_name, inline=True)
    embed.add_field(name="Oluşturulma", value=ticket.get("created_at"), inline=True)
    embed.add_field(name="Kapanma", value=ticket.get("closed_at"), inline=True)

    try:
        await user.send("🔒 Destek talebiniz kapatıldı. Özet aşağıdadır:", embed=embed)
    except discord.Forbidden:
        pass

    if log_channel:
        await log_channel.send(embed=embed)

    # feedback: send rating buttons to user
    try:
        await send_feedback_message(user, ticket_id)
    except Exception:
        pass

    # delete channel after short delay
    await asyncio.sleep(2)
    try:
        await channel.delete()
    except Exception:
        pass

# === FEEDBACK BUTTON: sadece 1 kez kullanılabilir ===
class FeedbackButton(ui.Button):
    def __init__(self, rating, ticket_id):
        super().__init__(label=str(rating), style=discord.ButtonStyle.secondary, custom_id=f"feedback_{ticket_id}_{rating}")
        self.rating = rating
        self.ticket_id = ticket_id

    async def callback(self, interaction: discord.Interaction):
        ticket = TICKETS.get(str(self.ticket_id))
        if not ticket:
            await interaction.response.send_message("❌ Ticket bulunamadı.", ephemeral=True)
            return

        # kullanıcı zaten feedback bırakmış mı kontrol et
        if ticket.get("feedback") is not None:
            await interaction.response.send_message("⚠️ Bu ticket için zaten değerlendirme yapıldı.", ephemeral=True)
            return

        ticket["feedback"] = {
            "rating": self.rating,
            "from": interaction.user.id,
            "at": datetime.now(timezone.utc).isoformat()
        }
        save_tickets()
        await interaction.response.send_message(f"✅ Değerlendirmeniz alındı: {self.rating}/5", ephemeral=True)

        # butonları devre dışı bırak (artık tekrar basılamasın)
        for child in self.view.children:
            child.disabled = True
        await interaction.message.edit(view=self.view)


# inactivity watcher
@tasks.loop(minutes=5)
async def inactivity_watcher():
    now = datetime.utcnow()
    to_close = []
    for tid, ticket in list(TICKETS.items()):
        if tid == "rate_limits":
            continue
        last = datetime.fromisoformat(ticket.get("last_activity"))
        status = ticket.get("status")
        if status != "closed" and (now - last).total_seconds() > INACTIVITY_SECONDS:
            to_close.append(int(tid))
    if not to_close:
        return
    guild = bot.get_guild(GUILD_ID)
    log_channel = guild.get_channel(LOG_CHANNEL_ID) if guild else None
    for tid in to_close:
        # perform auto-close (no interaction object); simulate an ephemeral interaction using a fake context via log channel
        ticket = TICKETS.get(str(tid))
        if not ticket:
            continue
        ticket["status"] = "closed"
        ticket["closed_at"] = datetime.utcnow().isoformat()
        ticket["closed_by"] = None
        save_tickets()
        # send user a DM
        try:
            user = await bot.fetch_user(ticket["user_id"])
            await user.send(f"🔒 Ticket ID {tid} otomatik olarak kapanmıştır (1 saat etkinlik yok).")
        except Exception:
            pass
        # close channel if exists
        try:
            ch = guild.get_channel(ticket["channel_id"]) if guild else None
            if ch:
                await ch.delete()
        except Exception:
            pass
        if log_channel:
            await log_channel.send(f"🔒 Ticket ID {tid} otomatik kapatıldı (etkinlik yok).")

# --- EVENTS TO TRACK MESSAGES INSIDE TICKETS ---
@bot.event
async def on_message(message):
    if message.author.bot:
        return

    # if DM to bot: ask to use panel if no ticket exists
    if isinstance(message.channel, discord.DMChannel):
        guild = bot.get_guild(GUILD_ID)
        category = guild.get_channel(MODMAIL_CATEGORY_ID)
        existing = None
        for t in TICKETS.values():
            if isinstance(t, dict) and t.get("user_id") == message.author.id and t.get("status") != "closed":
                existing = t
                break
        if not existing:
            await message.channel.send("📩 Lütfen sunucudaki ticket panelini kullanarak ticket açın.")
            return
        else:
            # forward message to channel
            ch = bot.get_channel(existing["channel_id"])
            if ch:
                embed = discord.Embed(description=message.content, timestamp=datetime.utcnow())
                embed.set_author(name=message.author.display_name, icon_url=message.author.avatar.url if message.author.avatar else None)
                await ch.send(f"💬 **{message.author.name}** (DM):", embed=embed)
                existing["messages"].append({"from": message.author.id, "content": message.content, "at": datetime.utcnow().isoformat()})
                existing["last_activity"] = datetime.utcnow().isoformat()
                save_tickets()
            return

    # inside guild: if channel is a ticket, store messages and update last_activity
    for tid, ticket in TICKETS.items():
        if tid == "rate_limits":
            continue
        if isinstance(ticket, dict) and message.channel.id == ticket.get("channel_id"):
            ticket.setdefault("messages", []).append({"from": message.author.id, "content": message.content, "at": datetime.utcnow().isoformat()})
            ticket["last_activity"] = datetime.utcnow().isoformat()
            save_tickets()
            break

    await bot.process_commands(message)

# === Slash commands & utilities ===
@bot.event
async def on_ready():
    guild = discord.Object(id=GUILD_ID)
    await bot.tree.sync(guild=guild)
    print("✅ Slash komutları sunucuya yüklendi:", bot.user)
    print(f"✅ Bot aktif: {bot.user}")
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name="Ticket"))

    panel_channel = bot.get_channel(PANEL_CHANNEL_ID)
    if panel_channel is None:
        print("❌ Panel kanalı bulunamadı. ID'yi kontrol et.")
    else:
        # ensure panel exists
        async for msg in panel_channel.history(limit=20):
            if msg.author.id == bot.user.id and msg.embeds and "Talebini Oluştur!" in msg.embeds[0].title:
                print("📌 Ticket paneli zaten gönderilmiş.")
                break
        else:
            await send_ticket_panel(panel_channel)

# send panel
async def send_ticket_panel(channel):
    embed = discord.Embed(
        title="📩 Talebini Oluştur!",
        description=(
            "Aşağıdaki butonu kullanarak destek talebi (ticket) oluşturabilirsiniz.\n"
            "**Destek türünü** seçmeniz istenecek.\n\n"
            "📌 *Yetkililer en kısa sürede size yardımcı olacak.*"
        ),
        color=discord.Color.from_rgb(46, 204, 113)
    )
    embed.set_thumbnail(url="https://emoji.discadia.com/emojis/187b52f2-ff3c-41f6-9b87-b5bbccbd05da.png")
    embed.set_footer(text="Flare Boat Destek Sistemi • 2025")
    await channel.send(embed=embed, view=TicketOpenView())

# ticketpanel command
@bot.tree.command(name="ticketpanel", description="Ticket panelini gönderir.")
@app_commands.default_permissions(administrator=True)
async def ticketpanel_slash(interaction: discord.Interaction):
    await interaction.response.send_message("Ticket paneli gönderiliyor...", ephemeral=True)
    panel_channel = bot.get_channel(PANEL_CHANNEL_ID)
    if panel_channel:
        await send_ticket_panel(panel_channel)
    else:
        await interaction.response.send_message("❌ Panel kanalı bulunamadı.", ephemeral=True)

@bot.command(name="yetkilidurumu")
async def yetkilidurumu(ctx):
    # örnek: yetkililerin ortalama puanlarını hesapla
    results = {}
    for ticket in TICKETS.values():
        fb = ticket.get("feedback")
        if fb:
            uid = fb["from"]
            results.setdefault(uid, []).append(fb["rating"])

    if not results:
        await ctx.send("Henüz değerlendirme yok.")
        return

    msg = "**Yetkili Durumları (Ortalama Puanlar)**\n"
    for uid, ratings in results.items():
        avg = sum(ratings) / len(ratings)
        user = await bot.fetch_user(uid)
        msg += f"👤 {user.name}: {avg:.2f} / 5\n"

    await ctx.send(msg)

# === BLACKLIST KOMUTU (Slash) ===
@bot.tree.command(name="blacklist", description="Bir kullanıcıyı kara listeye ekler.")
@app_commands.default_permissions(manage_roles=True)
@app_commands.describe(
    user="Kara listeye eklenecek kullanıcı",
    duration="Süre (ör: 2h, 1d, 30m). Kalıcı için boş bırakın.",
    reason="Kara liste sebebi"
)
async def blacklist_slash(
    interaction: discord.Interaction,
    user: discord.Member,
    duration: str = None,
    reason: str = "Belirtilmedi"
):
    if duration:
        match = re.match(r"(\d+)([hmd])", duration)
        if not match:
            await interaction.response.send_message("🚫 Geçersiz süre formatı. Örnek: `1h`, `2d`, `30m`", ephemeral=True)
            return
        value, unit = match.groups()
        value = int(value)
        seconds = 0
        if unit == 'h':
            seconds = value * 3600
        elif unit == 'd':
            seconds = value * 86400
        elif unit == 'm':
            seconds = value * 60
        expires_at = (datetime.utcnow() + timedelta(seconds=seconds)).isoformat()
    else:
        expires_at = 'inf'

    BLACKLIST[str(user.id)] = {
        "reason": reason,
        "by": interaction.user.id,
        "by_name": interaction.user.display_name,
        "added_at": datetime.utcnow().isoformat(),
        "expires_at": expires_at
    }
    save_blacklist()
    await interaction.response.send_message(f"🚫 {user.mention} kara listeye alındı. Sebep: {reason}", ephemeral=True)



# whitelist command
@bot.tree.command(name="whitelist", description="Bir kullanıcıyı kara listeden çıkarır.")
@app_commands.default_permissions(manage_roles=True)
@app_commands.describe(user="Kara listeden çıkarılacak kullanıcı")
async def whitelist_slash(interaction: discord.Interaction, user: discord.Member):
    if str(user.id) in BLACKLIST:
        del BLACKLIST[str(user.id)]
        save_blacklist()
        await interaction.response.send_message(f"✅ {user.mention} kara listeden çıkarıldı.", ephemeral=True)
    else:
        await interaction.response.send_message("❌ Bu kullanıcı kara listede değil.", ephemeral=True)

# view blacklist detail
@bot.tree.command(name="blacklistinfo", description="Kara liste bilgisini gösterir.")
@app_commands.default_permissions(manage_roles=True)
@app_commands.describe(user="Kullanıcı")
async def blacklistinfo_slash(interaction: discord.Interaction, user: discord.Member):
    info = BLACKLIST.get(str(user.id))
    if not info:
        await interaction.response.send_message("❌ Bu kullanıcı kara listede değil.", ephemeral=True)
        return
    embed = discord.Embed(title=f"Kara Liste Bilgisi - {user}")
    embed.add_field(name="Sebep", value=info.get("reason"))
    embed.add_field(name="Ekleyen", value=info.get("by_name"))
    embed.add_field(name="Eklendiği zaman", value=info.get("added_at"))
    embed.add_field(name="Bitiş", value=info.get("expires_at"))
    await interaction.response.send_message(embed=embed, ephemeral=True)

# reply command (owner to DM user)
@bot.tree.command(name="reply", description="Kullanıcıya DM üzerinden yanıt gönderir.")
@app_commands.describe(user="Yanıt gönderilecek kullanıcı", message="Yanıt mesajı")
async def reply_slash(interaction: discord.Interaction, user: discord.Member, message: str):
    if not any(role.name in STAFF_ROLES for role in interaction.user.roles):
        await interaction.response.send_message("🚫 Bu komutu kullanamazsınız.", ephemeral=True)
        return
    try:
        await user.send(f"**Yetkili Yanıtı:** {message}")
        await interaction.response.send_message(f"✅ Yanıt başarıyla {user.mention}'a gönderildi.", ephemeral=True)
    except discord.Forbidden:
        await interaction.response.send_message("❌ Kullanıcının DM'leri kapalı olduğu için mesaj gönderilemedi.", ephemeral=True)

# mytickets command
@bot.tree.command(name="mytickets", description="Geçmiş ve aktif ticketlerinizi listeler.")
async def mytickets_slash(interaction: discord.Interaction):
    uid = interaction.user.id
    embed = discord.Embed(title="Sizin Ticketleriniz", description="Aktif ve geçmiş ticketlerinizi listeler.")
    found = False
    for tid, t in TICKETS.items():
        if tid == "rate_limits":
            continue
        if t.get("user_id") == uid:
            found = True
            status = t.get("status")
            embed.add_field(name=f"ID: {t.get('id')} | {t.get('title')}", value=f"Durum: {status} | Oluşturulma: {t.get('created_at')}", inline=False)
    if not found:
        embed.description = "Herhangi bir ticket bulunamadı."
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ticketdevret command (slash alternative) - transfer via command
@bot.tree.command(name="ticketdevret", description="Aktif bir ticketi başka bir yetkiliye devreder.")
@app_commands.default_permissions(manage_roles=True)
@app_commands.describe(ticket_id="Ticket ID", target="Devredilecek yetkili")
async def ticketdevret_slash(interaction: discord.Interaction, ticket_id: int, target: discord.Member):
    ticket = TICKETS.get(str(ticket_id))
    if not ticket:
        await interaction.response.send_message("❌ Ticket bulunamadı.", ephemeral=True)
        return
    if not any(role.name in STAFF_ROLES for role in target.roles):
        await interaction.response.send_message("🚫 Hedef kullanıcısı bir yetkili değil.", ephemeral=True)
        return
    ticket["assigned_to"] = target.id
    ticket["last_activity"] = datetime.utcnow().isoformat()
    save_tickets()
    await interaction.response.send_message(f"✅ Ticket {ticket_id} başarıyla {target.mention} kişisine devredildi.", ephemeral=True)

# run the bot
try:
    bot.run(config["BOT_TOKEN"])
except KeyError:
    print("Hata: config.json dosyasında 'BOT_TOKEN' bulunamadı.")
except Exception as e:
    print(f"Bot çalışırken bir hata oluştu: {e}")
