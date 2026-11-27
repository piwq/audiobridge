"""Звуковой бэкенд под текущую ОС: PulseAudio/PipeWire на Linux, WASAPI на Windows.

Оба модуля дают одно и то же: Capture, Playback, AudioError, Devices (setup/route/cleanup/server_name).
"""
import sys

if sys.platform == "win32":
    from .winaudio import *  # noqa: F401,F403
    from .winaudio import AudioError, Capture, Devices, Playback  # noqa: F401
else:
    from .pulse import *  # noqa: F401,F403
    from .pulse import AudioError, Capture, Devices, Playback  # noqa: F401
