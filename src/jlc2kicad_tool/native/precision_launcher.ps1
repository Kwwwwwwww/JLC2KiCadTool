param(
    [ValidateSet('Open','Check','DryRun','CheckCached')][string]$Mode = 'Open',
    [string]$KiCadBin = ''
)
$ErrorActionPreference = 'Stop'
try {
    $projectDir = $PSScriptRoot
    $precisionSpec = Get-Content -LiteralPath (Join-Path $projectDir 'kicad-precision.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $keys = @($precisionSpec.PSObject.Properties.Name | Where-Object { $_ -cne 'maximum_threads' } | Sort-Object)
    $maximumThreads = 1
    if ($precisionSpec.PSObject.Properties.Name -ccontains 'maximum_threads') {
        if ($precisionSpec.maximum_threads -isnot [int] -or $precisionSpec.maximum_threads -lt 1 -or $precisionSpec.maximum_threads -gt 64) { throw 'Invalid maximum_threads.' }
        $maximumThreads = $precisionSpec.maximum_threads
    }
    if (($keys -join ',') -cne 'commit,runtime_bin_hint,schema,simplification_nm,version' -or
        $precisionSpec.schema -isnot [int] -or $precisionSpec.schema -ne 1 -or
        $precisionSpec.simplification_nm -isnot [int] -or $precisionSpec.simplification_nm -ne 10 -or
        $precisionSpec.version -isnot [string] -or $precisionSpec.commit -isnot [string] -or
        $precisionSpec.version -cne '10.0.6' -or
        $precisionSpec.commit -cne 'caf7377e9cb6fa1535ec3596dcb8c99bf44a996e' -or
        $precisionSpec.runtime_bin_hint -isnot [string]) { throw 'Unsupported precision manifest.' }
    $pcb = Join-Path $projectDir 'project.kicad_pcb'
    if (-not (Test-Path -LiteralPath $pcb -PathType Leaf)) { throw 'Missing project.kicad_pcb.' }
    # Explicit selection must never silently fall back to a different binary.
    $candidates = if ($KiCadBin) { @($KiCadBin) } else {
        @($precisionSpec.runtime_bin_hint, (Join-Path $env:ProgramFiles 'KiCad\10.0\bin'))
    }
    $selected = $null
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath (Join-Path $candidate 'kicad-cli.exe') -PathType Leaf)) {
            $selected = (Resolve-Path -LiteralPath $candidate).Path; break
        }
    }
    if (-not $selected) { throw 'KiCad 10.0.6 not found. Specify -KiCadBin with its bin directory.' }
    $cli = Join-Path $selected 'kicad-cli.exe'
    $editor = Join-Path $selected 'pcbnew.exe'
    if (-not (Test-Path -LiteralPath $editor -PathType Leaf)) { throw 'Missing pcbnew.exe.' }
    $runtimeDir = Join-Path $projectDir '.kicad-precision-runtime'
    $folders = @{
        APPDATA='AppData\Roaming'; LOCALAPPDATA='AppData\Local'; HOME='home'; USERPROFILE='home';
        KICAD_CONFIG_HOME='kicad-config'; KICAD_CACHE_HOME='kicad-cache';
        KICAD_DOCUMENTS_HOME='Documents'; KICAD_USER_TEMPLATE_DIR='user-templates';
        XDG_DATA_HOME='xdg-data'; XDG_CACHE_HOME='xdg-cache'
    }
    $childEnv = @{}
    foreach ($key in $folders.Keys) {
        $dir = Join-Path $runtimeDir $folders[$key]
        [void][System.IO.Directory]::CreateDirectory($dir)
        $childEnv[$key] = $dir
    }
    $childEnv['PATH'] = "$selected;$env:SystemRoot\System32;$env:SystemRoot"
    $fontConfig = Join-Path (Split-Path $selected -Parent) 'etc\fonts\fonts.conf'
    if (Test-Path -LiteralPath $fontConfig -PathType Leaf) {
        $childEnv['FONTCONFIG_FILE'] = $fontConfig
        $childEnv['FONTCONFIG_PATH'] = Split-Path $fontConfig -Parent
    }
    $configVersion = Join-Path $childEnv['KICAD_CONFIG_HOME'] '10.0'
    [void][System.IO.Directory]::CreateDirectory($configVersion)
    [System.IO.File]::WriteAllText((Join-Path $configVersion 'kicad_advanced'), "MaximumThreads=$maximumThreads`nTriangulateSimplificationLevel=10`n", [System.Text.UTF8Encoding]::new($false))
    function Quote-Argument([string]$Value) {
        # Windows CommandLineToArgvW escaping; never invoke a shell with these values.
        return '"' + [regex]::Replace([regex]::Replace($Value, '(\\*)"', '$1$1\"'), '(\\+)$', '$1$1') + '"'
    }
    function Invoke-Native([string]$Exe, [string[]]$Values, [bool]$WaitForExit) {
        $start = [System.Diagnostics.ProcessStartInfo]::new()
        $start.FileName = $Exe
        $start.Arguments = (($Values | ForEach-Object { Quote-Argument $_ }) -join ' ')
        $start.WorkingDirectory = $projectDir
        $start.UseShellExecute = $false
        $start.CreateNoWindow = $WaitForExit
        $start.EnvironmentVariables.Remove('KICAD_RUN_FROM_BUILD_DIR')
        $start.EnvironmentVariables.Remove('KICAD_ERC_CLI')
        foreach ($key in $childEnv.Keys) { $start.EnvironmentVariables[$key] = $childEnv[$key] }
        $start.RedirectStandardOutput = $WaitForExit
        $start.RedirectStandardError = $WaitForExit
        $process = [System.Diagnostics.Process]::Start($start)
        if (-not $WaitForExit) { return @{pid=$process.Id} }
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $process.WaitForExit()
        return @{exit_code=$process.ExitCode; stdout=$stdout.Result; stderr=$stderr.Result}
    }
    $version = Invoke-Native $cli @('version','--format','commit') $true
    if ($version.exit_code -ne 0 -or $version.stdout.Trim() -cne $precisionSpec.commit) { throw 'KiCad binary commit does not match verified original 10.0.6.' }
    if ($Mode -eq 'DryRun') {
        @{executable=$editor; arguments=@($pcb); environment=$childEnv; version=$precisionSpec.version; commit=$version.stdout.Trim()} | ConvertTo-Json -Depth 5
        exit 0
    }
    if ($Mode -eq 'Open') {
        Invoke-Native $editor @($pcb) $false | ConvertTo-Json
        exit 0
    }
    $schematic = Join-Path $projectDir 'project.kicad_sch'
    if (-not (Test-Path -LiteralPath $schematic -PathType Leaf)) { throw 'Missing project.kicad_sch; cannot verify schematic parity.' }
    # KiCad can return success from PCB DRC even when the parity netlist could
    # not be generated. Verify the schematic export and retain native messages.
    $netlist = Join-Path $projectDir 'precision-netlist.xml'
    if (Test-Path -LiteralPath $netlist) { Remove-Item -LiteralPath $netlist }
    $netlistResult = Invoke-Native $cli @('sch','export','netlist','--format','kicadxml','-o',$netlist,$schematic) $true
    $netlistResult | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $projectDir 'precision-netlist-command.json') -Encoding UTF8
    if ($netlistResult.exit_code -ne 0 -or -not (Test-Path -LiteralPath $netlist -PathType Leaf)) {
        throw ('Schematic netlist export failed: ' + $netlistResult.stderr)
    }
    $report = Join-Path $projectDir 'precision-drc.json'
    if (Test-Path -LiteralPath $report) { Remove-Item -LiteralPath $report }
    $arguments = @('pcb','drc','--severity-all','--all-track-errors','--schematic-parity')
    if ($Mode -eq 'Check') { $arguments += @('--refill-zones','--save-board') }
    $arguments += @('--format','json','-o',$report,$pcb)
    $result = Invoke-Native $cli $arguments $true
    $result | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $projectDir 'precision-drc-command.json') -Encoding UTF8
    if ($result.exit_code -ne 0) { [Console]::Error.WriteLine($result.stderr); exit $result.exit_code }
    $raw = Get-Content -LiteralPath $report -Raw -Encoding UTF8 | ConvertFrom-Json
    $counts = @{}
    foreach ($kind in @('violations','unconnected_items','schematic_parity')) {
        $counts[$kind] = @{error=@($raw.$kind | Where-Object severity -eq 'error').Count; warning=@($raw.$kind | Where-Object severity -eq 'warning').Count; total=@($raw.$kind).Count}
    }
    @{report=$report; counts=$counts; precision_nm=10; commit=$precisionSpec.commit;
      native_stdout=$result.stdout; native_stderr=$result.stderr; schematic_export_stderr=$netlistResult.stderr} | ConvertTo-Json -Depth 5
    if (($counts.violations.error + $counts.unconnected_items.error + $counts.schematic_parity.error) -gt 0) { exit 5 }
    exit 0
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 2
}
