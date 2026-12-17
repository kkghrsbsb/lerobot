# 2-模型训练

## 对于服务器裸环境

### 以 smolvla 为例

在服务器上部署，在原来的基础上加 `--extra smolvla --extra training`

```bash
cd path/to/lerobot
uv sync --locked --extra core_scripts --extra smolvla --extra training
```

#### 试跑 somke test (eg. --steps=50 跑个 50 步看看试跑能否跑通)

```bash
# 示例
# 请按照实际数据集名称位置，数据格式，训练需求等更改参数

cd /path/to/lerobot
CUDA_VISIBLE_DEVICES=1 uv run --no-sync lerobot-train \
  --policy.path=lerobot/smolvla_base \
  --policy.push_to_hub=false \
  --dataset.repo_id=local/piper_uarm_place_doll_20261216_222305 \
  --rename_map='{"observation.images.emeet": "observation.images.camera1", "observation.images.dabai": "observation.images.camera2"}' \
  --trackio.enable=false \
  --batch_size=32 \
  --steps=50 \
  --log_freq=10 \
  --save_checkpoint=false \
  --output_dir=outputs/train/smoke1 \
  --job_name=smoke \
  --policy.device=cuda \
  2>&1 | tee smoke.log
```

`CUDA_VISIBLE_DEVICES=1` 使用哪张编号的物理显卡

`2>&1 | tee smoke.log` 一边在屏幕上实时看训练输出，一边把所有输出（包括报错信息）完整地存到 `/path/to/lerobot/smoke.log` 里

参数配置：

对于 `--trackio.enable=`

默认是 `true` ，smoke test 的时候可以关，训练曲线等正式训练的时候再开

如果是 `true` ，会关联 `--trackio.push_to_hub=` 默认是 `true`，登录了 Hugging Face 的话，曲线会自动同步到你账号下的一个私有 Space <用户名>/lerobot-trackio，没有就会创建

所以正式训练的时候就把 `--trackio.enable=false` 换成 `--trackio.push_to_hub=false`再加 `--trackio.project=`

怎么看曲线？

在服务器上启动面板，项目名要和上面的一致：

```bash
# 项目名对应 --trackio.project=
uv run --no-sync trackio show --project <项目名>
```

在本机看，SSH 端口转发

```bash
# 本机终端（trackio 默认端口应该是 7860）
ssh -L 7860:localhost:7860 用户名@服务器地址
```

对于 `--output_dir`

实验输出目录，试跑的时候把目录命名为 smoke1、smoke2、smoke3 出于两个原因：

避免目录冲突报错：很多训练框架（包括 LeRobot）在启动时，如果发现 --output_dir 指定的文件夹已经存在，会直接报错退出，或者直接覆盖掉上一次的运行结果。每次改一下编号（比如从 smoke1 改成 smoke2），就能确保是一个全新的空目录。

方便对比不同的试跑配置：例如 smoke1 测的是 batch_size=16，smoke2 改成了 batch_size=32，smoke3 换了数据集或 rename_map。用编号区分开，方便回头看每次试跑的日志和配置差异。

对于 `--job_name=`

是给这次训练起的名字，只是一个标签会写进日志，不影响训练本身

对于 `--rename_map=`

把数据集里的相机名映射成预训练模型期望的名字，如果两边对不上，策略会找不到图像输入，训练会报错或者图像被忽略

#### 正式训练

```bash
# 示例
# 请按照实际数据集名称位置，数据格式，训练需求等更改参数

cd /path/to/lerobot
CUDA_VISIBLE_DEVICES=1 nohup uv run --no-sync lerobot-train \
  --policy.path=lerobot/smolvla_base \
  --policy.push_to_hub=false \
  --dataset.repo_id=local/piper_uarm_place_doll_20261216_222305 \
  --rename_map='{"observation.images.emeet": "observation.images.camera1", "observation.images.dabai": "observation.images.camera2"}' \
  --trackio.push_to_hub=false \
  --trackio.project=piper_uarm \
  --batch_size=32 \
  --steps=20000 \
  --save_freq=5000 \
  --output_dir=outputs/train/piper_smolvla \
  --job_name=piper_smolvla \
  --policy.device=cuda \
  > train.log 2>&1 &
```

`nohup` (no hang up 不挂断)让程序在后台持续运行

`> train.log 2>&1 &` 把程序的所有输出（正常信息 + 报错信息）存进 `/path/to/lerobot/train.log` ，同时让程序在后台静默运行

对于 `--save_freq=`

保存 checkpoints 频率。示例对应 005000、010000、015000、020000 和 last
