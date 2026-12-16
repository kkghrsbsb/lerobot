# 一、主要补充

`src/lerobot/motors/piper`

基于 piper_control 的 Piper 机械臂 CAN 总线驱动，负责使能、读取关节和夹爪位置、下发指令（夹爪由后台线程平滑推送）、阻塞式回零和断开时停靠安全位，并通过 PIPER_MOTION 信号告知其他模块"刚回过零"。

`src/lerobot/robots/piper_follower`

把总线封装成 lerobot 的 Robot，提供 get_observation、send_action（带限位和限速）和连接时回零，并新增异步的 Home 键（home.py），可在录制中让 Piper 回零且夹爪同时收到 0 m，不影响 record 流程；另带腕部相机 Orbbec DaBai DC1 的相机类（`type: dabai`，由 `dabai_camera.py` 通过 pyorbbecsdk 在进程内直接读取，wheel 放在 `dist/`），默认相机为 DaBai 加 EMEET C960（按 `/dev/v4l/by-id` 固定路径，换主机后同一台相机不用改配置）。以后如果需要更换摄像头，请更改 `config_piper_follower.py` 参数。

`src/lerobot/teleoperators/uarm_leader`

把自制 U-Arm 的串口舵机读数映射成 Piper 的 7 维动作（符号、缩放、平滑、夹爪），并在每次 Piper 回零后自动重新对齐零点，因此录制流程里不需要额外的处理步骤。

# 二、环境搭建

新设备连接 Piper 一次性 CAN 口激活（需要 udev rule，参考 [piper-control](https://github.com/Reimagine-Robotics/piper_control) 文档）：

```bash
git clone https://github.com/kkghrsbsb/test-teleop-uarm-piper.git
cd test-teleop-uarm-piper
sudo ./src/lerobot/robots/piper_follower/scripts/piper-generate-udev-rule -i can0 -b 1000000
```

克隆仓库，切换 `feat/piper-adapter-src` 分支

```bash
git clone https://github.com/kkghrsbsb/lerobot.git
cd lerobot
git switch feat/piper-adapter-src
```

装 lerobot 本体和录制要用的依赖（跟着锁文件走）

```bash
uv sync --locked --extra core_scripts
```

把 Piper 的两个包装进同一个 .venv（两个都从 git 装）

```bash
uv pip install \
  "piper-sdk @ git+https://github.com/Reimagine-Robotics/piper_sdk.git" \
  "piper-control @ git+https://github.com/Reimagine-Robotics/piper_control.git"
# 验证守卫能看到，预期输出 piper available: True。
.venv/bin/python -c "import lerobot.utils.import_utils as i; from lerobot.motors.piper.piper import PiperMotorsBus; print('piper available:', i._piper_control_available)"
```

对于 piper 当前腕部相机 Dabai DC1 出帧（需要 USB 访问权限，参考 [piper-vision-demo](https://github.com/kkghrsbsb/piper-vision-demo/tree/main/camera/dabai_dc1)）

```bash
git clone https://github.com/kkghrsbsb/piper-vision-demo.git
cd piper-vision-demo
sudo install -m 0644 ./camera/dabai_dc1/99-orbbec-dabai-dc1.rules /etc/udev/rules.d/99-orbbec-dabai-dc1.rules
sudo udevadm control --reload-rules
```

然后拔插一次相机。

# 三、相机编译相关

DaBai DC1 没有 `/dev/video` 节点（内核 uvcvideo 无法使用），只能走 Orbbec SDK，即 `pyorbbecsdk`。

`src/lerobot/robots/piper_follower/dist/` 里现成的 wheel 是 `pyorbbecsdk-1.3.1-cp312-cp312-linux_x86_64.whl`（Orbbec SDK 1.10.16），**只适用于当前 lerobot 的 Python 3.12、Linux x86_64**，直接安装即可：

```bash
uv pip install src/lerobot/robots/piper_follower/dist/pyorbbecsdk-1.3.1-cp312-cp312-linux_x86_64.whl
```

根目录 `.gitignore` 里有 `dist/`，所以这个 wheel 是用 `git add -f` 加进仓库的。

换 Python 版本（如 3.13）或换架构（如 arm64）时需要重新编译打包，过程参考 [pyorbbecsdk 文档](https://github.com/orbbec/pyorbbecsdk/blob/main/docs/README_CN.md)，在目标 Python 和架构的机器上做：

```bash
git clone https://github.com/orbbec/pyorbbecsdk.git   # main 分支，Orbbec SDK 1.10，支持 DaBai DC1
cd pyorbbecsdk
sudo apt-get install python3-dev cmake g++            # 编译依赖

# 用目标 Python 建一个只用于编译的环境，pybind11 必须 >= 2.12
uv venv --python 3.12 venv312
uv pip install --python venv312/bin/python "pybind11>=2.12,<3" setuptools wheel

mkdir build && cd build
cmake -DPython3_EXECUTABLE=$(pwd)/../venv312/bin/python \
      -Dpybind11_DIR=$(../venv312/bin/python -m pybind11 --cmakedir) ..
make -j4
make install            # 产物在 install/lib
cd ..

# 打包，wheel 出现在 dist/
venv312/bin/python setup.py bdist_wheel
```

注意 pybind11 要 >= 2.12：仓库 `requirements.txt` 钉的 `pybind11==2.11.0` 搭配 NumPy 2 会得到步长为 0 的数组，读出的每一帧都是一片纯灰，而且不报错（相机类里已加了检查，遇到这种 wheel 会直接报错）。编译不需要装 `requirements.txt` 里的其他依赖。

替换 `dist`，并装进 lerobot 的 `.venv`：

```bash
cd lerobot
rm src/lerobot/robots/piper_follower/dist/pyorbbecsdk-*.whl
cp /path/to/pyorbbecsdk/dist/pyorbbecsdk-1.3.1-cp312-cp312-linux_x86_64.whl src/lerobot/robots/piper_follower/dist/
uv pip install --no-deps --reinstall src/lerobot/robots/piper_follower/dist/pyorbbecsdk-*.whl
git add -f src/lerobot/robots/piper_follower/dist/
```

验证（应列出 `DaBai DC1`，并读到一帧 `(480, 640, 3)`，`std` 明显大于 0；纯灰的画面 `std` 为 0）：

```bash
.venv/bin/python -c "from lerobot.robots.piper_follower import DabaiCamera, DabaiCameraConfig; print(DabaiCamera.find_cameras()); c = DabaiCamera(DabaiCameraConfig(width=640, height=480, fps=30)); c.connect(); f = c.read(); c.disconnect(); print(f.shape, 'std', round(float(f.std()), 1))"
```

# 一些对于当前的说明

现在 U-Arm 的舵机读取速度上限不高，读一次约 44 ms，折合约 22 Hz，所以控制循环只能贴近上限 20 Hz，即控制循环每秒跑 20 次。20 Hz 对抓取、放置这类缓慢到中速的任务够用，快速动作的细节会丢一些。

数采、训练、推理三处 fps 都用 20，别在中途改。

想提高 fps，瓶颈在 U-Arm 的串口读取，它是逐个舵机依次询问的。要提速需要更改读取方式为并行，光改命令行参数没有用。

# 更改日志（部分）

2026.03.18

旧 `feat/piper-robot-adapter` 分支 robot 数据流接口图

![lerobot-robot-dataflow](./images/lerobot-robot-dataflow.png)

2026.12.13

现从 lerobot 最新 tag v0.7.1 签出的分支，分支名 `feat/piper-adapter-src`

主要更改：

src/lerobot/motors/piper

src/lerobot/robots/piper_follower

此图是按下 Home 键之后的处理流程：

![piper-home-key-press-flow](./images/piper-home-key-press-flow.png)

src/lerobot/teleoperators/uarm_leader

src/lerobot/utils/import_utils.py

tests/scripts/piper-uarm/teleop_check.py

参考：

https://github.com/kkghrsbsb/test-teleop-uarm-piper
