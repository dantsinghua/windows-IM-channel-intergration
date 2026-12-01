# Independent release-gate regression. No executable or installer is launched.
#requires -Version 5.1
BeforeAll {
    $script:Installer = Split-Path -Parent $PSScriptRoot
    Import-Module (Join-Path $script:Installer 'sfx-stub\QTrade.SfxStub.psm1') -DisableNameChecking
    $build = Join-Path $script:Installer 'build\build.ps1'
    $tokens = $errors = $null
    $ast = [Management.Automation.Language.Parser]::ParseFile($build, [ref]$tokens, [ref]$errors)
    $reader = $ast.Find({
        param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Read-QtSfxOptions'
    }, $false)
    if ($errors.Count -or -not $reader) { throw 'SFX configuration parser not found in a valid build script.' }
    $source = $ast.Extent.Text
    $start = $source.IndexOf("Write-Section ('G5 ")
    if ($start -lt 0) { throw 'SFX gate start not found.' }
    $end = $source.IndexOf("`nif (`$CheckOnly)", $start)
    if ($end -le $start) { throw 'SFX gate boundary not found.' }
    $script:Gate = [scriptblock]::Create($reader.Extent.Text + "`n" + $source.Substring($start, $end - $start))
    function script:Write-Section { param($Text) }
    function script:Write-Ok { param($Text) }
    function script:Write-Bad { param($Text) }
    $script:NewStub = $env:QTRADE_TEST_SFX_STUB
    $script:FixtureStub = $script:NewStub
    if (-not $script:FixtureStub) { $script:FixtureStub = Join-Path $script:Installer 'build\QTradeSD.sfx' }
    function script:New-LegacyStub {
        (Test-QtSfxStubBinary -Path $script:FixtureStub).Ok | Should -BeTrue
        $legacy = Join-Path $TestDrive 'legacy.sfx'
        $bytes = [IO.File]::ReadAllBytes($script:FixtureStub)
        $wide = [Text.Encoding]::Unicode.GetString($bytes)
        foreach ($hit in [regex]::Matches($wide, 'QTRADE_UNIQUE_STAGE_V1')) { $bytes[2 * $hit.Index] = 0 }
        [IO.File]::WriteAllBytes($legacy, $bytes)
        return $legacy
    }
}

Describe 'SFX configuration and binary jointly prove secure random staging' {
    BeforeEach {
        $script:BuildDir = $TestDrive
        $script:InstallerRoot = $script:Installer
        $script:SfxConfigName = 'sfx-config-qtrade.txt'
        $script:StubKind = 'qtrade'
        $script:ChainHeadName = 'run-engine.cmd'
        $script:SfxAllowedKeys = @('Title','BeginPrompt','Progress','Directory','RunProgram','ExecuteFile','ExecuteParameters','InstallPath')
        $script:SfxStub = $script:FixtureStub
        $script:ConfigPath = Join-Path $TestDrive $script:SfxConfigName
        $script:Config = 'Title="Fixture"' + "`n" + 'InstallPath="%ProgramData%\\QTrade-Staging"' + "`n" + 'RunProgram="install\\engine\\run-engine.cmd"' + "`n"
    }
    It 'accepts the exact staging token with the new verified native stub' {
        if (-not $script:NewStub) { Set-ItResult -Skipped -Because 'QTRADE_TEST_SFX_STUB not supplied.'; return }
        [IO.File]::WriteAllText($script:ConfigPath, $script:Config)
        { & $script:Gate } | Should -Not -Throw
        (Test-QtSfxStubBinary -Path $script:NewStub).Ok | Should -BeTrue
    }
    It 'rejects a live-root extraction value even though InstallPath is a known key' {
        [IO.File]::WriteAllText($script:ConfigPath, $script:Config.Replace('QTrade-Staging', 'QTrade'))
        { & $script:Gate } | Should -Throw -ExpectedMessage 'QTrade SFX must use the exact %ProgramData%\QTrade-Staging token.'
    }
    It 'rejects duplicate InstallPath values rather than depending on parser winner order' {
        [IO.File]::WriteAllText($script:ConfigPath, $script:Config + 'InstallPath="%ProgramData%\\QTrade-Staging"')
        { & $script:Gate } | Should -Throw -ExpectedMessage 'Duplicate SFX configuration key: InstallPath'
    }
    It 'rejects an old patched binary that lacks the unique staging implementation' {
        $r = Test-QtSfxStubBinary -Path (New-LegacyStub)
        $r.Ok | Should -BeFalse
        ($r.Problems -join ' ') | Should -Match 'QTRADE_UNIQUE_STAGE_V1'
    }
    It 'keeps old binary out of CheckOnly validation as well as final assembly' {
        $script:SfxStub = New-LegacyStub
        [IO.File]::WriteAllText($script:ConfigPath, $script:Config)
        { & $script:Gate } | Should -Throw -ExpectedMessage 'Unsafe QTrade SFX stub: Missing QTRADE_UNIQUE_STAGE_V1 secure staging behavior marker.'
    }
}
