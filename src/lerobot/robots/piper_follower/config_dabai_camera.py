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

from dataclasses import dataclass

from lerobot.cameras import CameraConfig, ColorMode


@CameraConfig.register_subclass("dabai")
@dataclass
class DabaiCameraConfig(CameraConfig):
    """Colour stream of an Orbbec DaBai DC1, read through the Orbbec SDK (`pyorbbecsdk`).

    The kernel's `uvcvideo` driver cannot use this camera (there is no `/dev/video` for it), so lerobot's
    `opencv` camera cannot open it. `width`, `height` and `fps` go together: all three, or none of them
    (then the camera's default colour profile is used and they are filled in on connect).

    Attributes:
        serial_number: Serial number of the camera to open. If None, `device_index` picks it.
        device_index: Position of the camera in the SDK's device list, when `serial_number` is None.
        color_mode: Colour order of the frames returned: RGB (default) or BGR.
        warmup_s: Seconds to wait for the first frame on connect.
    """

    serial_number: str | None = None
    device_index: int = 0
    color_mode: ColorMode = ColorMode.RGB
    warmup_s: float = 3.0

    def __post_init__(self) -> None:
        self.color_mode = ColorMode(self.color_mode)

        if self.device_index < 0:
            raise ValueError(f"`device_index` must be >= 0, but {self.device_index} is provided.")
        if self.warmup_s <= 0:
            raise ValueError(f"`warmup_s` must be positive, but {self.warmup_s} is provided.")

        given = [value is not None for value in (self.width, self.height, self.fps)]
        if any(given) and not all(given):
            raise ValueError(
                "`width`, `height` and `fps` must be given together (or none of them), but got "
                f"width={self.width}, height={self.height}, fps={self.fps}."
            )
