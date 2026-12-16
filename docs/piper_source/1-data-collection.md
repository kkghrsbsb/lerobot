# 1-数据采集

请先看 [0-about](./0-about.md) 配置好环境

## 一、理解与安全

整体流程

```
启动 → connect（使能 + 回零位） → [episode 循环] → disconnect（安全关闭）
                                        │
                          ┌─────────────┼─────────────┐
                          ▼             ▼             ▼
                      录制 episode   等待 reset   保存 episode
                     (episode_time_s) (按键确认)   (save_episode)
```

启动前请确认 U-Arm 静止放在座上，机械臂周围没有障碍；可以按 Esc 随时停止

如发生碰撞，异常状态控制等故障，不想插拔电源，可以运行失能脚本：

```bash
uv run src/lerobot/robots/piper_follower/scripts/disable_safe.py
```

## 二、语音提示

一定要听本机语音提示做操作

可能会听到

"Recording episode x .."

开始一次 episode 摇操录制

"reset the environment"

录制停止，reset 任务环境；在提前结束 或 `episdoe_time_s` 超时后

## 三、按键控制

`→`（右箭头）或 `n`

提前结束当前这一段，直接进入重置阶段；如果已经在重置阶段，就跳过重置，开始下一段

`←`（左箭头）或 `r`

丢掉当前这一段，重新录这一段

`Esc` 或 `q`

停止整个录制，已经录完的段会保存

`Home`

> 需要在重置阶段按 `Home

Piper 回零，夹爪同时关到 0 m，并有语音提示。

录制中途按 `Home` 会毁掉那一段。 这个按键没有阶段判断，机械臂回零时那段数据里动作是冻结的。要回零，最好在重置阶段按。

## 四、示例与规范

本地数据采集示例：

```bash
uv run --no-sync lerobot-record \
  --robot.type=piper_follower \
  --teleop.type=uarm_leader \
  --dataset.repo_id=local/piper_uarm_try \
  --dataset.single_task="try" \
  --dataset.fps=20 \
  --dataset.num_episodes=2 \
  --dataset.episode_time_s=60 \
  --dataset.reset_time_s=30 \
  --dataset.push_to_hub=false \
  --display_data=true
```

> 这里必须加 --no-sync。不加的话，uv run 会先按锁文件同步环境，可能把你手动装进 .venv 的 pyorbbecsdk（cp312 wheel）、piper_control 等这些包卸掉或换掉。

参数配置：

对于 `--dataset.repo_id=`

数据集默认写到 `~/.cache/huggingface/lerobot/../`

推荐格式：local/<机器人>_<任务>，全小写，用下划线或连字符，不要空格和中文。
  
eg. local/piper_uarm_pick_cube

对于 `--dataset.single_task=`

建议写成完整的一句话，例如 "Pick up the orange cube and put it in the box","Place the little doll on the small cushion"。策略训练（尤其是带语言条件的）会用到它，它比数据集名字更重要。

对于 `--dataset.episode_time_s=`，`--dataset.reset_time_s=`

建议预留 60 s 以上的录制时间，30 s 以上的重置时间。

对于 `--dataset.push_to_hub=`

采集结束后是否上传 HuggingFace Hub。

对于 `--display_data=`

是否通过 rerun 可视化相机和关节数据。


### 如何更换机械臂零位

机械臂的零位：`src/lerobot/robots/piper_follower/config_piper_follower.py`

U-Arm 的对齐位：`src/lerobot/teleoperators/uarm_leader/config_uarm_leader.py`


不用改代码的做法:

```bash
--robot.init_position='[-1.5708, 0.0, 0.0, 0.0, 0.0, 0.0]' \
  --teleop.home_position='[-1.5708, 0.0, 0.0, 0.0, 0.0, 0.0]'
```

两个值都能在命令行覆盖，两处写成同一个值就行，不用改源码
