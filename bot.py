import asyncio
import base64
import os
import re
import traceback
from collections import deque

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import yt_dlp

load_dotenv()

BOT_TOKEN = os.getenv("DISCORD_TOKEN")
COMMAND_PREFIX = "!"
EMBED_COLOR = 0x1DB954
BOT_STATUS = "/bé bo"

YTDL_PROXY = os.getenv("YTDL_PROXY")
GUILD_ID = os.getenv("GUILD_ID")  # Tùy chọn: sync lệnh nhanh vào 1 server
YTDL_CLIENTS = os.getenv("YTDL_CLIENTS")  # Tùy chọn: vd "tv,ios,web_safari"

COOKIE_FILE = "cookies.txt"
TEMP_COOKIE_FILE = "/tmp/cookies.txt"


def is_valid_netscape_cookies(text: str) -> bool:
    if not text:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False

    first = lines[0]
    if not (
        first.startswith("# Netscape HTTP Cookie File")
        or first.startswith("# HTTP Cookie File")
    ):
        return False

    return any(("\t" in ln and not ln.startswith("#")) for ln in lines)


def looks_like_cookie_header(text: str) -> bool:
    if not text:
        return False
    t = text.strip()
    if "\t" in t or t.startswith("# Netscape"):
        return False
    return "=" in t and ";" in t


def prepare_cookies():
    """
    Trả về:
      - (cookiefile, None) nếu có file Netscape hợp lệ
      - (None, cookie_header) nếu có chuỗi Cookie header
      - (None, None) nếu không có cookies
    """
    # 1. File cookies.txt trong project
    if os.path.isfile(COOKIE_FILE):
        try:
            with open(COOKIE_FILE, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()

            if is_valid_netscape_cookies(content):
                print("[OK] Đã nạp cookies.txt đúng định dạng Netscape.")
                return COOKIE_FILE, None
            else:
                print("[WARN] cookies.txt không đúng định dạng Netscape -> bỏ qua.")
        except Exception as e:
            print(f"[WARN] Không đọc được cookies.txt: {e}")

    # 2. Biến môi trường YTDL_COOKIES / YTDL_COOKIES_B64
    raw = os.getenv("YTDL_COOKIES")
    b64 = os.getenv("YTDL_COOKIES_B64")

    if not raw and b64:
        try:
            raw = base64.b64decode(b64).decode("utf-8", errors="ignore")
        except Exception as e:
            print(f"[WARN] Không decode được YTDL_COOKIES_B64: {e}")
            raw = None

    if raw:
        raw = raw.strip()

        if is_valid_netscape_cookies(raw):
            try:
                with open(TEMP_COOKIE_FILE, "w", encoding="utf-8") as f:
                    f.write(raw)
                print("[OK] Đã nạp cookies từ biến môi trường (Netscape).")
                return TEMP_COOKIE_FILE, None
            except Exception as e:
                print(f"[WARN] Không ghi được temp cookies: {e}")

        elif looks_like_cookie_header(raw):
            print("[OK] Đã nạp cookies từ biến môi trường (Cookie header).")
            return None, raw

        else:
            print("[WARN] YTDL_COOKIES không đúng Netscape lẫn Cookie header -> bỏ qua.")

    return None, None


COOKIEFILE, COOKIE_HEADER = prepare_cookies()


def get_ytdl_options():
    opts = {
        # Selector linh hoạt: ưu tiên audio, fallback sang best, cuối cùng là b (bất kỳ)
        "format": "bestaudio[ext=m4a]/bestaudio/best/b",
        "noplaylist": False,
        "nocheckcertificate": True,
        "ignoreerrors": False,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "default_search": "ytsearch",
        "source_address": "0.0.0.0",
        "geo_bypass": True,
        "socket_timeout": 20,
        "retries": 5,
        "fragment_retries": 5,
        "skip_unavailable_fragments": True,
        "cachedir": False,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.youtube.com/",
        },
    }

    if YTDL_PROXY:
        opts["proxy"] = YTDL_PROXY

    if COOKIEFILE:
        opts["cookiefile"] = COOKIEFILE
    elif COOKIE_HEADER:
        opts["http_headers"]["Cookie"] = COOKIE_HEADER

    # Chỉ ép player_client nếu bạn set env YTDL_CLIENTS.
    # Mặc định để yt-dlp tự chọn client tối ưu theo phiên bản mới.
    if YTDL_CLIENTS:
        clients = [c.strip() for c in YTDL_CLIENTS.split(",") if c.strip()]
        if clients:
            opts["extractor_args"] = {
                "youtube": {
                    "player_client": clients,
                }
            }

    return opts


FFMPEG_OPTIONS = {
    "before_options": (
        "-reconnect 1 "
        "-reconnect_streamed 1 "
        "-reconnect_delay_max 5 "
        "-nostdin "
        "-hide_banner "
        "-loglevel error"
    ),
    "options": "-vn -bufsize 512k",
}


async def safe_followup(interaction: discord.Interaction, **kwargs):
    try:
        return await interaction.followup.send(**kwargs)
    except discord.NotFound as e:
        if getattr(e, "code", None) == 10062:
            print("[WARN] Interaction expired (10062).")
        else:
            print(f"[WARN] followup NotFound: {e}")
    except discord.HTTPException as e:
        print(f"[WARN] followup HTTPException: {e}")


class YTDLSource(discord.PCMVolumeTransformer):
    def __init__(self, source, *, data, volume=0.5):
        super().__init__(source, volume)
        self.data = data
        self.title = data.get("title", "Unknown")
        self.url = data.get("webpage_url", "")
        self.duration = data.get("duration", 0)
        self.thumbnail = data.get("thumbnail", "")
        self.uploader = data.get("uploader", "Unknown")

    @classmethod
    async def from_url(cls, url, *, loop=None):
        loop = loop or asyncio.get_running_loop()

        def _extract():
            with yt_dlp.YoutubeDL(get_ytdl_options()) as ydl:
                return ydl.extract_info(url, download=False)

        try:
            data = await asyncio.wait_for(
                loop.run_in_executor(None, _extract),
                timeout=90,
            )
        except asyncio.TimeoutError:
            raise ValueError("Hết thời gian lấy thông tin bài hát (yt-dlp timeout).")

        if data is None:
            raise ValueError("Không thể lấy thông tin bài hát.")

        if "entries" in data:
            entries = [e for e in data["entries"] if e and e.get("url")]
            if not entries:
                raise ValueError("Playlist trống hoặc không có bài hợp lệ.")
            return [cls._make(e) for e in entries]

        return [cls._make(data)]

    @classmethod
    def _make(cls, data):
        stream_url = data.get("url")
        if not stream_url:
            raise ValueError("Không lấy được link stream audio.")

        return cls(
            discord.FFmpegPCMAudio(stream_url, **FFMPEG_OPTIONS),
            data=data,
        )

    @staticmethod
    def fmt_dur(sec):
        if not sec:
            return "Live"
        m, s = divmod(int(sec), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class MusicPlayer:
    def __init__(self, guild_id):
        self.guild_id = guild_id
        self.queue = deque()
        self.current = None
        self.loop = False
        self.loop_queue = False
        self.volume = 0.5

    def add(self, sources):
        self.queue.extend(sources)

    def next(self):
        if self.loop and self.current:
            return self.current

        if self.loop_queue and self.current:
            self.queue.append(self.current)

        if self.queue:
            self.current = self.queue.popleft()
            return self.current

        self.current = None
        return None

    def clear(self):
        self.queue.clear()
        self.current = None


class MusicCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.players = {}
        self.locks = {}

    def get_player(self, guild_id):
        if guild_id not in self.players:
            self.players[guild_id] = MusicPlayer(guild_id)
        return self.players[guild_id]

    def get_lock(self, guild_id):
        if guild_id not in self.locks:
            self.locks[guild_id] = asyncio.Lock()
        return self.locks[guild_id]

    async def ensure_voice(self, guild, channel):
        vc = guild.voice_client

        if vc is not None:
            is_closing = getattr(vc, "is_closing", lambda: False)()
            if not vc.is_connected() or is_closing:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
                vc = None

        if vc is None:
            last_err = None
            for _ in range(2):
                try:
                    vc = await channel.connect(
                        timeout=15.0,
                        reconnect=True,
                        self_deaf=True,
                    )
                    return vc
                except Exception as e:
                    last_err = e
                    existing = guild.voice_client
                    if existing:
                        try:
                            await existing.disconnect(force=True)
                        except Exception:
                            pass
                    await asyncio.sleep(1)

            raise last_err

        if vc.channel != channel:
            await vc.move_to(channel)

        return vc

    def _after(self, guild, error=None):
        if error:
            print(f"[ERROR] Playback error: {error}")

        if self.bot.is_closed():
            return

        player = self.get_player(guild.id)
        vc = guild.voice_client

        if not vc or not vc.is_connected():
            return

        source = player.next()
        if source:
            try:
                vc.play(source, after=lambda e: self._after(guild, e))
                if vc.source:
                    vc.source.volume = player.volume
            except Exception as e:
                print(f"[ERROR] Cannot play next track: {e}")
                player.current = None
                self._after(guild)

    @app_commands.command(name="play", description="Phát nhạc từ link hoặc tên bài")
    @app_commands.describe(query="Link YouTube hoặc tên bài hát")
    async def play(self, interaction: discord.Interaction, query: str):
        # Defer ngay lập tức để tránh lỗi 10062 Unknown interaction
        try:
            await interaction.response.defer(thinking=True)
        except discord.NotFound:
            return

        if not interaction.user.voice or not interaction.user.voice.channel:
            return await safe_followup(
                interaction,
                embed=discord.Embed(
                    description="Bạn cần vào kênh thoại trước!",
                    color=0xFF4444,
                ),
            )

        vc_channel = interaction.user.voice.channel
        guild = interaction.guild

        if not re.match(r"https?://", query):
            query = f"ytsearch:{query}"

        try:
            sources = await YTDLSource.from_url(query, loop=self.bot.loop)
        except yt_dlp.utils.DownloadError as e:
            msg = str(e)

            if "not available in your country" in msg or "available in Viet Nam" in msg:
                tip = (
                    "Video bị chặn theo vùng. Cần proxy/VPN đúng quốc gia "
                    "(đặt biến môi trường YTDL_PROXY)."
                )
            elif "Requested format is not available" in msg:
                tip = (
                    "YouTube không trả định dạng audio khả dụng. "
                    "Hãy chắc chắn Railway đã cài `ffmpeg` + `deno`, "
                    "và `yt-dlp` là bản mới nhất (`yt-dlp[default]`)."
                )
            elif "Sign in to confirm" in msg or "bot" in msg.lower():
                tip = (
                    "YouTube yêu cầu xác thực/bot-check. "
                    "Thêm cookies (tài khoản phụ) qua `cookies.txt` đúng Netscape "
                    "hoặc biến môi trường `YTDL_COOKIES`."
                )
            elif "403" in msg:
                tip = (
                    "Lỗi 403: YouTube chặn request. Thử link khác "
                    "hoặc thêm cookies/proxy."
                )
            elif "Private" in msg:
                tip = "Video này đang ở chế độ riêng tư."
            else:
                tip = f"Không tải được: {msg[:200]}"

            return await safe_followup(
                interaction,
                embed=discord.Embed(description=tip, color=0xFF4444),
            )
        except Exception as e:
            return await safe_followup(
                interaction,
                embed=discord.Embed(description=f"Lỗi: {e}", color=0xFF4444),
            )

        lock = self.get_lock(guild.id)

        async with lock:
            try:
                vc = await self.ensure_voice(guild, vc_channel)
            except Exception as e:
                return await safe_followup(
                    interaction,
                    embed=discord.Embed(
                        description=f"Lỗi kết nối voice: {e}",
                        color=0xFF4444,
                    ),
                )

            player = self.get_player(guild.id)
            player.add(sources)

            if not vc.is_playing() and not vc.is_paused():
                source = player.next()
                if source:
                    try:
                        vc.play(source, after=lambda e: self._after(guild, e))
                        if vc.source:
                            vc.source.volume = player.volume
                    except Exception as e:
                        return await safe_followup(
                            interaction,
                            embed=discord.Embed(
                                description=f"Lỗi phát nhạc: {e}",
                                color=0xFF4444,
                            ),
                        )

                    embed = discord.Embed(
                        title="Now Playing",
                        description=f"[{source.title}]({source.url})",
                        color=EMBED_COLOR,
                    )
                    embed.add_field(
                        name="Duration",
                        value=YTDLSource.fmt_dur(source.duration),
                    )
                    embed.add_field(name="Channel", value=source.uploader)
                    if source.thumbnail:
                        embed.set_thumbnail(url=source.thumbnail)
                    embed.set_footer(
                        text=f"Requested by {interaction.user.display_name}"
                    )
                    return await safe_followup(interaction, embed=embed)

            added = sources[0]
            embed = discord.Embed(
                title="Added to Queue",
                description=f"[{added.title}]({added.url})",
                color=EMBED_COLOR,
            )
            embed.add_field(
                name="Duration",
                value=YTDLSource.fmt_dur(added.duration),
            )
            embed.add_field(name="Position", value=f"#{len(player.queue)}")
            if len(sources) > 1:
                embed.add_field(
                    name="Playlist",
                    value=f"Added {len(sources)} tracks",
                    inline=False,
                )
            if added.thumbnail:
                embed.set_thumbnail(url=added.thumbnail)

            await safe_followup(interaction, embed=embed)

    @app_commands.command(name="join", description="Bot tham gia kênh thoại của bạn")
    async def join(self, interaction: discord.Interaction):
        try:
            await interaction.response.defer(ephemeral=True)
        except discord.NotFound:
            return

        if not interaction.user.voice or not interaction.user.voice.channel:
            return await safe_followup(
                interaction,
                embed=discord.Embed(
                    description="Bạn cần vào kênh thoại trước!",
                    color=0xFF4444,
                ),
                ephemeral=True,
            )

        vc_channel = interaction.user.voice.channel
        guild = interaction.guild
        lock = self.get_lock(guild.id)

        async with lock:
            try:
                vc = await self.ensure_voice(guild, vc_channel)
                if vc.channel == vc_channel:
                    await safe_followup(
                        interaction,
                        embed=discord.Embed(
                            description="✅ Bot đã tham gia kênh thoại!",
                            color=EMBED_COLOR,
                        ),
                        ephemeral=True,
                    )
            except Exception as e:
                await safe_followup(
                    interaction,
                    embed=discord.Embed(
                        description=f"Lỗi khi join: {e}",
                        color=0xFF4444,
                    ),
                    ephemeral=True,
                )

    @app_commands.command(name="loop", description="Bật/tắt lặp lại bài hiện tại")
    async def loop(self, interaction: discord.Interaction):
        player = self.get_player(interaction.guild.id)
        player.loop = not player.loop
        if player.loop:
            player.loop_queue = False

        status = (
            "✅ Đã bật **TREO** bài hiện tại"
            if player.loop
            else "❌ Đã tắt treo bài"
        )
        await interaction.response.send_message(
            embed=discord.Embed(description=status, color=EMBED_COLOR)
        )

    @app_commands.command(name="loopqueue", description="Bật/tắt lặp lại toàn bộ hàng chờ")
    async def loopqueue(self, interaction: discord.Interaction):
        player = self.get_player(interaction.guild.id)
        player.loop_queue = not player.loop_queue
        if player.loop_queue:
            player.loop = False

        status = (
            "✅ Đã bật **TREO HÀNG CHỜ**"
            if player.loop_queue
            else "❌ Đã tắt treo hàng chờ"
        )
        await interaction.response.send_message(
            embed=discord.Embed(description=status, color=EMBED_COLOR)
        )

    @app_commands.command(name="skip", description="Bỏ qua bài hiện tại")
    async def skip(self, interaction: discord.Interaction):
        guild = interaction.guild
        lock = self.get_lock(guild.id)

        async with lock:
            vc = guild.voice_client
            if not vc or not vc.is_connected() or not vc.is_playing():
                return await interaction.response.send_message(
                    embed=discord.Embed(
                        description="Không có bài nào đang phát.",
                        color=0xFF4444,
                    ),
                    ephemeral=True,
                )
            try:
                vc.stop()
            except Exception:
                pass

        await interaction.response.send_message(
            embed=discord.Embed(description="Skipped!", color=EMBED_COLOR)
        )

    @app_commands.command(name="stop", description="Dừng nhạc và rời kênh")
    async def stop(self, interaction: discord.Interaction):
        guild = interaction.guild
        lock = self.get_lock(guild.id)

        async with lock:
            player = self.get_player(guild.id)
            player.clear()

            vc = guild.voice_client
            if vc:
                try:
                    if vc.is_playing() or vc.is_paused():
                        vc.stop()
                except Exception:
                    pass
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass

        await interaction.response.send_message(
            embed=discord.Embed(
                description="Stopped and left voice channel.",
                color=EMBED_COLOR,
            )
        )

    @app_commands.command(name="pause", description="Tạm dừng nhạc")
    async def pause(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if vc and vc.is_connected() and vc.is_playing():
            try:
                vc.pause()
            except Exception:
                pass
            await interaction.response.send_message(
                embed=discord.Embed(description="Paused.", color=EMBED_COLOR)
            )
        else:
            await interaction.response.send_message(
                embed=discord.Embed(
                    description="Không có gì đang phát.",
                    color=0xFF4444,
                ),
                ephemeral=True,
            )

    @app_commands.command(name="resume", description="Tiếp tục phát nhạc")
    async def resume(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if vc and vc.is_connected() and vc.is_paused():
            try:
                vc.resume()
            except Exception:
                pass
            await interaction.response.send_message(
                embed=discord.Embed(description="Resumed!", color=EMBED_COLOR)
            )
        else:
            await interaction.response.send_message(
                embed=discord.Embed(
                    description="Bot không đang tạm dừng.",
                    color=0xFF4444,
                ),
                ephemeral=True,
            )

    @app_commands.command(name="queue", description="Xem hàng chờ")
    async def queue_cmd(self, interaction: discord.Interaction):
        player = self.get_player(interaction.guild.id)
        embed = discord.Embed(title="Queue", color=EMBED_COLOR)

        if player.current:
            loop_status = ""
            if player.loop:
                loop_status = " | 🔁 Treo bài"
            elif player.loop_queue:
                loop_status = " | 🔁 Treo hàng chờ"

            embed.add_field(
                name="Now Playing",
                value=(
                    f"[{player.current.title}]({player.current.url}) "
                    f"`{YTDLSource.fmt_dur(player.current.duration)}`{loop_status}"
                ),
                inline=False,
            )

        if player.queue:
            lines = []
            for i, s in enumerate(list(player.queue)[:15], 1):
                lines.append(
                    f"`{i}.` [{s.title}]({s.url}) "
                    f"`{YTDLSource.fmt_dur(s.duration)}`"
                )
            if len(player.queue) > 15:
                lines.append(f"...and {len(player.queue) - 15} more")
            embed.add_field(name="Up Next", value="\n".join(lines), inline=False)

        if not player.current and not player.queue:
            embed.description = "Queue is empty."

        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="volume", description="Điều chỉnh âm lượng (0-200)")
    @app_commands.describe(level="Âm lượng từ 0 đến 200")
    async def volume(self, interaction: discord.Interaction, level: int):
        if not (0 <= level <= 200):
            return await interaction.response.send_message(
                embed=discord.Embed(
                    description="Âm lượng phải từ 0 đến 200.",
                    color=0xFF4444,
                ),
                ephemeral=True,
            )

        player = self.get_player(interaction.guild.id)
        player.volume = level / 100

        vc = interaction.guild.voice_client
        if vc and vc.source:
            try:
                vc.source.volume = player.volume
            except Exception:
                pass

        await interaction.response.send_message(
            embed=discord.Embed(
                description=f"Volume set to {level}%",
                color=EMBED_COLOR,
            )
        )

    @app_commands.command(name="nowplaying", description="Xem bài đang phát")
    async def nowplaying(self, interaction: discord.Interaction):
        player = self.get_player(interaction.guild.id)
        if not player.current:
            return await interaction.response.send_message(
                embed=discord.Embed(
                    description="Không có bài nào đang phát.",
                    color=0xFF4444,
                ),
                ephemeral=True,
            )

        s = player.current
        embed = discord.Embed(
            title="Now Playing",
            description=f"[{s.title}]({s.url})",
            color=EMBED_COLOR,
        )
        embed.add_field(name="Duration", value=YTDLSource.fmt_dur(s.duration))
        embed.add_field(name="Channel", value=s.uploader)

        loop_status = ""
        if player.loop:
            loop_status = "🔁 **Treo bài hiện tại**"
        elif player.loop_queue:
            loop_status = "🔁 **Treo toàn bộ hàng chờ**"
        if loop_status:
            embed.add_field(name="Loop", value=loop_status, inline=False)

        if s.thumbnail:
            embed.set_thumbnail(url=s.thumbnail)

        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="leave", description="Bot rời kênh thoại")
    async def leave(self, interaction: discord.Interaction):
        guild = interaction.guild
        lock = self.get_lock(guild.id)

        async with lock:
            player = self.get_player(guild.id)
            player.clear()

            vc = guild.voice_client
            if vc:
                try:
                    if vc.is_playing() or vc.is_paused():
                        vc.stop()
                except Exception:
                    pass
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass

        await interaction.response.send_message(
            embed=discord.Embed(
                description="Left voice channel.",
                color=EMBED_COLOR,
            )
        )


intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True


class MusicBot(commands.Bot):
    async def setup_hook(self):
        await self.add_cog(MusicCog(self))

        try:
            if GUILD_ID:
                guild_obj = discord.Object(id=int(GUILD_ID))
                self.tree.copy_global_to(guild=guild_obj)
                synced = await self.tree.sync(guild=guild_obj)
                print(f"[OK] Synced {len(synced)} commands to guild {GUILD_ID}.")
            else:
                synced = await self.tree.sync()
                print(f"[OK] Synced {len(synced)} global commands.")
        except Exception as e:
            print(f"[ERROR] Sync failed: {e}")
            traceback.print_exc()


bot = MusicBot(command_prefix=COMMAND_PREFIX, intents=intents)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    print(f"[ERROR] Slash command error: {error}")
    traceback.print_exc()
    try:
        if interaction.response.is_done():
            await safe_followup(
                interaction,
                embed=discord.Embed(
                    description=f"Lỗi: {error}",
                    color=0xFF4444,
                ),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                embed=discord.Embed(
                    description=f"Lỗi: {error}",
                    color=0xFF4444,
                ),
                ephemeral=True,
            )
    except Exception:
        pass


@bot.event
async def on_ready():
    print(f"[OK] Bot online: {bot.user}")
    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.listening,
            name=BOT_STATUS,
        )
    )


@bot.event
async def on_voice_state_update(member, before, after):
    if member.id != bot.user.id:
        return

    if after.channel is None and member.guild:
        cog = bot.get_cog("MusicCog")
        if cog:
            player = cog.players.get(member.guild.id)
            if player:
                player.clear()


if __name__ == "__main__":
    if not BOT_TOKEN:
        print("[ERROR] Điền DISCORD_TOKEN vào biến môi trường trước!")
        exit(1)
    bot.run(BOT_TOKEN)