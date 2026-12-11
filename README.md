# iommu-domain-dma-ownership-validator

面向虚拟机热迁移、PCIe 直通设备复位、IOMMU 代次切换、超时重试与内存回收交错场景的
**DMA 所有权仲裁器与确定性验收验证器**。仓库不连接真实内核、QEMU、VFIO 或 IOMMU
硬件，而是用纯 Python 标准库建模代次栅栏、写屏障、完成账本、页面隔离、资源上限和
SLO 战役；核心裁决顺序可直接映射到内核/IOMMU/设备复位接入点。

## 运行

```bash
# 全量 unittest（当前 32 个用例）
./run_tests.sh
# 或
PYTHONPATH=. python3 -m unittest discover -s tests -v

# 默认中文事故剧情
PYTHONPATH=. python3 -m iommu_domain_dma_ownership_validator demo

# 完整验收：多种子 SLO、89 个闸门、内存上限和旧协议负对照
PYTHONPATH=. python3 run_acceptance.py \
  --out artifacts/iommu-dma-ownership-report.json

# 机器可读剧情/验收
PYTHONPATH=. python3 -m iommu_domain_dma_ownership_validator demo --json
PYTHONPATH=. python3 -m iommu_domain_dma_ownership_validator acceptance \
  --seeds 7,42,101 --io-count 512 --json
```

退出码：`0` 表示所有闸门通过；`1` 表示剧情或验收失败；`2` 表示命令行参数错误。

最近一次默认验收结果：`PASS 89/89`；默认剧情最大恢复延迟 `310 ms`（上限 3000 ms）。
三种种子、`io_count=512` 下，受影响设备吞吐比约 `0.984`（要求 `>= 0.85`），
P99 比值约 `1.023–1.024`（要求 `<= 1.10`）；未迁移设备吞吐比约 `0.984–0.985`，
P99 比值约 `1.022–1.023`。这些数值来自确定性虚拟时间和固定开销模型，用于验证机制与
预算比较，不是真实硬件基准。

## 事故根因与修复原则

题目中的故障来自四个顺序/身份错误：

1. **设备就绪先于旧 DMA 栅栏**：宿主发布“新 VM 可用”时，旧 IOMMU 域/设备上下文
   尚未失效，旧设备迟到 DMA 仍能翻译并写入已回收页面。
2. **完成先于写屏障**：失效请求或设备请求在底层写操作未结束时上报完成，新驱动提前
   启动传输。
3. **完成身份只按请求号关联**：超时重试和复位重放产生多个完成；新代次复用同一请求号
   时，旧完成可能覆盖新结果。
4. **不可证明的页面直接交付**：丢失写确认或存在未知在途 DMA 时，页面被正常回收并映射
   给新 VM，旧数据随后注入且客户端无错误。

本实现采用以下不变量：

- **代次单调且先栅栏后授权**：每次迁移交接/回滚生成新的所有权代次；旧 IOMMU 域先
  fence、映射清空并 flush，之后新 VM 域和 `DEVICE_READY` 才允许生效。
- **所有 DMA 经过唯一裁决点**：`OwnershipAuthority._authorize()` 同时检查设备代次、
  复位上下文、IOMMU 映射、页面归属和隔离状态；拒绝即返回带 `fault_id` 和稳定错误码的
  可归因错误，模型内存不会执行写入。
- **完成必须越过写屏障并按逻辑请求去重**：设备早完成进入 held 状态，所有 write barrier
  完成后才交付唯一 driver completion；completion ID、逻辑请求键和终态结果三层幂等。
- **不确定页面 fail-closed**：存在丢失确认/未排空写时先进入 `QUARANTINED`，从新映射
  移除；必须用迁移检查点修复并做 digest 校验，或保持隔离并返回失败，绝不直接交付。
- **回滚使用新代次**：迁移回滚不是复活旧代次，而是复位上下文并建立 rollback generation；
  原旧代次和候选新代次都保持 fenced，复位/重试/回滚重放不会产生第二个完成。
- **资源全部有硬上限**：待处理失效、故障记录、隔离页面、迁移状态、请求、完成 ID 和映射
  均通过 `MemoryBudget` 做 count/byte 记账；超限时抛出 `ResourceLimitExceeded` 或进入
  fail-closed，而不是无界增长。

## 需求映射

| 外部要求 | 实现位置 | 验证 |
| --- | --- | --- |
| 新 VM 就绪后不得有旧 VM DMA、旧数据注入或跨 VM 覆盖 | `ownership.py` 代次/IOMMU/页面裁决；`scenario.py` 主剧情迟到 DMA | `tests/test_narrative_acceptance.py::test_no_old_vm_write_after_new_ready`、`tests/test_ownership_core.py` |
| 不可解释为当前 VM 的 DMA 必须明确失败并可归因 | `FaultRecord`、`DmaVerdict`、稳定 `FaultCode` | `test_stale_generation_dma_is_explicitly_denied`、`test_unknown_completion_is_attributed` |
| 早完成不能让新驱动提前传输 | `CompletionEvent` held、`complete_write()` 后 pump、invalidation barrier | `test_early_completion_is_held_until_write_barrier`、剧情 `driverStarts` 闸门 |
| 超时重试/复位/回滚不能产生两个完成 | `DmaRequest`、attempt、completion ID 去重、终态账本 | `tests/test_completion_exactly_once.py` 全部用例 |
| 旧完成不能覆盖新请求结果 | `RequestKey(device,queue,owner_vm,request_id)` + ownership generation | `test_old_completion_reusing_new_request_id_is_fenced`、剧情 reused-id 闸门 |
| 无法证明旧请求无影响时页面不得交付 | `QuarantineRecord`、checkpoint/digest 修复、`resolve_quarantine` | `test_quarantined_page_is_removed_from_translation`、`test_unresolved_quarantine_fails_closed` |
| 故障恢复不超过 3 秒 | 虚拟时钟时间戳与 `MigrationState.recovery_latency_ms()`；验收硬闸门 | `test_recovery_within_three_seconds` |
| 吞吐 >= 基线 85%，P99 增幅 <= 10% | `engine.py` 确定性事件负载、`metrics.py` 百分位、`acceptance.py` SLO 闸门 | `tests/test_performance_slo.py`、默认 3 种子验收 |
| 四类状态内存有真实上限 | `bounded.py::MemoryBudget` 与 `models.MemoryLimits` | `test_quarantine_count_has_hard_cap`、`test_migration_state_count_has_hard_cap`、内存闸门 |
| 未迁移设备保持正常 I/O | `dev-nvme-0` 独立拓扑和负载 | `test_unaffected_device_keeps_normal_performance`、未迁移 SLO 闸门 |
| 能复现原始故障作为负对照 | `legacy.py::LegacyIncident` | `tests/test_legacy_negative.py` 和 `legacy-negative-control` 闸门 |

## 目录结构

```text
iommu_domain_dma_ownership_validator/
  models.py       枚举、配置、请求/完成/隔离/迁移记录与错误码
  errors.py       类型化协议、资源上限和不安全交接错误
  bounded.py      分类 count/byte 内存预算与百分位计算
  memory.py       确定性 4 KiB 页面、digest、checkpoint/恢复/擦除
  ownership.py    设备代次、IOMMU 域、DMA 裁决、完成账本、失效屏障、隔离和回滚
  metrics.py      设备吞吐、P50/P99/max 与报告指纹
  engine.py       确定性事件驱动稳态 I/O 性能模型（safe/baseline）
  scenario.py     中文事故剧情：超时重试、早完成、回收、隔离修复、交接、迟到 DMA、回滚
  legacy.py       旧有朴素顺序的负向故障复现
  acceptance.py   多种子验收战役与 89 个闸门
  cli.py          demo / acceptance / legacy 命令
tests/            32 个 unittest 用例
artifacts/        生成的机器可读验收报告
```

## 快速 API

```python
from iommu_domain_dma_ownership_validator import CampaignConfig, run_acceptance
from iommu_domain_dma_ownership_validator.scenario import NarrativeWorld

report = NarrativeWorld(CampaignConfig(seed=7, io_count=256)).run()
assert report["success"] is True
assert report["unexpectedMemoryWrites"] == []

campaign = run_acceptance(seeds=(7, 42, 101), io_count=512)
assert campaign["success"] is True
```

## 生产接入映射

该仓库是行为级参考实现，不替代内核补丁。落地到真实虚拟化栈时，可把裁决点映射为：

- `OwnershipAuthority` 的代次/栅栏状态 → 宿主迁移协调器与 VFIO/IOMMU group/domain 状态；
- `install_owner_generation()` / `fence_domain()` → `vfio_device` 迁移复位、IOMMU
  domain detach/attach、IOTLB flush 和硬件 DMA 隔离确认；
- `authorize_raw_dma()` → IOMMU 页表翻译、DMA ownership token、设备 reset epoch 和
  DMA API 错误传播；真实强制点必须在内核/IOMMU/设备侧，不能只依赖客户机驱动；
- `CompletionEvent` 去重 → virtio/vhost completion、设备 MSI/中断和超时重试的
  request ID + generation/attempt 幂等账本；
- `QuarantineRecord` → 迁移后可疑页隔离池、checkpoint/digest 校验、零页/重传修复和
  新 VM 映射门控；
- `MemoryBudget` → 待处理 invalidation、fault、quarantine page、migration state 的
  `kmem_cache`/固定池和配额，超限时停止交接并告警；
- `engine.py` 的 SLO 比较 → 真实 `fio`/内核 trace 的 IOPS、P99 和恢复时间采集，
  阈值保持本仓库验收常量。

## 建模边界

所有时间均为虚拟毫秒，负载、服务时间、故障注入和延迟均由固定种子生成；报告中的性能
比值用于验证协议开销和闸门逻辑。它不执行真实 DMA、不修改宿主机 IOMMU 配置，也不连接
QEMU、libvirt 或云平台控制面。
