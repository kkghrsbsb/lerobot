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

from dataclasses import dataclass, field

from ..config import TeleoperatorConfig

NUM_JOINTS = 6


@TeleoperatorConfig.register_subclass("uarm_leader")
@dataclass
class UArmLeaderConfig(TeleoperatorConfig):
    # Serial port of the servo bus of the U-Arm.
    port: str = "/dev/ttyUSB0"
    baudrate: int = 115200
    # How long to wait for the reply of one servo. The bus answers one servo at a time, so a frame takes
    # about 7 queries: keep `--dataset.fps` at or below 20.
    reply_timeout_s: float = 0.015

    # Direction of each U-Arm joint relative to the Piper joint of the same index.
    sign: list[float] = field(default_factory=lambda: [1.0, 1.0, 1.0, 1.0, -1.0, 1.0])
    # How far each Piper joint moves per U-Arm degree, relative to the pose they are aligned in. Lower it
    # for a pitch joint whose range on the U-Arm does not cover the one the Piper needs.
    joint_scale: list[float] = field(default_factory=lambda: [1.0, 1.0, 0.75, 1.0, 1.0, 1.0])
    # Smoothing of the joint positions: alpha * new + (1 - alpha) * previous. The smaller, the smoother and
    # the more it lags. None or 1.0 turns it off. The gripper is never smoothed.
    ema_alpha: float | None = 0.3

    # Piper pose (rad) the U-Arm is aligned to. It must be the pose the follower homes to
    # (`init_position` of `piper_follower`): the leader is aligned whenever the follower just homed.
    home_position: list[float] = field(default_factory=lambda: [-1.5708, 0.0, 0.0, 0.0, 0.0, 0.0])

    # The gripper opens as the U-Arm's gripper servo turns past its reading at alignment: 0 deg is closed and
    # `gripper_open_range_deg` is fully open. A little beyond either end counts as that end; further
    # than the tolerances, the reading is taken for a glitch and the gripper keeps its last target.
    gripper_open_range_deg: float = 20.0
    gripper_tol_low_deg: float = 5.0
    gripper_tol_high_deg: float = 12.0
    # Gripper stroke of the Piper in m (0.1 for the V2 gripper).
    gripper_max: float = 0.1

    # Alignment: the U-Arm must be still on its seat. This many frames are averaged, and the servos may
    # vary at most `offset_max_std_deg` (std, in degrees) across them.
    offset_samples: int = 30
    offset_max_std_deg: float = 0.5

    def __post_init__(self) -> None:
        for name in ("sign", "joint_scale", "home_position"):
            if len(getattr(self, name)) != NUM_JOINTS:
                raise ValueError(f"`{name}` must have {NUM_JOINTS} values.")
        if self.ema_alpha is not None and not 0.0 < self.ema_alpha <= 1.0:
            raise ValueError("`ema_alpha` must be in (0, 1], or None.")
        if self.offset_samples < 2:
            raise ValueError("`offset_samples` must be at least 2 to measure how still the U-Arm is.")
        if self.gripper_open_range_deg <= 0:
            raise ValueError("`gripper_open_range_deg` must be positive.")
