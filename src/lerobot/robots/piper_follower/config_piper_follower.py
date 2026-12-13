#!/usr/bin/env python

# Copyright 2025 The HuggingFace Inc. team. All rights reserved.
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

from lerobot.cameras import CameraConfig
from lerobot.cameras.opencv import OpenCVCameraConfig
from lerobot.motors.piper.piper import NUM_JOINTS

from ..config import RobotConfig


@RobotConfig.register_subclass("piper_follower")
@dataclass
class PIPERFollowerConfig(RobotConfig):
    # CAN port name, e.g. "can0". None = the first active CAN port.
    port: str | None = None

    cameras: dict[str, CameraConfig] = field(
        default_factory=lambda: {
            "cam2": OpenCVCameraConfig(
                index_or_path=2,
                fps=30,
                width=640,
                height=480,
            ),
            "cam4": OpenCVCameraConfig(
                index_or_path=4,
                fps=30,
                width=640,
                height=480,
            ),
        }
    )

    # Joint positions (rad) the arm homes to, and parks at before it is disabled.
    init_position: list[float] = field(default_factory=lambda: [-1.5708, 0.0, 0.0, 0.0, 0.0, 0.0])
    safe_position: list[float] = field(default_factory=lambda: [-1.5708, 0.0, 0.0, 0.02, 0.5, 0.0])
    # Home the arm in `connect()`. Recording starts from a known pose, and a leader device aligns to it.
    go_home_on_connect: bool = True
    # Gripper opening (m) that homing closes the gripper to, while the joints move. None leaves it as is.
    home_gripper: float | None = 0.0

    # Arm speed, in percent of the maximum, when homing / parking and when following per-frame commands.
    # (No percent sign here: draccus shows these comments in `--help`, where argparse chokes on it.)
    reset_speed: int = 10
    follow_speed: int = 80
    # Cap on how fast the commanded joint positions may change (rad/s). Commands further from the last
    # one than this allows are cut short, so a glitch of the leader cannot throw the arm.
    max_joint_speed: float = 1.5
    # Gripper force (N·m), and how fast the gripper target is followed (m/s).
    gripper_effort: float = 1.0
    max_gripper_speed: float = 0.15

    # Key that sends the arm home while recording, e.g. between two episodes. It is global: it works
    # whichever window has the focus. A `pynput` key name ("home", "f9") or a single character ("h").
    # None disables it. Needs an X11 session.
    home_key: str | None = "home"
    # Require the key twice within 2 s: advised for a plain character, which one types by accident.
    home_double_press: bool = False
    # Say "Homing the Piper" / "Piper home" aloud.
    home_announce: bool = True

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("init_position", "safe_position"):
            if len(getattr(self, name)) != NUM_JOINTS:
                raise ValueError(f"`{name}` must have {NUM_JOINTS} joint positions.")
        if self.home_gripper is not None and self.home_gripper < 0:
            raise ValueError("`home_gripper` must be 0 or more, or None.")
        if self.max_joint_speed <= 0:
            raise ValueError("`max_joint_speed` must be positive.")
