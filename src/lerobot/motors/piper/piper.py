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

"""Motor bus for the AgileX Piper arm, built on ``piper_control`` (CAN).

``piper_control`` and ``piper-sdk`` are optional and not part of any lerobot extra: install the
Reimagine-Robotics builds from git (see ``_INSTALL_HINT``).

Typical use, which is what ``lerobot-record`` drives through the follower::

    bus.connect()  # find the CAN port, enable the arm and the gripper
    bus.go_home()  # blocking, speed-limited move to ``init_position``
    bus.write([...])  # 6 joints (rad) + gripper (m), once per control frame
    bus.disconnect()  # park at ``safe_position``, then disable the arm and the gripper
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from lerobot.utils.decorators import check_if_already_connected, check_if_not_connected
from lerobot.utils.errors import DeviceNotConnectedError
from lerobot.utils.import_utils import _piper_control_available

if TYPE_CHECKING or _piper_control_available:
    from piper_control import piper_connect, piper_control, piper_init, piper_interface

logger = logging.getLogger(__name__)

NUM_JOINTS = 6

# `piper-control` pulls `piper-sdk` from PyPI unless told otherwise, so install both from git.
_INSTALL_HINT = (
    "uv pip install "
    '"piper-sdk @ git+https://github.com/Reimagine-Robotics/piper_sdk.git" '
    '"piper-control @ git+https://github.com/Reimagine-Robotics/piper_control.git"'
)


def _require_piper_control() -> None:
    if not _piper_control_available:
        raise ImportError(
            "'piper-control' is required to drive a Piper arm but is not installed. "
            f"Install it with: {_INSTALL_HINT}"
        )


# To auto-activate CAN on USB plug, run piper-generate-udev-rule at repo root:
# sudo ./piper-generate-udev-rule -i can0 -b 1000000
# from: https://github.com/Reimagine-Robotics/piper_control/blob/main/scripts/piper-generate-udev-rule
def connect_can() -> list[str]:
    """Find and activate the Piper CAN ports.

    Returns:
        The active CAN port names, e.g. ``["can0"]``.

    Raises:
        ValueError: if no CAN port is active.
    """
    _require_piper_control()
    ports = piper_connect.find_ports()
    logger.info("Piper CAN ports found: %s", ports)

    piper_connect.activate(ports)
    active = piper_connect.active_ports()
    if not active:
        raise ValueError("No active CAN port found. Make sure the Piper is connected and powered on.")
    return list(active)


class MotionSignal:
    """Process-wide notice that the Piper is doing, or has just done, a blocking move.

    A blocking move (homing, parking) drives the arm with the built-in controller, so whatever a leader
    device was aligned to is stale afterwards. ``lerobot-record`` builds the follower and the leader
    independently and never links them, so this module-level object is how the leader finds out. It assumes
    one Piper per process.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._moving = False
        self._epoch = 0

    @property
    def moving(self) -> bool:
        """Whether a blocking move is running."""
        return self._moving

    @property
    def epoch(self) -> int:
        """How many blocking moves have finished so far; a leader aligned at epoch N is stale at N + 1."""
        return self._epoch

    def begin(self) -> None:
        with self._lock:
            self._moving = True

    def end(self) -> None:
        with self._lock:
            self._moving = False
            self._epoch += 1


PIPER_MOTION = MotionSignal()


@dataclass
class PiperMotorsBusConfig:
    # name -> (index, model). The first six entries are the joints in order, the last is the gripper.
    motors: dict[str, tuple[int, str]]
    # CAN port name. None = auto-discover in connect().
    port: str | None = None
    # Joint positions (rad) that `go_home()` moves to, and that the arm parks at before it is disabled.
    init_position: tuple[float, ...] = (-1.5708, 0.0, 0.0, 0.0, 0.0, 0.0)
    safe_position: tuple[float, ...] = (-1.5708, 0.0, 0.0, 0.02, 0.5, 0.0)
    # Gripper opening (m) that `go_home()` closes the gripper to, while the joints move. None leaves it as is.
    home_gripper: float | None = 0.0
    # Built-in controller speed (% of max) for homing and parking.
    reset_speed: int = 10
    # Arm speed (% of max) while following per-frame position commands.
    follow_speed: int = 80
    # A blocking move is done once every joint is within `move_threshold` rad of its target.
    move_threshold: float = 0.01
    move_timeout_s: float = 12.0
    # Wait between reaching the safe position and disabling the arm.
    disable_settle_s: float = 1.0
    # Gripper force (N·m) used by every gripper command.
    gripper_effort: float = 1.0
    # The gripper is commanded by a background thread at this rate, moving at most
    # `max_gripper_speed` m/s towards the last target. A single large target per control frame makes the
    # gripper ignore most commands and lurch now and then; a stream of tiny steps follows smoothly.
    gripper_stream_hz: float = 200.0
    max_gripper_speed: float = 0.15

    def __post_init__(self) -> None:
        if len(self.motors) != NUM_JOINTS + 1:
            raise ValueError(f"Expected {NUM_JOINTS} joints and a gripper, got {len(self.motors)} motors.")
        if self.home_gripper is not None and self.home_gripper < 0:
            raise ValueError("`home_gripper` must be 0 or more, or None.")
        for name in ("init_position", "safe_position"):
            if len(getattr(self, name)) != NUM_JOINTS:
                raise ValueError(f"`{name}` must have {NUM_JOINTS} joint positions.")


class _GripperStreamer:
    """Streams gripper commands from a background thread.

    The control loop only updates the *target* with :meth:`set_target`. The thread moves the commanded
    value towards it at no more than ``max_speed`` m/s and sends a command whenever the value changed.

    It shares ``lock`` with the control loop: both send on the same CAN bus. If the thread dies, the next
    :meth:`set_target` raises, so a dead gripper does not go unnoticed.
    """

    def __init__(
        self,
        arm: piper_interface.PiperInterface,
        lock: threading.Lock,
        effort: float,
        max_speed: float,
        hz: float,
    ) -> None:
        self._arm = arm
        self._lock = lock
        self._effort = effort
        self._period = 1.0 / hz
        self._step = max_speed * self._period  # farthest the commanded value moves per tick
        self._target: float | None = None
        self._cur = float(arm.get_gripper_state()[0])  # start from the measured position
        self._error: Exception | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="piper-gripper-stream", daemon=True)
        self._thread.start()

    def set_target(self, position: float) -> None:
        if self._error is not None:
            raise RuntimeError("The Piper gripper streaming thread stopped.") from self._error
        self._target = position

    def wait_until_reached(self, timeout: float) -> bool:
        """Wait until the commanded value is the target. Returns whether it is, within ``timeout`` s."""
        deadline = time.perf_counter() + timeout
        while self._error is None and self._target is not None and abs(self._target - self._cur) > 1e-9:
            if time.perf_counter() >= deadline:
                return False
            time.sleep(self._period)
        return self._error is None

    def _run(self) -> None:
        next_tick = time.perf_counter()
        try:
            while not self._stop.is_set():
                target = self._target
                if target is not None:
                    new = self._cur + min(max(target - self._cur, -self._step), self._step)
                    if abs(new - self._cur) > 1e-9:  # nothing to send once the target is reached
                        self._cur = new
                        with self._lock:
                            self._arm.command_gripper(position=new, effort=self._effort)
                next_tick += self._period
                remaining = next_tick - time.perf_counter()
                if remaining > 0:
                    self._stop.wait(remaining)
                else:
                    next_tick = time.perf_counter()  # fell behind: re-sync instead of catching up
        except Exception as e:  # a thread's exception would otherwise vanish; surface it in set_target
            self._error = e
            logger.exception("Piper gripper streaming thread died")

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)


class PiperMotorsBus:
    """Piper arm (6 joints + gripper) over CAN, based on ``piper_control``.

    The ``PiperInterface`` is created in :meth:`connect`, so building a bus or its config neither opens
    nor discovers any CAN port.

    Joint and gripper values are in rad and m. ``piper_control`` clips joint commands to the arm's joint
    limits and the gripper to its stroke.
    """

    def __init__(self, config: PiperMotorsBusConfig) -> None:
        _require_piper_control()
        self.config = config
        self.motors = config.motors
        self.arm: piper_interface.PiperInterface | None = None
        self._is_connected = False
        # In follow mode the arm tracks the position commands of `write()` and the gripper is streamed.
        self._following = False
        self._gripper: _GripperStreamer | None = None
        # Guards CAN sends: the control loop and the gripper thread both send.
        self._can_lock = threading.Lock()
        # Held for a whole blocking move, and briefly by every `write()`. A move can run on another thread
        # (see the follower's home key), and the control loop keeps calling `write()`: it must not switch
        # the arm back to follow mode in the middle of the move, so `write()` skips while this is held.
        self._move_lock = threading.Lock()

    @property
    def is_connected(self) -> bool:
        return self._is_connected

    @property
    def motor_names(self) -> list[str]:
        return list(self.motors.keys())

    @property
    def motor_models(self) -> list[str]:
        return [model for _, model in self.motors.values()]

    @property
    def motor_indices(self) -> list[int]:
        return [idx for idx, _ in self.motors.values()]

    @property
    def _iface(self) -> piper_interface.PiperInterface:
        if self.arm is None:
            raise DeviceNotConnectedError(f"{self.__class__.__name__} is not connected.")
        return self.arm

    @property
    @check_if_not_connected
    def joint_limits(self) -> dict[str, list[float]]:
        """``{"min": [...], "max": [...]}`` in rad, from ``piper_control``."""
        return self._iface.joint_limits

    @property
    @check_if_not_connected
    def gripper_angle_max(self) -> float:
        """Gripper stroke in m."""
        return float(self._iface.gripper_angle_max)

    @staticmethod
    def _probe_enabled(
        check: Callable[[], bool],
        label: str,
        settle_s: float = 0.3,
        sample_count: int = 5,
        sample_interval_s: float = 0.05,
    ) -> bool:
        """Sample an enabled flag several times: a single read can be wrong right after the connection."""
        time.sleep(settle_s)
        samples = []
        for _ in range(sample_count):
            samples.append(bool(check()))
            time.sleep(sample_interval_s)
        enabled = any(samples)
        logger.info("Piper %s %s (samples=%s)", label, "enabled" if enabled else "disabled", samples)
        return enabled

    def _ensure_arm(self) -> None:
        """Discover the CAN port and create the ``PiperInterface``, once."""
        if self.arm is not None:
            return
        ports = connect_can()
        port = self.config.port or ports[0]
        if port not in ports:
            raise ValueError(f"Configured port '{port}' not found in active CAN ports: {ports}")
        self.arm = piper_interface.PiperInterface(can_port=port)
        logger.info("PiperInterface created on port: %s", port)

    @check_if_already_connected
    def connect(self) -> None:
        """Open the CAN port and enable the arm and the gripper, unless they already are."""
        self._ensure_arm()
        arm = self._iface

        if not self._probe_enabled(arm.is_arm_enabled, "arm"):
            logger.info("Resetting the Piper arm")
            piper_init.reset_arm(
                arm,
                arm_controller=piper_interface.ArmController.POSITION_VELOCITY,
                move_mode=piper_interface.MoveMode.JOINT,
            )
        if not self._probe_enabled(arm.is_gripper_enabled, "gripper"):
            logger.info("Resetting the Piper gripper")
            piper_init.reset_gripper(arm)

        logger.debug("Piper status:\n%s", arm.format_status())
        self._is_connected = True

    def _new_gripper_streamer(self) -> _GripperStreamer:
        return _GripperStreamer(
            self._iface,
            self._can_lock,
            effort=self.config.gripper_effort,
            max_speed=self.config.max_gripper_speed,
            hz=self.config.gripper_stream_hz,
        )

    def _leave_follow_mode(self) -> None:
        if self._gripper is not None:
            self._gripper.stop()
            self._gripper = None
        self._following = False

    @check_if_not_connected
    def move_to(
        self, position: Sequence[float], speed: int | None = None, gripper: float | None = None
    ) -> bool:
        """Blocking, speed-limited move to joint ``position`` (rad), with the built-in controller.

        That controller replaces the follow mode, so the first :meth:`write` after it switches back. It is
        safe to call from another thread than the one that calls :meth:`write`: those calls are skipped
        until the move is over. Moves run one at a time.

        With ``gripper`` (m), the gripper moves to that opening meanwhile, at ``max_gripper_speed``, and
        the call also waits for it. The built-in controller leaves the gripper alone.

        Returns:
            Whether every joint got within ``move_threshold`` before ``move_timeout_s``. The gripper is
            not part of it: it has no target it must be within.
        """
        arm = self._iface
        speed = self.config.reset_speed if speed is None else speed
        target = [float(x) for x in position]

        with self._move_lock:
            self._leave_follow_mode()
            PIPER_MOTION.begin()
            streamer: _GripperStreamer | None = None
            try:
                if gripper is not None:
                    streamer = self._new_gripper_streamer()
                    streamer.set_target(float(gripper))
                with piper_control.BuiltinJointPositionController(arm, rest_position=None) as controller:
                    arm.set_arm_mode(speed=speed)
                    logger.info("Moving the Piper to %s at %d%% speed", target, speed)
                    reached = bool(
                        controller.move_to_position(
                            target, threshold=self.config.move_threshold, timeout=self.config.move_timeout_s
                        )
                    )
                if streamer is not None and not streamer.wait_until_reached(self.config.move_timeout_s):
                    logger.warning("The Piper gripper did not get its command to %s m", gripper)
            finally:
                if streamer is not None:
                    streamer.stop()
                PIPER_MOTION.end()
        if not reached:
            logger.warning("The Piper did not reach %s within %.1fs", target, self.config.move_timeout_s)
        return reached

    def go_home(self) -> bool:
        """Blocking move to ``init_position``, closing the gripper to ``home_gripper`` at the same time."""
        return self.move_to(self.config.init_position, gripper=self.config.home_gripper)

    @check_if_not_connected
    def begin_follow(self) -> None:
        """Switch the arm to position-velocity control and start streaming the gripper.

        Without it, joint commands are ignored or limited to the speed of the last blocking move.
        :meth:`write` calls it when needed.
        """
        with self._move_lock:
            self._begin_follow_locked()

    def _begin_follow_locked(self) -> None:
        """:meth:`begin_follow`, for a caller that holds ``_move_lock``."""
        if self._following:
            return
        arm = self._iface
        arm.set_arm_mode(
            speed=self.config.follow_speed,
            arm_controller=piper_interface.ArmController.POSITION_VELOCITY,
            move_mode=piper_interface.MoveMode.JOINT,
        )
        self._gripper = self._new_gripper_streamer()
        self._following = True

    @check_if_not_connected
    def read(self) -> dict[str, float]:
        """Measured joint positions (rad) and gripper opening (m), keyed by motor name."""
        arm = self._iface
        joints = arm.get_joint_positions()
        gripper_pos, _effort = arm.get_gripper_state()
        values = [*joints[:NUM_JOINTS], gripper_pos]
        return dict(zip(self.motor_names, (float(v) for v in values), strict=True))

    @check_if_not_connected
    def write(self, target: Sequence[float]) -> bool:
        """Command ``[joint_1..joint_6 (rad), gripper (m)]`` for this control frame.

        Joints are sent at once. The gripper only gets a new target: its thread moves it there.

        Returns:
            Whether the command was sent: ``False`` while a blocking move runs, which owns the arm.
        """
        if len(target) != NUM_JOINTS + 1:
            raise ValueError(f"Expected {NUM_JOINTS + 1} values (joints + gripper), got {len(target)}.")
        values = [float(x) for x in target]
        if not all(math.isfinite(v) for v in values):
            raise ValueError(f"Refusing to send a non-finite Piper command: {values}")

        if not self._move_lock.acquire(blocking=False):
            return False
        try:
            self._begin_follow_locked()
            gripper = self._gripper
            if gripper is None:  # _begin_follow_locked() just created it
                raise RuntimeError("The Piper gripper stream is not running.")

            with self._can_lock:
                self._iface.command_joint_positions(values[:NUM_JOINTS])
            gripper.set_target(values[NUM_JOINTS])
        finally:
            self._move_lock.release()
        return True

    @check_if_not_connected
    def disconnect(self) -> None:
        """Park at ``safe_position``, then disable the gripper and the arm.

        The arm and the gripper are disabled even if parking fails or is interrupted (Ctrl+C), so
        a failed park never leaves them enabled.
        """
        arm = self._iface
        try:
            self.move_to(self.config.safe_position)
            time.sleep(self.config.disable_settle_s)
        finally:
            try:
                arm.disable_gripper()
                arm.disable_arm()
                logger.info("Piper arm and gripper disabled")
            finally:
                self._is_connected = False
