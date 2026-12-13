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

import contextlib
import logging
import time
from functools import cached_property

import numpy as np

from lerobot.cameras import make_cameras_from_configs
from lerobot.lerobot_types import RobotAction, RobotObservation
from lerobot.motors.piper.piper import NUM_JOINTS, PIPER_MOTION, PiperMotorsBus, PiperMotorsBusConfig
from lerobot.utils.decorators import check_if_already_connected, check_if_not_connected
from lerobot.utils.utils import log_say

from ..robot import Robot
from .config_piper_follower import PIPERFollowerConfig
from .home import AsyncHomer, HomeKeyListener

logger = logging.getLogger(__name__)

MOTOR_NAMES = [f"joint_{i}" for i in range(1, NUM_JOINTS + 1)] + ["gripper"]
# The time step used for the speed cap on the first command after a start or a homing, and its ceiling: a
# stalled control loop must not be allowed a jump of seconds' worth of speed.
_FIRST_DT_S = 0.05
_MAX_DT_S = 0.25


class PIPERFollower(Robot):
    """AgileX Piper arm (6 joints + gripper) driven over CAN, as the follower of a leader device.

    Observations and actions are ``{joint_1..joint_6}.pos`` in rad and ``gripper.pos`` in m.
    ``send_action`` limits what it is given to the joint limits and to ``max_joint_speed``, and returns
    what it sent, which is what gets recorded.
    """

    config_class = PIPERFollowerConfig
    name = "piper_follower"
    # The action is cut to the joint limits and the speed cap: record what was sent, not what was asked.
    record_sent_action = True

    def __init__(self, config: PIPERFollowerConfig):
        super().__init__(config)
        self.config = config
        self.bus = PiperMotorsBus(
            PiperMotorsBusConfig(
                motors={name: (i + 1, "agilex_piper") for i, name in enumerate(MOTOR_NAMES)},
                port=config.port,
                init_position=tuple(config.init_position),
                safe_position=tuple(config.safe_position),
                home_gripper=config.home_gripper,
                reset_speed=config.reset_speed,
                follow_speed=config.follow_speed,
                gripper_effort=config.gripper_effort,
                max_gripper_speed=config.max_gripper_speed,
            )
        )
        self.cameras = make_cameras_from_configs(config.cameras)

        self._homer = AsyncHomer(
            self.bus.go_home, lambda text: log_say(text, play_sounds=config.home_announce)
        )
        self._home_key: HomeKeyListener | None = None

        # Speed cap state: the last command sent, when, and after how many blocking moves of the arm.
        self._last_command: np.ndarray | None = None
        self._last_command_t = 0.0
        self._command_epoch = -1
        self._joint_min = np.full(NUM_JOINTS, -np.inf)
        self._joint_max = np.full(NUM_JOINTS, np.inf)
        self._gripper_max = np.inf

    @property
    def _motors_ft(self) -> dict[str, type]:
        return {f"{motor}.pos": float for motor in self.bus.motors}

    @property
    def _cameras_ft(self) -> dict[str, tuple]:
        return {cam_key: (cam.height, cam.width, 3) for cam_key, cam in self.cameras.items()}

    @cached_property
    def observation_features(self) -> dict[str, type | tuple]:
        return {**self._motors_ft, **self._cameras_ft}

    @cached_property
    def action_features(self) -> dict[str, type]:
        return self._motors_ft

    @property
    def is_connected(self) -> bool:
        return self.bus.is_connected and all(cam.is_connected for cam in self.cameras.values())

    @property
    def is_calibrated(self) -> bool:
        # The Piper has absolute encoders: nothing to calibrate, `calibrate()` only homes the arm.
        return True

    @check_if_already_connected
    def connect(self, calibrate: bool = True) -> None:
        """Enable the arm, connect the cameras and, unless disabled, home the arm.

        Homing is blocking and takes up to ``move_timeout_s``: keep the leader device on its seat.
        """
        # Fail on a bad home key before anything moves.
        home_key = None
        if self.config.home_key:
            home_key = HomeKeyListener(
                self.config.home_key, self._homer.request, double_press=self.config.home_double_press
            )

        self.bus.connect()
        try:
            limits = self.bus.joint_limits
            self._joint_min = np.asarray(limits["min"], dtype=float)
            self._joint_max = np.asarray(limits["max"], dtype=float)
            self._gripper_max = self.bus.gripper_angle_max

            for cam in self.cameras.values():
                cam.connect()
            self.configure()
            if calibrate and self.config.go_home_on_connect:
                self.calibrate()
        except Exception:
            # `is_connected` is False while a camera is not, so a caller's cleanup would skip the arm.
            self._release()
            raise

        if home_key is not None and home_key.start():
            self._home_key = home_key
        logger.info(f"{self} connected.")

    def configure(self) -> None:
        pass

    @check_if_not_connected
    def calibrate(self) -> None:
        """Home the arm: a blocking, speed-limited move to ``init_position``."""
        self.bus.go_home()

    @check_if_not_connected
    def get_observation(self) -> RobotObservation:
        obs_dict: RobotObservation = {f"{motor}.pos": val for motor, val in self.bus.read().items()}
        for cam_key, cam in self.cameras.items():
            obs_dict[cam_key] = cam.read_latest()
        return obs_dict

    def _limit(self, target: np.ndarray) -> np.ndarray:
        """Cut ``[6 joints, gripper]`` to the joint limits and the speed cap."""
        joints = np.clip(target[:NUM_JOINTS], self._joint_min, self._joint_max)
        gripper = float(np.clip(target[NUM_JOINTS], 0.0, self._gripper_max))

        now = time.perf_counter()
        if self._last_command is None or self._command_epoch != PIPER_MOTION.epoch:
            # First command, or the arm was moved by a blocking move: start from where it is.
            measured = self.bus.read()
            previous = np.array([measured[name] for name in MOTOR_NAMES[:NUM_JOINTS]])
            dt = _FIRST_DT_S
        else:
            previous = self._last_command[:NUM_JOINTS]
            dt = min(now - self._last_command_t, _MAX_DT_S)
        max_step = self.config.max_joint_speed * dt
        joints = previous + np.clip(joints - previous, -max_step, max_step)

        return np.append(joints, gripper)

    @check_if_not_connected
    def send_action(self, action: RobotAction) -> RobotAction:
        """Command the arm to a target joint configuration.

        The action is cut to the joint limits and to ``max_joint_speed``. While the arm is busy with a
        blocking move (the home key), nothing is sent.

        Returns:
            The action sent, or, while nothing is sent, the measured pose the arm holds.
        """
        missing = [f"{motor}.pos" for motor in MOTOR_NAMES if f"{motor}.pos" not in action]
        if missing:
            raise ValueError(f"The action is missing {missing}.")
        target = np.array([float(action[f"{motor}.pos"]) for motor in MOTOR_NAMES])

        command = self._limit(target)
        if not self.bus.write(command):
            return {f"{motor}.pos": val for motor, val in self.bus.read().items()}

        self._last_command = command
        self._last_command_t = time.perf_counter()
        self._command_epoch = PIPER_MOTION.epoch
        return {f"{motor}.pos": float(val) for motor, val in zip(MOTOR_NAMES, command, strict=True)}

    def _release(self) -> None:
        """Park and disable the arm, and disconnect the cameras: whatever is connected."""
        if self._home_key is not None:
            self._home_key.stop()
            self._home_key = None
        self._homer.join()
        try:
            if self.bus.is_connected:
                self.bus.disconnect()
        finally:
            for cam in self.cameras.values():
                if cam.is_connected:
                    with contextlib.suppress(Exception):
                        cam.disconnect()

    @check_if_not_connected
    def disconnect(self) -> None:
        self._release()
        logger.info(f"{self} disconnected.")
