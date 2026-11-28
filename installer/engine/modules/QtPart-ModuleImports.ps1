foreach ($qtDependency in $args) {
    if ($qtDependency -cnotmatch '\A[A-Za-z]+\z') { throw 'INVALID_ENGINE_MODULE_NAME' }
    Import-Module (Join-Path $PSScriptRoot ('QTrade.' + $qtDependency + '.psm1')) -DisableNameChecking
}
