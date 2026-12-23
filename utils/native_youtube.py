"""Experimental native YouTube audio using public, authorized media only."""
import asyncio
import logging
import random
import shutil
import subprocess
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import discord
import yt_dlp

LOG=logging.getLogger(__name__)
YT_HOSTS={"youtube.com","www.youtube.com","m.youtube.com","music.youtube.com","youtu.be"}
PROBE_URL="https://www.youtube.com/watch?v=YE7VzlLtp-4"
PROBE_STATE="Not tested"

class AudioError(Exception):
    pass

class Quiet:
    def debug(self,*args): pass
    def warning(self,*args): pass
    def error(self,*args): pass

@dataclass
class Track:
    query:str
    title:str
    author:str
    length:int
    is_stream:bool=False
    source:str="youtube"

def youtube_query(query):
    query=query.strip()
    if not query or len(query)>300:
        raise AudioError("Enter a song name or YouTube URL.")
    if "://" in query or query.startswith("//"):
        parsed=urlsplit(query)
        if parsed.scheme!="https" or parsed.hostname not in YT_HOSTS or parsed.username or parsed.password or parsed.port not in (None,443):
            raise AudioError("Only HTTPS YouTube links are supported for native playback.")
        return query
    if ":" in query.split(" ",1)[0]:
        raise AudioError("Enter plain search words or a YouTube link.")
    return "ytsearch1:"+query

def binaries():
    ffmpeg=shutil.which("ffmpeg")
    deno=shutil.which("deno")
    if not ffmpeg or not deno:
        raise AudioError("FFmpeg or Deno is unavailable.")
    return ffmpeg,deno

def extract(query):
    ffmpeg,deno=binaries()
    options={"format":"bestaudio[abr<=96][protocol=https]/bestaudio[protocol=https]",
             "youtube_include_dash_manifest":False,"youtube_include_hls_manifest":False,
             "noplaylist":True,"quiet":True,"logger":Quiet(),
             "socket_timeout":10,"retries":0,"extractor_retries":0,
             "ffmpeg_location":ffmpeg,"js_runtimes":{"deno":{"path":deno}},
             "allowed_extractors":["youtube","youtube:search"]}
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            item=ydl.extract_info(youtube_query(query),download=False)
        if item and "entries" in item:
            item=next((x for x in item["entries"] if x),None)
        if not item or item.get("is_live"):
            raise AudioError("No supported on-demand audio was found.")
        url=item.get("url","")
        parsed=urlsplit(url)
        if parsed.scheme!="https" or not (parsed.hostname or "").endswith(".googlevideo.com"):
            raise AudioError("No direct HTTPS audio stream was returned.")
        canonical=item.get("webpage_url") or ""
        if urlsplit(canonical).hostname not in YT_HOSTS:
            raise AudioError("Unrecognized media source.")
        track=Track(canonical,str(item.get("title") or "YouTube track"),str(item.get("uploader") or "Unknown"),int(item.get("duration") or 0)*1000)
        return track,url
    except yt_dlp.utils.DownloadError as exc:
        msg=str(exc).lower()
        if "sign in" in msg or "not a bot" in msg or "login" in msg:
            raise AudioError("YouTube requires login or blocked this hosting IP.") from None
        if "403" in msg or "429" in msg:
            raise AudioError("YouTube refused or rate-limited the request.") from None
        if "unavailable" in msg or "private" in msg:
            raise AudioError("This video is unavailable or private.") from None
        raise AudioError("YouTube extraction failed.") from None

async def resolve(query):
    return await asyncio.wait_for(asyncio.to_thread(extract,query),35)

async def probe():
    global PROBE_STATE
    try:
        _,url=await resolve(PROBE_URL)
        ffmpeg,_=binaries()
        proc=await asyncio.create_subprocess_exec(ffmpeg,"-nostdin","-loglevel","error","-rw_timeout","10000000","-i",url,"-t","1","-vn","-f","null","-",stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
        try:
            code=await asyncio.wait_for(proc.wait(),20)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise AudioError("FFmpeg probe timed out.")
        if code:
            raise AudioError("Extraction succeeded but FFmpeg could not read the stream.")
        PROBE_STATE="Passed: public CC sample extraction and one-second audio decode"
    except AudioError as exc:
        PROBE_STATE=str(exc)
    except Exception as exc:
        PROBE_STATE="Probe failed ("+type(exc).__name__+")"
    print("Rockstar native YouTube probe: "+PROBE_STATE,flush=True)

class NativeQueue(list):
    def shuffle(self):
        random.shuffle(self)
    def reset(self):
        self.clear()

class NativeSession:
    def __init__(self,vc,notify):
        self.vc=vc
        self.notify=notify
        self.queue=NativeQueue()
        self.current=None
        self.volume=50
        self.loop_enabled=False
        self.worker=None
        self.skip_requested=False
        self.started=0.0
        self.pause_at=None
        self.closed=False

    @property
    def connected(self): return self.vc.is_connected()
    @property
    def channel(self): return self.vc.channel
    @property
    def paused(self): return self.vc.is_paused()
    @property
    def position(self):
        return int(max(0,(self.pause_at or time.monotonic())-self.started)*1000) if self.started else 0

    def enqueue(self,track,url):
        if self.worker is None or self.worker.done():
            self.current=track
            self.worker=asyncio.create_task(self.run(track,url))
            return False
        self.queue.append(track)
        return True

    async def run(self,track,url):
        try:
            while track and self.connected and not self.closed:
                self.current=track
                self.skip_requested=False
                self.started=0.0
                self.pause_at=None
                try:
                    if url is None:
                        track,url=await resolve(track.query)
                        self.current=track
                    if self.skip_requested:
                        raise AudioError("Skipped")
                    ffmpeg,_=binaries()
                    audio=discord.PCMVolumeTransformer(discord.FFmpegPCMAudio(url,executable=ffmpeg,before_options="-nostdin -rw_timeout 15000000 -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 3",options="-vn",stderr=subprocess.DEVNULL),volume=self.volume/100)
                    loop=asyncio.get_running_loop()
                    done=loop.create_future()
                    def after(err):
                        def finish():
                            if not done.done():done.set_result(err)
                        loop.call_soon_threadsafe(finish)
                    try:
                        self.vc.play(audio,after=after)
                    except Exception:
                        audio.cleanup()
                        raise
                    self.started=time.monotonic()
                    err=await done
                    if err:
                        raise AudioError("Voice audio playback failed.")
                    if self.loop_enabled and not self.skip_requested:
                        url=None
                        continue
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if not self.skip_requested:
                        self.loop_enabled=False
                        await self.notify(str(exc) if isinstance(exc,AudioError) else "Native audio playback failed.")
                track=self.queue.pop(0) if self.queue else None
                url=None
        finally:
            self.current=None
            self.started=0.0
            self.pause_at=None

    async def pause(self,enabled):
        if enabled and self.vc.is_playing():
            self.vc.pause()
            self.pause_at=time.monotonic()
        elif not enabled and self.vc.is_paused():
            if self.pause_at:
                self.started+=time.monotonic()-self.pause_at
            self.pause_at=None
            self.vc.resume()

    async def skip(self,force=True):
        self.skip_requested=True
        if self.vc.is_playing() or self.vc.is_paused():
            self.vc.stop()

    async def set_volume(self,percent):
        self.volume=percent
        if isinstance(self.vc.source,discord.PCMVolumeTransformer):
            self.vc.source.volume=percent/100

    async def disconnect(self):
        self.closed=True
        self.queue.clear()
        if self.worker and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker,return_exceptions=True)
        self.vc.stop()
        if self.vc.is_connected():
            await self.vc.disconnect(force=True)
