"""Original test tone to exercise Discord voice without any music provider."""
import asyncio
import math
import struct

import discord


class TestTone(discord.AudioSource):
    """Two seconds of quiet, generated 48 kHz stereo PCM in 20 ms frames."""
    __test__ = False

    def __init__(self):
        self.frame = 0
        self.frame_count = 100

    def read(self):
        if self.frame >= self.frame_count:
            return b""
        offset = self.frame * 960
        self.frame += 1
        samples = []
        for index in range(offset, offset + 960):
            t = index / 48000
            fade = min(1, t / .08, (2 - t) / .08)
            frequency = 440 if t < 1 else 660
            sample = round(3000 * max(0, fade) * math.sin(2 * math.pi * frequency * t))
            samples.extend((sample, sample))
        return struct.pack("<1920h", *samples)


async def play_test_tone(voice):
    source = TestTone()
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def after(error):
        def complete():
            if not done.done():
                if error:
                    done.set_exception(error)
                else:
                    done.set_result(None)
        if not loop.is_closed():
            loop.call_soon_threadsafe(complete)

    voice.play(source, after=after)
    try:
        await asyncio.wait_for(done, timeout=12)
        if source.frame != source.frame_count:
            raise RuntimeError("Test audio ended prematurely")
    finally:
        if voice.is_playing() or voice.is_paused():
            voice.stop()
