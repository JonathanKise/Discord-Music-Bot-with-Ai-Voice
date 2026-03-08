import os
import shutil
import asyncio
import json
import random
import time
import concurrent.futures
from collections import deque
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import discord
from discord.ext import commands
from discord import app_commands
import yt_dlp
from dotenv import load_dotenv
from mutagen.mp3 import MP3
import requests
from bs4 import BeautifulSoup
from elevenlabs.client import ElevenLabs

# ====================
# ENV / CONFIG
# ====================
load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
if not DISCORD_TOKEN:
    raise RuntimeError("DISCORD_TOKEN missing in .env")

ELEVENLABS_TOKEN = os.getenv("ELEVENLABS_TOKEN")
if not ELEVENLABS_TOKEN:
    raise RuntimeError("ELEVENLABS_TOKEN missing in .env")

DELETE_AFTER_PLAY   = os.getenv("DELETE_AFTER_PLAY", "false").lower() == "true"
ARCHIVE_FOLDER      = os.getenv("ARCHIVE_FOLDER", "./Archive")
MAX_PLAYLIST_SIZE   = int(os.getenv("MAX_PLAYLIST_SIZE", "50"))
MUSIC_FOLDER        = os.getenv("MUSIC_FOLDER", "./music")
DOWNLOAD_FOLDER     = os.getenv("MUSIC_DOWNLOAD_FOLDER", "./Queue")
TTS_FOLDER          = "./tts_cache"
MUSIC_VOLUME        = float(os.getenv("MUSIC_VOLUME", "0.5"))
SPEECH_CONFIG_PATH  = "./speech_config.json"

for folder in (ARCHIVE_FOLDER, DOWNLOAD_FOLDER, MUSIC_FOLDER, TTS_FOLDER):
    os.makedirs(folder, exist_ok=True)

with open(SPEECH_CONFIG_PATH, "r") as f:
    SPEECH_CONFIG = json.load(f)

tts_client = ElevenLabs(api_key=ELEVENLABS_TOKEN)

# ====================
# HELPERS
# ====================
async def safe_delete(msg: discord.Message, delay: float = 0):
    """Delete a message after an optional delay, ignoring errors."""
    try:
        if delay:
            await asyncio.sleep(delay)
        await msg.delete()
    except Exception:
        pass

def build_download_bar(percent: float, length: int = 20) -> str:
    filled = int(percent / 100 * length)
    bar = "█" * filled + "░" * (length - filled)
    return f"`[{bar}] {percent:.0f}%`"

# ====================
# DISCORD SETUP
# ====================
intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

class MusicBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.queues: dict[int, deque[str]] = {}

    async def setup_hook(self):
        await self.tree.sync()
        print("✅ Slash commands synced")

bot = MusicBot()

# ====================
# BUTTON CONTROLS
# ====================
class MusicControls(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="⏸ Pause", style=discord.ButtonStyle.gray, custom_id="pause_resume", row=0)
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        voice = interaction.guild.voice_client
        if not voice:
            await interaction.response.send_message("❌ Not connected", ephemeral=True)
            return
        if voice.is_paused():
            voice.resume()
            button.label = "⏸ Pause"
            button.style = discord.ButtonStyle.gray
            await interaction.response.edit_message(view=self)
            msg = await interaction.followup.send("▶ Resumed")
            await safe_delete(msg, delay=3)
        else:
            voice.pause()
            button.label = "▶ Resume"
            button.style = discord.ButtonStyle.green
            await interaction.response.edit_message(view=self)
            msg = await interaction.followup.send("⏸ Paused")
            await safe_delete(msg, delay=3)

    @discord.ui.button(label="⏭ Skip", style=discord.ButtonStyle.blurple, row=0)
    async def skip(self, interaction: discord.Interaction, _):
        voice = interaction.guild.voice_client
        if voice:
            voice.stop()
        await interaction.response.send_message("⏭ Skipped")
        await safe_delete(await interaction.original_response(), delay=3)

    @discord.ui.button(label="🔀 Shuffle", style=discord.ButtonStyle.green, row=1)
    async def shuffle(self, interaction: discord.Interaction, _):
        voice = interaction.guild.voice_client
        if not voice:
            await interaction.response.send_message("❌ Not connected", ephemeral=True)
            return
        q = get_guild_queue(interaction.guild.id)
        if not q:
            await interaction.response.send_message("❌ Queue is empty", ephemeral=True)
            return
        shuffled = list(q)
        random.shuffle(shuffled)
        q.clear()
        q.extend(shuffled)
        await interaction.response.send_message("🔀 Queue shuffled!")
        await safe_delete(await interaction.original_response(), delay=4)

    @discord.ui.button(label="⏹ Stop", style=discord.ButtonStyle.red, row=1)
    async def stop(self, interaction: discord.Interaction, _):
        voice = interaction.guild.voice_client
        if voice:
            voice.stop()
            await voice.disconnect()
            q = get_guild_queue(interaction.guild.id)
            q.clear()
            for file in os.listdir(DOWNLOAD_FOLDER):
                try:
                    os.remove(os.path.join(DOWNLOAD_FOLDER, file))
                except:
                    pass
            if hasattr(voice, 'now_playing_msg'):
                try:
                    await voice.now_playing_msg.delete()
                except:
                    pass
        await interaction.response.send_message("⏹ Stopped & left")
        await safe_delete(await interaction.original_response(), delay=4)

# ====================
# NOW PLAYING HELPERS
# ====================
def create_progress_bar(position_ms: int, duration_ms: int, length: int = 15) -> str:
    if duration_ms == 0:
        return "🌿" + "─" * (length - 1)
    progress = min(position_ms / duration_ms, 1.0)
    filled = int(progress * length)
    bar = "─" * filled + "🌿" + "─" * (length - filled - 1)
    return bar

def format_time(ms: int) -> str:
    seconds = int(ms // 1000)
    minutes = seconds // 60
    seconds %= 60
    return f"{minutes}:{seconds:02d}"

async def update_progress_bar(voice: discord.VoiceClient):
    if not hasattr(voice, 'now_playing_msg') or not voice.now_playing_msg:
        return
    while voice.is_playing() or voice.is_paused():
        await asyncio.sleep(5)
        if not voice.is_connected():
            break
        position = (time.time() - voice.start_time - voice.paused_time) * 1000
        if position > voice.duration + 2000:
            break
        progress = create_progress_bar(position, voice.duration)
        time_display = f"{format_time(position)} {progress} {format_time(voice.duration)}"
        title = os.path.basename(voice.current_path).replace('.mp3', '')
        embed = discord.Embed(
            title="🎵 Now Playing 🌿",
            description=f"**{title}**\n{time_display}",
            color=discord.Color.green()
        )
        try:
            await voice.now_playing_msg.edit(embed=embed, view=MusicControls())
        except discord.NotFound:
            break
        except discord.HTTPException as e:
            if e.code == 50027:
                break
            print(f"Edit failed: {e}")
    if hasattr(voice, 'now_playing_msg'):
        try:
            await voice.now_playing_msg.delete()
        except:
            pass
        del voice.now_playing_msg

# ====================
# MUSIC CATEGORY HELPERS
# ====================
def get_category_path(category: str) -> str:
    return os.path.join(MUSIC_FOLDER, category.lower())

def get_category_tracks(category: str) -> list[str]:
    folder = get_category_path(category)
    if not os.path.isdir(folder):
        return []
    tracks = [
        os.path.join(folder, f)
        for f in os.listdir(folder)
        if f.lower().endswith(".mp3")
    ]
    random.shuffle(tracks)
    return tracks

def list_categories() -> list[str]:
    return [
        d for d in os.listdir(MUSIC_FOLDER)
        if os.path.isdir(os.path.join(MUSIC_FOLDER, d))
    ]

# ====================
# YT-DLP HELPERS
# ====================
def download_mp3_with_progress(url: str, output_folder: str, progress_callback) -> str | None:
    os.makedirs(output_folder, exist_ok=True)
    title_holder = ["Downloading..."]

    def ydl_hook(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            if total > 0:
                percent = downloaded / total * 100
                progress_callback(min(percent, 90), title_holder[0])
        elif d["status"] == "finished":
            title_holder[0] = d.get("filename", title_holder[0])
            progress_callback(95, title_holder[0])

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": f"{output_folder}/%(title)s.%(ext)s",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
        "quiet": True,
        "noplaylist": True,
        "ignorewarnings": True,
        "progress_hooks": [ydl_hook],
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title_holder[0] = info.get("title", "Unknown")
        filename = ydl.prepare_filename(info)
        for ext in (".webm", ".m4a", ".opus", ".wav"):
            if filename.endswith(ext):
                filename = filename.replace(ext, ".mp3")
                break
        progress_callback(100, title_holder[0])
        return filename

async def async_download_with_progress(
    url: str,
    output_folder: str,
    progress_msg: discord.Message,
    category: str
) -> str | None:
    loop = asyncio.get_running_loop()
    last_update = {"t": 0.0}

    def progress_callback(percent: float, title: str):
        now = time.time()
        if now - last_update["t"] < 2.0 and percent < 100:
            return
        last_update["t"] = now
        bar = build_download_bar(percent)
        embed = discord.Embed(
            title="📥 Downloading..." if percent < 100 else "✅ Download Complete!",
            description=f"**{title}**\n{bar}",
            color=discord.Color.orange() if percent < 100 else discord.Color.green()
        )
        asyncio.run_coroutine_threadsafe(progress_msg.edit(embed=embed), loop)

    with concurrent.futures.ThreadPoolExecutor() as pool:
        try:
            return await loop.run_in_executor(
                pool,
                download_mp3_with_progress,
                url,
                output_folder,
                progress_callback
            )
        except yt_dlp.utils.DownloadError as e:
            print(f"Download error: {e}")
            return None
        except Exception as e:
            print(f"Unexpected download error: {e}")
            return None

# ====================
# QUEUE / PLAYER LOGIC
# ====================
def get_guild_queue(guild_id: int) -> deque[str]:
    if guild_id not in bot.queues:
        bot.queues[guild_id] = deque()
    return bot.queues[guild_id]

async def play_next_in_queue(guild: discord.Guild):
    voice = guild.voice_client
    if not voice:
        return
    q = get_guild_queue(guild.id)
    if not q:
        return
    next_path = q.popleft()
    print(f"▶ Playing: {next_path}")
    voice.current_path = next_path
    try:
        voice.duration = MP3(next_path).info.length * 1000
    except:
        voice.duration = 0
    voice.start_time = time.time()
    voice.paused_time = 0.0
    voice.pause_start = None

    progress = create_progress_bar(0, voice.duration)
    time_display = f"{format_time(0)} {progress} {format_time(voice.duration)}"
    title = os.path.basename(next_path).replace('.mp3', '')
    embed = discord.Embed(
        title="🎵 Now Playing 🌿",
        description=f"**{title}**\n{time_display}",
        color=discord.Color.green()
    )
    text_channel = getattr(voice, 'text_channel', guild.text_channels[0] if guild.text_channels else None)
    if text_channel:
        try:
            if hasattr(voice, 'now_playing_msg') and voice.now_playing_msg:
                await voice.now_playing_msg.edit(embed=embed, view=MusicControls())
            else:
                msg = await text_channel.send(embed=embed, view=MusicControls())
                voice.now_playing_msg = msg
            bot.loop.create_task(update_progress_bar(voice))
        except Exception as e:
            print(f"Now playing error: {e}")

    def after_play(err=None):
        if err:
            print("FFmpeg error:", err)
        asyncio.run_coroutine_threadsafe(play_next_in_queue(guild), bot.loop)

    source = discord.PCMVolumeTransformer(
        discord.FFmpegPCMAudio(next_path, executable="ffmpeg"),
        volume=MUSIC_VOLUME
    )
    voice.play(source, after=after_play)

# ====================
# TTS / ELEVENLABS HELPER
# ====================
def generate_tts(text: str) -> str:
    audio = tts_client.text_to_speech.convert(
        model_id=SPEECH_CONFIG["model_id"],
        voice_id=SPEECH_CONFIG["voice_id"],
        text=text,
        output_format=SPEECH_CONFIG["output_format"],
    )
    filename = os.path.join(TTS_FOLDER, f"tts_{int(time.time()*1000)}.mp3")
    with open(filename, "wb") as f:
        for chunk in audio:
            f.write(chunk)
    return filename

async def async_generate_tts(text: str) -> str | None:
    loop = asyncio.get_running_loop()
    with concurrent.futures.ThreadPoolExecutor() as pool:
        try:
            return await loop.run_in_executor(pool, generate_tts, text)
        except Exception as e:
            print(f"TTS error: {e}")
            return None

async def play_tts_in_voice(guild: discord.Guild, voice: discord.VoiceClient, tts_path: str):
    was_playing = voice.is_playing() or voice.is_paused()
    current_path = getattr(voice, 'current_path', None)

    # Stop current music so we can take over the voice client
    if was_playing:
        voice.stop()

    done_event = asyncio.Event()

    def after_tts(err=None):
        if err:
            print(f"TTS playback error: {err}")
        try:
            os.remove(tts_path)
        except:
            pass
        done_event.set()

    source = discord.FFmpegPCMAudio(tts_path, executable="ffmpeg")
    voice.play(source, after=after_tts)
    await done_event.wait()

    # Resume music by replaying the current track then letting queue continue
    if was_playing and current_path and os.path.exists(current_path):
        voice.current_path = current_path
        try:
            voice.duration = MP3(current_path).info.length * 1000
        except:
            voice.duration = 0
        voice.start_time = time.time()
        voice.paused_time = 0.0
        voice.pause_start = None

        def after_resume(err=None):
            if err:
                print("FFmpeg resume error:", err)
            asyncio.run_coroutine_threadsafe(play_next_in_queue(guild), bot.loop)

        resume_source = discord.PCMVolumeTransformer(
            discord.FFmpegPCMAudio(current_path, executable="ffmpeg"),
            volume=MUSIC_VOLUME
        )
        voice.play(resume_source, after=after_resume)

# ====================
# SLASH COMMANDS
# ====================

@bot.tree.command(name="play", description="Play a music category (e.g. lofi, rock)")
@app_commands.describe(category="Music category folder name")
async def play(interaction: discord.Interaction, category: str):
    await interaction.response.defer()

    if not interaction.user.voice or not interaction.user.voice.channel:
        msg = await interaction.followup.send("❌ You must be in a voice channel.")
        await safe_delete(msg, delay=5)
        return

    tracks = get_category_tracks(category)
    if not tracks:
        cats = list_categories()
        cat_list = ", ".join(f"`{c}`" for c in cats) if cats else "*(none yet)*"
        msg = await interaction.followup.send(
            f"❌ No tracks found in category **{category}**.\nAvailable: {cat_list}"
        )
        await safe_delete(msg, delay=8)
        return

    voice = interaction.guild.voice_client
    if not voice:
        try:
            voice = await interaction.user.voice.channel.connect()
        except Exception as e:
            msg = await interaction.followup.send(f"❌ Failed to connect: `{e}`")
            await safe_delete(msg, delay=5)
            return

    voice.text_channel = interaction.channel
    q = get_guild_queue(interaction.guild.id)
    q.clear()
    q.extend(tracks)

    msg = await interaction.followup.send(
        f"🎵 Loaded **{len(tracks)}** tracks from **{category}** (shuffled)!"
    )
    await safe_delete(msg, delay=5)

    if not voice.is_playing():
        await play_next_in_queue(interaction.guild)


@bot.tree.command(name="addsong", description="Download a YouTube URL and add it to a music category")
@app_commands.describe(
    category="Category folder to save to (e.g. lofi, rock)",
    url="YouTube URL to download"
)
async def addsong(interaction: discord.Interaction, category: str, url: str):
    await interaction.response.defer()

    category_folder = get_category_path(category)
    os.makedirs(category_folder, exist_ok=True)

    embed = discord.Embed(
        title="📥 Downloading...",
        description=f"**Starting...**\n{build_download_bar(0)}",
        color=discord.Color.orange()
    )
    progress_msg = await interaction.followup.send(embed=embed)

    path = await async_download_with_progress(url, category_folder, progress_msg, category)

    if not path:
        await progress_msg.edit(content="❌ Download failed. Check the URL and try again.", embed=None)
        await safe_delete(progress_msg, delay=6)
        return

    title = os.path.basename(path).replace(".mp3", "")
    done_embed = discord.Embed(
        title="✅ Download Complete!",
        description=f"**{title}**\nadded to **{category}**\n{build_download_bar(100)}",
        color=discord.Color.green()
    )
    await progress_msg.edit(embed=done_embed)
    await safe_delete(progress_msg, delay=5)


@bot.tree.command(name="categories", description="List all available music categories")
async def categories(interaction: discord.Interaction):
    cats = list_categories()
    if not cats:
        await interaction.response.send_message("📁 No music categories found yet. Use `/addsong` to add some!", ephemeral=True)
        return
    lines = []
    for cat in sorted(cats):
        count = len(get_category_tracks(cat))
        lines.append(f"📂 **{cat}** — {count} track{'s' if count != 1 else ''}")
    await interaction.response.send_message("🎵 **Music Categories:**\n" + "\n".join(lines), ephemeral=True)


@bot.tree.command(name="dab", description="Tell someone to take a dab using AI voice")
@app_commands.describe(user="The user to call out")
async def dab(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer()

    line_template = random.choice(SPEECH_CONFIG["dab_lines"])
    text = line_template.replace("{username}", user.display_name)

    if not interaction.user.voice or not interaction.user.voice.channel:
        msg = await interaction.followup.send("❌ You need to be in a voice channel to use this!")
        await safe_delete(msg, delay=5)
        return

    voice = interaction.guild.voice_client
    if not voice:
        try:
            voice = await interaction.user.voice.channel.connect()
        except Exception as e:
            msg = await interaction.followup.send(f"❌ Failed to connect: `{e}`")
            await safe_delete(msg, delay=5)
            return

    voice.text_channel = interaction.channel

    dab_msg = await interaction.followup.send(
        f"🌬️ **{interaction.user.display_name}** called out **{user.display_name}**:\n> {text}"
    )

    tts_path = await async_generate_tts(text)
    if not tts_path:
        msg = await interaction.followup.send("❌ TTS generation failed.")
        await safe_delete(msg, delay=5)
        await safe_delete(dab_msg)
        return

    was_playing_music = voice.is_playing() or voice.is_paused()

    await play_tts_in_voice(interaction.guild, voice, tts_path)

    # Delete dab message after TTS finishes
    await safe_delete(dab_msg)

    # Leave voice if no music was playing before the dab
    if not was_playing_music:
        await voice.disconnect()


@bot.tree.command(name="skip", description="Skip the current song")
async def skip(interaction: discord.Interaction):
    voice = interaction.guild.voice_client
    if not voice or not voice.is_connected():
        await interaction.response.send_message("❌ Not connected.", ephemeral=True)
        return
    if not voice.is_playing():
        await interaction.response.send_message("❌ Nothing is playing.", ephemeral=True)
        return
    voice.stop()
    await interaction.response.send_message("⏭ Skipped.")
    await safe_delete(await interaction.original_response(), delay=3)


@bot.tree.command(name="stop", description="Stop playback and clear the queue")
async def stop(interaction: discord.Interaction):
    voice = interaction.guild.voice_client
    if voice and voice.is_connected():
        voice.stop()
        await voice.disconnect()
    q = get_guild_queue(interaction.guild.id)
    q.clear()
    for file in os.listdir(DOWNLOAD_FOLDER):
        try:
            os.remove(os.path.join(DOWNLOAD_FOLDER, file))
        except Exception as e:
            print(f"Error deleting {file}: {e}")
    await interaction.response.send_message("⏹ Stopped and cleared the queue.")
    await safe_delete(await interaction.original_response(), delay=4)


@bot.tree.command(name="queue", description="Show the current queue")
async def queue_cmd(interaction: discord.Interaction):
    q = get_guild_queue(interaction.guild.id)
    if not q:
        await interaction.response.send_message("🎵 Queue is empty.", ephemeral=True)
        return
    lines = []
    for i, path in enumerate(list(q)[:10], start=1):
        name = os.path.basename(path).replace(".mp3", "")
        lines.append(f"{i}. {name}")
    if len(q) > 10:
        lines.append(f"... and {len(q) - 10} more")
    await interaction.response.send_message("🎵 **Current queue:**\n" + "\n".join(lines), ephemeral=True)


@bot.tree.command(name="pause", description="Pause the current song")
async def pause(interaction: discord.Interaction):
    voice = interaction.guild.voice_client
    if not voice or not voice.is_connected():
        await interaction.response.send_message("❌ Not connected.", ephemeral=True)
        return
    if not voice.is_playing():
        await interaction.response.send_message("❌ Nothing is playing.", ephemeral=True)
        return
    voice.pause()
    await interaction.response.send_message("⏸ Paused.")
    await safe_delete(await interaction.original_response(), delay=3)


@bot.tree.command(name="resume", description="Resume the current song")
async def resume(interaction: discord.Interaction):
    voice = interaction.guild.voice_client
    if not voice or not voice.is_connected():
        await interaction.response.send_message("❌ Not connected.", ephemeral=True)
        return
    if not voice.is_paused():
        await interaction.response.send_message("❌ Not paused.", ephemeral=True)
        return
    voice.resume()
    await interaction.response.send_message("▶ Resumed.")
    await safe_delete(await interaction.original_response(), delay=3)


# ====================
# RUN BOT
# ====================
if __name__ == "__main__":
    print("🚀 Starting bot...")
    bot.run(DISCORD_TOKEN)