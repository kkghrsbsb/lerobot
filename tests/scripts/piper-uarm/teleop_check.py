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

"""Try the Piper + U-Arm teleoperation on the real hardware, through the unchanged `lerobot-record`.

This is a manual check, not a pytest test (it moves a real arm, and its name does not match `test_*.py`).
It is only `lerobot-record` with the arguments of this setup filled in: no cameras, 20 fps, nothing
pushed to the Hub, and a throwaway dataset: `lerobot-record` always writes one, so it goes to a temporary
directory that is deleted when the script ends.

    .venv/bin/python tests/scripts/piper-uarm/teleop_check.py

Any `lerobot-record` argument, written `--name=value`, replaces the default of the same name:

    .venv/bin/python tests/scripts/piper-uarm/teleop_check.py --robot.port=can0 --dataset.num_episodes=1
    .venv/bin/python tests/scripts/piper-uarm/teleop_check.py --robot.home_key=h --robot.home_double_press=true

Passing `--dataset.root=...` keeps the dataset there.
"""

import shutil
import sys
import tempfile
from pathlib import Path

from lerobot.scripts.lerobot_record import main

DEFAULTS: dict[str, str] = {
    "--robot.type": "piper_follower",
    "--robot.cameras": "{}",
    "--teleop.type": "uarm_leader",
    "--dataset.repo_id": "local/piper_uarm_check",
    "--dataset.single_task": "piper uarm teleop check",
    # The U-Arm answers one servo at a time: about 20 Hz at best.
    "--dataset.fps": "20",
    "--dataset.num_episodes": "3",
    "--dataset.episode_time_s": "60",
    "--dataset.reset_time_s": "30",
    "--dataset.push_to_hub": "false",
    "--display_data": "false",
}

BANNER = """\
Piper + U-Arm teleoperation check (the real lerobot-record, nothing kept).

  Before it starts: the U-Arm still on its seat, nothing in the way of the arm.
  The arm homes first (up to 12 s), then the U-Arm is aligned (about 1.5 s, keep it still).

  Home key (default `Home`)   send the Piper home while resetting, then put the U-Arm back on its seat
  Right arrow / n             end the current phase early
  Left arrow / r              redo the episode
  Esc / q                     stop (the arm parks and disables itself)
"""


def build_args(user_args: list[str]) -> tuple[list[str], bool]:
    """The `lerobot-record` arguments: the defaults, each replaced by the user's `--name=value` of that name.

    Returns:
        The arguments, and whether the dataset goes to a temporary directory (no `--dataset.root` given).
    """
    merged = dict(DEFAULTS)
    others: list[str] = []
    for arg in user_args:
        name, sep, value = arg.partition("=")
        if sep:
            merged[name] = value
        else:
            others.append(arg)
    return [f"{name}={value}" for name, value in merged.items()] + others, "--dataset.root" not in merged


def run(user_args: list[str]) -> None:
    args, throwaway = build_args(user_args)
    tmp_dir = None
    if throwaway:
        tmp_dir = Path(tempfile.mkdtemp(prefix="piper_uarm_check_"))
        args.append(f"--dataset.root={tmp_dir / 'dataset'}")  # the directory must not exist yet

    print(BANNER)
    sys.argv = [sys.argv[0], *args]
    try:
        main()
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    run(sys.argv[1:])
