# H3 链式身份锁定（ref2va）

## 问题

链式 `first_frame` 只能保证接缝连续。当前段首帧如果是极限特写，脸部像素不足，H3 会在段内重新建立宽景并重绘脸。只把首帧放进 `MiniMaxH3AddGuide` 也不够，因为它是弱条件引导。

## 工作流约定

- `first_frame`：上一段尾帧，负责帧级接缝。
- `refs[0]`：整条链共用的已批准角色/首帧参考图，负责身份连续。
- 两者可以同时使用：ref2va 负责身份，AddGuide 负责链首帧位置和动作连续。
- Sulphur refs 模式使用 `minimax_h3_ref2va_pruned_int8_convrot.safetensors`。
- 参考图必须来自 OpenMontage 已批准 image job，不能用未审批的临时 PNG。

## 实现

`sulphur_profile.validate_profile()` 允许 `refs`，并接受 ref2va 模型；`install_on_child_runner()` 在 refs 非空时选择 ref2va 权重。`h3_run.apply_images()` 生成 `ReferenceToVideo -> AddGuide -> BasicGuider` 图，原始 `ImageToVideo` 在 ref 模式下被替换。

## 链式提交示例

```json
{
  "image_to_video": true,
  "bindings": {"first_frame": "<approved chain-frame job>"},
  "params": {
    "profile": "sulphur3-w4a8",
    "refs": ["<approved identity image path>"],
    "model": "minimax_h3_ref2va_pruned_int8_convrot.safetensors"
  }
}
```

## 验收

1. 检查 job dump 中 `refs` 非空，且每个后续段使用同一个参考图路径/哈希。
2. 检查 worker.log 显示 `模型: minimax_h3_ref2va_pruned_int8_convrot.safetensors` 和 `[参考模式]`。
3. 抽取每段首/中/尾帧，比较脸部和参考图；不要只看 job `complete`。
4. 检查每个链缝前后帧，确保 ref2va 没破坏帧级连续。
5. 如果身份仍漂移，优先换一张包含清晰脸的 approved identity ref；不要继续堆“人物形象完全一致”提示词。
