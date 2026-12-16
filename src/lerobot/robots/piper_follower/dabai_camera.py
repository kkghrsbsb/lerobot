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

"""The colour stream of an Orbbec DaBai DC1 as a lerobot camera.

The DaBai DC1 has no V4L2 node, so it is read through Orbbec's SDK (`pyorbbecsdk`). The wheel built for
the Python of the environment lives in this package's `dist/` folder:

    uv pip install src/lerobot/robots/piper_follower/dist/pyorbbecsdk-*-cp312-*.whl

That wheel is built from https://github.com/orbbec/pyorbbecsdk (branch `main`, Orbbec SDK 1.10, the one that
supports the DaBai DC1) with CMake, then `python setup.py bdist_wheel`. Build it with pybind11 >= 2.12: the
`pybind11==2.11.0` pinned in that repository's requirements.txt does not work with NumPy 2 (flat gray frames).

Select it with `--robot.cameras='{ dabai: {type: dabai, width: 640, height: 480, fps: 30}}'`.
"""

import ctypes
import importlib
import importlib.util
import logging
import sys
import time
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from lerobot.cameras import Camera, ColorMode
from lerobot.utils.decorators import check_if_already_connected, check_if_not_connected
from lerobot.utils.errors import DeviceNotConnectedError

from .config_dabai_camera import DabaiCameraConfig

logger = logging.getLogger(__name__)

# The shared library shipped in the SDK wheel. The extension of a wheel built elsewhere has the RUNPATH of
# the build machine, so the loader may not find it by itself: it is loaded by absolute path first.
SDK_LIBRARY = "libOrbbecSDK.so.1.10"
READ_POLL_MS = 100
MAX_CONSECUTIVE_FAILURES = 10

_sdk: Any = None


def _load_sdk() -> Any:
    """Import `pyorbbecsdk` (once), after loading its shared library by absolute path."""
    global _sdk
    if _sdk is not None:
        return _sdk

    spec = importlib.util.find_spec("pyorbbecsdk")
    if spec is None or spec.origin is None:
        tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
        wheels = sorted((Path(__file__).parent / "dist").glob(f"pyorbbecsdk-*-{tag}-*.whl"))
        hint = (
            f"`uv pip install {wheels[-1]}`"
            if wheels
            else f"a wheel for Python {sys.version_info.major}.{sys.version_info.minor} (tag {tag}) in "
            f"{Path(__file__).parent / 'dist'} (build one from https://github.com/orbbec/pyorbbecsdk)"
        )
        raise ImportError(f"`pyorbbecsdk` is not installed, which the DaBai camera needs: install {hint}.")

    library = Path(spec.origin).parent / SDK_LIBRARY
    if library.is_file():
        ctypes.CDLL(str(library), mode=ctypes.RTLD_GLOBAL)
    sdk = importlib.import_module("pyorbbecsdk")

    # By default the SDK prints its logs and writes `Log/OrbbecSDK.log.txt` in the working directory. It also
    # logs "Get usb core type failed!" as an error each time it opens a DaBai DC1, which is harmless: keep
    # its console to fatal errors (the failures that matter are raised as exceptions).
    sdk.Context.set_logger_to_console(sdk.OBLogLevel.FATAL)
    sdk.Context.set_logger_to_file(sdk.OBLogLevel.NONE, "")
    _sdk = sdk
    return sdk


def frame_to_rgb(data: NDArray[np.uint8], width: int, height: int, fmt: str) -> NDArray[np.uint8]:
    """Convert the raw buffer of a colour frame (SDK format name `fmt`) to an RGB image of its own."""
    if fmt == "RGB":
        return data.reshape(height, width, 3).copy()
    if fmt == "BGR":
        return cv2.cvtColor(data.reshape(height, width, 3), cv2.COLOR_BGR2RGB)
    if fmt == "MJPG":
        decoded = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if decoded is None:
            raise ValueError("Could not decode an MJPG frame.")
        return cv2.cvtColor(decoded, cv2.COLOR_BGR2RGB)
    two_channel = {"YUYV": cv2.COLOR_YUV2RGB_YUYV, "UYVY": cv2.COLOR_YUV2RGB_UYVY}
    if fmt in two_channel:
        return cv2.cvtColor(data.reshape(height, width, 2), two_channel[fmt])
    planar = {"I420": cv2.COLOR_YUV2RGB_I420, "NV12": cv2.COLOR_YUV2RGB_NV12, "NV21": cv2.COLOR_YUV2RGB_NV21}
    if fmt in planar:
        return cv2.cvtColor(data.reshape(height * 3 // 2, width), planar[fmt])
    raise ValueError(f"Unsupported colour format: {fmt}")


class DabaiCamera(Camera):
    """An Orbbec DaBai DC1 (colour stream only), read by a background thread.

    Example:
        ```python
        camera = DabaiCamera(DabaiCameraConfig(width=640, height=480, fps=30))
        camera.connect()
        frame = camera.async_read()  # (480, 640, 3) uint8, RGB
        camera.disconnect()
        ```
    """

    def __init__(self, config: DabaiCameraConfig):
        super().__init__(config)
        self.config = config
        self.color_mode = config.color_mode

        self._context: Any = None
        self._pipeline: Any = None
        self._thread: Thread | None = None
        self._stop_event: Event | None = None
        self._frame_lock = Lock()
        self._latest_frame: NDArray[Any] | None = None
        self._latest_timestamp: float | None = None
        self._new_frame_event = Event()

    def __str__(self) -> str:
        target = self.config.serial_number or f"#{self.config.device_index}"
        return f"{self.__class__.__name__}({target})"

    @property
    def is_connected(self) -> bool:
        return self._pipeline is not None

    @staticmethod
    def find_cameras() -> list[dict[str, Any]]:
        """The Orbbec cameras the SDK sees: `name`, `type`, `id` (serial number), `index`, `vid`, `pid`."""
        devices = _load_sdk().Context().query_devices()
        cameras = []
        for i in range(devices.get_count()):
            # The serial number of the device list is empty for a DaBai DC1: ask the device itself.
            info = devices.get_device_by_index(i).get_device_info()
            cameras.append(
                {
                    "name": info.get_name(),
                    "type": "Dabai",
                    "id": info.get_serial_number(),
                    "index": i,
                    "vid": devices.get_device_vid_by_index(i),
                    "pid": devices.get_device_pid_by_index(i),
                }
            )
        return cameras

    def _open_device(self, context: Any) -> Any:
        devices = context.query_devices()
        count = devices.get_count()
        if count == 0:
            raise ConnectionError(
                "No Orbbec camera found. Check the USB cable, and that the udev rule of the camera "
                "(99-orbbec-dabai-dc1.rules, or the SDK's 99-obsensor-libusb.rules) is installed: "
                "without it the SDK cannot open the device."
            )
        if self.config.serial_number is not None:
            # Matched here and not with the SDK's `get_device_by_serial_number`: the device list has no
            # serial number for a DaBai DC1, and for an unknown one that call hands back a null device.
            known = []
            for i in range(count):
                device = devices.get_device_by_index(i)
                serial_number = device.get_device_info().get_serial_number()
                if serial_number == self.config.serial_number:
                    return device
                known.append(serial_number)
            raise ConnectionError(
                f"No Orbbec camera with serial number {self.config.serial_number}: found {known}."
            )
        if self.config.device_index >= count:
            raise ConnectionError(
                f"`device_index` {self.config.device_index} is out of range: {count} camera(s)."
            )
        return devices.get_device_by_index(self.config.device_index)

    @check_if_already_connected
    def connect(self, warmup: bool = True) -> None:
        """Open the camera and start the colour stream and the reading thread.

        Args:
            warmup: If True (default), wait up to `warmup_s` for a first frame before returning.
        """
        logger.info("Connecting to %s...", self)
        sdk = _load_sdk()
        pipeline = None
        try:
            self._context = sdk.Context()
            pipeline = sdk.Pipeline(self._open_device(self._context))
            profiles = pipeline.get_stream_profile_list(sdk.OBSensorType.COLOR_SENSOR)
            if self.width is None or self.height is None or self.fps is None:
                profile = profiles.get_default_video_stream_profile()
                self.width = int(profile.get_width())
                self.height = int(profile.get_height())
                self.fps = int(profile.get_fps())
                logger.info("%s default profile: %dx%d @ %s fps", self, self.width, self.height, self.fps)
            else:
                try:
                    profile = profiles.get_video_stream_profile(
                        self.width, self.height, sdk.OBFormat.RGB, self.fps
                    )
                except sdk.OBError as e:
                    raise ConnectionError(
                        f"{self} has no {self.width}x{self.height} RGB colour profile at {self.fps} fps."
                    ) from e

            config = sdk.Config()
            config.enable_stream(profile)
            pipeline.start(config)
            self._pipeline = pipeline
            self._start_read_thread()

            if warmup and not self._new_frame_event.wait(timeout=self.config.warmup_s):
                raise ConnectionError(f"{self} sent no frame within {self.config.warmup_s} s of warmup.")
        except Exception as e:
            self._release(pipeline)
            raise RuntimeError(f"Failed to connect to {self}: {e}") from e
        logger.info("%s connected.", self)

    def _read_frame(self) -> NDArray[Any] | None:
        """The next colour frame as an RGB (or BGR) image, or None if the camera sent none in time."""
        frames = self._pipeline.wait_for_frames(READ_POLL_MS)
        if frames is None:
            return None
        color = frames.get_color_frame()
        if color is None:
            return None
        data = np.asanyarray(color.get_data())
        if data.size > 1 and data.strides[0] == 0:
            # A wheel built with pybind11 < 2.12 hands NumPy 2 an array that repeats its first byte: every
            # frame would be a flat gray one, without any error.
            raise RuntimeError(
                "pyorbbecsdk returned a frame with a zero stride: it was built with pybind11 < 2.12, which "
                "does not work with NumPy 2. Rebuild it with pybind11 >= 2.12."
            )
        fmt = str(color.get_format()).rsplit(".", 1)[-1]
        image = frame_to_rgb(data, color.get_width(), color.get_height(), fmt)
        if self.color_mode is ColorMode.BGR:
            image = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
        return image

    def _read_loop(self) -> None:
        stop_event = self._stop_event
        if stop_event is None:
            raise RuntimeError(f"{self}: stop_event is not initialized.")

        failures = 0
        while not stop_event.is_set():
            try:
                frame = self._read_frame()
            except Exception as e:
                failures += 1
                logger.warning("%s read error (%d/%d): %s", self, failures, MAX_CONSECUTIVE_FAILURES, e)
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    logger.error("%s stopped reading: too many consecutive failures.", self)
                    return
                continue
            failures = 0
            if frame is None:
                continue
            with self._frame_lock:
                self._latest_frame = frame
                self._latest_timestamp = time.perf_counter()
            self._new_frame_event.set()

    def _start_read_thread(self) -> None:
        with self._frame_lock:
            self._latest_frame = None
            self._latest_timestamp = None
        self._new_frame_event.clear()
        self._stop_event = Event()
        self._thread = Thread(target=self._read_loop, daemon=True, name=f"{self}_read_loop")
        self._thread.start()

    def _stop_read_thread(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            if self._thread.is_alive():
                logger.warning("%s read thread did not terminate within timeout.", self)
        self._thread = None
        self._stop_event = None

    def _release(self, pipeline: Any = None) -> None:
        """Stop the thread and the stream, and forget the frames."""
        self._stop_read_thread()
        pipeline = pipeline if pipeline is not None else self._pipeline
        self._pipeline = None
        if pipeline is not None:
            try:
                pipeline.stop()
            except Exception as e:
                logger.warning("%s could not stop its pipeline cleanly: %s", self, e)
        self._context = None
        with self._frame_lock:
            self._latest_frame = None
            self._latest_timestamp = None
        self._new_frame_event.clear()

    @check_if_not_connected
    def read(self) -> NDArray[Any]:
        """The next new frame, waiting for it (blocking)."""
        self._new_frame_event.clear()
        return self.async_read(timeout_ms=2000)

    @check_if_not_connected
    def async_read(self, timeout_ms: float = 200) -> NDArray[Any]:
        """The latest frame not returned yet, waiting up to `timeout_ms` for it.

        Raises:
            DeviceNotConnectedError: If the camera is not connected.
            RuntimeError: If the reading thread is not running.
            TimeoutError: If no new frame arrives within `timeout_ms`.
        """
        if self._thread is None or not self._thread.is_alive():
            raise RuntimeError(f"{self} read thread is not running.")

        if not self._new_frame_event.wait(timeout=timeout_ms / 1000.0):
            raise TimeoutError(f"{self} async_read timeout after {timeout_ms} ms.")

        with self._frame_lock:
            frame = self._latest_frame
            self._new_frame_event.clear()
        if frame is None:
            raise RuntimeError(f"{self} has no frame available.")
        return frame

    @check_if_not_connected
    def read_latest(self, max_age_ms: int = 500) -> NDArray[Any]:
        """The most recent frame, at once (it may be stale).

        Raises:
            DeviceNotConnectedError: If the camera is not connected.
            RuntimeError: If the reading thread is not running, or no frame was captured yet.
            TimeoutError: If the latest frame is older than `max_age_ms`.
        """
        if self._thread is None or not self._thread.is_alive():
            raise RuntimeError(f"{self} read thread is not running.")

        with self._frame_lock:
            frame, timestamp = self._latest_frame, self._latest_timestamp
        if frame is None or timestamp is None:
            raise RuntimeError(f"{self} has not captured any frame yet.")

        age_ms = (time.perf_counter() - timestamp) * 1e3
        if age_ms > max_age_ms:
            raise TimeoutError(
                f"{self} latest frame is too old: {age_ms:.1f} ms (max allowed: {max_age_ms} ms)."
            )
        return frame

    def disconnect(self) -> None:
        if not self.is_connected and self._thread is None:
            raise DeviceNotConnectedError(f"{self} is not connected.")
        self._release()
        logger.info("%s disconnected.", self)
