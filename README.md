# MateBook E 2022 的 i915 DSI 修复（LineageOS for PCs，Linux 7.2）

华为 MateBook E 2022（DRC-WXX，Tiger Lake，双链路 DSI 面板）在
[LineageOS for PCs](https://github.com/mateusseiboth/android_device_pc_x86_64)
（`lineage-24.0`，内核 = upstream Linux 7.2）上：从 U 盘引导安装时界面横向割裂/花屏，
之后光标卡顿，休眠唤醒后屏幕不亮。

这里给出四个内核补丁（针对 `kernel/pc` 树，也就是 upstream 7.2），
以及一个 GitHub Actions 工作流，用 vanilla Linux 7.2 源码把
`drivers/gpu/drm/i915` 编出来并核对补丁确实进了 `i915.ko`。

## 根因

`mipi_exec_gpio()`（`drivers/gpu/drm/i915/display/intel_dsi_vbt.c`）在 ICL+ 上执行
native MIPI GPIO 序列（commit `f087cfe6fcff`）。MateBook E 的 VBT 把
`DEASSERT_RESET + INIT_OTP + DISPLAY_ON` 打包进 `INIT_OTP`，内核去翻 HPD /
`PP_CONTROL` 引脚，打乱了固件（UEFI GOP 显示 logo 时）已经设好的面板状态，
首次 modeset 因此横向割裂。

同一面板在 7.2 上还有两个次生问题：

- `45c548642b56`（drm/i915/dsb: Use DSB for plane/color management updates）
  让后续提交的画面撕裂；
- 传统光标快速路径绕过 `intel_pipe_update_end()`，command mode 下面板收不到
  frame update，指针卡住后跳变。

## 补丁

| 文件 | 作用 |
|---|---|
| `patches/0040-drm-i915-dsi-skip-native-mipi-gpio-on-huawei-matebook-e.patch` | DMI 命中 `HUAWEI DRC-WXX` / `HUAWEI MateBook E` 时跳过 native MIPI GPIO，保留固件状态。模块参数 `i915.dsi_native_gpio_bypass`（`-1` auto / `0` never / `1` always） |
| `patches/0041-drm-i915-dsb-do-not-use-dsb-for-dsi-outputs.patch` | DSI 输出不用 DSB，回退 MMIO |
| `patches/0042-drm-i915-dsi-send-frame-update-after-legacy-cursor-update.patch` | 光标快速路径补发 `icl_dsi_frame_update()` |
| `patches/0043-drm-i915-dsi-replay-native-gpio-on-resume.patch` | 0040 的副作用修复：suspend 钩子置位，恢复提交的第一个 `pre_pll_enable()` 一次性放行 native GPIO，唤醒后面板重新上电。参数 `i915.dsi_native_gpio_resume`（`-1` auto / `0` off / `1` 全量 / `2` 仅电源轨） |

**顺序有依赖**：0043 修改 0040 引入的 `dsi_skip_native_gpio(int)` 签名，必须
0040 → 0043 顺序应用（文件名排序即正确顺序）。

DMI 表只命中 MateBook E；其他机型上这些补丁不改变行为（`-1` 即 auto 是默认值）。

## 用法（LineageOS for PCs 设备树）

```bash
git clone https://github.com/mateusseiboth/android_device_pc_x86_64 -b lineage-24.0
cp patches/004*.patch android_device_pc_x86_64/kernel/patches/
# 然后照常构建：
PC_SECUREBOOT_KEYS=~/keys android_device_pc_x86_64/kernel/build_kernel.sh all
```

`kernel/build_kernel.sh` 先把补丁涉及的文件 `git checkout` 回 HEAD，再按文件名
顺序 `git apply` 全部补丁，不需要额外改动。

也可以只重建内核（不建 Android），见设备树 README 的
"Trying a kernel without building Android"。

## CI

`.github/workflows/build-i915.yml` 有两个 job：

1. **patch-check**：把补丁应用到 **Linux 7.2** 与 **Linux 7.2.15** 两棵
   vanilla 源码树，确认无拒绝、无 `.rej`/`.orig`，并检查补丁内容确实在文件里。
2. **build**：在 Linux 7.2 上 `CONFIG_DRM_I915=m`（与 PC 内核一致），用 clang 18
   编译 `bzImage` + `modules`，然后检查 `i915.ko` 中确实包含五个补丁的格式串：

   ```
   Not touching native DSI GPIOs
   DSB not used for DSI output
   DSI legacy cursor fastpath
   DSI suspend: panel will be re-powered
   DSI resume: replaying native MIPI GPIO
   ```

   产物 `i915-matebook-e-7.2` 包含 `i915.ko`、`bzImage`、`.config`、`build.log`、
   `SHA256SUMS`。

注意：`build-i915.yml` 的 `i915.ko` 来自 vanilla 7.2 + 这四个补丁，**不能**直接替换 PC 镜像里
的模块（版本、签名、Fedora config 都不同）。它的用途是证明补丁能编译、内容确实
进入产物；真正可用的内核由设备树自己的 `build_kernel.sh` 构建。

`build-iso-remaster.yml` 是真正可用的镜像流水线：手动触发，用 Linux 7.2.15 +
设备树的全部内核补丁和这四个 i915 补丁构建完整内核，签名后 remaster 进官方 ISO，
除内核与模块外，`--key` 还会把本次签名证书放进 ISO 供 MokManager enroll，并更新
`SECURE_BOOT.txt`；其余 Android 内容不变。它在
`ubuntu-24.04` 标准 runner 上运行；磁盘紧张，可选择不构建 wl / facetimehd / vd55g0
这三个树外模块。产物是 GitHub Release（ISO 按 900 MiB 分片，因为单个 release
asset 上限 2 GiB），附 `SHA256SUMS.iso` / `SHA256SUMS.parts`。

Secure Boot 密钥有两种模式：

- 设置仓库 secrets `SB_PRIVATE_KEY`（PEM 私钥）和 `SB_CERT`（PEM 证书）：每次构建
  用同一把钥匙，已经 enroll 过 DER 的机器升级后不用重复 enroll；
- 不设置 secrets：每次构建临时生成新钥匙，ISO 自带 `ENROLL_THIS_KEY_TOO_kernel.der`，
  真机每次都要重新 enroll。

私有密钥只写入 runner 的临时目录，不会进产物、artifact 或仓库。

## 运行时开关

`CONFIG_DRM_I915=m`，参数可写 `kernel/modules.options`（`BOARD_VENDOR_KERNEL_MODULES_OPTIONS_FILE`）：

```
options i915 dsi_native_gpio_bypass=1
options i915 dsi_native_gpio_resume=2
```

或内核命令行 `i915.dsi_native_gpio_bypass=1`。

- `dsi_native_gpio_bypass=0`：关闭割裂修复。
- `dsi_native_gpio_resume=0`：唤醒不重放（屏幕保持黑）。
- `dsi_native_gpio_resume=2`：只重放电源轨、不动 RESET_1/2 —— 万一完整重放
  又把撕裂带回来的退路（HPD 引脚兼作面板复位）。

## 验证（真机）

```bash
sudo dmesg | grep -E 'native DSI GPIOs|DSB not used for DSI|DSI legacy cursor|DSI suspend|DSI resume'
```

| 输出 | 含义 |
|---|---|
| `Not touching native DSI GPIOs (dsi_native_gpio_bypass=-1, -1 = auto/DMI), keeping firmware state` | 0040 生效 |
| `[CRTC:..] DSB not used for DSI output, falling back to MMIO` | 0041 生效 |
| `[CRTC:..] DSI legacy cursor fastpath: sending frame update (mode_flags=0x..)` | 0042 生效；`mode_flags` 带 TE0/TE1 位说明面板处于 command mode |
| `DSI suspend: panel will be re-powered by the resume path` | 休眠时 0043 置位 |
| `DSI resume: replaying native MIPI GPIO power-up sequences` | 唤醒时 0043 重放 |

## 已知取舍

- 0040 依赖固件冷启动时已点亮面板；无内屏冷启动时内核不会重新给内屏上电。
- 0043 的标志是全局 static，双链路 DSI 的两个 encoder 共享，只有恢复提交里
  第一个 `pre_pll_enable()` 放行 GPIO。
- 补丁思路与在 Deepin 25.3（6.18）和 FydeOS v23（6.12）上已发布验证的版本相同，
  这里只是适配 7.2 的代码结构。
