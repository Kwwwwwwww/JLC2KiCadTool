# JLC2KiCadTool

将嘉立创 EDA 专业版（EasyEDA Pro）的 `.epro2` 归档转换为可继续编辑的 KiCad 工程。Python 直接写出原理图、PCB、符号库、封装库和设计规则。可选导入 STEP 装配，并调用原版 KiCad 验证结果。当前源码版本为 0.3.0，验证环境为 Windows x64、Python 3.12 和 KiCad 10.0.6。

## DAC 板的 KiCad 3D 视图

![DAC 板的 KiCad 斜视图，展示顶面元器件和装配高度](docs/images/dac-3d.png)

上图由 KiCad 10.0.6 直接读取转换后的 `project.kicad_pcb` 渲染。转换时同时选择 `.epro2` 和配套的装配 STEP，即可生成带 3D 模型的 KiCad 工程。打开 PCB 编辑器，按 **Alt+3** 即可旋转查看。

![同一块 DAC 板的 KiCad 顶视图，展示模型在各封装上的位置](docs/images/dac-top.png)

这块板共有 108 个封装实例。装配 STEP 中的 96 个模型实例全部绑定成功，其余 12 个元件在源工程中没有声明模型。模型随工程保存，27 个项目库封装也写入了默认模型。

## 适合什么场景

- **迁移后继续设计。** 普通铺铜保留网络和边界，交给 KiCad 重铺。支持的固定铜图形按矢量几何写出。源铺铜缓存跳过并记录原因。
- **核对连接和规则。** 原生验证会导出网表，在交付目录重铺、保存并重开 PCB，再运行 DRC。可用 `--shadow-rule-ir` 输出规则来源，定位源规则与目标约束的对应关系。
- **连同 3D 资产交付。** 桌面界面可指定工程、板和装配 STEP。能够唯一匹配的模型保存在项目目录，以相对路径绑定到封装。有歧义的实例会列入报告。
- **批量处理时保留证据。** 每个设计分别报告写出、源对象覆盖、KiCad 回读、模型绑定和 DRC。命令退出码 0 表示请求的工程已写出，验收请读取报告各分项。

## 从源码运行（Windows PowerShell）

在仓库根目录运行。安装时使用 editable 模式，使工具能够定位仓库中的配置和脚本。准备自己的源工程，输出目录应为新目录或空目录。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install -e .
# 使用 STEP 时安装可选依赖
.\.venv\Scripts\python -m pip install -e ".[models3d]"
# 指向含 bin\kicad-cli.exe 的安装根目录
$env:JLC2KICAD_RUNTIME = 'C:\Program Files\KiCad\10.0'
.\.venv\Scripts\jlc2kicad-tool doctor
.\.venv\Scripts\jlc2kicad-tool inspect .\board.epro2
.\.venv\Scripts\jlc2kicad-tool convert .\board.epro2 --step .\assembly.step -o .\out
```

不需要模型时使用 `--no-3d`。只写工程、跳过 KiCad 原生验收时使用 `--no-verify`。多板归档可用 `--design` 选择。`doctor` 分别列出 Python 依赖、KiCad 和可选 STEP 后端的可用性。原生验收固定检查 KiCad 10.0.6 及提交 `caf7377e9cb6fa1535ec3596dcb8c99bf44a996e`。

现有 Windows 桌面入口 `JLC2KiCad-UI.cmd`、命令入口 `JLC2KiCad.cmd` 和测试入口 `Run-Tests.cmd` 使用便携目录布局。仓库和 `runtime` 为同级目录，Python 在 `runtime/kicad_nightly_R/python/python.exe`，Python 依赖在其同级 `vendor/`，KiCad 在 `runtime/kicad-10.0/`，可选 CAD 依赖在 `runtime/step3d/`。公开仓库仅分发源码。使用常规 Python 环境时可直接采用上面的命令行入口。

## 实板结果与限制

| 已验证案例 | 实际结果 | 仍需关注 |
| --- | --- | --- |
| DAC 板，带 STEP | 96 个板上实例绑定模型，27 个库封装带默认模型 | 已验证的装配条件为顶面、毫米单位和刚体变换 |
| 泰山派 3M（RK3576） | 原理图、PCB、网表及几何回读通过。重开后 DRC 为 0 错误、245 条原始警告、0 未连接、0 原理图一致性问题 | 源覆盖为 PARTIAL。947 个元件中 290 个绑定模型，其余 657 个未绑定。586 个因倾斜、镜像或底面放置被拒绝。该次完整流程约 76 分钟 |

- 输入支持专业版 `.epro2`。源属性、特殊过孔和复杂规则的适用条件各不相同。遇到未验证的变体，请查看对象诊断、覆盖报告及原始记录。
- 工程默认将 KiCad 的 `solder_mask_bridge`（阻焊开窗跨不同网络）设为忽略。上表 DRC 结果使用此设置。需要检查这类开窗时，在 PCB 编辑器的板设置中恢复其严重级别，再运行 DRC。
- 重铺采用 KiCad 算法。回读和 DRC 可以发现连接或几何问题，但制造输出的等价性仍需针对具体工程对照 Gerber 和钻孔文件。
- 底面、镜像、倾斜、定位不唯一或缺少模型声明的实例可能没有 3D 模型。请检查 `binding-report.json`，库默认模型另见 `library-binding-report.json`。

## 验证与开发

先读输出根目录的 `summary.json`，按设计查看 `write`、`source_coverage`、`native_readback`、`models3d` 和 `drc`。默认保留的工作目录中有 `readback.json` 和 `drc-reopened.json`。实际投板前请逐项复核警告及源覆盖缺口。

源码位于 `src/jlc2kicad_tool/`。`source/` 解析归档，`conversion/` 转换原理图、PCB、规则和 3D，`pipeline/` 编排任务，`project/` 写出工程，`verify/` 调用原生工具并核对结果。公开测试包含合成样例和可选实板测试入口。开发工作区中从实际设计提取的数据及依赖这些数据的测试未随仓库分发。

便携环境运行 `Run-Tests.cmd` 和 `Run-Tests.cmd 3d`。普通 Python 环境可从仓库根目录运行 `python tools/check_imports.py`，再分别以 `python -m unittest discover -s tests/pipeline` 等方式运行 engine、pipeline、enhancements 和 models3d 套件。真实工程及相应运行条件缺失时，条件测试会跳过。

## 许可证

本仓库转换器源码采用 [MIT License](LICENSE)。KiCad、Python 依赖及用户提供的 EDA 工程和 STEP 模型各自适用其原有许可。
