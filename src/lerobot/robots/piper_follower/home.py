#!/usr/bin/env python

# Copyright 2026 The HuggingFace Inc. team. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""A "go home" key for the Piper follower, independent of the recording loop.

Between two episodes the operator puts the leader back on its seat and wants the Piper at its exact home
pose. A key press asks for that; the move itself runs on a worker thread, so ``lerobot-record`` keeps
looping, unaware (the bus skips the loop's commands while the move runs, see ``PiperMotorsBus.write``).

The listener is a global ``pynput`` one: it sees the key whichever window has the focus. It is therefore
bound to the ``Home`` key by default, and can ask for a double press.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from lerobot.utils.import_utils import _pynput_available
from lerobot.utils.keyboard_input import pynput_can_capture

if TYPE_CHECKING:
    from pynput import keyboard
else:
    keyboard = None
    if _pynput_available:
        try:
            from pynput import keyboard
        except Exception as e:  # e.g. no reachable X display on a headless Linux box
            logging.getLogger(__name__).info("Could not import pynput keyboard backend: %s", e)

logger = logging.getLogger(__name__)

# With `double_press`, the second press must follow the first within this many seconds.
DOUBLE_PRESS_WINDOW_S = 2.0


class AsyncHomer:
    """Runs a blocking move home on a worker thread, one at a time, and announces its outcome."""

    def __init__(self, go_home: Callable[[], bool], announce: Callable[[str], None]) -> None:
        self._go_home = go_home
        self._announce = announce
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def request(self) -> bool:
        """Start homing. Returns ``False`` if a homing is already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                logger.info("The Piper is already homing.")
                return False
            self._thread = threading.Thread(target=self._run, name="piper-home", daemon=True)
            self._thread.start()
            return True

    def _run(self) -> None:
        self._announce("Homing the Piper")
        try:
            reached = self._go_home()
        except Exception:
            logger.exception("Homing the Piper failed")
            self._announce("Piper homing failed")
            return
        self._announce("Piper home" if reached else "Piper did not reach home")

    def join(self, timeout: float | None = None) -> None:
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)


class HomeKeyListener:
    """Calls ``on_home`` when ``key`` is pressed, from a ``pynput`` listener thread.

    ``key`` is a single character (``"h"``) or the name of a ``pynput.keyboard.Key`` (``"home"``).
    With ``double_press``, the key has to be pressed twice within ``DOUBLE_PRESS_WINDOW_S``.

    There is no terminal fallback, unlike the keys of ``lerobot-record``: that one reads the same TTY as
    the recorder's own terminal listener, and a terminal does not report ``Home`` as a plain byte.
    """

    def __init__(self, key: str, on_home: Callable[[], object], double_press: bool = False) -> None:
        """
        Raises:
            ValueError: if ``key`` is neither a single character nor a ``pynput.keyboard.Key`` name.
                Checked here, so a typo fails before the robot moves; without pynput nothing can be checked.
        """
        self._key = key.strip().lower()
        if keyboard is not None and len(self._key) != 1 and not hasattr(keyboard.Key, self._key):
            raise ValueError(f"Unknown home key '{key}': use a single character or a pynput Key name.")
        self._on_home = on_home
        self._double_press = double_press
        self._last_press: float | None = None
        self._listener: Any = None

    def _matches(self, pressed: Any) -> bool:
        if len(self._key) == 1:
            return (getattr(pressed, "char", None) or "").lower() == self._key
        return bool(pressed == getattr(keyboard.Key, self._key))

    def _on_press(self, pressed: Any) -> None:
        try:
            if not self._matches(pressed):
                return
            if self._double_press:
                now = time.monotonic()
                if self._last_press is None or now - self._last_press > DOUBLE_PRESS_WINDOW_S:
                    self._last_press = now
                    logger.info(
                        "Press '%s' again within %.0f s to home the Piper.", self._key, DOUBLE_PRESS_WINDOW_S
                    )
                    return
                self._last_press = None
            self._on_home()
        except Exception:  # an exception would end the listener thread, and with it the key
            logger.exception("Piper home key handler failed")

    def start(self) -> bool:
        """Start listening. Returns ``False`` if no key can be captured here (no X11 session, no pynput)."""
        if keyboard is None or not pynput_can_capture():
            logger.warning(
                "The Piper home key is disabled: pynput cannot capture keys here (needs the `pynput` "
                "package and an X11 session)."
            )
            return False

        self._listener = keyboard.Listener(on_press=self._on_press)
        self._listener.start()
        logger.info("Press '%s'%s to send the Piper home.", self._key, " twice" if self._double_press else "")
        return True

    def stop(self) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None
