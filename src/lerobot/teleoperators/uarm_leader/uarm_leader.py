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

import logging
import math
import re
import time
from typing import TYPE_CHECKING, Any

import numpy as np

from lerobot.lerobot_types import RobotAction
from lerobot.motors.piper.piper import PIPER_MOTION
from lerobot.utils.decorators import check_if_already_connected, check_if_not_connected
from lerobot.utils.import_utils import _serial_available, require_package

from ..teleoperator import Teleoperator
from .config_uarm_leader import NUM_JOINTS, UArmLeaderConfig

if TYPE_CHECKING or _serial_available:
    import serial

logger = logging.getLogger(__name__)

NUM_SERVOS = NUM_JOINTS + 1  # 6 joints + the gripper
SERVO_RANGE_DEG = 270.0  # the servos turn 0-270 deg; a reading outside is a failed or garbled one
MOTOR_NAMES = [f"joint_{i}" for i in range(1, NUM_JOINTS + 1)] + ["gripper"]


class UArmLeader(Teleoperator):
    """U-Arm (home-made leader arm with Zhonglin serial servos) driving a Piper follower.

    Each frame the servos are read, mapped to Piper joint positions and returned as
    ``{joint_1..joint_6}.pos`` (rad) and ``gripper.pos`` (m).

    The U-Arm and the Piper do not share a zero, so the mapping is aligned first: with the Piper at its home
    pose and the U-Arm still on its seat, ``offset = home - sign * scale * rad(U-Arm reading)``. That is
    done by the first ``get_action()``, which blocks for about ``offset_samples`` frames, and again after
    every blocking move of the Piper (it was homed, e.g. with the follower's home key), which
    ``PIPER_MOTION`` tells. Meanwhile, and while the U-Arm is not still, the action is the home pose.

    It therefore needs a follower that homes to ``home_position`` when it connects, and a U-Arm resting on
    its seat at that moment.
    """

    config_class = UArmLeaderConfig
    name = "uarm_leader"

    def __init__(self, config: UArmLeaderConfig):
        super().__init__(config)
        self.config = config
        self._serial: Any = None
        self._sign = np.asarray(config.sign, dtype=float)
        self._scale = np.asarray(config.joint_scale, dtype=float)
        self._home = np.asarray(config.home_position, dtype=float)

        self._offset = np.zeros(NUM_JOINTS)
        self._grip_ref = 0.0
        self._smooth_q: np.ndarray | None = None
        self._last_gripper = 0.0
        # The number of Piper blocking moves seen when aligned; None = not aligned.
        self._aligned_epoch: int | None = None
        self._last_action = self._home_action()

    @property
    def action_features(self) -> dict[str, type]:
        return {f"{motor}.pos": float for motor in MOTOR_NAMES}

    @property
    def feedback_features(self) -> dict[str, type]:
        return {}

    @property
    def is_connected(self) -> bool:
        return self._serial is not None and bool(self._serial.is_open)

    @property
    def is_calibrated(self) -> bool:
        # The servos report absolute angles, and the alignment is redone whenever it is needed.
        return True

    def calibrate(self) -> None:
        pass

    def configure(self) -> None:
        pass

    def _home_action(self) -> RobotAction:
        action: RobotAction = {
            f"{motor}.pos": float(pos)
            for motor, pos in zip(MOTOR_NAMES[:NUM_JOINTS], self._home, strict=True)
        }
        action["gripper.pos"] = 0.0
        return action

    # -- servo bus ---------------------------------------------------------------------------------------

    def _query(self, servo: int) -> float:
        """Angle (deg) of one servo, or nan if it did not answer in time.

        The bus handles one command at a time: ask one servo, and wait for its reply.
        """
        port = self._serial
        port.reset_input_buffer()
        port.write(f"#{servo:03d}PRAD!".encode("ascii"))
        pattern = re.compile(rf"#{servo:03d}P(\d{{4}})")
        reply = ""
        deadline = time.perf_counter() + self.config.reply_timeout_s
        while time.perf_counter() < deadline:
            reply += port.read_all().decode("ascii", errors="ignore")
            match = pattern.search(reply)
            if match:
                return (int(match.group(1)) - 500) / 2000 * SERVO_RANGE_DEG
            time.sleep(0.0005)
        return math.nan

    def _read_angles(self) -> np.ndarray:
        """The 7 servo angles (deg); nan for a servo that did not answer."""
        return np.array([self._query(servo) for servo in range(NUM_SERVOS)])

    @staticmethod
    def _valid(angles: np.ndarray) -> bool:
        return bool(np.isfinite(angles).all() and ((angles >= 0) & (angles <= SERVO_RANGE_DEG)).all())

    # -- connection --------------------------------------------------------------------------------------

    @check_if_already_connected
    def connect(self, calibrate: bool = True) -> None:
        require_package("pyserial", extra="pyserial-dep", import_name="serial")
        self._serial = serial.Serial(self.config.port, self.config.baudrate, timeout=0.01)
        try:
            angles = self._read_angles()
            if np.isnan(angles).all():
                raise ConnectionError(
                    f"The U-Arm on {self.config.port} did not answer. Check the port and the power."
                )
            if np.isnan(angles).any():
                logger.warning(
                    "Servos %s of the U-Arm did not answer.", np.flatnonzero(np.isnan(angles)).tolist()
                )
        except Exception:
            self._serial.close()
            self._serial = None
            raise
        self._aligned_epoch = None
        logger.info(f"{self} connected.")

    @check_if_not_connected
    def disconnect(self) -> None:
        self._serial.close()
        self._serial = None
        self._aligned_epoch = None
        logger.info(f"{self} disconnected.")

    # -- alignment and mapping ---------------------------------------------------------------------------

    def _align(self) -> bool:
        """Align the mapping with the Piper at its home pose. Returns whether it succeeded.

        Blocks for ``offset_samples`` frames. Fails, to be tried again at the next frame, if a servo did
        not answer, one read out of range, or the U-Arm was not still.
        """
        epoch = PIPER_MOTION.epoch
        frames = np.array([self._read_angles() for _ in range(self.config.offset_samples)])

        if np.isnan(frames).any():
            logger.warning("Aligning the U-Arm: a servo did not answer. Check the wiring.")
            return False
        if ((frames < 0) | (frames > SERVO_RANGE_DEG)).any():
            logger.warning("Aligning the U-Arm: a reading is outside 0-%.0f deg.", SERVO_RANGE_DEG)
            return False
        std = frames.std(axis=0)
        if std.max() > self.config.offset_max_std_deg:
            logger.warning(
                "Aligning the U-Arm: it is not still, put it on its seat (std per servo, deg: %s).",
                np.round(std, 2).tolist(),
            )
            return False

        mean = frames.mean(axis=0)
        self._offset = self._home - self._scale * self._sign * np.radians(mean[:NUM_JOINTS])
        self._grip_ref = float(mean[NUM_JOINTS])
        self._smooth_q = None
        self._last_gripper = 0.0
        self._last_action = self._home_action()
        # The epoch read before the frames: a move of the Piper in the meantime makes this one stale.
        self._aligned_epoch = epoch
        logger.info("U-Arm aligned (offset, rad: %s).", np.round(self._offset, 4).tolist())
        return True

    def _smooth(self, q: np.ndarray) -> np.ndarray:
        alpha = self.config.ema_alpha
        if self._smooth_q is None or alpha is None:
            self._smooth_q = q
        else:
            self._smooth_q = alpha * q + (1 - alpha) * self._smooth_q
        return self._smooth_q

    def _map(self, angles: np.ndarray) -> RobotAction:
        """U-Arm readings (deg, valid) to a Piper action. Joint limits and speed are the follower's job."""
        q = self._scale * self._sign * np.radians(angles[:NUM_JOINTS])
        joints = self._smooth(q) + self._offset

        delta = angles[NUM_JOINTS] - self._grip_ref
        cfg = self.config
        if -cfg.gripper_tol_low_deg <= delta <= cfg.gripper_open_range_deg + cfg.gripper_tol_high_deg:
            ratio = min(max(delta / cfg.gripper_open_range_deg, 0.0), 1.0)
            self._last_gripper = ratio * cfg.gripper_max
        # else: keep the last target, the reading is taken for a glitch

        action: RobotAction = {
            f"{motor}.pos": float(pos) for motor, pos in zip(MOTOR_NAMES[:NUM_JOINTS], joints, strict=True)
        }
        action["gripper.pos"] = float(self._last_gripper)
        return action

    @check_if_not_connected
    def get_action(self) -> RobotAction:
        """The Piper action for the U-Arm's pose; the home pose while the mapping is not aligned."""
        if PIPER_MOTION.moving:
            # The Piper is being moved (homed): wait for it, and align afterwards.
            return self._home_action()
        if self._aligned_epoch != PIPER_MOTION.epoch and not self._align():
            return self._home_action()

        angles = self._read_angles()
        if not self._valid(angles):
            return dict(self._last_action)  # a failed or garbled frame: keep the last action
        self._last_action = self._map(angles)
        return dict(self._last_action)

    @check_if_not_connected
    def send_feedback(self, feedback: dict[str, Any]) -> None:
        raise NotImplementedError("The U-Arm has no feedback.")
