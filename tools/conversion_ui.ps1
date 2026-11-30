$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework, System.Windows.Forms

$toolRoot = Split-Path $PSScriptRoot -Parent
$conversionRoot = Split-Path $toolRoot -Parent
$workspace = Get-Content -LiteralPath (Join-Path $toolRoot 'config\workspace.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$pythonHome = [IO.Path]::GetFullPath((Join-Path $toolRoot $workspace.python.home))
$pythonVendor = [IO.Path]::GetFullPath((Join-Path $toolRoot $workspace.python.vendor))
$pythonExe = Join-Path $pythonHome 'python.exe'
$state = @{ Job = $null; Catalog = $null; Output = $null }

function Start-ToolProcess([string[]] $Arguments) {
    # Windows PowerShell uses ProcessStartInfo.Arguments, which takes one quoted string.
    $quoted = foreach ($argument in @('-X', 'utf8', '-m', 'jlc2kicad_tool') + $Arguments) {
        '"' + ($argument -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
    }
    $start = [Diagnostics.ProcessStartInfo]::new($pythonExe, ($quoted -join ' '))
    $start.WorkingDirectory = $toolRoot
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.StandardOutputEncoding = [Text.Encoding]::UTF8
    $start.StandardErrorEncoding = [Text.Encoding]::UTF8
    $start.EnvironmentVariables['PYTHONHOME'] = $pythonHome
    $start.EnvironmentVariables['PYTHONPATH'] = "$(Join-Path $toolRoot 'src');$pythonVendor"
    $start.EnvironmentVariables['PYTHONDONTWRITEBYTECODE'] = '1'
    $start.EnvironmentVariables['PYTHONNOUSERSITE'] = '1'
    $process = [Diagnostics.Process]::Start($start)
    return @{
        Process = $process
        Stdout = $process.StandardOutput.ReadToEndAsync()
        Stderr = $process.StandardError.ReadToEndAsync()
    }
}

function Get-ConversionArguments {
    $outputPath = $ui.OutputPath.Text.Trim()
    if ($outputPath -notmatch '^(?:[a-zA-Z]:[\\/]|\\\\)') {
        throw '请选择输出目录，或输入完整的绝对路径。'
    }
    $outputPath = [IO.Path]::GetFullPath($outputPath)
    if ([IO.File]::Exists($outputPath) -or
        ([IO.Directory]::Exists($outputPath) -and @(Get-ChildItem -LiteralPath $outputPath -Force).Count)) {
        throw '请选择空目录，或输入一个新的输出目录。'
    }
    $design = $ui.Design.SelectedItem.Tag
    if ($ui.SchematicOnly.IsChecked) {
        $selector = $design.schematic_id
    } else {
        $selector = $design.board_id
    }
    $arguments = @('convert', $ui.SourcePath.Text, '-o', $outputPath, '--design', $selector)
    if ($ui.SchematicOnly.IsChecked) {
        $arguments += '--schematic-only'
    }
    if ($ui.StepPath.Text -and !$ui.SchematicOnly.IsChecked) {
        $arguments += @('--step', $ui.StepPath.Text)
    } else {
        $arguments += '--no-3d'
    }
    if (!$ui.Verify.IsChecked) {
        $arguments += '--no-verify'
    }
    return $arguments
}

function Update-Controls {
    $idle = $null -eq $state.Job
    $allowStep = $idle -and $null -ne $ui.Design.SelectedItem -and !$ui.SchematicOnly.IsChecked
    $ui.InputForm.IsEnabled = $idle
    $ui.BrowseStep.IsEnabled = $allowStep
    $ui.ClearStep.IsEnabled = $allowStep -and [bool] $ui.StepPath.Text
    $ui.ConvertButton.IsEnabled = $idle -and $null -ne $ui.Design.SelectedItem -and
        ![string]::IsNullOrWhiteSpace($ui.OutputPath.Text)
    $ui.OpenOutput.IsEnabled = $idle -and [bool] $state.Output
    if ($ui.SchematicOnly.IsChecked) {
        $ui.StepHint.Text = '仅转换原理图时跳过 3D 导入。'
    } else {
        $ui.StepHint.Text = '留空时跳过 3D 导入。'
    }
}

function Update-Designs {
    $ui.Design.Items.Clear()
    if ($null -eq $state.Catalog) { return }
    $rows = if ($ui.SchematicOnly.IsChecked) { $state.Catalog.schematics } else { $state.Catalog.boards }
    foreach ($row in $rows) {
        if ($row.diagnostics.Count) { continue }
        $option = [Windows.Controls.ComboBoxItem]::new()
        $option.Content = '{0}. {1}' -f $row.index, $row.name
        $option.Tag = $row
        [void] $ui.Design.Items.Add($option)
    }
    if ($ui.Design.Items.Count -eq 1) {
        $ui.Design.SelectedIndex = 0
        $ui.Status.Text = '确认设计、装配和输出目录后开始转换。'
    } elseif ($ui.Design.Items.Count -gt 1) {
        $ui.Status.Text = '请选择要转换的设计。'
    } else {
        $ui.Status.Text = if ($ui.SchematicOnly.IsChecked) {
            '此文件没有可转换的原理图。'
        } else {
            '此文件没有可转换的板。可切换到仅转换原理图。'
        }
    }
    Update-Controls
}

function Select-InputFile($Title, $Filter, $InitialDirectory) {
    $dialog = [Microsoft.Win32.OpenFileDialog]::new()
    $dialog.Title = $Title
    $dialog.Filter = $Filter
    $dialog.CheckFileExists = $true
    if ([IO.Directory]::Exists($InitialDirectory)) {
        $dialog.InitialDirectory = $InitialDirectory
    }
    if ($dialog.ShowDialog($window)) { $dialog.FileName }
}

function Start-Inspection($Path) {
    $state.Catalog = $null
    $state.Output = $null
    $ui.SourcePath.Text = $Path
    $ui.StepPath.Clear()
    $ui.Result.Clear()
    Update-Designs
    $state.Job = Start-ToolProcess @('inspect', $Path)
    $state.Job.Kind = 'Inspect'
    $ui.Status.Text = '正在读取归档中的设计…'
    Update-Controls
}

function Show-ConversionResult($Job, $Stdout, $Stderr, $ExitCode) {
    $lines = @()
    $reportPath = Join-Path $Job.Output 'summary.json'
    if ([IO.File]::Exists($reportPath)) {
        $report = Get-Content -LiteralPath $reportPath -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($design in $report.designs) {
            $lines += '{0}  |  写出 {1}  |  源覆盖 {2}  |  回读 {3}  |  3D {4}' -f
                $design.name, $design.write.status, $design.source_coverage.status,
                $design.native_readback.status, $design.models3d.status
            $detail = "DRC $($design.drc.status)"
            if ($null -ne $design.drc.counts) {
                $detail += '  |  错误 {0}  |  警告 {1}  |  未连接 {2}' -f
                    [int] $design.drc.counts.error.raw, [int] $design.drc.counts.warning.raw,
                    [int] $design.drc.unconnected_items
            }
            $lines += $detail
            if ($design.error) { $lines += $design.error }
            if ($design.native_readback.error) { $lines += $design.native_readback.error }
            if ($design.models3d.error) { $lines += $design.models3d.error }
        }
        if ($report.error) { $lines += $report.error }
        $lines += $reportPath
        $state.Output = $Job.Output
    } else {
        $lines += $Stdout.Trim(), $Stderr.Trim()
    }
    $ui.Result.Text = ($lines | Where-Object { $_ }) -join [Environment]::NewLine
    $ui.Status.Text = if ($ExitCode -eq 0) { '工程已写出。' } else { '工程写出失败，请查看运行结果。' }
}

function Initialize-ConversionWindow {
    if (![IO.File]::Exists($pythonExe)) {
        throw "找不到 Python 运行库。请检查路径 $pythonExe"
    }
    $reader = [Xml.XmlReader]::Create((Join-Path $PSScriptRoot 'conversion_ui.xaml'))
    try {
        $script:window = [Windows.Markup.XamlReader]::Load($reader)
    } finally {
        $reader.Dispose()
    }
    $script:ui = @{}
    foreach ($name in @('InputForm', 'SourcePath', 'BrowseSource', 'SchematicOnly', 'Design', 'StepPath',
            'BrowseStep', 'ClearStep', 'StepHint', 'OutputPath', 'BrowseOutput', 'Verify', 'ConvertButton',
            'Status', 'Result', 'OpenOutput')) {
        $ui[$name] = $window.FindName($name)
    }
    $ui.BrowseSource.Add_Click({
        try {
            $path = Select-InputFile '选择 EasyEDA Pro 源工程' 'EasyEDA Pro (*.epro2)|*.epro2' (
                Join-Path $conversionRoot 'input-projects')
            if ($path) { Start-Inspection $path }
        } catch {
            $ui.Status.Text = $_.Exception.Message
            Update-Controls
        }
    })
    $ui.BrowseStep.Add_Click({
        $path = Select-InputFile '选择对应的 STEP 装配' 'STEP 装配 (*.step;*.stp)|*.step;*.stp' (
            Split-Path $ui.SourcePath.Text -Parent)
        if ($path) {
            $ui.StepPath.Text = $path
            Update-Controls
        }
    })
    $ui.ClearStep.Add_Click({ $ui.StepPath.Clear(); Update-Controls })
    $ui.SchematicOnly.Add_Checked({ Update-Designs })
    $ui.SchematicOnly.Add_Unchecked({ Update-Designs })
    $ui.Design.Add_SelectionChanged({
        # Any previously selected assembly belongs to the previous design.
        $ui.StepPath.Clear()
        if ($ui.Design.SelectedItem) {
            $ui.Status.Text = '确认设计、装配和输出目录后开始转换。'
        }
        Update-Controls
    })
    $ui.OutputPath.Add_TextChanged({ Update-Controls })
    $ui.BrowseOutput.Add_Click({
        $dialog = [System.Windows.Forms.FolderBrowserDialog]::new()
        try {
            $dialog.Description = '选择空的输出目录，或新建一个目录。'
            $dialog.ShowNewFolderButton = $true
            if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
                $ui.OutputPath.Text = $dialog.SelectedPath
            }
        } finally {
            $dialog.Dispose()
        }
    })
    $ui.ConvertButton.Add_Click({
        try {
            $arguments = Get-ConversionArguments
            $state.Job = Start-ToolProcess $arguments
            $state.Job.Kind = 'Convert'
            $state.Job.Output = $arguments[3]
            $state.Output = $null
            $ui.Result.Clear()
            $ui.Status.Text = '正在转换。启用原生回读时，KiCad 会重铺并检查生成的板。'
            Update-Controls
        } catch {
            $ui.Status.Text = $_.Exception.Message
        }
    })
    $ui.OpenOutput.Add_Click({ Invoke-Item -LiteralPath $state.Output })
    $window.Add_Closing({
        param($sender, $eventArgs)
        if ($state.Job) {
            $eventArgs.Cancel = $true
            $ui.Status.Text = '操作仍在运行，请等待完成后关闭窗口。'
        }
    })
    $timer = [Windows.Threading.DispatcherTimer]::new()
    $timer.Interval = [TimeSpan]::FromMilliseconds(200)
    $timer.Add_Tick({
        $job = $state.Job
        if (!$job -or !$job.Process.HasExited -or !$job.Stdout.IsCompleted -or !$job.Stderr.IsCompleted) { return }
        $state.Job = $null
        try {
            $stdout = $job.Stdout.GetAwaiter().GetResult()
            $stderr = $job.Stderr.GetAwaiter().GetResult()
            $exitCode = $job.Process.ExitCode
            if ($job.Kind -eq 'Convert') {
                Show-ConversionResult $job $stdout $stderr $exitCode
            } elseif ($exitCode -eq 0) {
                $state.Catalog = $stdout | ConvertFrom-Json
                Update-Designs
                $diagnostics = @($state.Catalog.diagnostics | ForEach-Object {
                    if ($_.reason) { $_.reason } elseif ($_.severity -eq 'error') { $_.code }
                })
                if ($diagnostics.Count) {
                    $ui.Result.Text = $diagnostics -join [Environment]::NewLine
                }
            } else {
                $ui.Status.Text = '无法读取源工程。'
                $ui.Result.Text = $stderr.Trim()
            }
        } catch {
            $ui.Status.Text = '无法读取运行结果。'
            $ui.Result.Text = $_.Exception.Message
        } finally {
            $job.Process.Dispose()
            Update-Controls
        }
    })
    $script:conversionTimer = $timer
    $window.Add_Closed({ $conversionTimer.Stop() })
    $timer.Start()
    Update-Controls
}

if ($MyInvocation.InvocationName -ne '.') {
    try {
        Initialize-ConversionWindow
        [void] $window.ShowDialog()
    } catch {
        [void] [Windows.MessageBox]::Show($_.Exception.Message, '嘉立创工程转 KiCad')
        exit 1
    }
}
