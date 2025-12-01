## 实验室摆放与可视化工具

这个仓库提供了一套用于实验室台面器材规划的脚本，能够在已有的大型设备模型基础上，自动摆放小型器材、生成合规布局、并将结果以 2D 图形展示。工作流程面向以下场景：

- 读取 `large_equiment.json` 描述的场景几何（目前是实验台）以及 `small_equipment.json` 描述的小器材；
- 根据边界、标签、通风橱等约束自动求解摆放方案，并考虑分组距离、前沿偏好、机械臂可达区域等软约束；
- 将生成的摆放写入 `placements_generated*.json`，同时附带机械臂的同心环工作区，用来驱动可视化；
- 借助 `visualize_layout.py` 绘制俯视图（表面、器材、机械臂可达环等）。

---

### 仓库结构

| 文件 | 说明 |
| ---- | ---- |
| `arrange_equipment.py` | 核心 CLI：`plan` 自动布局、`validate` 校验现有方案。包含机械臂环约束、分组锚点逻辑、LLM 建议钩子等。 |
| `visualize_layout.py` | 读取几何与 `placements_generated*.json`，绘制表面、器材和机械臂同心椭圆。 |
| `large_equiment.json` | 当前实验台的参数（位置、AABB 尺寸）。 |
| `small_equipment.json` | 小器材的尺寸、标签、约束示例。 |
| `placements_generated*.json` | 不同参数下生成的摆放案例，包含 `placements` 与 `workspace_rings`。 |
| `layout*.png` | 对应 JSON 的可视化图片，可用于比对不同策略。 |

---

### 核心能力速览

1. **自动求解摆放**  
   - 多种硬约束：台面边界、允许的标签 / 类型、padding 清空间、Z 对齐。  
   - 软约束：靠近桌沿、x 轴对齐、同组器材距离、表面整体均匀性。  
   - 机械臂约束：臂基设置在桌子 y 负半轴边界 + x=0 投影点，维持内外椭圆环的可达区。

2. **约束校验**  
   任意布局文件都可以通过 `validate` 子命令快速检查，输出所有违规项（越界、碰撞、机械臂不可达等）。

3. **可视化输出**  
   `visualize_layout.py` 支持直接画出表面、摆放、机械臂环，方便人工审阅。

4. **LLM 提示（可选）**  
   设置 `LAB_LAYOUT_API_KEY` 后，可在 `plan` 命令中通过 `--llm-hint` 请求外部模型给出文字建议，不影响几何求解，仅供参考。

---

### 快速使用

```bash
# 自动布局（结果写入 placements_generated8.json）
python arrange_equipment.py plan \
  --large large_equiment.json \
  --small small_equipment.json \
  --output placements_generated8.json

# 校验既有方案
python arrange_equipment.py validate \
  --large large_equiment.json \
  --small small_equipment.json \
  --placements placements_generated8.json

# 生成可视化
python visualize_layout.py \
  --large large_equiment.json \
  --small small_equipment.json \
  --placements placements_generated8.json \
  --output layout8.png
```

可选参数：

- `--group-distance`：控制同组器材允许的最大间距（默认 30cm）。  
- `--seed`：随机种子，便于复现。  
- `--llm-hint` / `--llm-model` / `--llm-base-url`：启用 LLM 建议。

---

### 数据格式说明

#### `large_equiment.json`
- 每个条目描述一个大型设备（如实验台），关键字段：`position`、`bounding_box`。  
- 解析时会自动把顶面当作可用表面，并计算机械臂的工作区（外椭圆半轴由 `ARM_OUTER_RATIO_*` 控制）。

#### `small_equipment.json`
- 包含一组小器材，提供包围盒尺寸和可选的 `constraints`（如 `group_id`、`padding_margin`、`target_surface_type`、`preference` 等）。

#### `placements_generated*.json`
- `placements`：计划的物品放置列表。  
- `workspace_rings`：对应每个表面的机械臂工作区，供可视化和仿真使用。

---

### 机制细节

- **候选点排序**：基于网格采样 + 多指标评分（中心距离、x 对齐、锚点距离、偏好等），确保放置顺序既考虑硬需求、也兼顾操作便利。  
- **锚点策略**：同组物品使用组内质心，表面所有物品也维护一个平均锚点，保证“不要过近 / 过远”的约束对所有物体生效。  
- **机械臂环**：使用内外同心椭圆保证臂的可操作范围；自动排除不在环内的候选点。

---

### 可拓展方向

- 支持更多大型设备/表面组合，以及多机械臂场景；  
- 引入物体旋转、三维姿态规划；  
- 对接仿真软件或数字孪生平台，实现自动验证；  
- 把现有规则抽象成配置文件，便于不同实验室复用。

---

如需进一步扩展或有特定约束（例如危险品专用柜、自动化流水线等），欢迎在此基础上继续迭代。祝使用顺利! 💡

