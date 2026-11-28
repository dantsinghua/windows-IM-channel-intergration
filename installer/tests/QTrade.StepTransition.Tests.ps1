BeforeAll {
    $entry = Join-Path (Split-Path -Parent $PSScriptRoot) 'engine\run-step.ps1'
    $tokens = $null
    $errors = $null
    $ast = [Management.Automation.Language.Parser]::ParseFile($entry, [ref]$tokens, [ref]$errors)
    if ($errors) { throw 'DISPATCHER_PARSE_ERROR' }
    $definition = $ast.Find({ param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Save-QtStepTransition'
    }, $false)
    if (-not $definition) { throw 'TRANSITION_DEFINITION_MISSING' }
    . ([scriptblock]::Create($definition.Extent.Text))

    function Set-QtState {
        param($State, $To, $Note)
        $script:events.Add('set')
        $script:noteBound = $PSBoundParameters.ContainsKey('Note')
        $script:noteSeen = $Note
        if ($script:failSet) { throw 'SET_SYNTHETIC_FAILED' }
        $State.Step = $To
        $paths.StateFile = 'after-state-change'
        return 'suppress-set-output'
    }

    function Write-QtInstallState {
        param($State, $Path)
        $script:events.Add('write')
        $script:persisted = $State
        $script:writtenStep = $State.Step
        $script:writtenPath = $Path
        if ($script:failWrite) { throw 'WRITE_SYNTHETIC_FAILED' }
        return 'suppress-write-output'
    }
}

Describe 'Installer step transition persistence' {
    BeforeEach {
        $script:events = [Collections.Generic.List[string]]::new()
        $script:failSet = $false
        $script:failWrite = $false
        $script:noteBound = $false
        $script:noteSeen = $null
        $script:persisted = $null
        $script:writtenStep = $null
        $script:writtenPath = $null
        $paths = [pscustomobject]@{ StateFile = 'before-state-change' }
        $state = [pscustomobject]@{ Step = 'old' }
    }

    It 'sets then persists the same changed state exactly once without leaking command output' {
        $returned = @(Save-QtStepTransition -State $state -To 'next')
        ($script:events -join ',') | Should -BeExactly 'set,write'
        [object]::ReferenceEquals($state, $script:persisted) | Should -BeTrue
        $script:writtenStep | Should -BeExactly 'next'
        $returned.Count | Should -Be 0
    }

    It 'reads the persistence destination after Set-QtState has finished' {
        Save-QtStepTransition -State $state -To 'next'
        $script:writtenPath | Should -BeExactly 'after-state-change'
    }

    It 'keeps a missing note unbound' {
        Save-QtStepTransition -State $state -To 'next'
        $script:noteBound | Should -BeFalse
    }

    It 'forwards an explicit note without altering it' {
        Save-QtStepTransition -State $state -To 'next' -Note '  note  '
        $script:noteBound | Should -BeTrue
        $script:noteSeen | Should -BeExactly '  note  '
    }

    It 'keeps explicit empty and null notes bound' {
        Save-QtStepTransition -State $state -To 'one' -Note ''
        $script:noteBound | Should -BeTrue
        $script:noteSeen | Should -BeExactly ''
        Save-QtStepTransition -State $state -To 'two' -Note $null
        $script:noteBound | Should -BeTrue
        ($null -eq $script:noteSeen) | Should -BeTrue
    }

    It 'propagates a state-change error and never calls persistence' {
        $script:failSet = $true
        { Save-QtStepTransition -State $state -To 'next' } | Should -Throw -ExpectedMessage 'SET_SYNTHETIC_FAILED'
        ($script:events -join ',') | Should -BeExactly 'set'
    }

    It 'propagates persistence failure to the dispatching step' {
        $script:failWrite = $true
        { Save-QtStepTransition -State $state -To 'next' } | Should -Throw -ExpectedMessage 'WRITE_SYNTHETIC_FAILED'
        ($script:events -join ',') | Should -BeExactly 'set,write'
    }
}
